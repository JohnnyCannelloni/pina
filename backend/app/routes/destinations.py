"""destinations: find a city, add it (which starts its sync), read its sync
progress, re-run the sync, remove it."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import limits
from app.db import get_db
from app.geocode import GeocodeError, NominatimClient, get_geocoder
from app.guests import get_owned_destination, get_owned_trip
from app.models import Destination, SyncState, Trip
from app.schemas import (
    DestinationCreate,
    DestinationDetail,
    DestinationRead,
    GeocodeCandidate,
)
from app.sync import clamp_area, get_sync_runner, places_in

router = APIRouter()


def limit_geocode(request: Request, db: Session = Depends(get_db)) -> None:
    """/geocode: per ip per hour."""
    subject = limits.ip_subject(request)
    limits.check(db, subject, limits.geocode_limit())
    limits.record(db, "geocode", subject)


@router.get("/geocode", response_model=list[GeocodeCandidate])
def geocode(
    q: Annotated[str, Query(min_length=1, description="A place name to look up.")],
    _: None = Depends(limit_geocode),
    geocoder: NominatimClient = Depends(get_geocoder),
) -> list[GeocodeCandidate]:
    """candidate destinations for a typed name. several, so the user picks."""
    try:
        results = geocoder.search(q)
    except GeocodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    return [GeocodeCandidate.model_validate(result) for result in results]


@router.post(
    "/trips/{trip_id}/destinations",
    response_model=DestinationDetail,
    status_code=status.HTTP_201_CREATED,
)
def create_destination(
    trip_id: int,
    payload: DestinationCreate,
    background_tasks: BackgroundTasks,
    trip: Trip = Depends(get_owned_trip),
    db: Session = Depends(get_db),
    start_sync: Callable[[int], None] = Depends(get_sync_runner),
) -> DestinationDetail:
    """add a destination and start filling its places in the background.

    returns straight away with sync_state='pending'.
    """
    # each new destination can mean an overpass query.
    limits.check_destination_add(db, trip.owner_id)

    # shrink an oversized geocoder box, see MAX_DESTINATION_SPAN_DEGREES.
    south, west, north, east = clamp_area(
        payload.latitude,
        payload.longitude,
        payload.south,
        payload.west,
        payload.north,
        payload.east,
    )

    destination = Destination(
        trip_id=trip.id,
        name=payload.name,
        latitude=payload.latitude,
        longitude=payload.longitude,
        south=south,
        west=west,
        north=north,
        east=east,
        osm_ref=payload.osm_ref,
        sync_state=SyncState.PENDING,
    )
    db.add(destination)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "ix_destinations_trip_osm_ref" in str(exc.orig):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{payload.name} is already a destination on this trip.",
            ) from exc
        raise

    db.refresh(destination)
    limits.record_destination_add(db, trip.owner_id)

    # runs after the response is sent: one overpass query for this box, or
    # none if another synced destination already covers it.
    background_tasks.add_task(start_sync, destination.id)

    return _destination_detail(db, destination)


@router.get("/destinations/{destination_id}", response_model=DestinationDetail)
def get_destination(
    destination_id: int,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> DestinationDetail:
    """a destination with its sync progress. the ui polls this while syncing."""
    return _destination_detail(db, destination)


@router.delete(
    "/destinations/{destination_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_destination(
    destination_id: int,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> None:
    """remove a destination and its saved places.

    the cached osm places are kept, since they're shared by every destination.
    """
    db.delete(destination)
    db.commit()


@router.post("/destinations/{destination_id}/sync", response_model=DestinationDetail)
def resync_destination(
    destination_id: int,
    background_tasks: BackgroundTasks,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
    start_sync: Callable[[int], None] = Depends(get_sync_runner),
) -> DestinationDetail:
    """re-run the sync. saved places are untouched."""

    destination.sync_state = SyncState.PENDING
    destination.sync_error = None
    db.commit()
    db.refresh(destination)

    background_tasks.add_task(start_sync, destination_id)
    return _destination_detail(db, destination)


def _destination_detail(
    db: Session, destination: Destination
) -> DestinationDetail:
    """a destination plus how many places are loaded in its area."""
    return DestinationDetail(
        **DestinationRead.model_validate(destination).model_dump(),
        osm_place_count=places_in(db, destination),
    )
