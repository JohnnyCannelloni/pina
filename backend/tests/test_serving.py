"""production serving: the built frontend at /, and the deploy-time settings."""

from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import Settings, settings
from app.limits import client_ip
from app.main import mount_frontend


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    """a tiny stand-in for frontend/dist."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html><title>Pina</title>")
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log('pina')")
    return tmp_path


@pytest.fixture
def site(dist: Path) -> TestClient:
    """an app laid out like app.main: the api and /health, then the frontend."""
    api = APIRouter(prefix="/api")

    @api.get("/trips")
    def trips() -> list[str]:
        return []

    app = FastAPI()
    app.include_router(api)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    assert mount_frontend(app, dist)
    return TestClient(app)


def test_the_page_is_served_at_the_root_and_always_rechecked(site: TestClient) -> None:
    response = site.get("/")

    assert response.status_code == 200
    assert "<title>Pina</title>" in response.text
    assert response.headers["cache-control"] == "no-cache"


def test_hashed_assets_are_cached_for_a_year(site: TestClient) -> None:
    response = site.get("/assets/index-abc123.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_the_api_and_health_still_win(site: TestClient) -> None:
    assert site.get("/api/trips").json() == []
    assert site.get("/health").json() == {"status": "ok"}
    # an unknown api path is still a json 404, not the page.
    response = site.get("/api/nope")
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("path", ["/trips/5", "/trips/5/destinations/7"])
def test_app_routes_get_the_page(site: TestClient, path: str) -> None:
    """a reload or a shared link on a page of the app still loads it."""
    response = site.get(path)

    assert response.status_code == 200
    assert "<title>Pina</title>" in response.text
    assert response.headers["cache-control"] == "no-cache"


def test_a_missing_file_is_still_a_404(site: TestClient) -> None:
    assert site.get("/assets/missing-abc.js").status_code == 404
    assert site.get("/api/trips/5/nope").status_code == 404


def test_nothing_is_mounted_without_a_build(tmp_path: Path) -> None:
    app = FastAPI()

    assert not mount_frontend(app, tmp_path / "missing")
    assert TestClient(app).get("/").status_code == 404


# --- settings ----------------------------------------------------------------


def make_settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # what hosts like railway hand out.
        ("postgres://u:p@db.internal:5432/railway", "postgresql+psycopg://u:p@db.internal:5432/railway"),
        ("postgresql://u:p@db:5432/pina", "postgresql+psycopg://u:p@db:5432/pina"),
        # already naming the driver: left alone.
        ("postgresql+psycopg://u:p@db:5432/pina", "postgresql+psycopg://u:p@db:5432/pina"),
    ],
)
def test_database_urls_use_the_psycopg_driver(given: str, expected: str) -> None:
    assert make_settings(DATABASE_URL=given).DATABASE_URL == expected


def test_cors_origins_are_comma_separated() -> None:
    configured = make_settings(
        DATABASE_URL="postgresql://x", CORS_ORIGINS=" https://a.example , https://b.example,"
    )
    assert configured.cors_origins == ["https://a.example", "https://b.example"]
    assert make_settings(DATABASE_URL="postgresql://x", CORS_ORIGINS="").cors_origins == []


def request_from(address: str, headers: dict[str, str]) -> Request:
    return Request({
        "type": "http",
        "client": (address, 1234),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    })


def test_the_client_ip_comes_from_the_proxy_header_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = request_from("10.0.0.1", {"CF-Connecting-IP": "203.0.113.7"})

    # by default, the connection's address.
    assert client_ip(request) == "10.0.0.1"

    monkeypatch.setattr(settings, "CLIENT_IP_HEADER", "CF-Connecting-IP")
    assert client_ip(request) == "203.0.113.7"
    # header missing: back to the connection's address.
    assert client_ip(request_from("10.0.0.1", {})) == "10.0.0.1"
