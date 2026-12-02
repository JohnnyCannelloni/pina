"""reuse the model's understanding of a first question for a while.

the model call is the only part of ask pina that costs money, so its output
(the cleaned SearchIntent) is what's cached, not the whole answer: the area
lookup and the search still run per request, so results stay fresh and
"already saved" stays right for each guest.

the key is the destination's area (rounded to about 100 m), the normalized
question and the provider and model. not the destination id: every guest has
their own copy of lisboa, and they should all share one entry. follow-ups
depend on the previous search, so only first questions are cached.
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
from app.models import Destination, IntentCacheEntry
from app.schemas import SearchIntent

#: 3 decimal places of a degree is about 110 m of latitude.
AREA_DECIMALS = 3


def normalize(question: str) -> str:
    """"  Best SUSHI near Alfama?? " -> "best sushi near alfama"."""
    text = re.sub(r"\s+", " ", question.casefold()).strip()
    return text.rstrip(" ?!.,;:")


def cache_key(
    destination: Destination, question: str, provider: str, model: str
) -> str:
    box = [
        round(value, AREA_DECIMALS)
        for value in (destination.south, destination.west, destination.north, destination.east)
    ]
    parts = json.dumps([box, normalize(question), provider, model], ensure_ascii=False)
    return hashlib.sha256(parts.encode()).hexdigest()


def _ttl() -> timedelta:
    return timedelta(hours=settings.ANSWER_CACHE_TTL_HOURS)


def get(db: Session, key: str, now: datetime | None = None) -> SearchIntent | None:
    """the cached intent, if it's younger than ANSWER_CACHE_TTL_HOURS."""
    since = (now or datetime.now(UTC)) - _ttl()
    stored = db.scalar(
        select(IntentCacheEntry.intent).where(
            IntentCacheEntry.key == key, IntentCacheEntry.created_at > since
        )
    )
    return None if stored is None else SearchIntent.model_validate(stored)


def put(
    db: Session, key: str, intent: SearchIntent, now: datetime | None = None
) -> None:
    """store (or refresh) an intent, and commit."""
    now = now or datetime.now(UTC)
    values = {"intent": intent.model_dump(mode="json"), "created_at": now}
    db.execute(
        insert(IntentCacheEntry)
        .values(key=key, **values)
        .on_conflict_do_update(constraint="uq_intent_cache_key", set_=values)
    )
    db.commit()


def cleanup(db: Session, now: datetime | None = None) -> int:
    """delete expired entries. returns how many went."""
    since = (now or datetime.now(UTC)) - _ttl()
    deleted = db.execute(
        delete(IntentCacheEntry).where(IntentCacheEntry.created_at <= since)
    ).rowcount
    db.commit()
    return deleted
