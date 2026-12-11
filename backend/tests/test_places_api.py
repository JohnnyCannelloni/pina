"""saving, reading and deleting places. only map places (osm_places) can be saved."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Destination, Place
from tests.conftest import add_osm_place

# a real spot in venice. compared exactly after the round trip.
PIN_LATITUDE = 45.43713
PIN_LONGITUDE = 12.33265


def save(client: TestClient, destination: Destination, body: dict):
    return client.post(f"/api/destinations/{destination.id}/places", json=body)


def test_save_a_map_place_and_read_it_back(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """the saved place takes its name, category and pin from the map data."""
    add_osm_place(
        db_session, "node/1234567", "Trattoria alla Madonna", "restaurant",
        PIN_LATITUDE, PIN_LONGITUDE,
    )

    response = save(client, venice, {"source_ref": "node/1234567", "must_go": True})

    assert response.status_code == 201, response.text
    created = response.json()
    assert created["name"] == "Trattoria alla Madonna"
    assert created["category"] == "restaurant"
    assert created["must_go"] is True
    assert created["source"] == "osm"
    assert created["source_ref"] == "node/1234567"
    assert created["destination_id"] == venice.id
    assert isinstance(created["id"], int)
    assert created["created_at"] is not None

    # read it back in a separate request.
    places = client.get(f"/api/destinations/{venice.id}/places").json()
    assert len(places) == 1
    place = places[0]
    assert place["id"] == created["id"]
    assert place["name"] == "Trattoria alla Madonna"
    # exact equality: double precision round-trips through json.
    assert place["latitude"] == PIN_LATITUDE
    assert place["longitude"] == PIN_LONGITUDE


def test_must_go_defaults_to_false(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Caffè Florian")

    response = save(client, venice, {"source_ref": "node/1"})

    assert response.status_code == 201, response.text
    assert response.json()["must_go"] is False


def test_a_place_that_isnt_in_the_map_data_is_rejected(
    client: TestClient, venice: Destination
) -> None:
    response = save(client, venice, {"source_ref": "node/404"})

    assert response.status_code == 422, response.text
    assert "map data" in response.json()["detail"]
    assert client.get(f"/api/destinations/{venice.id}/places").json() == []


def test_a_client_cant_send_its_own_name_or_pin(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """extra fields are a 422, not silently ignored, so an old client notices."""
    add_osm_place(db_session, "node/1", "Caffè Florian")

    for extra in (
        {"name": "Renamed"},
        {"category": "sight"},
        {"latitude": 1.0, "longitude": 2.0},
        {"source": "manual"},
    ):
        response = save(client, venice, {"source_ref": "node/1", **extra})
        assert response.status_code == 422, (extra, response.text)

    assert client.get(f"/api/destinations/{venice.id}/places").json() == []


def test_a_body_without_a_source_ref_is_rejected(
    client: TestClient, venice: Destination
) -> None:
    """the old manual form's body: a name and a category, no map place."""
    response = save(client, venice, {"name": "My Aunt's", "category": "restaurant"})

    assert response.status_code == 422, response.text


def test_saving_the_same_map_place_twice_is_a_conflict(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1234567", "Trattoria alla Madonna", "restaurant")
    body = {"source_ref": "node/1234567"}

    assert save(client, venice, body).status_code == 201

    second = save(client, venice, body)
    assert second.status_code == 409, second.text
    assert "Trattoria alla Madonna" in second.json()["detail"]
    assert "already saved" in second.json()["detail"]

    # still one row, and the session recovered from the failed commit.
    assert len(client.get(f"/api/destinations/{venice.id}/places").json()) == 1


def test_old_manual_places_are_still_listed(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """places saved by the removed manual form stay, without osm details."""
    db_session.add(
        Place(destination_id=venice.id, name="My Aunt's", category="restaurant")
    )
    db_session.commit()

    places = client.get(f"/api/destinations/{venice.id}/places").json()

    assert [(p["name"], p["source"], p["details"]) for p in places] == [
        ("My Aunt's", "manual", None)
    ]


# --- deleting ----------------------------------------------------------------


def test_delete_a_place(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    add_osm_place(db_session, "node/1", "Caffè Florian")
    created = save(client, venice, {"source_ref": "node/1"}).json()

    response = client.delete(f"/api/destinations/{venice.id}/places/{created['id']}")
    assert response.status_code == 204, response.text
    assert response.content == b""

    assert client.get(f"/api/destinations/{venice.id}/places").json() == []


def test_delete_an_unknown_place_is_a_404(
    client: TestClient, venice: Destination
) -> None:
    response = client.delete(f"/api/destinations/{venice.id}/places/999999")
    assert response.status_code == 404, response.text


def test_delete_through_the_wrong_destination_is_a_404(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """a place can only be deleted through its own destination."""
    add_osm_place(db_session, "node/1", "Caffè Florian")
    created = save(client, venice, {"source_ref": "node/1"}).json()

    response = client.delete(f"/api/destinations/999999/places/{created['id']}")
    assert response.status_code == 404, response.text

    # still there.
    assert len(client.get(f"/api/destinations/{venice.id}/places").json()) == 1


def test_a_deleted_place_can_be_saved_again(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """deleting frees the slot, so re-saving isn't a 409."""
    add_osm_place(db_session, "node/1234567", "Trattoria alla Madonna", "restaurant")
    body = {"source_ref": "node/1234567"}
    created = save(client, venice, body).json()
    client.delete(f"/api/destinations/{venice.id}/places/{created['id']}")

    response = save(client, venice, body)
    assert response.status_code == 201, response.text
