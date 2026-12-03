"""ask pina: a question about a destination -> real places (app/ask.py)."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import ask, limits
from app.config import settings
from app.db import get_db
from app.geocode import NominatimClient, get_geocoder
from app.guests import get_current_owner, get_owned_destination
from app.llm import LlmProvider, get_llm
from app.models import Destination, Owner
from app.schemas import AskRequest, AskResponse, Feature

router = APIRouter()


def limit_ask(
    request: Request,
    owner: Owner = Depends(get_current_owner),
    db: Session = Depends(get_db),
) -> None:
    """/ask: per minute and per day, for the guest and for the ip."""
    subjects = (limits.owner_subject(owner.id), limits.ip_subject(request))
    for subject in subjects:
        limits.check(db, subject, *limits.ask_limits())
    limits.record(db, "ask", *subjects)


@router.post("/destinations/{destination_id}/ask", response_model=AskResponse)
def ask_pina(
    destination_id: int,
    payload: AskRequest,
    destination: Destination = Depends(get_owned_destination),
    # after the ownership check, so a 404 isn't counted.
    _: None = Depends(limit_ask),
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
        results=ask.assemble(places, ranking),
        dropped_features=dropped,
        ranked=ranking is not None and bool(ranking.picks),
        note=ranking.note if ranking is not None else None,
    )
