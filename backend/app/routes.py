"""http endpoints. everything under a trip or destination is scoped to the
caller's guest owner (app/guests.py); someone else's ids answer 404.

    GET    /api/trips                            trips with their destinations
    POST   /api/trips                            start a trip
    GET    /api/trips/{id}                       one trip
    PATCH  /api/trips/{id}                       rename it or change its dates
    DELETE /api/trips/{id}                       delete it with everything in it
    GET    /api/geocode?q=                       find a city to add
    POST   /api/trips/{id}/destinations          add a destination, start its sync
    GET    /api/destinations/{id}                destination + sync progress
    DELETE /api/destinations/{id}                remove it and its saved places
    POST   /api/destinations/{id}/sync           re-run / resume the sync
    GET    /api/destinations/{id}/places         saved places
    POST   /api/destinations/{id}/places         save a place
    DELETE /api/destinations/{id}/places/{pid}   remove a saved place
    GET    /api/destinations/{id}/nearby         cached osm places in a viewport
    POST   /api/destinations/{id}/ask            ask pina: a question -> places
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import ask, limits
from app.config import settings
from app.db import get_db
from app.geocode import GeocodeError, NominatimClient, get_geocoder
from app.guests import get_current_owner, get_owned_destination, get_owned_trip
from app.llm import LlmProvider, get_llm
from app.models import (
    Category,
    Destination,
    OsmArea,
    OsmPlace,
    Owner,
    Place,
    SyncState,
    Trip,
)
from app.schemas import (
    AskRequest,
    AskResponse,
    BoundingBox,
    Cluster,
    Coverage,
    DestinationCreate,
    DestinationDetail,
    Feature,
    GeocodeCandidate,
    NearbyResponse,
    PlaceCreate,
    PlaceRead,
    TripCreate,
    TripRead,
    TripStats,
    TripSummary,
    TripUpdate,
)
from app.sync import clamp_area, get_sync_runner

router = APIRouter(prefix="/api")

# a tuple, so the default below can't be mutated.
ALL_CATEGORIES = (Category.RESTAURANT, Category.CAFE, Category.SIGHT)

#: above this many places in the viewport, return clusters instead of pins.
CLUSTER_THRESHOLD = 400

#: target grid cells per side when clustering.
CLUSTER_GRID = 8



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


def get_bounding_box(
    south: Annotated[float, Query(description="Southern edge of the search box.")],
    west: Annotated[float, Query(description="Western edge of the search box.")],
    north: Annotated[float, Query(description="Northern edge of the search box.")],
    east: Annotated[float, Query(description="Eastern edge of the search box.")],
) -> BoundingBox:
    """build a BoundingBox from the four query params, as a dependency.

    fastapi 0.115 either returns a 500 for model validation errors
    (Depends()) or mis-parses the params next to `categories` (Query()), so
    the box is built by hand and errors are re-raised as a normal 422.
    """
    try:
        return BoundingBox(south=south, west=west, north=north, east=east)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc


@router.get("/destinations/{destination_id}/nearby", response_model=NearbyResponse)
def list_nearby(
    destination_id: int,
    # already validated by get_bounding_box.
    bbox: Annotated[BoundingBox, Depends(get_bounding_box)],
    categories: Annotated[
        list[Category],
        # ?categories=restaurant&categories=cafe
        Query(description="Which kinds of place to look for."),
    ] = list(ALL_CATEGORIES),
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> NearbyResponse:
    """cached osm places in a rectangle. a plain indexed read, no outside calls.

    counts first: few enough returns pins (`mode="places"`), too many returns
    grid counts (`mode="clusters"`). decided by the real count, not the zoom.
    `coverage` says whether the area has been imported at all.
    """

    category_values = [str(category) for category in categories]

    # shared by the count and the fetch, so they always agree.
    in_viewport = (
        OsmPlace.latitude >= bbox.south,
        OsmPlace.latitude <= bbox.north,
        OsmPlace.longitude >= bbox.west,
        OsmPlace.longitude <= bbox.east,
        OsmPlace.category.in_(category_values),
    )

    total = db.scalar(
        select(func.count()).select_from(OsmPlace).where(*in_viewport)
    ) or 0

    coverage = _coverage_for(db, bbox)

    if total > CLUSTER_THRESHOLD:
        return NearbyResponse(
            mode="clusters",
            total=total,
            coverage=coverage,
            clusters=_clusters_in(db, bbox, in_viewport),
        )

    places = list(db.scalars(select(OsmPlace).where(*in_viewport)))

    # "already saved" is per destination, even though places are global.
    return NearbyResponse(
        mode="places",
        total=total,
        coverage=coverage,
        places=ask.to_suggestions(db, destination_id, places),
    )


@router.post("/destinations/{destination_id}/ask", response_model=AskResponse)
def ask_pina(
    destination_id: int,
    payload: AskRequest,
    destination: Destination = Depends(get_owned_destination),
    # after the ownership check, so a 404 isn't counted.
    _: None = Depends(limits.limit_ask),
    db: Session = Depends(get_db),
    llm: LlmProvider = Depends(get_llm),
    geocoder: NominatimClient = Depends(get_geocoder),
) -> AskResponse:
    """ask pina: "italian with outdoor seating near alfama" -> real places.

    1. the model turns the question into a SearchIntent (app/llm.py), or
       keywords do if the model fails (app/fallback.py).
    2. a named area is geocoded inside the destination.
    3. sql finds matching places, closest first (app/ask.py).
    4. the model picks the best few of those, with a reason each. if it
       can't, the plain search results are shown.

    the interpretation is returned too, so the ui can show what was understood.
    """
    destination_box = ask.destination_box(destination)

    understood = ask.understand(
        db,
        llm,
        payload.question,
        destination,
        ask.cuisines_in(db, destination_box),
        previous=payload.previous,
    )
    intent = understood.intent

    area = ask.resolve_area(
        intent, destination, payload.viewport, geocoder,
        exact_name=understood.exact_area,
    )
    if area.area_ignored:
        # not a real place name, so don't show it as understood.
        intent = intent.model_copy(update={"area": None})
    # a bigger pool than we show, so pre-ranking has something to choose from.
    total, places = ask.search_places(db, intent, area.box, limit=settings.RANK_POOL)

    # nothing has every feature? try once without them, and say which were
    # dropped. feature tags are sparse, so "not recorded" is the likely reason.
    dropped: list[Feature] = []
    if total == 0 and intent.features:
        relaxed = intent.model_copy(update={"features": []})
        total, places = ask.search_places(
            db, relaxed, area.box, limit=settings.RANK_POOL
        )
        if total:
            dropped = list(intent.features)

    # 4. the model picks the best of the real candidates, with a reason each.
    # not in simple search mode: if the model just failed, it likely would again.
    ranking = None
    if understood.mode == "llm":
        ranking = ask.rank(
            db,
            llm,
            payload.question,
            destination,
            ask.prerank(places, settings.RANK_CANDIDATES, intent.name_words),
            area.box,
            previous=payload.previous,
        )

    return AskResponse(
        mode=understood.mode,
        reply=ask.describe(intent, area, total, dropped),
        interpretation=intent,
        area_label=area.label,
        area_found=area.found,
        total=total,
        results=ask.assemble(db, destination.id, places, ranking),
        dropped_features=dropped,
        ranked=ranking is not None and bool(ranking.picks),
        note=ranking.note if ranking is not None else None,
    )


def _clusters_in(
    db: Session, bbox: BoundingBox, in_viewport: tuple
) -> list[Cluster]:
    """group the viewport into a grid and count each cell.

    the step is relative to the viewport, so there are always about
    CLUSTER_GRID x CLUSTER_GRID cells. bubbles sit at the cells' average
    position rather than their centre.
    """
    lat_step = max((bbox.north - bbox.south) / CLUSTER_GRID, 1e-6)
    lon_step = max((bbox.east - bbox.west) / CLUSTER_GRID, 1e-6)

    # floor(x / step) is the cell index.
    lat_cell = func.floor(OsmPlace.latitude / lat_step)
    lon_cell = func.floor(OsmPlace.longitude / lon_step)

    rows = db.execute(
        select(
            func.avg(OsmPlace.latitude),
            func.avg(OsmPlace.longitude),
            func.count().label("n"),
        )
        .where(*in_viewport)
        .group_by(lat_cell, lon_cell)
        # biggest first, so dense bubbles draw on top.
        .order_by(func.count().desc())
        # no limit: the grid already bounds the cell count, and a limit would
        # make the counts stop adding up to `total`.
    ).all()

    return [
        Cluster(latitude=float(lat), longitude=float(lon), count=int(count))
        for lat, lon, count in rows
    ]


def _coverage_for(db: Session, bbox: BoundingBox) -> Coverage:
    """whether loaded areas (osm_areas) cover this viewport.

    approximate: one loaded area containing it all is COVERED, any overlap is
    PARTIAL, none is MISSING. a view spanning two adjacent areas reports
    PARTIAL.
    """
    areas = list(
        db.execute(
            select(OsmArea.south, OsmArea.west, OsmArea.north, OsmArea.east)
        ).all()
    )

    overlaps = False
    for south, west, north, east in areas:
        if (
            south <= bbox.south
            and north >= bbox.north
            and west <= bbox.west
            and east >= bbox.east
        ):
            return Coverage.COVERED
        if (
            south <= bbox.north
            and north >= bbox.south
            and west <= bbox.east
            and east >= bbox.west
        ):
            overlaps = True

    return Coverage.PARTIAL if overlaps else Coverage.MISSING


# --- destinations ------------------------------------------------------------


@router.get("/geocode", response_model=list[GeocodeCandidate])
def geocode(
    q: Annotated[str, Query(min_length=1, description="A place name to look up.")],
    _: None = Depends(limits.limit_geocode),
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
    """a destination plus its cache status, counted in sql."""
    # by area, since osm_places is global.
    osm_place_count = db.scalar(
        select(func.count())
        .select_from(OsmPlace)
        .where(
            OsmPlace.latitude >= destination.south,
            OsmPlace.latitude <= destination.north,
            OsmPlace.longitude >= destination.west,
            OsmPlace.longitude <= destination.east,
        )
    ) or 0

    return DestinationDetail(
        id=destination.id,
        name=destination.name,
        latitude=destination.latitude,
        longitude=destination.longitude,
        south=destination.south,
        west=destination.west,
        north=destination.north,
        east=destination.east,
        sync_state=SyncState(destination.sync_state),
        sync_error=destination.sync_error,
        synced_at=destination.synced_at,
        suggested_questions=destination.suggested_questions,
        osm_place_count=osm_place_count,
    )
