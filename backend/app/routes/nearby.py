"""the map: cached osm places in a viewport, or cluster counts when there
are too many, whether the area has been loaded at all, and search by name."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import ask
from app.db import get_db
from app.guests import get_owned_destination
from app.models import Category, Destination, OsmArea, OsmPlace
from app.schemas import BoundingBox, Cluster, Coverage, NearbyResponse, Suggestion

router = APIRouter()


# a tuple, so the default below can't be mutated.
ALL_CATEGORIES = (Category.RESTAURANT, Category.CAFE, Category.SIGHT)

#: above this many places in the viewport, return clusters instead of pins.
CLUSTER_THRESHOLD = 400

#: target grid cells per side when clustering.
CLUSTER_GRID = 8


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
        places=ask.to_suggestions(places),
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


#: the most places a name search returns. it's for finding one you know.
SEARCH_LIMIT = 10


def _escape_like(text: str) -> str:
    """make %, _ and \\ in user input match literally inside a LIKE pattern."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/destinations/{destination_id}/search", response_model=list[Suggestion])
def search_by_name(
    destination_id: int,
    q: Annotated[
        str,
        Query(min_length=2, max_length=80, description="Part of the place's name."),
    ],
    destination: Destination = Depends(get_owned_destination),
    db: Session = Depends(get_db),
) -> list[Suggestion]:
    """cached osm places in the destination whose name contains `q`.

    case and accents are ignored ("cafe" finds "Café"): both sides go through
    postgres's unaccent() and ILIKE. names starting with `q` come first, then
    shorter names, which are usually the closer match. no model is called.
    """
    needle = func.unaccent(_escape_like(q.strip()))
    name = func.unaccent(OsmPlace.name)

    stmt = (
        select(OsmPlace)
        .where(
            OsmPlace.latitude >= destination.south,
            OsmPlace.latitude <= destination.north,
            OsmPlace.longitude >= destination.west,
            OsmPlace.longitude <= destination.east,
            name.ilike(func.concat("%", needle, "%"), escape="\\"),
        )
        .order_by(
            # True sorts after False, so desc() puts prefix matches first.
            name.ilike(func.concat(needle, "%"), escape="\\").desc(),
            func.length(OsmPlace.name),
            OsmPlace.name,
        )
        .limit(SEARCH_LIMIT)
    )
    return ask.to_suggestions(db.scalars(stmt))
