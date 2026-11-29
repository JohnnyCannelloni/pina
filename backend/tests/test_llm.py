"""the model layer: the logged call, the openai provider, schema and settings.

the openai sdk client is replaced with a fake, so nothing leaves the machine.
"""

from types import SimpleNamespace

import httpx
import openai
import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app import llm as llm_module
from app.config import Settings
from app.llm import (
    LlmError,
    LlmTimeout,
    OllamaProvider,
    OpenAIProvider,
    Usage,
    extract_intent,
    intent_schema,
)
from app.models import Category, LlmCall
from app.schemas import Feature, SearchIntent
from tests.conftest import FakeLlm

ANSWER = (
    '{"category": "restaurant", "cuisines": ["italian"], '
    '"features": ["outdoor_seating"], "name_words": ["Trattoria"], '
    '"area": "Alfama"}'
)


def calls(db: Session) -> list[LlmCall]:
    return db.query(LlmCall).order_by(LlmCall.id).all()


# --- the logged call ---------------------------------------------------------


def test_a_successful_call_is_cleaned_and_logged(db_session: Session) -> None:
    fake = FakeLlm()
    # "thai" isn't offered here and "Trattoria" needs lower-casing.
    fake.intent = SearchIntent(cuisines=["italian", "thai"], name_words=["Trattoria"])

    intent = extract_intent(db_session, fake, "pasta", "Lisbon", ["italian"])

    assert intent.cuisines == ["italian"]
    assert intent.name_words == ["trattoria"]
    [row] = calls(db_session)
    assert (row.provider, row.model, row.operation, row.outcome) == (
        "fake", "fake-1", "extract_intent", "success",
    )
    assert (row.input_tokens, row.output_tokens) == (100, 20)
    assert row.latency_ms >= 0


@pytest.mark.parametrize(
    ("error", "outcome", "tokens"),
    [
        (LlmTimeout("too slow"), "timeout", (None, None)),
        # an unusable answer was still paid for.
        (LlmError("bad json", Usage(90, 40)), "error", (90, 40)),
    ],
)
def test_a_failed_call_is_logged_and_raised(
    db_session: Session, error: LlmError, outcome: str, tokens: tuple,
) -> None:
    fake = FakeLlm()
    fake.error = error

    with pytest.raises(type(error)):
        extract_intent(db_session, fake, "pasta", "Lisbon", [])

    [row] = calls(db_session)
    assert row.outcome == outcome
    assert (row.input_tokens, row.output_tokens) == tokens


def test_an_unexpected_exception_becomes_an_llm_error(db_session: Session) -> None:
    fake = FakeLlm()
    fake.error = KeyError("a bug")

    with pytest.raises(LlmError):
        extract_intent(db_session, fake, "pasta", "Lisbon", [])

    assert calls(db_session)[0].outcome == "error"


# --- the schema --------------------------------------------------------------


def test_the_schema_is_strict_and_uses_this_destinations_cuisines() -> None:
    schema = intent_schema(["italian", "seafood"])

    # openai's strict mode: every field required, nothing extra.
    assert set(schema["required"]) == set(schema["properties"])  # type: ignore[arg-type]
    assert schema["additionalProperties"] is False
    props = schema["properties"]
    assert props["cuisines"]["items"]["enum"] == ["italian", "seafood"]  # type: ignore[index]
    assert props["category"]["enum"] == ["restaurant", "cafe", "sight", None]  # type: ignore[index]
    assert props["features"]["items"]["enum"] == [str(f) for f in Feature]  # type: ignore[index]


# --- the openai provider -----------------------------------------------------


class FakeOpenAI:
    """stands in for openai.OpenAI: records the request, returns `response`."""

    def __init__(self) -> None:
        self.sent: dict = {}
        self.response: object = openai_response(ANSWER)
        self.error: Exception | None = None
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: object) -> object:
        self.sent = kwargs
        if self.error is not None:
            raise self.error
        return self.response


def openai_response(
    text: str, status: str = "completed", part_type: str = "output_text"
) -> SimpleNamespace:
    part = (
        SimpleNamespace(type="refusal", refusal="no")
        if part_type == "refusal"
        else SimpleNamespace(type="output_text", text=text)
    )
    return SimpleNamespace(
        status=status,
        output=[SimpleNamespace(type="message", content=[part])],
        output_text=text if part_type == "output_text" else "",
        usage=SimpleNamespace(input_tokens=812, output_tokens=64),
    )


@pytest.fixture
def fake_openai() -> FakeOpenAI:
    return FakeOpenAI()


def provider(fake: FakeOpenAI) -> OpenAIProvider:
    return OpenAIProvider(
        model="gpt-6-luna", api_key="sk-test-secret", timeout=15,
        reasoning_effort="low", client=fake,
    )


def test_openai_sends_a_strict_schema_and_reads_the_answer(
    fake_openai: FakeOpenAI,
) -> None:
    reply = provider(fake_openai).extract_intent(
        "terrace italian in Alfama", "Lisbon", ["italian"],
        previous=SearchIntent(area="Baixa"),
    )

    assert reply.intent == SearchIntent(
        category=Category.RESTAURANT, cuisines=["italian"],
        features=[Feature.OUTDOOR_SEATING], name_words=["Trattoria"], area="Alfama",
    )
    assert reply.usage == Usage(input_tokens=812, output_tokens=64)

    sent = fake_openai.sent
    assert sent["model"] == "gpt-6-luna"
    assert sent["input"] == "terrace italian in Alfama"
    assert "Allowed cuisines: italian" in sent["instructions"]
    assert '"area":"Baixa"' in sent["instructions"]
    assert sent["reasoning"] == {"effort": "low"}
    assert sent["store"] is False
    assert "temperature" not in sent
    fmt = sent["text"]["format"]
    assert (fmt["type"], fmt["name"], fmt["strict"]) == (
        "json_schema", "search_intent", True,
    )
    assert fmt["schema"]["properties"]["cuisines"]["items"]["enum"] == ["italian"]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (openai_response("", status="incomplete"), "incomplete"),
        (openai_response("", part_type="refusal"), "declined"),
        (openai_response("not json"), "didn't fit"),
        (openai_response('{"category": "bar"}'), "didn't fit"),
    ],
    ids=["incomplete", "refusal", "not json", "off schema"],
)
def test_openai_unusable_answers_are_errors_with_their_tokens(
    fake_openai: FakeOpenAI, response: object, message: str,
) -> None:
    fake_openai.response = response

    with pytest.raises(LlmError, match=message) as caught:
        provider(fake_openai).extract_intent("x", "Lisbon", [])

    assert caught.value.usage == Usage(input_tokens=812, output_tokens=64)


REQUEST = httpx.Request("POST", "https://api.openai.test/v1/responses")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (openai.APITimeoutError(request=REQUEST), LlmTimeout),
        (openai.APIConnectionError(request=REQUEST), LlmError),
        (
            openai.RateLimitError(
                "slow down", response=httpx.Response(429, request=REQUEST), body=None
            ),
            LlmError,
        ),
    ],
    ids=["timeout", "connection", "rate limit"],
)
def test_openai_failures_are_llm_errors(
    fake_openai: FakeOpenAI, error: Exception, expected: type,
) -> None:
    fake_openai.error = error

    with pytest.raises(expected):
        provider(fake_openai).extract_intent("x", "Lisbon", [])


def test_a_rejected_key_never_appears_in_the_error(fake_openai: FakeOpenAI) -> None:
    fake_openai.error = openai.AuthenticationError(
        "Incorrect API key provided: sk-test-secret",
        response=httpx.Response(401, request=REQUEST),
        body=None,
    )

    with pytest.raises(LlmError) as caught:
        provider(fake_openai).extract_intent("x", "Lisbon", [])

    assert "LLM_API_KEY" in str(caught.value)
    assert "sk-test" not in str(caught.value)


def test_the_real_client_gets_the_timeout_and_no_retries() -> None:
    real = OpenAIProvider(
        model="gpt-6-luna", api_key="sk-test", timeout=15, reasoning_effort="low",
    )
    assert real.client.max_retries == 0
    assert real.client.timeout == 15


# --- settings ----------------------------------------------------------------


def make_settings(**values: object) -> Settings:
    # _env_file=None: ignore backend/.env, use only what the test passes.
    return Settings(_env_file=None, DATABASE_URL="postgresql://test", **values)  # type: ignore[call-arg]


def test_a_hosted_provider_without_a_key_refuses_to_start() -> None:
    with pytest.raises(ValidationError, match="LLM_API_KEY"):
        make_settings(LLM_PROVIDER="openai", LLM_MODEL="gpt-6-luna")


def test_the_key_is_hidden_when_settings_are_printed() -> None:
    settings = make_settings(LLM_PROVIDER="openai", LLM_API_KEY="sk-test-secret")

    assert "sk-test-secret" not in repr(settings)
    assert settings.LLM_API_KEY is not None
    assert settings.LLM_API_KEY.get_secret_value() == "sk-test-secret"


def test_the_provider_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    build = llm_module._provider.__wrapped__  # skip the cache

    monkeypatch.setattr(llm_module, "settings", make_settings())
    assert isinstance(build(), OllamaProvider)

    monkeypatch.setattr(
        llm_module,
        "settings",
        make_settings(
            LLM_PROVIDER="openai", LLM_MODEL="gpt-6-luna", LLM_API_KEY="sk-test",
        ),
    )
    chosen = build()
    assert isinstance(chosen, OpenAIProvider)
    assert (chosen.name, chosen.model) == ("openai", "gpt-6-luna")

