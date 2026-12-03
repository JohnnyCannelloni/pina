"""reuse the model's ranking when the same question meets the same places.

the key is the normalized question, the search it refines (for follow-ups),
the provider and model, and the candidates' refs in the order they were
shown. any change (another area, a newly loaded place, a different model)
is a different key. entries live ANSWER_CACHE_TTL_HOURS, like intent_cache.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import settings
from app.intent_cache import normalize
from app.models import RankCacheEntry
from app.schemas import SearchIntent


@dataclass(frozen=True)
class CachedRanking:
    #: (source_ref, reason), best first.
    picks: list[tuple[str, str]]
    note: str | None


def cache_key(
    question: str,
    previous: SearchIntent | None,
    provider: str,
    model: str,
    candidate_refs: list[str],
) -> str:
    parts = json.dumps(
        [
            normalize(question),
            None if previous is None else previous.model_dump(mode="json"),
            provider,
            model,
            candidate_refs,
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(parts.encode()).hexdigest()


def _ttl() -> timedelta:
    return timedelta(hours=settings.ANSWER_CACHE_TTL_HOURS)


def get(db: Session, key: str, now: datetime | None = None) -> CachedRanking | None:
    since = (now or datetime.now(UTC)) - _ttl()
    stored = db.scalar(
        select(RankCacheEntry.ranking).where(
            RankCacheEntry.key == key, RankCacheEntry.created_at > since
        )
    )
    if stored is None:
        return None
    return CachedRanking(
        picks=[(p["source_ref"], p["reason"]) for p in stored["picks"]],
        note=stored.get("note"),
    )


def put(
    db: Session, key: str, ranking: CachedRanking, now: datetime | None = None
) -> None:
    """store (or refresh) a ranking, and commit."""
    values = {
        "ranking": {
            "picks": [{"source_ref": ref, "reason": reason} for ref, reason in ranking.picks],
            "note": ranking.note,
        },
        "created_at": now or datetime.now(UTC),
    }
    db.execute(
        insert(RankCacheEntry)
        .values(key=key, **values)
        .on_conflict_do_update(constraint="uq_rank_cache_key", set_=values)
    )
    db.commit()


def cleanup(db: Session, now: datetime | None = None) -> int:
    """delete expired entries. returns how many went."""
    since = (now or datetime.now(UTC)) - _ttl()
    deleted = db.execute(
        delete(RankCacheEntry).where(RankCacheEntry.created_at <= since)
    ).rowcount
    db.commit()
    return deleted
