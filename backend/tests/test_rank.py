"""rank and describe: the model picks the best real places, with reasons.

the model is faked (FakeLlm in conftest, FakeOpenAI from test_llm), so
nothing leaves the machine.
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import ask as ask_module
from app.config import settings
from app.llm import (
    Candidate,
    LlmError,
    LlmTimeout,
    Pick,
    RankReply,
    Usage,
    clean_picks,
    rank_input,
    rank_schema,
    spend_today,
)
from app.models import Category, Destination, LlmCall, OsmPlace
from app.schemas import BoundingBox, SearchIntent
from tests.conftest import FakeGeocoder, FakeLlm
from tests.test_ask_api import CENTER, ask, names, place
from tests.test_llm import FakeOpenAI, openai_response, provider


@pytest.fixture
def four_places(db_session: Session) -> None:
    """four restaurants, nearest first: Uno, Due, Tre, Quattro."""
    for i, name in enumerate(["Uno", "Due", "Tre", "Quattro"], start=1):
        place(db_session, f"node/{i}", name, at=(CENTER[0] + i * 0.001, CENTER[1]))


def calls(db: Session) -> list[tuple[str, str]]:
    db.expire_all()
    return [
        (row.operation, row.outcome)
        for row in db.scalars(select(LlmCall).order_by(LlmCall.id))
    ]


# --- through the api ---------------------------------------------------------


def test_the_picks_come_first_with_reasons_then_the_rest(
    client: TestClient, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.intent = SearchIntent(category=Category.RESTAURANT)
    fake_llm.picks = [("p3", "Quiet and close."), ("p1", "The nearest one.")]
    fake_llm.note = "Only a few fit well."

    answer = ask(client, venice, question="somewhere quiet")

    assert answer["ranked"] is True
    assert answer["note"] == "Only a few fit well."
    assert names(answer) == ["Tre", "Uno", "Due", "Quattro"]
    assert [r["reason"] for r in answer["results"]] == [
        "Quiet and close.", "The nearest one.", None, None,
    ]


def test_the_model_sees_the_real_candidates(
    client: TestClient, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    ask(client, venice, question="dinner")

    [candidates] = fake_llm.rank_calls
    assert [c.id for c in candidates] == ["p1", "p2", "p3", "p4"]
    assert [c.name for c in candidates] == ["Uno", "Due", "Tre", "Quattro"]
    # distances from the search centre, in metres, nearest first.
    assert candidates[0].distance_m < candidates[1].distance_m < candidates[3].distance_m


def test_every_returned_place_is_a_real_row(
    client: TestClient, db_session: Session, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.picks = [("p2", "Good."), ("p4", "Also good.")]

    answer = ask(client, venice)

    stored = set(db_session.scalars(select(OsmPlace.source_ref)))
    assert {r["source_ref"] for r in answer["results"]} <= stored


@pytest.mark.parametrize(
    ("picks", "expected"),
    [
        # an id the model made up is dropped.
        ([("p99", "Invented."), ("p2", "Real.")], ["Due"]),
        # so is a second pick of the same place.
        ([("p2", "First."), ("p2", "Again."), ("p1", "Other.")], ["Due", "Uno"]),
    ],
    ids=["invented id", "duplicate id"],
)
def test_bad_picks_are_dropped(
    client: TestClient, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
    picks: list[tuple[str, str]], expected: list[str],
) -> None:
    fake_llm.picks = picks

    answer = ask(client, venice)

    ranked = [r["name"] for r in answer["results"] if r["reason"] is not None]
    assert ranked == expected
    # every place still appears once.
    assert sorted(names(answer)) == sorted(["Uno", "Due", "Tre", "Quattro"])


@pytest.mark.parametrize(
    "failure",
    ["no valid picks", "timeout", "crash"],
)
def test_a_failed_ranking_shows_the_plain_search(
    client: TestClient, db_session: Session, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, failure: str,
) -> None:
    if failure == "no valid picks":
        fake_llm.picks = [("p99", "Nope.")]
    elif failure == "timeout":
        fake_llm.rank_error = LlmTimeout("too slow")
    else:
        fake_llm.rank_error = KeyError("a bug")

    answer = ask(client, venice)

    assert answer["ranked"] is False
    assert answer["note"] is None
    assert names(answer) == ["Uno", "Due", "Tre", "Quattro"]
    assert all(r["reason"] is None for r in answer["results"])
    # the failed call is in the usage log.
    assert calls(db_session)[-1][0] == "rank"
    assert calls(db_session)[-1][1] in {"error", "timeout", "success"}


def test_no_ranking_in_simple_search_mode(
    client: TestClient, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.error = LlmTimeout("too slow")

    answer = ask(client, venice, question="restaurants")

    assert answer["mode"] == "fallback"
    assert answer["ranked"] is False
    assert fake_llm.rank_calls == []


def test_one_result_is_not_ranked(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Solo")

    answer = ask(client, venice)

    assert names(answer) == ["Solo"]
    assert fake_llm.rank_calls == []


def test_the_same_question_about_the_same_places_is_ranked_once(
    client: TestClient, db_session: Session, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.picks = [("p3", "Quiet."), ("p1", "Near.")]

    first = ask(client, venice, question="Somewhere quiet")
    second = ask(client, venice, question="  somewhere quiet? ")

    assert len(fake_llm.rank_calls) == 1
    assert second["results"] == first["results"]
    assert ("rank", "cache_hit") in calls(db_session)


def test_the_ranking_is_logged_and_counts_toward_the_budget(
    client: TestClient, db_session: Session, venice: Destination, four_places: None,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    ask(client, venice)

    assert calls(db_session) == [("extract_intent", "success"), ("rank", "success")]
    # the fake reports 100+20 tokens for the intent and 500+60 for the rank.
    assert spend_today(db_session, datetime.now(UTC)) == pytest.approx(
        (600 * settings.LLM_INPUT_USD_PER_MTOK + 80 * settings.LLM_OUTPUT_USD_PER_MTOK)
        / 1_000_000
    )


# --- the rank step on its own ------------------------------------------------


def osm(ref: str, name: str, tags: dict | None = None, at: tuple = CENTER) -> OsmPlace:
    return OsmPlace(
        source_ref=ref, name=name, category="restaurant",
        latitude=at[0], longitude=at[1], tags=tags,
    )


def test_prerank_keeps_the_search_order_with_a_small_boost_for_rich_data() -> None:
    plain = [osm(f"node/{i}", f"Plain {i}") for i in range(5)]
    rich = osm(
        "node/rich", "Rich",
        {"website": "https://x.example", "opening_hours": "Mo-Su 12-23", "cuisine": ["pizza"]},
    )
    # sixth in the search, three signs of richer data: up six places, to first.
    places = [*plain, rich]

    ordered = ask_module.prerank(places, keep=4)

    assert [p.name for p in ordered] == ["Rich", "Plain 0", "Plain 1", "Plain 2"]


def test_prerank_never_lifts_a_place_above_a_name_match() -> None:
    named = osm("node/1", "Fábrica de Pastéis de Nata")
    rich = osm("node/2", "Tasca", {"website": "https://t.example", "cuisine": ["portuguese"]})

    ordered = ask_module.prerank([named, rich], keep=2, name_words=["nata"])

    assert [p.name for p in ordered] == ["Fábrica de Pastéis de Nata", "Tasca"]


def test_rank_is_skipped_over_budget(
    db_session: Session, venice: Destination, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeLlm()
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 0.0)
    places = [osm("node/1", "A"), osm("node/2", "B")]
    box = BoundingBox(south=45.43, west=12.30, north=45.45, east=12.33)

    assert ask_module.rank(db_session, fake, "pizza", venice, places, box) is None
    assert fake.rank_calls == []


def test_reasons_are_capped_and_at_most_eight_picks_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = {f"p{i}" for i in range(1, 13)}
    long_reason = "word " * 100
    reply = RankReply(
        [Pick(f"p{i}", long_reason) for i in range(1, 13)], None, Usage()
    )

    picks = clean_picks(reply, ids)

    assert len(picks) == settings.RANK_MAX_PICKS == 8
    assert all(len(p.reason) <= settings.RANK_MAX_REASON_CHARS for p in picks)
    assert picks[0].reason.endswith("…")


# --- the prompt and the openai request ---------------------------------------


def candidate(id_: str, name: str, **extra: object) -> Candidate:
    fields = dict(
        category="restaurant", cuisine=[], features=[], opening_hours=None,
        has_website=False, street=None, distance_m=120,
    )
    fields.update(extra)
    return Candidate(id=id_, name=name, **fields)  # type: ignore[arg-type]


def test_rank_input_has_the_request_the_earlier_search_and_compact_rows() -> None:
    text = rank_input(
        "only vegan ones",
        [
            candidate("p1", "Ao 26", cuisine=["vegan"], features=["vegan"], street="Rua Vítor Cordon"),
            candidate("p2", "Tasca"),
        ],
        previous=SearchIntent(category=Category.RESTAURANT, area="Chiado"),
    )

    assert text.startswith("Request: only vegan ones")
    assert '"area":"Chiado"' in text
    # empty fields are left out; non-latin text isn't escaped.
    assert '{"id":"p1","name":"Ao 26","category":"restaurant","cuisine":["vegan"],' in text
    assert '"street":"Rua Vítor Cordon"' in text
    assert '{"id":"p2","name":"Tasca","category":"restaurant","distance_m":120}' in text


def test_the_rank_schema_only_allows_this_requests_ids() -> None:
    schema = rank_schema(["p1", "p2"])

    item = schema["properties"]["results"]["items"]  # type: ignore[index]
    assert item["properties"]["id"]["enum"] == ["p1", "p2"]
    assert set(item["required"]) == {"id", "reason"}
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"results", "note"}  # type: ignore[arg-type]


def test_openai_ranks_with_a_strict_schema() -> None:
    fake = FakeOpenAI()
    fake.response = openai_response(
        '{"results":[{"id":"p2","reason":"Vegan and nearby."}],"note":null}'
    )

    reply = provider(fake).rank_places(
        "vegan lunch", "Lisboa", [candidate("p1", "A"), candidate("p2", "B")]
    )

    assert reply.picks == [Pick("p2", "Vegan and nearby.")]
    assert reply.note is None
    sent = fake.sent
    assert "Lisboa" in sent["instructions"]
    assert "Never mention ratings" in sent["instructions"]
    # seen live: an english question got portuguese reasons, the language
    # of the place names.
    assert "language the request is written" in sent["instructions"]
    assert sent["input"].startswith("Request: vegan lunch")
    fmt = sent["text"]["format"]
    assert (fmt["name"], fmt["strict"]) == ("ranked_places", True)
    assert sent["store"] is False


def test_an_unusable_ranking_is_an_error() -> None:
    fake = FakeOpenAI()
    fake.response = openai_response('{"results": "not a list"}')

    with pytest.raises(LlmError):
        provider(fake).rank_places("x", "Lisboa", [candidate("p1", "A")])
