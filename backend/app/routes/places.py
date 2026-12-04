"""a destination's saved places: list, save, remove."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import ask
from app.db import get_db
from app.guests import get_owned_destination
from app.models import Destination, Place
from app.schemas import PlaceCreate, PlaceRead

router = APIRouter()


def _with_details(db: Session, places: list[Place]) -> list[PlaceRead]:
    """saved places with their osm details, looked up in one query."""
    details = ask.details_for_refs(
        db, (place.source_ref for place in places if place.source_ref)
    )
    return [
        PlaceRead.model_validate(place).model_copy(
            update={"details": details.get(place.source_ref or "")}
        )
        for place in places
    ]


@router.get("/destinations/{destination_id}/places", response_model=list[PlaceRead])
def list_places(
    destination_id: int,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> list[PlaceRead]:
    """a destination's saved places. both the list and the map read this."""

    stmt = (
        select(Place)
        .where(Place.destination_id == destination_id)
        # must-go first, then newest.
        .order_by(Place.must_go.desc(), Place.created_at.desc(), Place.id.desc())
    )
    return _with_details(db, list(db.scalars(stmt)))


@router.post(
    "/destinations/{destination_id}/places",
    response_model=PlaceRead,
    status_code=status.HTTP_201_CREATED,
)
def create_place(
    destination_id: int,
    payload: PlaceCreate,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> PlaceRead:
    """save one place. validation happens in PlaceCreate."""

    # destination_id comes from the url, never the body.
    place = Place(
        destination_id=destination.id,
        name=payload.name,
        # store the plain string the check constraint expects.
        category=str(payload.category),
        must_go=payload.must_go,
        latitude=payload.latitude,
        longitude=payload.longitude,
        source=str(payload.source),
        source_ref=payload.source_ref,
    )

    # refresh picks up the generated id and created_at.
    db.add(place)
    try:
        db.commit()
    except IntegrityError as exc:
        # the session is unusable after a failed commit, so roll back first.
        db.rollback()

        # 409 only for the duplicate-osm-place index; anything else is our bug.
        if "ix_places_destination_source_ref" in str(exc.orig):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"'{payload.name}' is already saved to this destination.",
            ) from exc
        raise

    db.refresh(place)

    # return the saved row so the ui can use the real id without refetching.
    return _with_details(db, [place])[0]


@router.delete(
    "/destinations/{destination_id}/places/{place_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_place(
    destination_id: int,
    place_id: int,
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> None:
    """remove a saved place. the osm cache is untouched, so it becomes a
    suggestion again."""

    place = db.get(Place, place_id)
    # don't allow deleting another destination's place through this url.
    if place is None or place.destination_id != destination_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Place {place_id} not found in destination {destination_id}",
        )

    db.delete(place)
    db.commit()
