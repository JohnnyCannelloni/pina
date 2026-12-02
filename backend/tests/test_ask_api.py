"""ask pina: POST /api/destinations/{id}/ask and the pieces behind it.

the model is a fake returning a fixed SearchIntent (FakeLlm in conftest.py);
the search runs for real against the test database. no model, no network.
"""

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import llm as llm_module
from app.geocode import GeocodeError, GeocodeResult
from app.llm import LlmError, LlmTimeout, OllamaProvider, clean_intent
from app.models import Category, Destination, OsmPlace
from app.schemas import Feature, SearchIntent
from tests.conftest import FakeGeocoder, FakeLlm

# central venice, inside the seeded destination's box.
CENTER = (45.4408, 12.3155)


def place(
    db: Session,
    ref: str,
    name: str,
    category: str = "restaurant",
    tags: dict | None = None,
    at: tuple[float, float] = CENTER,
) -> None:
    db.add(
        OsmPlace(
            source_ref=ref,
            name=name,
            category=category,
            latitude=at[0],
            longitude=at[1],
            tags=tags,
        )
    )
    db.commit()


def geocoded(name: str, at: tuple[float, float]) -> GeocodeResult:
    return GeocodeResult(
        display_name=f"{name}, Venezia", name=name, latitude=at[0], longitude=at[1],
        south=at[0] - 0.0002, west=at[1] - 0.0002,
        north=at[0] + 0.0002, east=at[1] + 0.0002,
        osm_ref=f"node/{name}", country_code="it",
    )


def ask(client: TestClient, destination: Destination, **body: object) -> dict:
    body.setdefault("question", "anything")
    response = client.post(f"/api/destinations/{destination.id}/ask", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def names(answer: dict) -> list[str]:
    return [result["name"] for result in answer["results"]]


# --- what --------------------------------------------------------------------


def test_cuisine_matches_by_tag_or_by_name(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """italian means tagged italian or "trattoria" in the name."""
    place(db_session, "node/1", "Da Mario", tags={"cuisine": ["italian", "pizza"]})
    place(db_session, "node/2", "Trattoria alla Rampa")  # no tags at all
    place(db_session, "node/3", "Sushi Bar", tags={"cuisine": ["sushi"]})
    place(
        db_session, "node/4", "Caffè Italia", category="cafe",
        tags={"cuisine": ["italian"]},
    )
    fake_llm.intent = SearchIntent(
        category=Category.RESTAURANT, cuisines=["italian"], name_words=["trattoria"]
    )

    answer = ask(client, venice)

    assert sorted(names(answer)) == ["Da Mario", "Trattoria alla Rampa"]
    assert answer["total"] == 2
    assert answer["area_label"] == "in Venice"
    # the interpretation comes back for the ui's chips.
    assert answer["interpretation"]["cuisines"] == ["italian"]


def test_a_name_match_overrides_the_category_guess(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """a name that says it outright beats the category guess (seen live with
    "pastéis de nata")."""
    place(db_session, "node/1", "Fábrica de Pastéis de Nata", category="cafe",
          at=(CENTER[0] + 0.004, CENTER[1]))
    place(db_session, "node/2", "Tasca", tags={"cuisine": ["portuguese"]})
    place(db_session, "node/3", "Café Portugal", category="cafe",
          tags={"cuisine": ["portuguese"]})
    fake_llm.intent = SearchIntent(
        category=Category.RESTAURANT, cuisines=["portuguese"], name_words=["nata"]
    )

    answer = ask(client, venice)

    # the named café first, then the tagged restaurant. a café with only the
    # cuisine tag is still excluded by the category.
    assert names(answer) == ["Fábrica de Pastéis de Nata", "Tasca"]


def test_without_a_cuisine_name_words_rank_but_do_not_filter(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """without a cuisine, "vegano" ranks results but doesn't filter them."""
    place(db_session, "node/1", "Nicolau", category="cafe",
          tags={"diet:vegan": "yes"})
    place(db_session, "node/2", "Caffè Vegano", category="cafe",
          tags={"diet:vegan": "only"}, at=(CENTER[0] + 0.005, CENTER[1]))
    fake_llm.intent = SearchIntent(
        category=Category.CAFE, features=[Feature.VEGAN], name_words=["vegano"]
    )

    answer = ask(client, venice)

    # both found; the name match first even though it's further away.
    assert names(answer) == ["Caffè Vegano", "Nicolau"]


def test_every_feature_asked_for_must_be_present(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Both", tags={
        "outdoor_seating": "yes", "diet:vegetarian": "yes"})
    place(db_session, "node/2", "Vegan Only Terrace", tags={
        "outdoor_seating": "yes", "diet:vegan": "only"})
    place(db_session, "node/3", "Terrace No Veg", tags={"outdoor_seating": "yes"})
    place(db_session, "node/4", "Veg Indoors", tags={
        "outdoor_seating": "no", "diet:vegetarian": "yes"})
    place(db_session, "node/5", "Unknown")
    fake_llm.intent = SearchIntent(
        features=[Feature.OUTDOOR_SEATING, Feature.VEGETARIAN]
    )

    answer = ask(client, venice)

    # vegan-only counts as vegetarian; "no" and missing don't.
    assert sorted(names(answer)) == ["Both", "Vegan Only Terrace"]
    by_name = {result["name"]: result for result in answer["results"]}
    assert by_name["Both"]["details"]["features"] == ["outdoor_seating", "vegetarian"]


def test_features_nobody_has_are_dropped_and_reported(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """no seafood place has a recorded terrace: show the seafood and say the
    feature was dropped."""
    place(db_session, "node/1", "Fish", tags={"cuisine": ["seafood"]})
    place(db_session, "node/2", "Pizza Terrace", tags={
        "cuisine": ["pizza"], "outdoor_seating": "yes"})
    fake_llm.intent = SearchIntent(
        cuisines=["seafood"], features=[Feature.OUTDOOR_SEATING]
    )

    answer = ask(client, venice)

    assert names(answer) == ["Fish"]
    assert answer["dropped_features"] == ["outdoor_seating"]


def test_nothing_at_all_drops_nothing(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.intent = SearchIntent(
        cuisines=["seafood"], features=[Feature.OUTDOOR_SEATING]
    )

    answer = ask(client, venice)

    assert answer["results"] == []
    # dropping it didn't help, so it isn't reported as dropped.
    assert answer["dropped_features"] == []


def test_an_empty_intent_returns_the_closest_places_capped(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    for index in range(30):
        place(db_session, f"node/{index}", f"Place {index}",
              at=(CENTER[0] + index * 0.0001, CENTER[1]))

    answer = ask(client, venice)

    assert answer["total"] == 30
    assert len(answer["results"]) == 25
    # closest to the centre first.
    assert names(answer)[:3] == ["Place 0", "Place 1", "Place 2"]


def test_the_model_is_offered_only_cuisines_in_this_destination(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "A", tags={"cuisine": ["italian"]})
    place(db_session, "node/2", "B", tags={"cuisine": ["italian", "seafood"]})
    # far outside venice, so its cuisine isn't offered.
    place(db_session, "node/3", "C", tags={"cuisine": ["thai"]}, at=(38.7, -9.1))

    ask(client, venice, question="fish please")

    question, city, cuisines = fake_llm.calls[0]
    assert (question, city) == ("fish please", "Venice")
    assert cuisines == ["italian", "seafood"]  # commonest first


def test_saved_places_are_marked(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Saved One")
    client.post(
        f"/api/destinations/{venice.id}/places",
        json={"name": "Saved One", "category": "restaurant",
              "source": "osm", "source_ref": "node/1"},
    )

    answer = ask(client, venice)

    assert answer["results"][0]["already_saved"] is True


# --- where -------------------------------------------------------------------


def test_a_named_area_narrows_the_search(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    rialto = (45.4380, 12.3358)
    place(db_session, "node/1", "By The Bridge", at=rialto)
    place(db_session, "node/2", "Two Streets Away", at=(rialto[0] + 0.003, rialto[1]))
    place(db_session, "node/3", "Across Town", at=(rialto[0] - 0.03, rialto[1]))
    fake_llm.intent = SearchIntent(area="Rialto")
    fake_geocoder.results = [
        GeocodeResult(
            display_name="Ponte di Rialto, Venezia", name="Ponte di Rialto",
            latitude=rialto[0], longitude=rialto[1],
            # a bridge's outline is tiny; the box still covers nearby streets.
            south=rialto[0] - 0.0002, west=rialto[1] - 0.0002,
            north=rialto[0] + 0.0002, east=rialto[1] + 0.0002,
            osm_ref="way/1", country_code="it",
        )
    ]

    answer = ask(client, venice)

    assert names(answer) == ["By The Bridge", "Two Streets Away"]
    assert answer["area_label"] == "near Rialto"
    assert answer["area_found"] is True
    # looked up inside venice only.
    assert fake_geocoder.queries == ["Rialto"]
    south, west, north, east = fake_geocoder.viewboxes[0]
    assert south < venice.south and north > venice.north


def test_the_city_under_another_name_searches_the_whole_city(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """"pizza in venice" when the destination is called venezia."""
    place(db_session, "node/1", "Edge Of Town",
          at=(venice.south + 0.001, venice.west + 0.001))
    fake_llm.intent = SearchIntent(area="Venice")
    fake_geocoder.results = [
        GeocodeResult(
            display_name="Venezia, Veneto, Italia", name="Venezia",
            latitude=CENTER[0], longitude=CENTER[1],
            south=venice.south, west=venice.west,
            north=venice.north, east=venice.east,
            osm_ref="relation/44741", country_code="it",
        )
    ]

    answer = ask(client, venice)

    assert names(answer) == ["Edge Of Town"]
    assert answer["area_label"] == "in Venice"


def test_the_most_important_matching_area_wins(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """nominatim's first "rialto" in venice is a mainland road; the market
    comes later but is more important."""
    market = (45.4396, 12.3345)
    place(db_session, "node/1", "By The Market", at=market)
    place(db_session, "node/2", "By The Road", at=(45.4720, 12.2113))
    fake_llm.intent = SearchIntent(area="Rialto")

    def result(name: str, at: tuple[float, float], importance: float) -> GeocodeResult:
        return GeocodeResult(
            display_name=name, name=name, latitude=at[0], longitude=at[1],
            south=at[0] - 0.0001, west=at[1] - 0.0001,
            north=at[0] + 0.0001, east=at[1] + 0.0001,
            osm_ref=f"node/{name}", country_code="it", importance=importance,
        )

    fake_geocoder.results = [
        result("Rialto road", (45.4720, 12.2113), 0.04),
        result("Mercato di Rialto", market, 0.17),
    ]

    assert names(ask(client, venice)) == ["By The Market"]


@pytest.mark.parametrize("failure", ["no results", "geocoder down"])
def test_an_area_that_cannot_be_found_widens_and_says_so(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, failure: str,
) -> None:
    place(db_session, "node/1", "Somewhere")
    fake_llm.intent = SearchIntent(area="Atlantis")
    if failure == "geocoder down":
        fake_geocoder.error = GeocodeError("down")

    answer = ask(client, venice)

    assert names(answer) == ["Somewhere"]
    assert answer["area_found"] is False
    assert answer["area_label"] == "in Venice"


def test_no_area_uses_the_map_view_when_given(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "In View", at=(45.4400, 12.3300))
    place(db_session, "node/2", "Out Of View", at=(45.4300, 12.3000))
    viewport = {"south": 45.438, "west": 12.328, "north": 45.442, "east": 12.332}

    answer = ask(client, venice, viewport=viewport)

    assert names(answer) == ["In View"]
    assert answer["area_label"] == "in the map view"
    assert fake_geocoder.queries == []


# --- model failures and simple search mode ----------------------------------


def test_a_model_answer_is_llm_mode(
    client: TestClient, venice: Destination, fake_llm: FakeLlm,
    fake_geocoder: FakeGeocoder,
) -> None:
    fake_llm.intent = SearchIntent(category=Category.CAFE)

    answer = ask(client, venice, question="coffee")

    assert answer["mode"] == "llm"
    assert answer["interpretation"]["category"] == "cafe"


@pytest.mark.parametrize(
    "error",
    [
        LlmTimeout("too slow"),
        LlmError("didn't fit the schema"),
        LlmError("declined to answer"),
        RuntimeError("a bug in a provider"),
    ],
    ids=["timeout", "unusable", "refusal", "unexpected"],
)
def test_a_failing_model_falls_back_to_keywords(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder, error: Exception,
) -> None:
    place(db_session, "node/1", "Caffè Florian", category="cafe",
          tags={"diet:vegan": "yes"})
    place(db_session, "node/2", "Trattoria", tags={"diet:vegan": "yes"})
    fake_llm.error = error

    answer = ask(client, venice, question="a vegan café, please")

    assert answer["mode"] == "fallback"
    assert answer["interpretation"]["category"] == "cafe"
    assert answer["interpretation"]["features"] == ["vegan"]
    assert names(answer) == ["Caffè Florian"]
    assert answer["reply"].startswith("1 café with vegan options")


def test_fallback_uses_an_area_only_by_its_exact_name(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    rialto = (45.4380, 12.3358)
    place(db_session, "node/1", "By The Bridge", at=rialto)
    place(db_session, "node/2", "Across Town", at=(rialto[0] - 0.03, rialto[1]))
    fake_llm.error = LlmError("down")
    fake_geocoder.results = [geocoded("Rialto", rialto)]

    answer = ask(client, venice, question="restaurants near rialto")

    assert names(answer) == ["By The Bridge"]
    assert answer["area_label"] == "near rialto"
    assert answer["interpretation"]["area"] == "rialto"


def test_fallback_ignores_an_area_that_is_not_a_place_name(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Somewhere")
    fake_llm.error = LlmError("down")
    # the geocoder finds something, but not called exactly that.
    fake_geocoder.results = [geocoded("Bar Midnight", (45.44, 12.33))]

    answer = ask(client, venice, question="food around midnight")

    assert names(answer) == ["Somewhere"]
    assert answer["area_label"] == "in Venice"
    # not shown as understood, and not reported as missing either.
    assert answer["interpretation"]["area"] is None
    assert answer["area_found"] is True
    assert "couldn't find" not in answer["reply"]


def test_a_fallback_follow_up_keeps_the_previous_area(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    """the model chose that area last turn, so it needs no exact-name check."""
    rialto = (45.4380, 12.3358)
    place(db_session, "node/1", "By The Bridge", at=rialto,
          tags={"diet:vegan": "yes"})
    fake_llm.error = LlmError("down")
    fake_geocoder.results = [geocoded("Ponte di Rialto", rialto)]
    previous = {"category": "restaurant", "cuisines": [], "features": [],
                "name_words": [], "area": "Rialto"}

    answer = ask(client, venice, question="only vegan ones", previous=previous)

    assert answer["mode"] == "fallback"
    assert answer["area_label"] == "near Rialto"
    assert answer["interpretation"]["features"] == ["vegan"]
    assert names(answer) == ["By The Bridge"]


def test_each_question_logs_one_model_call(
    client: TestClient, venice: Destination, fake_llm: FakeLlm,
    fake_geocoder: FakeGeocoder, db_session: Session,
) -> None:
    from app.models import LlmCall

    ask(client, venice, question="coffee")
    fake_llm.error = LlmTimeout("too slow")
    # a different question: the same one again would come from the cache.
    ask(client, venice, question="tea")

    rows = db_session.query(LlmCall).order_by(LlmCall.id).all()
    assert [(r.provider, r.outcome) for r in rows] == [
        ("fake", "success"), ("fake", "timeout"),
    ]


def test_a_blank_question_is_a_422(client: TestClient, venice: Destination) -> None:
    response = client.post(
        f"/api/destinations/{venice.id}/ask", json={"question": "   "}
    )
    assert response.status_code == 422


def test_unknown_destination_is_a_404(client: TestClient, fake_llm: FakeLlm) -> None:
    response = client.post("/api/destinations/999999/ask", json={"question": "x"})
    assert response.status_code == 404


# --- cleaning what the model says --------------------------------------------


def test_clean_intent_keeps_only_what_the_data_can_answer() -> None:
    raw = SearchIntent(
        category=Category.RESTAURANT,
        cuisines=["italian", "klingon", "italian"],
        name_words=[
            "Trattoria", "restaurant", "ok", "trattoria", "osteria", "venice"
        ],
        area="Venice",
    )

    cleaned = clean_intent(raw, city="Venice", cuisines=["italian", "pizza"])

    assert cleaned.cuisines == ["italian"]  # invented and duplicate dropped
    # lowercased and deduped; generic, short and place-name words dropped.
    assert cleaned.name_words == ["trattoria", "osteria"]
    # the city itself isn't an area within it.
    assert cleaned.area is None


def test_clean_intent_drops_the_area_from_name_words() -> None:
    raw = SearchIntent(name_words=["museu", "belém"], area="Belém")
    cleaned = clean_intent(raw, city="Lisboa", cuisines=[])
    assert cleaned.name_words == ["museu"]
    assert cleaned.area == "Belém"


def ollama() -> OllamaProvider:
    return OllamaProvider(model="qwen3:8b", url="http://ollama.test", timeout=15)


class _FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    @property
    def is_error(self) -> bool:
        return self.status_code >= 400

    def json(self) -> object:
        return self._payload


def test_ollama_client_reads_a_structured_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict = {}

    def fake_post(url: str, json: dict, timeout: float) -> _FakeResponse:
        sent.update(json)
        content = (
            '{"category": "restaurant", "cuisines": ["italian"], '
            '"features": ["outdoor_seating"], "name_words": ["trattoria"], '
            '"area": "Alfama"}'
        )
        return _FakeResponse(200, {
            "message": {"content": content},
            "prompt_eval_count": 120, "eval_count": 30,
        })

    monkeypatch.setattr(llm_module.httpx, "post", fake_post)

    reply = ollama().extract_intent("terrace italian in Alfama", "Lisbon", ["italian"])

    assert reply.intent == SearchIntent(
        category=Category.RESTAURANT, cuisines=["italian"],
        features=[Feature.OUTDOOR_SEATING], name_words=["trattoria"], area="Alfama",
    )
    # no thinking pass, and the cuisine enum is this destination's list.
    assert sent["think"] is False
    assert sent["format"]["properties"]["cuisines"]["items"]["enum"] == ["italian"]
    assert sent["model"] == "qwen3:8b"
    # ollama's token counts are kept for the usage log.
    assert (reply.usage.input_tokens, reply.usage.output_tokens) == (120, 30)


def test_ollama_client_rejects_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm_module.httpx, "post",
        lambda *a, **k: _FakeResponse(200, {"message": {"content": "not json"}}),
    )
    with pytest.raises(LlmError):
        ollama().extract_intent("x", "Lisbon", [])


def test_ollama_client_reports_it_is_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(llm_module.httpx, "post", refuse)
    with pytest.raises(LlmError, match="brew services start ollama"):
        ollama().extract_intent("x", "Lisbon", [])


def test_ollama_client_reports_a_missing_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        llm_module.httpx, "post", lambda *a, **k: _FakeResponse(404, {})
    )
    with pytest.raises(LlmError, match="ollama pull"):
        ollama().extract_intent("x", "Lisbon", [])


def test_ollama_client_reports_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*args: object, **kwargs: object) -> None:
        raise httpx.ReadTimeout("too slow")

    monkeypatch.setattr(llm_module.httpx, "post", slow)
    with pytest.raises(LlmTimeout):
        ollama().extract_intent("x", "Lisbon", [])


# --- details on the other endpoints ------------------------------------------


def test_nearby_and_saved_places_carry_details(
    client: TestClient, db_session: Session, venice: Destination,
) -> None:
    place(db_session, "node/1", "Da Mario", tags={
        "cuisine": ["italian"], "opening_hours": "Mo-Su 12:00-23:00",
        "website": "https://damario.it", "phone": "+39 041 1"})

    nearby = client.get(
        f"/api/destinations/{venice.id}/nearby",
        params={"south": 45.43, "west": 12.30, "north": 45.45, "east": 12.33},
    ).json()
    assert nearby["places"][0]["details"]["cuisine"] == ["italian"]

    saved = client.post(
        f"/api/destinations/{venice.id}/places",
        json={"name": "Da Mario", "category": "restaurant",
              "source": "osm", "source_ref": "node/1"},
    ).json()
    assert saved["details"]["website"] == "https://damario.it"

    client.post(
        f"/api/destinations/{venice.id}/places",
        json={"name": "My Aunt's", "category": "restaurant"},
    )
    listed = {
        p["name"]: p["details"]
        for p in client.get(f"/api/destinations/{venice.id}/places").json()
    }
    assert listed["Da Mario"]["opening_hours"] == "Mo-Su 12:00-23:00"
    assert listed["My Aunt's"] is None


# --- conversation ------------------------------------------------------------


def test_a_follow_up_sends_the_previous_search_to_the_model(
    client: TestClient, venice: Destination, fake_llm: FakeLlm,
    fake_geocoder: FakeGeocoder,
) -> None:
    previous = {"category": "restaurant", "cuisines": ["italian"],
                "features": [], "name_words": [], "area": None}

    ask(client, venice, question="only vegan ones", previous=previous)
    ask(client, venice, question="something new")

    assert fake_llm.previous[0] == SearchIntent.model_validate(previous)
    # no previous means a fresh search.
    assert fake_llm.previous[1] is None


def test_an_oversized_previous_search_is_refused(
    client: TestClient, venice: Destination, fake_llm: FakeLlm,
) -> None:
    """`previous` goes into the prompt, so its size is capped."""
    response = client.post(
        f"/api/destinations/{venice.id}/ask",
        json={"question": "x", "previous": {"cuisines": ["italian"] * 500}},
    )
    assert response.status_code == 422
    assert fake_llm.calls == []


def test_the_prompt_includes_the_previous_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict = {}

    def fake_post(url: str, json: dict, timeout: float) -> _FakeResponse:
        sent.update(json)
        return _FakeResponse(200, {"message": {"content": "{}"}})

    monkeypatch.setattr(llm_module.httpx, "post", fake_post)

    ollama().extract_intent(
        "only vegan ones", "Lisbon", ["italian"],
        previous=SearchIntent(cuisines=["italian"], area="Alfama"),
    )

    system = sent["messages"][0]["content"]
    assert '"area":"Alfama"' in system
    assert "keep every field it does not change" in system


def test_pina_replies_in_words(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Da Mario", tags={
        "cuisine": ["italian"], "outdoor_seating": "yes"})
    place(db_session, "node/2", "Da Luigi", tags={
        "cuisine": ["italian"], "outdoor_seating": "yes"})
    fake_llm.intent = SearchIntent(
        category=Category.RESTAURANT, cuisines=["italian"],
        features=[Feature.OUTDOOR_SEATING],
    )

    reply = ask(client, venice)["reply"]

    assert reply == "2 Italian restaurants with outdoor seating in Venice."


def test_the_reply_is_honest_about_what_was_dropped_or_missing(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    place(db_session, "node/1", "Fish", tags={"cuisine": ["seafood"]})
    fake_llm.intent = SearchIntent(
        cuisines=["seafood"], features=[Feature.OUTDOOR_SEATING], area="Atlantis"
    )

    reply = ask(client, venice)["reply"]

    assert reply == (
        "I couldn't find “Atlantis” on the map, so I searched Venice instead. "
        "1 seafood place in Venice. None of them are recorded with outdoor "
        "seating — OpenStreetMap only notes that for some places, so check "
        "the Photos."
    )


def test_the_reply_when_nothing_matches(
    client: TestClient, db_session: Session, venice: Destination,
    fake_llm: FakeLlm, fake_geocoder: FakeGeocoder,
) -> None:
    # sushi exists here, just not as a café.
    place(db_session, "node/1", "Sushi Bar", tags={"cuisine": ["sushi"]})
    fake_llm.intent = SearchIntent(category=Category.CAFE, cuisines=["sushi"])

    reply = ask(client, venice)["reply"]

    assert reply == (
        "I couldn't find any sushi cafés in Venice. "
        "Try asking for less, or somewhere else."
    )


@pytest.mark.parametrize(
    ("cuisine", "word"),
    [("italian", "Italian"), ("japanese", "Japanese"), ("french", "French"),
     ("middle_eastern", "Middle eastern"), ("thai", "Thai"),
     ("seafood", "seafood"), ("fish", "fish"), ("coffee_shop", "coffee shop")],
)
def test_cuisine_words_are_capitalised_like_english(cuisine: str, word: str) -> None:
    from app.ask import _cuisine_word

    assert _cuisine_word(cuisine) == word
