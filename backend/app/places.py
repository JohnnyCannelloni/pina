"""load places from the command line: list, sync and seed.

    python -m app.places list                 destinations and their place counts
    python -m app.places sync 2               sync one destination
    python -m app.places sync --all           sync every destination
    python -m app.places seed Lisbon Rome     load cities ahead of time

sync uses the same sync_destination as the api: one overpass query per
destination, skipped when a loaded area already covers it. seed loads a
city's places without any destination, one nominatim lookup and one
overpass query per city, and skips cities already loaded, so it's safe to
run again (e.g. on every deploy).
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.geocode import GeocodeError, NominatimClient, get_geocoder
from app.models import Destination, SyncState
from app.overpass import (
    OverpassError,
    check_box,
    get_overpass,
    parse_elements,
    store_places,
)
from app.sync import (
    PlaceSource,
    clamp_area,
    covering_area,
    places_in,
    record_area,
    sync_destination,
)

logger = logging.getLogger(__name__)

#: nominatim's usage policy: at most one request a second.
SECONDS_BETWEEN_CITIES = 1.0


@dataclass(frozen=True)
class SeedResult:
    city: str
    #: "loaded", "skipped" (already loaded) or "failed".
    outcome: str
    detail: str


def seed_city(
    db: Session,
    city: str,
    geocoder: NominatimClient,
    overpass: PlaceSource,
) -> SeedResult:
    """load one city's places, unless its area already is. commits."""
    try:
        matches = geocoder.search(city, limit=1)
    except GeocodeError as exc:
        return SeedResult(city, "failed", str(exc))
    if not matches:
        return SeedResult(city, "failed", "No such place.")

    match = matches[0]
    # the same clamp as an added destination, so the box fits one query.
    box = clamp_area(
        match.latitude, match.longitude,
        match.south, match.west, match.north, match.east,
    )
    if covering_area(db, *box) is not None:
        return SeedResult(city, "skipped", f"{match.name} is already loaded.")

    try:
        check_box(*box)
        written = store_places(db, parse_elements(overpass.fetch(*box)))
    except OverpassError as exc:
        db.rollback()
        return SeedResult(city, "failed", str(exc))

    record_area(db, match.name, *box)
    db.commit()
    return SeedResult(city, "loaded", f"{written} places for {match.name}.")


def seed(
    cities: list[str],
    session_factory: Callable[[], Session] = SessionLocal,
    geocoder: NominatimClient | None = None,
    overpass: PlaceSource | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> list[SeedResult]:
    """seed each city in turn, pausing between them for nominatim."""
    geocoder = geocoder or get_geocoder()
    overpass = overpass or get_overpass()
    results = []
    with session_factory() as db:
        for index, city in enumerate(cities):
            if index:
                pause(SECONDS_BETWEEN_CITIES)
            results.append(seed_city(db, city, geocoder, overpass))
    return results


# --- list and sync ------------------------------------------------------------


def list_destinations() -> None:
    """print every destination and how many places are loaded in its area."""
    with SessionLocal() as db:
        rows = list(db.scalars(select(Destination).order_by(Destination.id)))
        if not rows:
            print("No destinations yet. Add one in the app.")
            return
        print(f"{'id':>3}  {'name':<24} {'state':<9} {'places':>7}")
        for destination in rows:
            print(
                f"{destination.id:>3}  {destination.name[:24]:<24} "
                f"{destination.sync_state:<9} {places_in(db, destination):>7}"
            )


def sync_destinations(ids: list[int]) -> int:
    """sync each destination in turn and print how it went. returns failures."""
    failures = 0
    for destination_id in ids:
        with SessionLocal() as db:
            destination = db.get(Destination, destination_id)
            if destination is None:
                print(f"destination {destination_id}: not found")
                failures += 1
                continue
            print(f"syncing {destination.name} (id {destination_id})…")

        sync_destination(destination_id)

        with SessionLocal() as db:
            # the destination may have been deleted while it synced.
            destination = db.get(Destination, destination_id)
            if destination is not None and destination.sync_state == SyncState.READY:
                print(f"  done: {places_in(db, destination)} places loaded")
            else:
                state = destination.sync_state if destination else "deleted"
                error = destination.sync_error if destination else None
                print(f"  {state}: {error or 'see the log above'}")
                failures += 1
    return failures


# --- the command --------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--quiet", action="store_true", help="Hide progress logging.")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list", help="Destinations and their place counts.")

    sync = commands.add_parser("sync", help="Load places for destinations.")
    which = sync.add_mutually_exclusive_group(required=True)
    which.add_argument("destination", nargs="?", type=int, help="A destination id.")
    which.add_argument("--all", action="store_true", help="Every destination.")

    seed_parser = commands.add_parser("seed", help="Load cities ahead of time.")
    seed_parser.add_argument(
        "cities", nargs="+", metavar="CITY", help='e.g. Lisbon Rome "New York"'
    )

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO, format="%(message)s"
    )

    if args.command == "list":
        list_destinations()
        return

    if args.command == "sync":
        if args.all:
            with SessionLocal() as db:
                ids = list(db.scalars(select(Destination.id).order_by(Destination.id)))
        else:
            ids = [args.destination]
        if sync_destinations(ids):
            raise SystemExit(1)
        return

    results = seed(args.cities)
    for result in results:
        print(f"{result.city:<20} {result.outcome:<8} {result.detail}")
    if any(result.outcome == "failed" for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
