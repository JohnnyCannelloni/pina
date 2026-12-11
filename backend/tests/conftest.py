"""test fixtures.

integration tests against a real postgres (pina_test), with the schema built by
the real migrations and requests going through fastapi's TestClient. each test
runs in a transaction that is rolled back. the geocoder, sync runner and
overpass client are faked, and so is the model, so nothing leaves the machine.
"""

from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import main as main_module
from app.config import settings
from app.db import get_db
from app.geocode import GeocodeError, GeocodeResult, get_geocoder
from app.guests import hash_token
from app.llm import Candidate, IntentReply, Pick, RankReply, Usage, get_llm
from app.main import app
from app.models import Destination, OsmPlace, Owner, Trip
from app.schemas import SearchIntent
from app.sync import get_sync_runner

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def engine() -> Generator[Engine, None, None]:
    """migrate the test database once per run and return an engine."""
    alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    # env.py reads this, so the suite never migrates the real database.
    alembic_cfg.set_main_option("sqlalchemy.url", settings.TEST_DATABASE_URL)

    # rebuild from scratch each run; also exercises downgrade().
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")

    test_engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def db_connection(engine: Engine) -> Generator[Connection, None, None]:
    """one connection per test, inside a transaction that's always rolled back.

    shared by the request session and the session a background sync opens.
    """
    connection = engine.connect()
    transaction = connection.begin()
    try:
        yield connection
    finally:
        transaction.rollback()
        connection.close()


def _session_factory(connection: Connection) -> sessionmaker[Session]:
    """sessions on the test connection whose commits become savepoints.

    the code under test really commits, and the outer rollback still undoes it.
    """
    return sessionmaker(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        autoflush=False,
    )


@pytest.fixture
def db_session(db_connection: Connection) -> Generator[Session, None, None]:
    """the session request handlers get through the get_db override."""
    session = _session_factory(db_connection)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sync_session_factory(db_connection: Connection) -> sessionmaker[Session]:
    """a session factory for sync_destination, bound to the test connection."""
    return _session_factory(db_connection)


#: the cookie token of the test client's guest.
OWNER_TOKEN = "test-owner-token"

# map centre, roughly the rialto, and the area around it.
VENICE_LATITUDE = 45.4408
VENICE_LONGITUDE = 12.3155
VENICE_HALF_SPAN = 0.06


def make_owner(db: Session, token: str) -> Owner:
    """a guest owner whose cookie is `token`."""
    owner = Owner(token_hash=hash_token(token))
    db.add(owner)
    db.commit()
    return owner


def add_venice(db: Session, owner: Owner) -> Destination:
    """italy -> venice for this owner, not yet synced."""
    trip = Trip(owner_id=owner.id, name="Italy")
    db.add(trip)
    # by id, not trip.destinations, so the session holds no stale collection.
    db.flush()
    destination = Destination(
        trip_id=trip.id,
        name="Venice",
        latitude=VENICE_LATITUDE,
        longitude=VENICE_LONGITUDE,
        south=VENICE_LATITUDE - VENICE_HALF_SPAN,
        north=VENICE_LATITUDE + VENICE_HALF_SPAN,
        west=VENICE_LONGITUDE - VENICE_HALF_SPAN,
        east=VENICE_LONGITUDE + VENICE_HALF_SPAN,
    )
    db.add(destination)
    db.commit()
    return destination


def add_osm_place(
    db: Session,
    source_ref: str,
    name: str,
    category: str = "cafe",
    latitude: float = VENICE_LATITUDE,
    longitude: float = VENICE_LONGITUDE,
    tags: dict | None = None,
) -> OsmPlace:
    """one place in the shared map data, as a sync would store it. only these
    can be saved. defaults to the middle of venice."""
    place = OsmPlace(
        source_ref=source_ref,
        name=name,
        category=category,
        latitude=latitude,
        longitude=longitude,
        tags=tags,
    )
    db.add(place)
    db.commit()
    return place


@pytest.fixture
def owner(db_session: Session) -> Owner:
    """the guest the test client is logged in as (see `client`)."""
    return make_owner(db_session, OWNER_TOKEN)


@pytest.fixture
def venice(db_session: Session, owner: Owner) -> Destination:
    """the test guest's trip: italy -> venice."""
    return add_venice(db_session, owner)


class FakeGeocoder:
    """stands in for NominatimClient. fakes only the network."""

    def __init__(self) -> None:
        self.results: list[GeocodeResult] = []
        self.error: GeocodeError | None = None
        self.queries: list[str] = []
        self.viewboxes: list[tuple[float, float, float, float] | None] = []

    def search(
        self,
        query: str,
        viewbox: tuple[float, float, float, float] | None = None,
        limit: int = 5,
    ) -> list[GeocodeResult]:
        self.queries.append(query)
        self.viewboxes.append(viewbox)
        if self.error is not None:
            raise self.error
        return self.results


@pytest.fixture
def fake_geocoder() -> Generator[FakeGeocoder, None, None]:
    """replace the nominatim client for one test."""
    fake = FakeGeocoder()
    app.dependency_overrides[get_geocoder] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_geocoder, None)


class FakeLlm:
    """stands in for a model provider. returns `intent`, or raises `error`."""

    name = "fake"
    model = "fake-1"

    def __init__(self) -> None:
        self.intent = SearchIntent()
        self.error: Exception | None = None
        self.calls: list[tuple[str, str, list[str]]] = []
        self.previous: list[SearchIntent | None] = []
        #: rank_places: (id, reason) pairs to answer with, or None for the
        #: first three candidates; and an error to raise instead.
        self.picks: list[tuple[str, str]] | None = None
        self.note: str | None = None
        self.rank_error: Exception | None = None
        self.rank_calls: list[list[Candidate]] = []

    def extract_intent(
        self,
        question: str,
        city: str,
        cuisines: list[str],
        previous: SearchIntent | None = None,
    ) -> IntentReply:
        self.calls.append((question, city, cuisines))
        self.previous.append(previous)
        if self.error is not None:
            raise self.error
        return IntentReply(self.intent, Usage(input_tokens=100, output_tokens=20))

    def rank_places(
        self,
        question: str,
        city: str,
        candidates: list[Candidate],
        previous: SearchIntent | None = None,
    ) -> RankReply:
        """picks `picks` if set, else the first three candidates in order."""
        self.rank_calls.append(candidates)
        if self.rank_error is not None:
            raise self.rank_error
        picks = (
            [Pick(id_, reason) for id_, reason in self.picks]
            if self.picks is not None
            else [Pick(c.id, f"{c.name} fits.") for c in candidates[:3]]
        )
        return RankReply(picks, self.note, Usage(input_tokens=500, output_tokens=60))


@pytest.fixture
def fake_llm() -> Generator[FakeLlm, None, None]:
    """replace the model provider for one test."""
    fake = FakeLlm()
    app.dependency_overrides[get_llm] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_llm, None)


class FakeOverpass:
    """stands in for OverpassClient. returns `elements`, or raises `error`.

    `on_fetch` runs before returning, so a test can change the database
    mid-sync (e.g. delete the destination being synced).
    """

    def __init__(self) -> None:
        self.elements: list[dict] = []
        self.error: Exception | None = None
        self.boxes: list[tuple[float, float, float, float]] = []
        self.on_fetch: Callable[[], None] | None = None

    def fetch(
        self, south: float, west: float, north: float, east: float
    ) -> list[dict]:
        self.boxes.append((south, west, north, east))
        if self.on_fetch is not None:
            self.on_fetch()
        if self.error is not None:
            raise self.error
        return self.elements


@pytest.fixture
def fake_overpass() -> FakeOverpass:
    """a fresh fake overpass client; pass it to sync_destination."""
    return FakeOverpass()


class RecordingSyncRunner:
    """records that a sync was scheduled, without running it.

    the sync itself is tested in test_sync.py.
    """

    def __init__(self) -> None:
        self.started: list[int] = []

    def __call__(self, destination_id: int) -> None:
        self.started.append(destination_id)


@pytest.fixture(autouse=True)
def no_real_sync() -> Generator[None, None, None]:
    """no request in any test may start a real sync (overpass, the dev db).

    a new guest's demo trip schedules one if its area isn't loaded; tests
    that want to see what was scheduled use `sync_runner` instead.
    """
    app.dependency_overrides[get_sync_runner] = lambda: RecordingSyncRunner()
    yield
    app.dependency_overrides.pop(get_sync_runner, None)


@pytest.fixture
def sync_runner() -> Generator[RecordingSyncRunner, None, None]:
    runner = RecordingSyncRunner()
    app.dependency_overrides[get_sync_runner] = lambda: runner
    yield runner
    app.dependency_overrides.pop(get_sync_runner, None)


@pytest.fixture
def client(
    db_session: Session,
    db_connection: Connection,
    owner: Owner,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[TestClient, None, None]:
    """a TestClient wired to the rolled-back session, as the `owner` guest.

    `client.cookies.clear()` makes it a brand-new visitor.
    """

    def override_get_db() -> Generator[Session, None, None]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    # the startup hook (stuck syncs, guest cleanup) uses the test database too.
    monkeypatch.setattr(main_module, "SessionLocal", _session_factory(db_connection))
    with TestClient(app) as test_client:
        test_client.cookies.set(settings.GUEST_COOKIE_NAME, OWNER_TOKEN)
        yield test_client
    app.dependency_overrides.pop(get_db, None)
