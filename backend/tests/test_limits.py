"""phase 4: rate limits, the daily model budget, the intent cache and the
nominatim throttle."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import geocode, limits, model_cache
from app.config import settings
from app.llm import LlmTimeout, spend_today
from app.models import Destination, LlmCall, ModelCacheEntry, RateEvent
from app.schemas import SearchIntent
from tests.conftest import FakeGeocoder, FakeLlm, add_venice, make_owner


def ask(client: TestClient, destination: Destination, question: str = "coffee", **body: object):
    return client.post(
        f"/api/destinations/{destination.id}/ask", json={"question": question, **body}
    )


def destination_body(name: str, osm_ref: str) -> dict:
    return {
        "name": name, "latitude": 41.9, "longitude": 12.5,
        "south": 41.8, "west": 12.4, "north": 42.0, "east": 12.6,
        "osm_ref": osm_ref,
    }


def add_destination(client: TestClient, venice: Destination, name: str, ref: str):
    return client.post(
        f"/api/trips/{venice.trip_id}/destinations", json=destination_body(name, ref)
    )


def switch_to(client: TestClient, token: str) -> None:
    """act as the guest whose cookie is `token`, from the same ip."""
    client.cookies.set(settings.GUEST_COOKIE_NAME, token)


def outcomes(db: Session) -> list[str]:
    db.expire_all()
    return [row.outcome for row in db.scalars(select(LlmCall).order_by(LlmCall.id))]


# --- /ask limits -------------------------------------------------------------


def test_too_many_questions_in_a_minute_is_a_429(
    client: TestClient, venice: Destination, fake_llm: FakeLlm,
    fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ASK_PER_MINUTE", 2)

    assert ask(client, venice, "coffee").status_code == 200
    assert ask(client, venice, "tea").status_code == 200
    response = ask(client, venice, "cake")

    assert response.status_code == 429
    assert response.json()["detail"] == (
        "You've asked a lot in the last minute. Try again in a moment."
    )
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    # refused before the model was asked.
    assert len(fake_llm.calls) == 2


def test_the_daily_question_limit(
    client: TestClient, venice: Destination, owner, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ASK_PER_DAY", 3)
    now = datetime.now(UTC)
    subject = limits.owner_subject(owner.id)
    # three this morning, and one from yesterday that no longer counts.
    limits.record(db_session, "ask", subject, now=now - timedelta(days=1, minutes=1))
    for hours in (3, 2):
        limits.record(db_session, "ask", subject, now=now - timedelta(hours=hours))

    assert ask(client, venice).status_code == 200
    response = ask(client, venice)

    assert response.status_code == 429
    assert "today's limit" in response.json()["detail"]


def test_the_ip_limit_covers_every_guest_on_that_ip(
    client: TestClient, venice: Destination, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ASK_PER_MINUTE", 2)
    neighbour = make_owner(db_session, "neighbour")
    their_venice = add_venice(db_session, neighbour)

    assert ask(client, venice, "coffee").status_code == 200
    assert ask(client, venice, "tea").status_code == 200
    switch_to(client, "neighbour")

    assert ask(client, their_venice, "cake").status_code == 429


def test_asking_about_someone_elses_destination_isnt_counted(
    client: TestClient, venice: Destination, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ASK_PER_MINUTE", 1)
    theirs = add_venice(db_session, make_owner(db_session, "them"))

    assert ask(client, theirs).status_code == 404
    assert ask(client, venice).status_code == 200


# --- other limits ------------------------------------------------------------


def test_destinations_per_guest_per_day(
    client: TestClient, venice: Destination, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DESTINATIONS_PER_OWNER_PER_DAY", 2)

    assert add_destination(client, venice, "Rome", "relation/1").status_code == 201
    # a duplicate is refused, and doesn't use up the allowance.
    assert add_destination(client, venice, "Rome", "relation/1").status_code == 409
    assert add_destination(client, venice, "Paris", "relation/2").status_code == 201
    response = add_destination(client, venice, "Berlin", "relation/3")

    assert response.status_code == 429
    assert response.json()["detail"] == (
        "You can add up to 2 destinations a day. Try again tomorrow."
    )


def test_destinations_across_the_app_per_day(
    client: TestClient, venice: Destination, db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DESTINATIONS_PER_DAY", 1)
    someone = make_owner(db_session, "someone")
    limits.record_destination_add(db_session, someone.id)

    response = add_destination(client, venice, "Rome", "relation/1")

    assert response.status_code == 429
    assert "as many destinations as it can today" in response.json()["detail"]


def test_new_guests_per_ip_per_day(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "NEW_GUESTS_PER_IP_PER_DAY", 1)

    client.cookies.clear()
    assert client.get("/api/trips").status_code == 200
    client.cookies.clear()
    response = client.get("/api/trips")

    assert response.status_code == 429
    assert "new visitors from your network" in response.json()["detail"]


def test_place_searches_per_ip_per_hour(
    client: TestClient, fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "GEOCODE_PER_IP_PER_HOUR", 1)

    assert client.get("/api/geocode", params={"q": "Rome"}).status_code == 200
    response = client.get("/api/geocode", params={"q": "Paris"})

    assert response.status_code == 429
    assert fake_geocoder.queries == ["Rome"]


def test_old_rate_events_are_cleaned_up(db_session: Session) -> None:
    now = datetime.now(UTC)
    limits.record(db_session, "ask", "all", now=now - timedelta(days=2))
    limits.record(db_session, "ask", "all", now=now - timedelta(hours=1))

    assert limits.cleanup(db_session, now=now) == 1
    assert len(db_session.scalars(select(RateEvent)).all()) == 1


# --- the daily budget --------------------------------------------------------


def spent(db: Session, input_tokens: int, output_tokens: int, at: datetime | None = None) -> None:
    db.add(LlmCall(
        provider="fake", model="fake-1", operation="extract_intent",
        input_tokens=input_tokens, output_tokens=output_tokens,
        latency_ms=1, outcome="success",
        **({"created_at": at} if at else {}),
    ))
    db.commit()


def test_spend_today_uses_the_prices_in_settings(db_session: Session) -> None:
    now = datetime.now(UTC)
    spent(db_session, 1_000_000, 100_000)
    # yesterday's doesn't count.
    spent(db_session, 5_000_000, 0, at=now - timedelta(days=1, hours=1))

    # 1M input at $0.10 + 100k output at $0.50.
    assert spend_today(db_session, now) == pytest.approx(0.10 + 0.05)


def test_over_budget_answers_with_keywords(
    client: TestClient, venice: Destination, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 0.10)
    spent(db_session, 1_000_000, 0)  # exactly $0.10

    response = ask(client, venice, "museums")

    assert response.status_code == 200
    assert response.json()["mode"] == "fallback"
    assert response.json()["interpretation"]["category"] == "sight"
    assert fake_llm.calls == []


def test_under_budget_asks_the_model(
    client: TestClient, venice: Destination, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    spent(db_session, 1000, 100)

    assert ask(client, venice).json()["mode"] == "llm"
    assert len(fake_llm.calls) == 1


# --- the intent cache --------------------------------------------------------


def test_another_guests_same_question_comes_from_the_cache(
    client: TestClient, venice: Destination, db_session: Session,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.intent = SearchIntent(category="cafe")
    first = ask(client, venice, "Coffee").json()

    # another guest, with their own copy of the same city.
    their_venice = add_venice(db_session, make_owner(db_session, "other"))
    switch_to(client, "other")
    second = ask(client, their_venice, "  coffee? ").json()

    assert len(fake_llm.calls) == 1
    assert second["mode"] == "llm"
    assert second["interpretation"] == first["interpretation"]
    assert outcomes(db_session) == ["success", "cache_hit"]


def test_follow_ups_are_not_cached(
    client: TestClient, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    previous = {"category": "cafe"}
    ask(client, venice, "only vegan ones", previous=previous)
    ask(client, venice, "only vegan ones", previous=previous)

    assert len(fake_llm.calls) == 2


def test_fallback_answers_are_not_cached(
    client: TestClient, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.error = LlmTimeout("too slow")
    assert ask(client, venice).json()["mode"] == "fallback"

    fake_llm.error = None
    assert ask(client, venice).json()["mode"] == "llm"
    assert len(fake_llm.calls) == 2


def test_a_cached_answer_expires(
    db_session: Session, venice: Destination
) -> None:
    key = model_cache.intent_key(venice, "coffee", "fake", "fake-1")
    now = datetime.now(UTC)
    model_cache.put(
        db_session, model_cache.INTENT, key, {"category": "cafe"},
        now=now - timedelta(hours=25),
    )

    assert model_cache.get(db_session, model_cache.INTENT, key, now=now) is None
    assert model_cache.cleanup(db_session, now=now) == 1
    assert db_session.scalars(select(ModelCacheEntry)).all() == []


def test_the_kinds_of_answer_are_kept_apart(db_session: Session) -> None:
    """an intent and a ranking never answer for each other, even with one key."""
    model_cache.put(db_session, model_cache.INTENT, "same", {"category": "cafe"})

    assert model_cache.get(db_session, model_cache.RANK, "same") is None
    assert model_cache.get(db_session, model_cache.INTENT, "same") == {"category": "cafe"}


def test_the_intent_key_depends_on_area_question_and_model(venice: Destination) -> None:
    key = model_cache.intent_key(venice, "Coffee!", "openai", "gpt-6-luna")

    # same meaning, different spelling of the question: same key.
    assert key == model_cache.intent_key(venice, "  coffee ", "openai", "gpt-6-luna")
    # another model, or another question: another key.
    assert key != model_cache.intent_key(venice, "coffee", "openai", "other-model")
    assert key != model_cache.intent_key(venice, "tea", "openai", "gpt-6-luna")

    # a box moved by ~10 m rounds the same; ~1 km doesn't.
    venice.south += 0.0001
    assert key == model_cache.intent_key(venice, "coffee", "openai", "gpt-6-luna")
    venice.south += 0.01
    assert key != model_cache.intent_key(venice, "coffee", "openai", "gpt-6-luna")


# --- the nominatim throttle --------------------------------------------------


def test_nominatim_calls_wait_for_their_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(geocode, "_clock", lambda: now[0])
    monkeypatch.setattr(geocode, "_sleep", sleep)
    monkeypatch.setattr(geocode, "_last_call", None)

    geocode._wait_turn()  # the first call goes straight away
    now[0] += 0.25
    geocode._wait_turn()  # 0.25 s later: waits the remaining 0.75 s
    now[0] += 5
    geocode._wait_turn()  # long after: no wait

    assert slept == [pytest.approx(0.75)]
