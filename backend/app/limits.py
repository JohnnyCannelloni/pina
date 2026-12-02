"""rate limits, counted in postgres.

each counted action is a row in rate_events: a bucket (what was done) and a
subject (who did it: a guest, a hashed ip, or "all"). a limit counts the rows
for a bucket and subject inside a time window; at the limit, the request gets
a 429 with a readable message and a Retry-After header.

postgres rather than memory, so limits survive restarts and deploys. the
numbers live in settings.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.guests import get_current_owner
from app.models import Owner, RateEvent

#: rows older than the longest window are useless.
LONGEST_WINDOW = timedelta(days=1)

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

#: the subject for app-wide limits.
EVERYONE = "all"


@dataclass(frozen=True)
class Limit:
    bucket: str
    max_events: int
    window: timedelta
    #: shown to the user as-is.
    message: str


# --- who ---------------------------------------------------------------------


def client_ip(request: Request) -> str:
    """the caller's ip.

    with CLIENT_IP_HEADER set (e.g. CF-Connecting-IP behind cloudflare),
    that header, which the proxy overwrites. otherwise the connection's
    address; behind a proxy, uvicorn's --proxy-headers takes it from
    x-forwarded-for. either can be faked by someone who skips the proxy, so
    these limits slow abuse down; the daily model budget is the backstop.
    """
    if settings.CLIENT_IP_HEADER:
        forwarded = request.headers.get(settings.CLIENT_IP_HEADER, "").strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def ip_subject(request: Request) -> str:
    """the ip, hashed: the table counts visitors without storing addresses."""
    return "ip:" + hashlib.sha256(client_ip(request).encode()).hexdigest()


def owner_subject(owner_id: int) -> str:
    return f"owner:{owner_id}"


# --- check and record --------------------------------------------------------


def check(
    db: Session, subject: str, *limits: Limit, now: datetime | None = None
) -> None:
    """raise a 429 if any of these limits is used up for this subject."""
    now = now or datetime.now(UTC)
    for limit in limits:
        since = now - limit.window
        count, oldest = db.execute(
            select(func.count(), func.min(RateEvent.created_at)).where(
                RateEvent.bucket == limit.bucket,
                RateEvent.subject == subject,
                RateEvent.created_at > since,
            )
        ).one()
        if count >= limit.max_events:
            # free again once the oldest counted event leaves the window.
            retry_after = max(1, math.ceil((oldest + limit.window - now).total_seconds()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=limit.message,
                headers={"Retry-After": str(retry_after)},
            )


def record(
    db: Session, bucket: str, *subjects: str, now: datetime | None = None
) -> None:
    """count one action for each subject, and commit."""
    now = now or datetime.now(UTC)
    db.add_all(RateEvent(bucket=bucket, subject=s, created_at=now) for s in subjects)
    db.commit()


def cleanup(db: Session, now: datetime | None = None) -> int:
    """delete events no window can see any more. returns how many went."""
    cutoff = (now or datetime.now(UTC)) - LONGEST_WINDOW
    deleted = db.execute(delete(RateEvent).where(RateEvent.created_at < cutoff)).rowcount
    db.commit()
    return deleted


# --- the limits (built per call, so settings changes apply) ------------------


def ask_limits() -> tuple[Limit, Limit]:
    return (
        Limit("ask", settings.ASK_PER_MINUTE, MINUTE,
              "You've asked a lot in the last minute. Try again in a moment."),
        Limit("ask", settings.ASK_PER_DAY, DAY,
              "You've reached today's limit of questions. Try again tomorrow."),
    )


def destination_limit_per_owner() -> Limit:
    return Limit(
        "destination", settings.DESTINATIONS_PER_OWNER_PER_DAY, DAY,
        f"You can add up to {settings.DESTINATIONS_PER_OWNER_PER_DAY} "
        "destinations a day. Try again tomorrow.",
    )


def destination_limit_overall() -> Limit:
    return Limit(
        "destination", settings.DESTINATIONS_PER_DAY, DAY,
        "Pina has added as many destinations as it can today. Try again tomorrow.",
    )


def new_guest_limit() -> Limit:
    return Limit(
        "guest", settings.NEW_GUESTS_PER_IP_PER_DAY, DAY,
        "Too many new visitors from your network today. Try again tomorrow.",
    )


def geocode_limit() -> Limit:
    return Limit(
        "geocode", settings.GEOCODE_PER_IP_PER_HOUR, HOUR,
        "Too many place searches in the last hour. Try again later.",
    )


# --- fastapi dependencies ----------------------------------------------------


def limit_ask(
    request: Request,
    owner: Owner = Depends(get_current_owner),
    db: Session = Depends(get_db),
) -> None:
    """/ask: per minute and per day, for the guest and for the ip."""
    subjects = (owner_subject(owner.id), ip_subject(request))
    for subject in subjects:
        check(db, subject, *ask_limits())
    record(db, "ask", *subjects)


def limit_geocode(request: Request, db: Session = Depends(get_db)) -> None:
    """/geocode: per ip per hour."""
    subject = ip_subject(request)
    check(db, subject, geocode_limit())
    record(db, "geocode", subject)


def check_destination_add(db: Session, owner_id: int) -> None:
    """before adding a destination: per guest and app-wide, per day."""
    check(db, owner_subject(owner_id), destination_limit_per_owner())
    check(db, EVERYONE, destination_limit_overall())


def record_destination_add(db: Session, owner_id: int) -> None:
    """after a destination was actually added; a failed add doesn't count."""
    record(db, "destination", owner_subject(owner_id), EVERYONE)
