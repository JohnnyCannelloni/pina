"""trips: list (with stats for my trips), create, read, update, delete."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.db import get_db
from app.guests import get_current_owner, get_owned_trip
from app.models import Category, Destination, Owner, Place, Trip
from app.schemas import TripCreate, TripRead, TripStats, TripSummary, TripUpdate

router = APIRouter()


#: must-go names shown on a trip's card.
CARD_MUST_GO_NAMES = 3


@router.get("/trips", response_model=list[TripSummary])
def list_trips(
    owner: Owner = Depends(get_current_owner), db: Session = Depends(get_db)
) -> list[TripSummary]:
    """this owner's trips with their stats, for my trips.

    three queries however many trips: the trips, their destinations, and
    their saved places' counts and must-go names.
    """
    stmt = (
        select(Trip)
        .where(Trip.owner_id == owner.id)
        .options(selectinload(Trip.destinations))
        .order_by(Trip.id)
    )
    trips = list(db.scalars(stmt))
    stats = _trip_stats(db, [trip.id for trip in trips])
    return [
        TripSummary.model_validate(trip).model_copy(
            update={"stats": stats.get(trip.id, TripStats())}
        )
        for trip in trips
    ]


def _trip_stats(db: Session, trip_ids: list[int]) -> dict[int, TripStats]:
    """saved-place counts per category and the newest must-go names, per trip."""
    if not trip_ids:
        return {}
    rows = db.execute(
        select(
            Destination.trip_id,
            Place.category,
            Place.must_go,
            Place.name,
        )
        .join(Destination, Place.destination_id == Destination.id)
        .where(Destination.trip_id.in_(trip_ids))
        .order_by(Place.created_at.desc(), Place.id.desc())
    ).all()

    stats: dict[int, TripStats] = {}
    for trip_id, category, must_go, name in rows:
        entry = stats.setdefault(trip_id, TripStats(by_category={}, must_go_names=[]))
        entry.place_count += 1
        entry.by_category[Category(category)] = entry.by_category.get(Category(category), 0) + 1
        if must_go:
            entry.must_go_count += 1
            if len(entry.must_go_names) < CARD_MUST_GO_NAMES:
                entry.must_go_names.append(name)
    return stats


@router.post("/trips", response_model=TripRead, status_code=status.HTTP_201_CREATED)
def create_trip(
    payload: TripCreate,
    owner: Owner = Depends(get_current_owner),
    db: Session = Depends(get_db),
) -> Trip:
    """start a new, empty trip."""
    count = db.scalar(
        select(func.count()).select_from(Trip).where(Trip.owner_id == owner.id)
    ) or 0
    if count >= settings.MAX_TRIPS_PER_OWNER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"You can have up to {settings.MAX_TRIPS_PER_OWNER} trips. "
                "Delete one to start another."
            ),
        )

    trip = Trip(
        owner_id=owner.id,
        name=payload.name,
        start_date=payload.start_date,
        end_date=payload.end_date,
    )
    db.add(trip)
    db.commit()
    db.refresh(trip)
    return trip


@router.get("/trips/{trip_id}", response_model=TripRead)
def get_trip(trip: Trip = Depends(get_owned_trip)) -> Trip:
    """one of this owner's trips, with its destinations."""
    return trip


@router.patch("/trips/{trip_id}", response_model=TripRead)
def update_trip(
    payload: TripUpdate,
    trip: Trip = Depends(get_owned_trip),
    db: Session = Depends(get_db),
) -> Trip:
    """rename a trip or change its dates. fields left out stay as they are."""
    sent = payload.model_fields_set
    if "name" in sent:
        if payload.name is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A trip needs a name.",
            )
        trip.name = payload.name
    if "start_date" in sent:
        trip.start_date = payload.start_date
    if "end_date" in sent:
        trip.end_date = payload.end_date

    # checked on the result, since one date can change without the other.
    if trip.start_date and trip.end_date and trip.end_date < trip.start_date:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The trip can't end before it starts.",
        )

    db.commit()
    db.refresh(trip)
    return trip


@router.delete("/trips/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trip(
    trip: Trip = Depends(get_owned_trip), db: Session = Depends(get_db)
) -> None:
    """delete a trip with its destinations and saved places. the shared place
    cache is untouched."""
    db.delete(trip)
    db.commit()
