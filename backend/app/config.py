"""settings, read once from the environment and backend/.env."""

from pathlib import Path
from typing import Literal, Self

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # absolute, so it's found no matter which directory you run from.
        env_file=BACKEND_DIR / ".env",
        extra="ignore",
    )

    # required: fail at startup rather than on the first query.
    DATABASE_URL: str

    # used by tests/conftest.py only.
    TEST_DATABASE_URL: str = (
        "postgresql+psycopg://pina:pina@localhost:5432/pina_test"
    )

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

    #: overpass and nominatim both ask clients to identify themselves.
    USER_AGENT: str = "Pina/0.1 (single-user travel planner; local development)"

    #: any overpass api instance. the public one asks for fair use: a query
    #: per destination is fine, bulk scraping isn't.
    OVERPASS_URL: str = "https://overpass-api.de/api/interpreter"
    #: server-side query timeout; the http timeout is a little longer.
    OVERPASS_TIMEOUT_SECONDS: int = 90

    # --- geocoding ---
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org/search"
    NOMINATIM_TIMEOUT_SECONDS: float = 15.0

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

    OLLAMA_URL: str = "http://localhost:11434"
    #: how long ollama keeps the model in memory between questions.
    OLLAMA_KEEP_ALIVE: str = "30m"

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
