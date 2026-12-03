"""settings, read once from the environment and backend/.env."""

from pathlib import Path
from typing import Literal, Self

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # absolute, so it's found no matter which directory you run from.
        env_file=BACKEND_DIR / ".env",
        extra="ignore",
    )

    # required: fail at startup rather than on the first query. hosts like
    # railway give "postgres://..." or "postgresql://..."; see _psycopg_url.
    DATABASE_URL: str

    # used by tests/conftest.py only.
    TEST_DATABASE_URL: str = (
        "postgresql+psycopg://pina:pina@localhost:5432/pina_test"
    )

    # --- serving ---

    #: the built frontend (npm run build). served at / when it exists, so the
    #: app and the api share one origin in production.
    FRONTEND_DIST_DIR: Path = BACKEND_DIR.parent / "frontend" / "dist"
    #: comma-separated origins allowed to call the api from a browser. only
    #: needed when the frontend runs elsewhere, like vite's dev server.
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"
    #: a header holding the visitor's real ip, set by a proxy in front of the
    #: app, e.g. "CF-Connecting-IP" behind cloudflare. empty: the connection's
    #: address (which uvicorn --proxy-headers takes from x-forwarded-for).
    CLIENT_IP_HEADER: str = ""
    #: the app's own log messages (new guests, cache hits, syncs).
    LOG_LEVEL: str = "INFO"

    # --- trips ---

    #: a guest can't create more trips than this.
    MAX_TRIPS_PER_OWNER: int = 20

    # --- guests (see app/guests.py) ---

    #: the cookie that identifies a guest. it holds a random token.
    GUEST_COOKIE_NAME: str = "pina_guest"
    #: send the cookie over https only. true in production, false for local http.
    COOKIE_SECURE: bool = False
    #: guests unseen for this long are deleted with all their trips.
    GUEST_INACTIVE_DAYS: int = 14
    #: how often a guest's last_seen_at (and cookie expiry) is refreshed.
    GUEST_TOUCH_INTERVAL_MINUTES: int = 60

    # --- place data (overpass api) ---

    #: overpass and nominatim both ask clients to identify themselves. in
    #: production, include the site's url, e.g. "Pina/1.0 (+https://example.com)".
    USER_AGENT: str = "Pina/0.1 (travel planner; local development)"

    #: any overpass api instance. the public one asks for fair use: a query
    #: per destination is fine, bulk scraping isn't.
    OVERPASS_URL: str = "https://overpass-api.de/api/interpreter"
    #: server-side query timeout; the http timeout is a little longer.
    OVERPASS_TIMEOUT_SECONDS: int = 90

    # --- geocoding ---
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org/search"
    NOMINATIM_TIMEOUT_SECONDS: float = 15.0
    #: the public server allows one request a second; calls queue for their turn.
    NOMINATIM_MIN_INTERVAL_SECONDS: float = 1.0

    # --- ask pina (see app/llm.py) ---

    #: which model provider ask pina uses: "ollama" (local) or "openai".
    LLM_PROVIDER: Literal["ollama", "openai"] = "ollama"
    #: the provider's model name, e.g. "qwen3:8b" or "gpt-6-luna".
    LLM_MODEL: str = "qwen3:8b"
    #: hosted providers only. never logged or sent to the frontend.
    LLM_API_KEY: SecretStr | None = None
    #: per model call. past this, ask pina answers in simple search mode.
    LLM_TIMEOUT_SECONDS: float = 15.0
    #: openai reasoning effort: "none", "low", "medium", "high", ...
    LLM_REASONING_EFFORT: str = "low"

    # --- cost: the daily model budget and the answer cache ---

    #: the model's price in usd per million tokens (gpt-6-luna's by default).
    LLM_INPUT_USD_PER_MTOK: float = 0.10
    LLM_OUTPUT_USD_PER_MTOK: float = 0.50
    #: estimated spend per utc day, from llm_calls. above it, ask pina answers
    #: in simple search mode until midnight utc.
    LLM_DAILY_BUDGET_USD: float = 1.0
    #: how long a first question's understanding, and a ranking, are reused.
    ANSWER_CACHE_TTL_HOURS: int = 24

    # --- ranking (see app/ask.py and app/llm.py) ---

    #: places fetched before pre-ranking, and how many of them the model sees.
    RANK_POOL: int = 40
    RANK_CANDIDATES: int = 20
    #: picks the model is asked for, and the most the server keeps.
    RANK_MIN_PICKS: int = 5
    RANK_MAX_PICKS: int = 8
    #: longer reasons are cut, with an ellipsis.
    RANK_MAX_REASON_CHARS: int = 220

    # --- rate limits (see app/limits.py) ---

    #: /ask, per guest and per ip.
    ASK_PER_MINUTE: int = 10
    ASK_PER_DAY: int = 100
    #: adding a destination (each can mean an overpass query).
    DESTINATIONS_PER_OWNER_PER_DAY: int = 3
    DESTINATIONS_PER_DAY: int = 20
    #: new guests (each gets a demo trip) per ip.
    NEW_GUESTS_PER_IP_PER_DAY: int = 50
    #: /geocode calls the public nominatim server.
    GEOCODE_PER_IP_PER_HOUR: int = 30

    OLLAMA_URL: str = "http://localhost:11434"
    #: how long ollama keeps the model in memory between questions.
    OLLAMA_KEEP_ALIVE: str = "30m"

    @field_validator("DATABASE_URL", "TEST_DATABASE_URL")
    @classmethod
    def _psycopg_url(cls, url: str) -> str:
        """"postgres://..." -> "postgresql+psycopg://...", the psycopg 3
        driver this app installs. a url naming a driver is left alone."""
        for scheme in ("postgres://", "postgresql://"):
            if url.startswith(scheme):
                return "postgresql+psycopg://" + url.removeprefix(scheme)
        return url

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @model_validator(mode="after")
    def hosted_provider_has_a_key(self) -> Self:
        """fail at startup rather than quietly answering in fallback mode."""
        if self.LLM_PROVIDER != "ollama" and not (
            self.LLM_API_KEY and self.LLM_API_KEY.get_secret_value()
        ):
            raise ValueError(
                f"LLM_PROVIDER={self.LLM_PROVIDER} needs LLM_API_KEY in backend/.env"
            )
        return self


settings = Settings()  # type: ignore[call-arg]  # values come from .env
