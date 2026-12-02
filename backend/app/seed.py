"""load cities' places ahead of time, so guests never wait on overpass.

    python -m app.seed --cities Lisbon Rome Barcelona

for each city: one nominatim lookup for its box, one overpass query for its
places, then the box is recorded in osm_areas. a city whose area is already
loaded is skipped, so it's safe to run again (e.g. on every deploy).
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.geocode import GeocodeError, NominatimClient, get_geocoder
from app.overpass import (
    OverpassError,
    check_box,
    get_overpass,
    parse_elements,
    store_places,
)
from app.sync import PlaceSource, clamp_area, covering_area, record_area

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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cities", nargs="+", required=True, metavar="CITY",
        help='e.g. --cities Lisbon Rome "New York"',
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    results = seed(args.cities)
    for result in results:
        print(f"{result.city:<20} {result.outcome:<8} {result.detail}")
    if any(result.outcome == "failed" for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
