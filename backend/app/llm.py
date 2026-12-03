"""the model side of ask pina, in two steps:

1. extract_intent: the question -> a SearchIntent, which app/ask.py runs
   against osm_places.
2. rank_places: the question and the real places that search found -> the
   best few, each with a reason.

the model never names places. structured outputs (a json schema) constrain
every answer: `features` and `cuisines` can only be values the data can
answer, and a ranked id can only be one of the candidates it was shown.

this is the only file that talks to a model. each provider is one class with
the same methods; LLM_PROVIDER picks one. every call is timed and written to
llm_calls.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Any, Protocol, TypeVar

import httpx
import openai
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Category, LlmCall, LlmOutcome
from app.schemas import Feature, SearchIntent

logger = logging.getLogger(__name__)

#: words that describe every place of a category; dropped from name_words so
#: "cafe with wifi" doesn't require "cafe" in the name.
GENERIC_NAME_WORDS = frozenset(
    {
        "restaurant", "restaurante", "ristorante", "cafe", "café", "caffè",
        "coffee", "bar", "food", "place", "places", "eat", "eatery", "shop",
    }
)

MAX_NAME_WORDS = 5


#: room for the json answer plus the model's reasoning.
MAX_OUTPUT_TOKENS = 2000

#: opening hours can be long; the gist is enough to judge "open late".
MAX_HOURS_CHARS = 80


@dataclass(frozen=True)
class Usage:
    """token counts, when the provider reports them."""

    input_tokens: int | None = None
    output_tokens: int | None = None


class LlmError(RuntimeError):
    """the model call failed, or the answer was unusable. ask pina falls back."""

    def __init__(self, message: str, usage: Usage | None = None) -> None:
        super().__init__(message)
        #: tokens spent anyway, e.g. on an answer that didn't parse.
        self.usage = usage or Usage()


class LlmTimeout(LlmError):
    """no answer within LLM_TIMEOUT_SECONDS."""


@dataclass(frozen=True)
class IntentReply:
    """a provider's answer, before clean_intent."""

    intent: SearchIntent
    usage: Usage


@dataclass(frozen=True)
class Candidate:
    """a place shown to the model for ranking. only what's in osm_places."""

    #: short and per request ("p1".."p20"), mapped back to source_ref.
    id: str
    name: str
    category: str
    cuisine: list[str]
    features: list[str]
    opening_hours: str | None
    has_website: bool
    street: str | None
    #: from the centre of the search area.
    distance_m: int

    def row(self) -> dict[str, object]:
        """compact json for the prompt; empty fields left out to save tokens."""
        row: dict[str, object] = {
            "id": self.id, "name": self.name, "category": self.category,
        }
        if self.cuisine:
            row["cuisine"] = self.cuisine
        if self.features:
            row["features"] = self.features
        if self.opening_hours:
            row["hours"] = self.opening_hours[:MAX_HOURS_CHARS]
        if self.has_website:
            row["website"] = True
        if self.street:
            row["street"] = self.street
        row["distance_m"] = self.distance_m
        return row


@dataclass(frozen=True)
class Pick:
    """one ranked place: a candidate id and why it fits."""

    id: str
    reason: str


@dataclass(frozen=True)
class RankReply:
    """a provider's ranking, before the server checks the ids."""

    picks: list[Pick]
    #: e.g. when nothing fits well. None otherwise.
    note: str | None
    usage: Usage


#: what _logged returns: either kind of provider answer.
_Reply = TypeVar("_Reply", IntentReply, RankReply)


class LlmProvider(Protocol):
    """what ask pina needs from a model. one class per provider; tests use a fake."""

    #: e.g. "openai". logged with each call.
    name: str
    model: str

    def extract_intent(
        self,
        question: str,
        city: str,
        cuisines: list[str],
        previous: SearchIntent | None = None,
    ) -> IntentReply: ...

    def rank_places(
        self,
        question: str,
        city: str,
        candidates: list[Candidate],
        previous: SearchIntent | None = None,
    ) -> RankReply: ...


# --- shared by every provider ------------------------------------------------

SYSTEM_PROMPT = """\
You turn a traveller's request into a search over a map of {city}.
Fill in the JSON fields:

- category: "restaurant", "cafe" (cafés, coffee, pastries, cakes, desserts, \
ice cream, bakeries) or \
"sight" (museums, viewpoints, attractions). null if the request does not say.
- cuisines: ONLY when the request names a food or cuisine, pick the matching \
values from the allowed list. "pasta" -> "italian", "fish" -> "seafood". \
Never add a cuisine the request did not ask for: "a café" alone has no \
cuisine. Empty if none.
- features: only ones the request explicitly asks for. "terrace" or \
"outside" -> outdoor_seating. "veggie" -> vegetarian. "vegan" -> vegan \
(not vegetarian). Empty if none.
- name_words: up to 3 lowercase words likely to appear IN THE NAME of a \
matching place, in the local language too. For Italian food: "trattoria", \
"pizzeria", "osteria". For museums in Lisbon: "museu", "museum". Never \
generic words like restaurant, cafe or bar. Empty if unsure.
- area: the neighbourhood, street or landmark the request names, exactly as \
written ("Alfama", "near the Colosseum" -> "Colosseum"). null if the request \
names no area, or only names {city} itself.

Never invent places. You only describe the search."""

#: added for follow-ups. without the examples, small models tend to drop the
#: rest of the search ("only vegan ones" -> vegan anything, anywhere).
FOLLOW_UP_PROMPT = """

This message follows an earlier one. The current search is:
{previous}

If the message refines the current search, return the complete updated search and keep every field it does not change:
- "only vegan ones" -> add the vegan feature, keep the rest
- "what about Baixa?" -> change only the area
- "cafés instead" -> change only the category
- "without the terrace" -> remove that feature
If it asks for something unrelated, start a new search."""


def system_prompt(
    city: str, cuisines: list[str], previous: SearchIntent | None = None
) -> str:
    """the instructions, with this destination's cuisines and any previous search."""
    system = (
        SYSTEM_PROMPT.format(city=city)
        + "\n\nAllowed cuisines: "
        + (", ".join(cuisines) if cuisines else "(none)")
    )
    if previous is not None:
        system += FOLLOW_UP_PROMPT.format(previous=previous.model_dump_json())
    return system


def intent_schema(cuisines: list[str]) -> dict[str, object]:
    """the json schema the answer must follow, with this destination's cuisines.

    hand-written and flat (no $refs): the cuisine enum is per request, and small
    models follow flat schemas more reliably. every field is required and no
    extras are allowed, as openai's strict mode needs.
    """
    # with no cuisine data, anything goes here and clean_intent drops it.
    cuisine_items: dict[str, object] = (
        {"type": "string", "enum": cuisines} if cuisines else {"type": "string"}
    )
    return {
        "type": "object",
        "properties": {
            "category": {
                "type": ["string", "null"],
                "enum": [str(category) for category in Category] + [None],
            },
            "cuisines": {"type": "array", "items": cuisine_items},
            "features": {
                "type": "array",
                "items": {"type": "string", "enum": [str(f) for f in Feature]},
            },
            "name_words": {"type": "array", "items": {"type": "string"}},
            "area": {"type": ["string", "null"]},
        },
        "required": ["category", "cuisines", "features", "name_words", "area"],
        "additionalProperties": False,
    }


def parse_intent(content: str, usage: Usage) -> SearchIntent:
    """the model's json text -> SearchIntent, or LlmError."""
    try:
        return SearchIntent.model_validate(json.loads(content))
    except (TypeError, ValueError, ValidationError) as exc:
        # ValueError covers bad json and bad enum values.
        logger.warning("unusable model answer: %r", content[:500])
        raise LlmError("The model's answer didn't fit the schema.", usage) from exc


def clean_intent(raw: SearchIntent, city: str, cuisines: list[str]) -> SearchIntent:
    """enforce what the schema can't: real cuisines, useful name words, a real area."""
    allowed = set(cuisines)
    city_lower = city.strip().lower()

    area = (raw.area or "").strip() or None

    # area words in name_words match whatever is named after the area.
    place_words = set(f"{city_lower} {(area or '').lower()}".split())

    words: list[str] = []
    for word in raw.name_words:
        cleaned = word.strip().lower()
        if (
            3 <= len(cleaned) <= 30
            and cleaned not in GENERIC_NAME_WORDS
            and cleaned not in place_words
            and cleaned not in words
        ):
            words.append(cleaned)

    # naming the city itself isn't an area within it.
    if area is not None and area.lower() in {city_lower, f"{city_lower} city"}:
        area = None

    return SearchIntent(
        category=raw.category,
        # dedupe, keeping order.
        cuisines=list(dict.fromkeys(c for c in raw.cuisines if c in allowed)),
        features=list(dict.fromkeys(raw.features)),
        name_words=words[:MAX_NAME_WORDS],
        area=area,
    )


# --- providers -----------------------------------------------------------------


# --- ranking ----------------------------------------------------------------

RANK_PROMPT = """\
You help a traveller choose among real places in {city}. You get their \
request and a list of candidate places found on the map, as JSON.

Pick the {min_picks} to {max_picks} candidates that best fit the request, \
best first. Pick fewer if fewer fit. For each, give its id and one short \
reason (at most 25 words) for why it fits this request.

Rules:
- Use ONLY the data given for each candidate: name, category, cuisine, \
features, hours, website, street and distance_m (metres from the centre of \
the search). Never mention ratings, reviews, awards, prices, popularity or \
anything else that is not in the data. Do not invent details.
- For vague requests ("cozy", "for a date", "cheap eats", "good for kids", \
"a quick bite", "open late"), judge from the signals you have, and say which \
one you used (e.g. "outdoor seating and open until midnight").
- Closer is better when two candidates fit equally well.
- If none of the candidates really fit, still pick the closest matches and \
say so honestly in "note". Otherwise "note" is null.
- Write the reasons and the note in the language the request is written \
in (the "Request:" line). The place names, streets and cuisines may be in \
another language; do not switch to theirs. An English request gets English \
reasons."""


def rank_prompt(city: str) -> str:
    return RANK_PROMPT.format(
        city=city,
        min_picks=settings.RANK_MIN_PICKS,
        max_picks=settings.RANK_MAX_PICKS,
    )


def rank_input(
    question: str, candidates: list[Candidate], previous: SearchIntent | None = None
) -> str:
    """the user message: the request, any earlier search it refines, and one
    json row per candidate."""
    lines = [f"Request: {question}"]
    if previous is not None:
        lines.append(
            "It refines an earlier search: "
            + previous.model_dump_json(exclude_defaults=True)
        )
    lines.append("")
    lines.append("Candidates:")
    lines.extend(
        json.dumps(c.row(), ensure_ascii=False, separators=(",", ":"))
        for c in candidates
    )
    return "\n".join(lines)


def rank_schema(ids: list[str]) -> dict[str, object]:
    """the answer's shape: ids limited to this request's candidates.

    strict-mode style, like intent_schema: every field required, no extras.
    """
    return {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "enum": ids},
                        "reason": {"type": "string"},
                    },
                    "required": ["id", "reason"],
                    "additionalProperties": False,
                },
            },
            "note": {"type": ["string", "null"]},
        },
        "required": ["results", "note"],
        "additionalProperties": False,
    }


def parse_rank(content: str, usage: Usage) -> RankReply:
    """the model's json text -> RankReply, or LlmError. ids are checked later,
    against the candidates, in clean_picks."""
    try:
        data = json.loads(content)
        picks = [
            Pick(id=str(item["id"]), reason=str(item["reason"]))
            for item in data["results"]
        ]
        note = data.get("note")
    except (TypeError, ValueError, KeyError) as exc:
        logger.warning("unusable rank answer: %r", content[:500])
        raise LlmError("The model's ranking didn't fit the schema.", usage) from exc
    return RankReply(
        picks, note if isinstance(note, str) and note.strip() else None, usage
    )


def clean_picks(reply: RankReply, candidate_ids: set[str]) -> list[Pick]:
    """enforce what the schema can't be trusted to: only real candidate ids,
    each once, at most RANK_MAX_PICKS, with a reason of sensible length."""
    picks: list[Pick] = []
    seen: set[str] = set()
    for pick in reply.picks:
        if pick.id not in candidate_ids or pick.id in seen:
            logger.info("dropping rank pick %r", pick.id)
            continue
        seen.add(pick.id)
        reason = " ".join(pick.reason.split())
        if len(reason) > settings.RANK_MAX_REASON_CHARS:
            reason = reason[: settings.RANK_MAX_REASON_CHARS - 1].rstrip() + "…"
        picks.append(Pick(pick.id, reason))
        if len(picks) == settings.RANK_MAX_PICKS:
            break
    return picks


class OllamaProvider:
    """a local ollama server, for development. one http call per question."""

    name = "ollama"

    def __init__(self, model: str, url: str, timeout: float) -> None:
        self.model = model
        self.url = url
        self.timeout = timeout

    def extract_intent(
        self,
        question: str,
        city: str,
        cuisines: list[str],
        previous: SearchIntent | None = None,
    ) -> IntentReply:
        content, usage = self._structured(
            system_prompt(city, cuisines, previous), question, intent_schema(cuisines)
        )
        return IntentReply(parse_intent(content, usage), usage)

    def rank_places(
        self,
        question: str,
        city: str,
        candidates: list[Candidate],
        previous: SearchIntent | None = None,
    ) -> RankReply:
        content, usage = self._structured(
            rank_prompt(city),
            rank_input(question, candidates, previous),
            rank_schema([c.id for c in candidates]),
        )
        return parse_rank(content, usage)

    def _structured(
        self, system: str, user: str, schema: dict[str, object]
    ) -> tuple[str, Usage]:
        """one chat call whose answer must match `schema`. -> (json text, usage)."""
        body = {
            "model": self.model,
            "stream": False,
            # skip qwen3's thinking pass; it doubles the wait for no gain here.
            "think": False,
            "keep_alive": settings.OLLAMA_KEEP_ALIVE,
            # deterministic: the same question gives the same answer.
            "options": {"temperature": 0},
            "format": schema,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }

        try:
            response = httpx.post(
                f"{self.url}/api/chat", json=body, timeout=self.timeout
            )
        except httpx.TimeoutException as exc:
            # also the first question after a break, while the model loads.
            raise LlmTimeout("Ollama took too long to answer.") from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                f"Could not reach Ollama ({exc}). Start it with: "
                "brew services start ollama"
            ) from exc

        if response.status_code == 404:
            raise LlmError(
                f"The model {self.model} isn't downloaded. Run: ollama pull {self.model}"
            )
        if response.is_error:
            raise LlmError(f"Ollama failed (HTTP {response.status_code}).")

        try:
            data = response.json()
            content = data["message"]["content"]
        except (KeyError, TypeError, ValueError) as exc:
            raise LlmError("Ollama's response had no answer in it.") from exc

        usage = Usage(
            input_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
        )
        return content, usage


class OpenAIProvider:
    """openai's responses api with a strict json schema."""

    name = "openai"

    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float,
        reasoning_effort: str,
        client: Any = None,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        # no sdk retries: on failure ask pina falls back instead of waiting
        # several timeouts. tests pass a fake client.
        self.client = client or openai.OpenAI(
            api_key=api_key, timeout=timeout, max_retries=0
        )

    def extract_intent(
        self,
        question: str,
        city: str,
        cuisines: list[str],
        previous: SearchIntent | None = None,
    ) -> IntentReply:
        content, usage = self._structured(
            system_prompt(city, cuisines, previous),
            question,
            "search_intent",
            intent_schema(cuisines),
        )
        return IntentReply(parse_intent(content, usage), usage)

    def rank_places(
        self,
        question: str,
        city: str,
        candidates: list[Candidate],
        previous: SearchIntent | None = None,
    ) -> RankReply:
        content, usage = self._structured(
            rank_prompt(city),
            rank_input(question, candidates, previous),
            "ranked_places",
            rank_schema([c.id for c in candidates]),
        )
        return parse_rank(content, usage)

    def _structured(
        self, system: str, user: str, name: str, schema: dict[str, object]
    ) -> tuple[str, Usage]:
        """one responses call whose answer must match `schema`.
        -> (json text, usage), or LlmError."""
        try:
            response = self.client.responses.create(
                model=self.model,
                instructions=system,
                input=user,
                reasoning={"effort": self.reasoning_effort},
                text={
                    "format": {
                        "type": "json_schema",
                        "name": name,
                        "schema": schema,
                        "strict": True,
                    }
                },
                max_output_tokens=MAX_OUTPUT_TOKENS,
                # don't keep questions on openai's side.
                store=False,
            )
        except openai.APITimeoutError as exc:
            raise LlmTimeout("OpenAI took too long to answer.") from exc
        except openai.AuthenticationError as exc:
            # the message would echo part of the key; keep it out of logs.
            raise LlmError("OpenAI rejected the API key. Check LLM_API_KEY.") from exc
        except openai.APIStatusError as exc:
            raise LlmError(f"OpenAI failed (HTTP {exc.status_code}).") from exc
        except openai.APIError as exc:
            raise LlmError(f"Could not reach OpenAI ({type(exc).__name__}).") from exc

        usage = Usage(
            input_tokens=getattr(response.usage, "input_tokens", None),
            output_tokens=getattr(response.usage, "output_tokens", None),
        )

        # e.g. "incomplete" when it ran out of output tokens.
        if response.status != "completed":
            raise LlmError(f"OpenAI's answer was {response.status}.", usage)
        for item in response.output:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    raise LlmError("OpenAI declined to answer.", usage)

        return response.output_text, usage


@cache
def _provider() -> LlmProvider:
    """built once, from settings."""
    if settings.LLM_PROVIDER == "openai":
        # config.py refuses to start without a key for a hosted provider.
        assert settings.LLM_API_KEY is not None
        return OpenAIProvider(
            model=settings.LLM_MODEL,
            api_key=settings.LLM_API_KEY.get_secret_value(),
            timeout=settings.LLM_TIMEOUT_SECONDS,
            reasoning_effort=settings.LLM_REASONING_EFFORT,
        )
    return OllamaProvider(
        model=settings.LLM_MODEL,
        url=settings.OLLAMA_URL,
        timeout=settings.LLM_TIMEOUT_SECONDS,
    )


def get_llm() -> LlmProvider:
    """fastapi dependency. tests swap this for a fake."""
    return _provider()


# --- logged calls ------------------------------------------------------------


def extract_intent(
    db: Session,
    llm: LlmProvider,
    question: str,
    city: str,
    cuisines: list[str],
    previous: SearchIntent | None = None,
) -> SearchIntent:
    """ask the model for a SearchIntent, log the call, and clean the answer.

    raises LlmError (or LlmTimeout) for any failure, so the caller can fall back.
    """
    reply = _logged(
        db, llm, "extract_intent",
        lambda: llm.extract_intent(question, city, cuisines, previous),
    )
    logger.info("ask %r -> %s", question, reply.intent.model_dump_json())
    return clean_intent(reply.intent, city, cuisines)


def rank_places(
    db: Session,
    llm: LlmProvider,
    question: str,
    city: str,
    candidates: list[Candidate],
    previous: SearchIntent | None = None,
) -> tuple[list[Pick], str | None]:
    """ask the model to rank the candidates, log the call, and check the picks.

    returns (picks, note). raises LlmError for any failure, or when no valid
    pick is left, so the caller can show the plain search instead.
    """
    reply = _logged(
        db, llm, "rank",
        lambda: llm.rank_places(question, city, candidates, previous),
    )
    picks = clean_picks(reply, {c.id for c in candidates})
    if not picks:
        raise LlmError("The model's ranking named none of the candidates.")
    logger.info("rank %r -> %s", question, [p.id for p in picks])
    return picks, reply.note


def _logged(
    db: Session, llm: LlmProvider, operation: str, call: Callable[[], _Reply]
) -> _Reply:
    """run one model call, timed, and write it to llm_calls either way.

    raises LlmError (or LlmTimeout) for any failure, including a bug in a
    provider, so ask pina can always fall back.
    """
    started = time.monotonic()
    try:
        reply = call()
    except LlmError as exc:
        outcome = LlmOutcome.TIMEOUT if isinstance(exc, LlmTimeout) else LlmOutcome.ERROR
        logger.warning("%s %s %s: %s", llm.name, operation, outcome, exc)
        _record(db, llm, operation, started, outcome, exc.usage)
        raise
    except Exception as exc:
        # a bug or an sdk surprise must not take ask pina down.
        logger.exception("%s %s crashed", llm.name, operation)
        _record(db, llm, operation, started, LlmOutcome.ERROR, Usage())
        raise LlmError("The model call failed unexpectedly.") from exc

    _record(db, llm, operation, started, LlmOutcome.SUCCESS, reply.usage)
    return reply


def record_cache_hit(db: Session, llm: LlmProvider, operation: str) -> None:
    """log an answer served from a cache: no tokens, nothing spent."""
    _record(db, llm, operation, time.monotonic(), LlmOutcome.CACHE_HIT, Usage())


def spend_today(db: Session, now: datetime | None = None) -> float:
    """estimated usd spent on models since midnight utc, from llm_calls.

    tokens times the prices in settings; failed calls count too, since
    their tokens were paid for.
    """
    now = now or datetime.now(UTC)
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    input_tokens, output_tokens = db.execute(
        select(
            func.coalesce(func.sum(LlmCall.input_tokens), 0),
            func.coalesce(func.sum(LlmCall.output_tokens), 0),
        ).where(LlmCall.created_at >= midnight)
    ).one()
    return (
        input_tokens * settings.LLM_INPUT_USD_PER_MTOK
        + output_tokens * settings.LLM_OUTPUT_USD_PER_MTOK
    ) / 1_000_000


def over_budget(db: Session, now: datetime | None = None) -> bool:
    """whether today's spend has reached LLM_DAILY_BUDGET_USD."""
    return spend_today(db, now) >= settings.LLM_DAILY_BUDGET_USD


def _record(
    db: Session,
    llm: LlmProvider,
    operation: str,
    started: float,
    outcome: LlmOutcome,
    usage: Usage,
) -> None:
    """write one llm_calls row. a logging failure never fails the answer."""
    try:
        db.add(
            LlmCall(
                provider=llm.name,
                model=llm.model,
                operation=operation,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                latency_ms=round((time.monotonic() - started) * 1000),
                outcome=str(outcome),
            )
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.exception("could not log the %s call", llm.name)
