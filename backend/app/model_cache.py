"""reuse model answers for a while, so the same question costs one call.

two kinds of answer are cached, in one table:

- INTENT: a first question's understanding (the cleaned SearchIntent).
  keyed by the destination's area (rounded to about 100 m), the normalized
  question and the model. not the destination id: every guest has their own
  copy of lisboa, and they should all share one entry. follow-ups depend on
  the previous search, so they aren't cached.
- RANK: the model's ranking of a set of places. keyed by the question, the
  search it refines (if any), the model, and the candidates' refs in the
  order they were shown. any change (another area, a newly loaded place, a
  different model) is a different key.

entries live ANSWER_CACHE_TTL_HOURS, then cleanup() deletes them.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Destination, ModelCacheEntry
from app.schemas import SearchIntent

INTENT = "intent"
RANK = "rank"

#: 3 decimal places of a degree is about 110 m of latitude.
AREA_DECIMALS = 3


def normalize(question: str) -> str:
    """"  Best SUSHI near Alfama?? " -> "best sushi near alfama"."""
    text = re.sub(r"\s+", " ", question.casefold()).strip()
    return text.rstrip(" ?!.,;:")


def _hash(*parts: object) -> str:
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def intent_key(
    destination: Destination, question: str, provider: str, model: str
) -> str:
    box = [
        round(value, AREA_DECIMALS)
        for value in (destination.south, destination.west, destination.north, destination.east)
    ]
    return _hash(box, normalize(question), provider, model)


def rank_key(
    question: str,
    previous: SearchIntent | None,
    provider: str,
    model: str,
    candidate_refs: list[str],
) -> str:
    return _hash(
        normalize(question),
        None if previous is None else previous.model_dump(mode="json"),
        provider,
        model,
        candidate_refs,
    )


def _ttl() -> timedelta:
    return timedelta(hours=settings.ANSWER_CACHE_TTL_HOURS)


def get(
    db: Session, kind: str, key: str, now: datetime | None = None
) -> dict[str, object] | None:
    """the cached value, if it's younger than ANSWER_CACHE_TTL_HOURS."""
    since = (now or datetime.now(UTC)) - _ttl()
    return db.scalar(
        select(ModelCacheEntry.value).where(
            ModelCacheEntry.kind == kind,
            ModelCacheEntry.key == key,
            ModelCacheEntry.created_at > since,
        )
    )


def put(
    db: Session,
    kind: str,
    key: str,
    value: dict[str, object],
    now: datetime | None = None,
) -> None:
    """store (or refresh) a value, and commit."""
    fields = {"value": value, "created_at": now or datetime.now(UTC)}
    db.execute(
        insert(ModelCacheEntry)
        .values(kind=kind, key=key, **fields)
        .on_conflict_do_update(constraint="uq_model_cache_kind_key", set_=fields)
    )
    db.commit()


def cleanup(db: Session, now: datetime | None = None) -> int:
    """delete expired entries. returns how many went."""
    since = (now or datetime.now(UTC)) - _ttl()
    deleted = db.execute(
        delete(ModelCacheEntry).where(ModelCacheEntry.created_at <= since)
    ).rowcount
    db.commit()
    return deleted
