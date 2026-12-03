"""trips: create, read, rename, change dates, delete."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Destination, Owner, Place, Trip


def create(client: TestClient, **body: object):
    return client.post("/api/trips", json={"name": "Japan", **body})


def test_create_a_trip_with_dates(client: TestClient) -> None:
    response = create(client, start_date="2027-03-12", end_date="2027-03-15")

    assert response.status_code == 201, response.text
    trip = response.json()
    assert (trip["name"], trip["start_date"], trip["end_date"]) == (
        "Japan", "2027-03-12", "2027-03-15",
    )
    assert trip["destinations"] == []
    # it shows up in the list, and on its own.
    assert trip["id"] in [t["id"] for t in client.get("/api/trips").json()]
    assert client.get(f"/api/trips/{trip['id']}").json()["name"] == "Japan"


def test_dates_are_optional(client: TestClient) -> None:
    trip = create(client).json()

    assert (trip["start_date"], trip["end_date"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "  "},
        {"name": "x" * 81},
        {"name": "Japan", "start_date": "2027-03-15", "end_date": "2027-03-12"},
    ],
    ids=["blank name", "name too long", "ends before it starts"],
)
def test_invalid_trips_are_422(client: TestClient, body: dict) -> None:
    assert client.post("/api/trips", json=body).status_code == 422


def test_the_trip_cap(
    client: TestClient, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "MAX_TRIPS_PER_OWNER", 2)

    assert create(client).status_code == 201
    assert create(client).status_code == 201
    response = create(client)

    assert response.status_code == 409
    assert "up to 2 trips" in response.json()["detail"]


def test_rename_and_change_dates(client: TestClient) -> None:
    trip_id = create(client, start_date="2027-03-12").json()["id"]

    renamed = client.patch(f"/api/trips/{trip_id}", json={"name": "Japan & Korea"})
    assert renamed.status_code == 200, renamed.text
    # fields left out are kept.
    assert renamed.json()["start_date"] == "2027-03-12"

    dated = client.patch(
        f"/api/trips/{trip_id}", json={"start_date": None, "end_date": "2027-04-01"}
    ).json()
    assert (dated["name"], dated["start_date"], dated["end_date"]) == (
        "Japan & Korea", None, "2027-04-01",
    )


@pytest.mark.parametrize(
    "body",
    [{"name": None}, {"name": ""}, {"end_date": "2027-03-01"}],
    ids=["null name", "empty name", "end before the existing start"],
)
def test_invalid_updates_are_422_and_change_nothing(
    client: TestClient, db_session: Session, body: dict
) -> None:
    trip_id = create(client, start_date="2027-03-12").json()["id"]

    assert client.patch(f"/api/trips/{trip_id}", json=body).status_code == 422

    db_session.expire_all()
    trip = db_session.get(Trip, trip_id)
    assert (trip.name, str(trip.start_date), trip.end_date) == (
        "Japan", "2027-03-12", None,
    )


def test_deleting_a_trip_deletes_its_destinations_and_places(
    client: TestClient, db_session: Session, venice: Destination
) -> None:
    db_session.add(Place(destination_id=venice.id, name="Bar", category="cafe"))
    db_session.commit()
    trip_id = venice.trip_id

    assert client.delete(f"/api/trips/{trip_id}").status_code == 204

    db_session.expire_all()
    assert db_session.get(Trip, trip_id) is None
    assert db_session.scalar(select(func.count()).select_from(Destination)) == 0
    assert db_session.scalar(select(func.count()).select_from(Place)) == 0
    assert client.get(f"/api/trips/{trip_id}").status_code == 404


def test_a_trip_can_hold_destinations(
    client: TestClient, sync_runner: object
) -> None:
    trip_id = create(client).json()["id"]
    added = client.post(
        f"/api/trips/{trip_id}/destinations",
        json={
            "name": "Tokyo", "latitude": 35.68, "longitude": 139.76,
            "south": 35.5, "west": 139.5, "north": 35.8, "east": 139.9,
            "osm_ref": "relation/1543125",
        },
    )

    assert added.status_code == 201, added.text
    assert [d["name"] for d in client.get(f"/api/trips/{trip_id}").json()["destinations"]] == ["Tokyo"]


def test_my_trips_lists_each_trips_stats(
    client: TestClient, db_session: Session, venice: Destination
) -> None:
    db_session.add_all([
        Place(destination_id=venice.id, name="Old", category="restaurant", must_go=True),
        Place(destination_id=venice.id, name="Gelato", category="cafe"),
        Place(destination_id=venice.id, name="Doge's Palace", category="sight", must_go=True),
        Place(destination_id=venice.id, name="Rialto", category="sight", must_go=True),
        Place(destination_id=venice.id, name="Newest", category="restaurant", must_go=True),
    ])
    db_session.commit()
    empty_id = create(client).json()["id"]

    trips = {t["id"]: t for t in client.get("/api/trips").json()}

    stats = trips[venice.trip_id]["stats"]
    assert (stats["place_count"], stats["must_go_count"]) == (5, 4)
    assert stats["by_category"] == {"restaurant": 2, "cafe": 1, "sight": 2}
    # newest first, at most three.
    assert len(stats["must_go_names"]) == 3
    assert "Old" not in stats["must_go_names"]
    # a trip with nothing saved still has stats.
    assert trips[empty_id]["stats"] == {
        "place_count": 0, "must_go_count": 0, "by_category": {}, "must_go_names": [],
    }
