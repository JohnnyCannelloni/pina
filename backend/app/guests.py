"""guest owners: who is asking, what they own, and cleaning up after them.

there's no signup. the first request without a valid cookie creates an owner,
gives it a copy of the demo trip (demo_trip.json) and sets a cookie holding a
random token. the database stores only the token's sha-256, so the table
alone can't be used to impersonate anyone.

every endpoint that reads or changes trips, destinations or saved places goes
through get_owned_trip / get_owned_destination, which answer 404 (not 403)
for someone else's ids, so ids don't reveal what exists.

    python -m app.guests cleanup        delete idle guests, old rate events and cache
    python -m app.guests claim-local    move the pre-guest trips to your browser
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

from fastapi import BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, get_db
from app.models import (
    Destination,
    OsmPlace,
    Owner,
    Place,
    PlaceSource,
    SyncState,
    Trip,
)
from app.sync import covering_area, get_sync_runner

logger = logging.getLogger(__name__)

DEMO_TRIP_FILE = Path(__file__).resolve().parent / "demo_trip.json"

#: a real token is 43 characters; anything far longer isn't ours.
MAX_TOKEN_LENGTH = 128


# --- tokens and owners -------------------------------------------------------


def hash_token(token: str) -> str:
    """what's stored for a cookie token. a fast hash is fine here: the token
    is 256 random bits, so there's nothing to brute-force."""
    return hashlib.sha256(token.encode()).hexdigest()


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        settings.GUEST_COOKIE_NAME,
        token,
        max_age=settings.GUEST_INACTIVE_DAYS * 24 * 60 * 60,
        httponly=True,  # page scripts can't read it
        secure=settings.COOKIE_SECURE,  # https only, in production
        samesite="lax",  # not sent on cross-site posts
    )


def get_current_owner(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    start_sync: Callable[[int], None] = Depends(get_sync_runner),
) -> Owner:
    """fastapi dependency: the owner behind this request's cookie.

    no cookie, or one we don't know (expired, cleaned up, made up), gets a new
    owner with its own copy of the demo trip.
    """
    token = request.cookies.get(settings.GUEST_COOKIE_NAME)
    now = datetime.now(UTC)

    if token and len(token) <= MAX_TOKEN_LENGTH:
        owner = db.scalar(select(Owner).where(Owner.token_hash == hash_token(token)))
        if owner is not None:
            # refresh at most every GUEST_TOUCH_INTERVAL_MINUTES, not on every
            # request; the cookie's expiry slides forward with it.
            touch_every = timedelta(minutes=settings.GUEST_TOUCH_INTERVAL_MINUTES)
            if now - owner.last_seen_at >= touch_every:
                owner.last_seen_at = now
                db.commit()
                _set_cookie(response, token)
            return owner

    # each new guest is a demo trip; cap them per network. (imported here:
    # app.limits needs get_current_owner from this module.)
    from app import limits

    ip = limits.ip_subject(request)
    limits.check(db, ip, limits.new_guest_limit(), now=now)
    limits.record(db, "guest", ip, now=now)

    token = secrets.token_urlsafe(32)
    owner = Owner(token_hash=hash_token(token), created_at=now, last_seen_at=now)
    db.add(owner)
    to_sync = copy_demo_trip(db, owner)
    db.commit()

    _set_cookie(response, token)
    for destination_id in to_sync:
        background_tasks.add_task(start_sync, destination_id)
    logger.info("new guest owner %s", owner.id)
    return owner


def get_owned_trip(
    trip_id: int,
    owner: Owner = Depends(get_current_owner),
    db: Session = Depends(get_db),
) -> Trip:
    """the trip, if this owner has it; otherwise 404, as if it didn't exist."""
    trip = db.scalar(select(Trip).where(Trip.id == trip_id, Trip.owner_id == owner.id))
    if trip is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Trip {trip_id} not found",
        )
    return trip


def get_owned_destination(
    destination_id: int,
    owner: Owner = Depends(get_current_owner),
    db: Session = Depends(get_db),
) -> Destination:
    """the destination, if it's on one of this owner's trips; otherwise 404."""
    destination = db.scalar(
        select(Destination)
        .join(Trip)
        .where(Destination.id == destination_id, Trip.owner_id == owner.id)
    )
    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Destination {destination_id} not found",
        )
    return destination


# --- the demo trip -----------------------------------------------------------


class DemoPlace(BaseModel):
    #: an osm_places ref; the name, category and pin come from that row.
    source_ref: str
    must_go: bool = False


class DemoDestination(BaseModel):
    name: str
    osm_ref: str | None = None
    latitude: float
    longitude: float
    south: float
    west: float
    north: float
    east: float
    suggested_questions: list[str] = []
    places: list[DemoPlace] = []


class DemoTrip(BaseModel):
    trip: str
    destinations: list[DemoDestination]


@cache
def demo_template() -> DemoTrip:
    """demo_trip.json, read and validated once."""
    return DemoTrip.model_validate(json.loads(DEMO_TRIP_FILE.read_text()))


def copy_demo_trip(db: Session, owner: Owner) -> list[int]:
    """give the owner a fresh copy of the demo trip. the caller commits.

    a destination whose area is already loaded starts ready. saved places are
    looked up in osm_places, and any that aren't there are skipped, so every
    saved place is a real row. returns the ids of destinations that still
    need a sync.
    """
    template = demo_template()
    now = datetime.now(UTC)
    trip = Trip(owner=owner, name=template.trip)

    for item in template.destinations:
        loaded = covering_area(db, item.south, item.west, item.north, item.east)
        destination = Destination(
            name=item.name,
            osm_ref=item.osm_ref,
            latitude=item.latitude,
            longitude=item.longitude,
            south=item.south,
            west=item.west,
            north=item.north,
            east=item.east,
            suggested_questions=item.suggested_questions or None,
            sync_state=SyncState.READY if loaded else SyncState.PENDING,
            synced_at=now if loaded else None,
        )

        refs = [place.source_ref for place in item.places]
        rows = {
            row.source_ref: row
            for row in db.scalars(select(OsmPlace).where(OsmPlace.source_ref.in_(refs)))
        }
        # newest-first in the list, so add them in reverse to keep the file's order.
        for place in reversed(item.places):
            row = rows.get(place.source_ref)
            if row is None:
                logger.warning("demo trip: %s isn't in osm_places", place.source_ref)
                continue
            destination.places.append(
                Place(
                    name=row.name,
                    category=row.category,
                    must_go=place.must_go,
                    latitude=row.latitude,
                    longitude=row.longitude,
                    source=PlaceSource.OSM,
                    source_ref=row.source_ref,
                )
            )

        trip.destinations.append(destination)

    db.add(trip)
    db.flush()
    return [
        destination.id
        for destination in trip.destinations
        if destination.sync_state == SyncState.PENDING
    ]


# --- maintenance -------------------------------------------------------------


def cleanup(db: Session, now: datetime | None = None) -> int:
    """delete guests idle for GUEST_INACTIVE_DAYS, with everything they own.

    the database cascades owner -> trips -> destinations -> places. the local
    owner (no token) is never deleted. returns how many owners went.
    """
    cutoff = (now or datetime.now(UTC)) - timedelta(days=settings.GUEST_INACTIVE_DAYS)
    deleted = db.execute(
        delete(Owner).where(
            Owner.token_hash.is_not(None),
            Owner.last_seen_at < cutoff,
        )
    ).rowcount
    db.commit()
    return deleted


def cleanup_all(db: Session, now: datetime | None = None) -> dict[str, int]:
    """everything that expires: idle guests, old rate events, stale cache
    entries. returns how many of each went, leaving out zeros."""
    from app import intent_cache, limits, rank_cache

    counts = {
        "idle guests": cleanup(db, now),
        "rate events": limits.cleanup(db, now),
        "cache entries": intent_cache.cleanup(db, now),
        "cached rankings": rank_cache.cleanup(db, now),
    }
    return {name: count for name, count in counts.items() if count}


def claim_local(db: Session) -> tuple[int, int] | None:
    """move the local owner's trips to the most recently seen guest.

    for a dev machine: trips from before guests belong to "local", and your
    browser is a new guest. open the app once, then run this. returns
    (guest id, trips moved), or None if there's nobody to move them to.
    """
    local = db.scalar(select(Owner).where(Owner.token_hash.is_(None)))
    guest = db.scalar(
        select(Owner)
        .where(Owner.token_hash.is_not(None))
        .order_by(Owner.last_seen_at.desc(), Owner.id.desc())
        .limit(1)
    )
    if local is None or guest is None:
        return None

    trips = list(local.trips)
    for trip in trips:
        trip.owner_id = guest.id
    db.commit()
    return guest.id, len(trips)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["cleanup", "claim-local"])
    args = parser.parse_args()

    with SessionLocal() as db:
        if args.command == "cleanup":
            counts = cleanup_all(db)
            print("Deleted " + (", ".join(f"{n} {what}" for what, n in counts.items()) or "nothing") + ".")
        else:
            result = claim_local(db)
            if result is None:
                print("Nothing to move: no local trips, or no guest yet. Open the app first.")
            else:
                guest_id, moved = result
                print(f"Moved {moved} trip(s) to guest {guest_id}. Reload the app.")


if __name__ == "__main__":
    main()
