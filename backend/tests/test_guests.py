"""guest owners: cookies, the demo trip, ownership checks, cleanup and seeding."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import guests
from app.config import settings
from app.geocode import GeocodeError, GeocodeResult
from app.guests import (
    DemoDestination,
    DemoPlace,
    DemoTrip,
    claim_local,
    cleanup,
    demo_template,
    hash_token,
)
from app.models import Destination, OsmArea, OsmPlace, Owner, Place, Trip
from app.places import seed, seed_city
from app.sync import MAX_DESTINATION_SPAN_DEGREES, record_area
from tests.conftest import (
    OWNER_TOKEN,
    FakeGeocoder,
    FakeOverpass,
    RecordingSyncRunner,
    add_osm_place,
    add_venice,
    make_owner,
)

# a small stand-in for demo_trip.json, so tests don't depend on its contents.
TEMPLATE = DemoTrip(
    trip="Weekend in Lisbon",
    destinations=[
        DemoDestination(
            name="Lisboa",
            osm_ref="relation/5400890",
            latitude=38.71, longitude=-9.14,
            south=38.69, west=-9.23, north=38.80, east=-9.09,
            suggested_questions=["best sushi near Alfama"],
            places=[
                DemoPlace(source_ref="node/1", must_go=True),
                DemoPlace(source_ref="node/2"),
                # not in osm_places: skipped.
                DemoPlace(source_ref="node/404"),
            ],
        )
    ],
)


@pytest.fixture
def template(
    monkeypatch: pytest.MonkeyPatch, sync_runner: RecordingSyncRunner
) -> DemoTrip:
    """the small template. a new visitor's copy may schedule a sync, so the
    recording runner is always installed: no test may start a real one."""
    monkeypatch.setattr(guests, "demo_template", lambda: TEMPLATE)
    return TEMPLATE


def lisbon_places(db: Session) -> None:
    """the template's places, as the database knows them."""
    db.add_all([
        OsmPlace(source_ref="node/1", name="Pastéis de Belém", category="cafe",
                 latitude=38.6975, longitude=-9.2033),
        OsmPlace(source_ref="node/2", name="Cervejaria Ramiro", category="restaurant",
                 latitude=38.7206, longitude=-9.1357),
    ])
    db.commit()


def new_visitor(client: TestClient) -> TestClient:
    """the same client, as a browser that has never been here."""
    client.cookies.clear()
    return client


def owners(db: Session) -> list[Owner]:
    db.expire_all()
    return list(db.scalars(select(Owner).order_by(Owner.id)))


# --- cookies -----------------------------------------------------------------


def test_a_new_visitor_gets_an_owner_and_a_cookie(
    client: TestClient, db_session: Session, template: DemoTrip
) -> None:
    response = new_visitor(client).get("/api/trips")
    assert response.status_code == 200, response.text

    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{settings.GUEST_COOKIE_NAME}=")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Secure" not in cookie  # COOKIE_SECURE is off for local http

    token = response.cookies[settings.GUEST_COOKIE_NAME]
    newest = owners(db_session)[-1]
    # only the hash is stored.
    assert newest.token_hash == hash_token(token)
    assert token not in newest.token_hash


def test_the_cookie_is_secure_in_production(
    client: TestClient, template: DemoTrip, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)

    response = new_visitor(client).get("/api/trips")

    assert "Secure" in response.headers["set-cookie"]


def test_a_returning_visitor_keeps_their_owner(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    before = len(owners(db_session))

    response = client.get("/api/trips")

    assert response.status_code == 200
    assert len(owners(db_session)) == before
    # nothing to refresh yet, so no new cookie.
    assert "set-cookie" not in response.headers


def test_an_unknown_cookie_gets_a_new_owner(
    client: TestClient, db_session: Session, template: DemoTrip
) -> None:
    before = len(owners(db_session))
    client.cookies.set(settings.GUEST_COOKIE_NAME, "made-up")

    response = client.get("/api/trips")

    assert len(owners(db_session)) == before + 1
    assert response.cookies[settings.GUEST_COOKIE_NAME] != "made-up"


def test_last_seen_is_refreshed_at_most_hourly(
    client: TestClient, db_session: Session, owner: Owner
) -> None:
    recently = datetime.now(UTC) - timedelta(minutes=10)
    owner.last_seen_at = recently
    db_session.commit()

    client.get("/api/trips")
    assert owners(db_session)[0].last_seen_at == recently

    owner = owners(db_session)[0]
    owner.last_seen_at = datetime.now(UTC) - timedelta(hours=2)
    db_session.commit()

    response = client.get("/api/trips")
    assert owners(db_session)[0].last_seen_at > recently
    # the cookie's expiry slides forward too.
    assert f"{settings.GUEST_COOKIE_NAME}={OWNER_TOKEN}" in response.headers["set-cookie"]


# --- the demo trip -----------------------------------------------------------


def test_a_new_visitor_gets_the_demo_trip_from_the_database(
    client: TestClient,
    db_session: Session,
    template: DemoTrip,
    sync_runner: RecordingSyncRunner,
) -> None:
    lisbon_places(db_session)
    record_area(db_session, "Lisboa", 38.69, -9.23, 38.80, -9.09)
    db_session.commit()

    [trip] = new_visitor(client).get("/api/trips").json()

    assert trip["name"] == "Weekend in Lisbon"
    [lisboa] = trip["destinations"]
    assert lisboa["name"] == "Lisboa"
    assert lisboa["suggested_questions"] == ["best sushi near Alfama"]
    # the area is loaded, so it's ready straight away, with no sync.
    assert lisboa["sync_state"] == "ready"
    assert sync_runner.started == []

    places = client.get(f"/api/destinations/{lisboa['id']}/places").json()
    # names, categories and pins come from osm_places; node/404 is skipped.
    assert [(p["name"], p["category"], p["must_go"], p["latitude"]) for p in places] == [
        ("Pastéis de Belém", "cafe", True, 38.6975),
        ("Cervejaria Ramiro", "restaurant", False, 38.7206),
    ]


def test_a_demo_trip_outside_loaded_areas_starts_a_sync(
    client: TestClient, template: DemoTrip, sync_runner: RecordingSyncRunner
) -> None:
    [trip] = new_visitor(client).get("/api/trips").json()

    [lisboa] = trip["destinations"]
    assert lisboa["sync_state"] == "pending"
    assert sync_runner.started == [lisboa["id"]]


def test_each_visitor_gets_their_own_copy(
    client: TestClient, template: DemoTrip
) -> None:
    [first] = new_visitor(client).get("/api/trips").json()
    [second] = new_visitor(client).get("/api/trips").json()

    assert first["id"] != second["id"]
    assert first["destinations"][0]["id"] != second["destinations"][0]["id"]


def test_the_real_demo_trip_file_is_valid() -> None:
    template = demo_template()

    assert template.destinations
    for destination in template.destinations:
        assert destination.north - destination.south <= MAX_DESTINATION_SPAN_DEGREES
        assert destination.east - destination.west <= MAX_DESTINATION_SPAN_DEGREES
        assert destination.suggested_questions
        assert destination.places


# --- ownership ---------------------------------------------------------------


@pytest.fixture
def someone_else(db_session: Session) -> tuple[Destination, Place]:
    """another guest's venice, with one saved place."""
    other = make_owner(db_session, "someone-else")
    destination = add_venice(db_session, other)
    place = Place(destination_id=destination.id, name="Their Bar", category="cafe")
    db_session.add(place)
    db_session.commit()
    return destination, place


BOX = {"south": 45.43, "west": 12.32, "north": 45.44, "east": 12.34}
NEW_DESTINATION = {
    "name": "Rome", "latitude": 41.9, "longitude": 12.5,
    "south": 41.8, "west": 12.4, "north": 42.0, "east": 12.6,
    "osm_ref": "relation/41485",
}

#: (method, url, body) for every endpoint that reads or changes owned data.
OWNED_ENDPOINTS = [
    ("GET", "/api/destinations/{d}", None),
    ("DELETE", "/api/destinations/{d}", None),
    ("POST", "/api/destinations/{d}/sync", None),
    ("GET", "/api/destinations/{d}/places", None),
    ("POST", "/api/destinations/{d}/places", {"source_ref": "node/1"}),
    ("DELETE", "/api/destinations/{d}/places/{p}", None),
    ("GET", "/api/destinations/{d}/nearby?" + "&".join(f"{k}={v}" for k, v in BOX.items()), None),
    ("GET", "/api/destinations/{d}/search?q=bar", None),
    ("POST", "/api/destinations/{d}/ask", {"question": "pizza"}),
    ("POST", "/api/trips/{t}/destinations", NEW_DESTINATION),
    ("GET", "/api/trips/{t}", None),
    ("PATCH", "/api/trips/{t}", {"name": "Mine now"}),
    ("DELETE", "/api/trips/{t}", None),
]


@pytest.mark.parametrize(
    ("method", "url", "body"),
    OWNED_ENDPOINTS,
    ids=[f"{method} {url.split('?')[0]}" for method, url, _ in OWNED_ENDPOINTS],
)
def test_another_owners_data_is_a_404(
    client: TestClient,
    db_session: Session,
    someone_else: tuple[Destination, Place],
    sync_runner: RecordingSyncRunner,
    method: str,
    url: str,
    body: dict | None,
) -> None:
    destination, place = someone_else
    path = url.format(d=destination.id, p=place.id, t=destination.trip_id)

    response = client.request(method, path, json=body)

    assert response.status_code == 404, response.text
    # nothing of theirs changed.
    db_session.expire_all()
    assert db_session.get(Destination, destination.id) is not None
    assert db_session.get(Place, place.id) is not None
    assert db_session.get(Trip, destination.trip_id).name == "Italy"
    assert db_session.scalar(
        select(func.count()).select_from(Destination)
        .where(Destination.trip_id == destination.trip_id)
    ) == 1
    assert sync_runner.started == []


def test_the_trip_list_shows_only_your_trips(
    client: TestClient, venice: Destination, someone_else: tuple[Destination, Place]
) -> None:
    trips = client.get("/api/trips").json()

    assert [trip["id"] for trip in trips] == [venice.trip_id]


def test_your_own_data_still_works(
    client: TestClient, venice: Destination, db_session: Session
) -> None:
    """the same requests succeed on the caller's own destination."""
    assert client.get(f"/api/destinations/{venice.id}").status_code == 200
    add_osm_place(db_session, "node/1", "Bar all'Arco")
    created = client.post(
        f"/api/destinations/{venice.id}/places", json={"source_ref": "node/1"}
    )
    assert created.status_code == 201


# --- cleanup -----------------------------------------------------------------


def test_cleanup_deletes_idle_guests_with_everything_they_own(
    db_session: Session,
) -> None:
    now = datetime.now(UTC)
    idle = make_owner(db_session, "idle")
    idle.last_seen_at = now - timedelta(days=settings.GUEST_INACTIVE_DAYS + 1)
    active = make_owner(db_session, "active")
    active.last_seen_at = now - timedelta(days=settings.GUEST_INACTIVE_DAYS - 1)
    local = Owner(token_hash=None, last_seen_at=now - timedelta(days=365))
    db_session.add(local)
    idle_venice_id = add_venice(db_session, idle).id
    db_session.add(Place(destination_id=idle_venice_id, name="Gone", category="cafe"))
    db_session.commit()
    idle_id = idle.id

    assert cleanup(db_session, now=now) == 1

    assert {o.token_hash for o in owners(db_session)} >= {hash_token("active"), None}
    assert db_session.get(Owner, idle_id) is None
    # the database cascades: trips, destinations and places go too.
    assert db_session.get(Destination, idle_venice_id) is None
    assert db_session.scalar(select(func.count()).select_from(Place)) == 0


def test_claim_local_moves_old_trips_to_the_newest_guest(db_session: Session) -> None:
    local = Owner(token_hash=None)
    db_session.add(local)
    db_session.commit()
    old = add_venice(db_session, local)
    earlier = make_owner(db_session, "earlier")
    earlier.last_seen_at = datetime.now(UTC) - timedelta(days=1)
    me = make_owner(db_session, "me")
    db_session.commit()

    assert claim_local(db_session) == (me.id, 1)

    db_session.expire_all()
    assert db_session.get(Trip, old.trip_id).owner_id == me.id


def test_claim_local_with_nobody_to_claim(db_session: Session) -> None:
    assert claim_local(db_session) is None


# --- seeding -----------------------------------------------------------------


def lisbon_match() -> GeocodeResult:
    return GeocodeResult(
        display_name="Lisboa, Portugal", name="Lisboa",
        latitude=38.71, longitude=-9.14,
        south=38.69, west=-9.23, north=38.80, east=-9.09,
        osm_ref="relation/5400890",
    )


def test_seeding_a_city_loads_its_places_and_records_the_area(
    db_session: Session, fake_overpass: FakeOverpass
) -> None:
    geocoder = FakeGeocoder()
    geocoder.results = [lisbon_match()]
    fake_overpass.elements = [
        {"type": "node", "id": 9, "lat": 38.72, "lon": -9.14,
         "tags": {"name": "Tasca", "amenity": "restaurant"}},
    ]

    result = seed_city(db_session, "Lisbon", geocoder, fake_overpass)

    assert result.outcome == "loaded"
    assert fake_overpass.boxes == [(38.69, -9.23, 38.80, -9.09)]
    assert db_session.scalar(select(OsmPlace.name)) == "Tasca"
    assert db_session.scalar(select(OsmArea.label)) == "Lisboa"


def test_seeding_skips_an_area_already_loaded(
    db_session: Session, fake_overpass: FakeOverpass
) -> None:
    record_area(db_session, "Lisboa", 38.6, -9.3, 38.9, -9.0)
    db_session.commit()
    geocoder = FakeGeocoder()
    geocoder.results = [lisbon_match()]

    result = seed_city(db_session, "Lisbon", geocoder, fake_overpass)

    assert result.outcome == "skipped"
    assert fake_overpass.boxes == []


def test_seeding_reports_failures_and_pauses_between_cities(
    db_session: Session, fake_overpass: FakeOverpass
) -> None:
    geocoder = FakeGeocoder()
    geocoder.error = GeocodeError("Could not reach the place lookup service.")
    pauses: list[float] = []

    results = seed(
        ["Lisbon", "Rome"],
        session_factory=lambda: db_session,
        geocoder=geocoder,
        overpass=fake_overpass,
        pause=pauses.append,
    )

    assert [r.outcome for r in results] == ["failed", "failed"]
    # nominatim allows one request a second.
    assert pauses == [1.0]
