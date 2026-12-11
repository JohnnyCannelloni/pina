"""finding a map place by name: GET /api/destinations/{id}/search?q="""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Destination
from app.routes.nearby import SEARCH_LIMIT
from tests.conftest import VENICE_HALF_SPAN, VENICE_LATITUDE, add_osm_place


def search(client: TestClient, destination: Destination, q: str):
    return client.get(f"/api/destinations/{destination.id}/search", params={"q": q})


def names(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [place["name"] for place in response.json()]


def test_finds_a_place_by_part_of_its_name(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Caffè Florian", "cafe")
    add_osm_place(db_session, "node/2", "Trattoria alla Madonna", "restaurant")

    response = search(client, venice, "florian")

    assert names(response) == ["Caffè Florian"]
    # the same shape as an ask pina result, so the same row can show it.
    result = response.json()[0]
    assert result["source_ref"] == "node/1"
    assert result["category"] == "cafe"
    assert result["reason"] is None


def test_ignores_case_and_accents(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Caffè Florian")
    add_osm_place(db_session, "node/2", "PASTICCERÍA TONOLO")

    assert names(search(client, venice, "CAFFE")) == ["Caffè Florian"]
    assert names(search(client, venice, "pasticceria")) == ["PASTICCERÍA TONOLO"]


def test_only_searches_inside_the_destination(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Bar al Ponte")
    # a degree north of the box.
    add_osm_place(
        db_session, "node/2", "Bar far away",
        latitude=VENICE_LATITUDE + VENICE_HALF_SPAN + 1,
    )

    assert names(search(client, venice, "bar")) == ["Bar al Ponte"]


def test_names_that_start_with_the_text_come_first(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Il Ristorante Rosa Salva")
    add_osm_place(db_session, "node/2", "Rosa Salva Bakery And Coffee")
    add_osm_place(db_session, "node/3", "Rosa Salva")

    # prefix matches first, shorter before longer, then the rest.
    assert names(search(client, venice, "rosa salva")) == [
        "Rosa Salva",
        "Rosa Salva Bakery And Coffee",
        "Il Ristorante Rosa Salva",
    ]


def test_returns_at_most_the_limit(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    for i in range(SEARCH_LIMIT + 5):
        add_osm_place(db_session, f"node/{i}", f"Bacaro {i}")

    assert len(names(search(client, venice, "bacaro"))) == SEARCH_LIMIT


def test_like_wildcards_in_the_text_match_literally(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """% and _ are ordinary characters, not "anything"."""
    add_osm_place(db_session, "node/1", "Bar 100% Venezia")
    add_osm_place(db_session, "node/2", "Bar 1000 Venezia")

    assert names(search(client, venice, "100%")) == ["Bar 100% Venezia"]
    assert names(search(client, venice, "1_0")) == []


def test_no_match_is_an_empty_list(client: TestClient, venice: Destination) -> None:
    assert names(search(client, venice, "nothing like it")) == []


def test_too_short_or_too_long_is_a_422(
    client: TestClient, venice: Destination
) -> None:
    assert search(client, venice, "a").status_code == 422
    assert search(client, venice, "x" * 81).status_code == 422
    missing = client.get(f"/api/destinations/{venice.id}/search")
    assert missing.status_code == 422


def test_an_unknown_destination_is_a_404(client: TestClient) -> None:
    assert client.get("/api/destinations/999999/search?q=bar").status_code == 404
