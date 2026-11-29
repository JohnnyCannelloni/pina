"""simple search mode: build a SearchIntent from keywords, without a model.

used when the model call fails, times out or answers with something unusable.
it only recognises words from small fixed lists and the destination's own
cuisines, so it understands less but never invents anything.
"""

from __future__ import annotations

import re
import unicodedata

from app.models import Category
from app.schemas import Feature, SearchIntent

#: words that name a category. matched as whole words, after folding.
CATEGORY_WORDS: dict[Category, tuple[str, ...]] = {
    Category.RESTAURANT: (
        "restaurant", "restaurants", "dinner", "lunch", "food", "eat",
        "eatery", "bistro", "trattoria", "pizzeria",
    ),
    Category.CAFE: (
        "cafe", "cafes", "coffee", "coffee shop", "bakery", "bakeries",
        "pastry", "pastries",
        "cake", "cakes", "dessert", "desserts", "ice cream", "gelato",
    ),
    Category.SIGHT: (
        "museum", "museums", "gallery", "galleries", "viewpoint", "viewpoints",
        "sight", "sights", "attraction", "attractions", "monument", "monuments",
    ),
}

_CATEGORY_PHRASES = frozenset(
    phrase for phrases in CATEGORY_WORDS.values() for phrase in phrases
)

#: words that ask for a feature.
FEATURE_WORDS: dict[Feature, tuple[str, ...]] = {
    Feature.OUTDOOR_SEATING: (
        "outdoor seating", "outdoor", "outdoors", "outside", "terrace", "patio",
    ),
    Feature.VEGETARIAN: ("vegetarian", "veggie"),
    Feature.VEGAN: ("vegan",),
    Feature.GLUTEN_FREE: ("gluten free", "celiac", "coeliac"),
    Feature.WHEELCHAIR: ("wheelchair", "accessible", "step free"),
    Feature.TAKEAWAY: ("takeaway", "take away", "takeout", "to go"),
    Feature.DELIVERY: ("delivery", "deliver", "delivers"),
}

#: "sushi near alfama" -> "alfama". the area ends at a word that starts
#: something else ("near alfama with a terrace").
_AREA = re.compile(
    r"\b(?:in|near|around|by|close to)\s+(?:the\s+)?(.+)", re.IGNORECASE
)
_AREA_END = re.compile(
    r"\s+(?:with|that|for|and|or|which|open)\b.*", re.IGNORECASE
)

#: an area is a name, not a sentence.
MAX_AREA_WORDS = 4


def fold(text: str) -> str:
    """lower-case, without accents: "Café" -> "cafe"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _words(text: str) -> str:
    """the folded text as " word word word ", for whole-word matching."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", fold(text))) + " "


def _has(words: str, phrase: str) -> bool:
    return f" {phrase} " in words


def _area(question: str) -> str | None:
    """the place named after "in", "near" or "around", if any."""
    # the original text, so the area keeps its spelling ("Alfama", "Baixa").
    match = _AREA.search(question.strip(" ?!."))
    if match is None:
        return None
    area = _AREA_END.sub("", match.group(1))
    area = re.sub(r"[?!.,;:]+", " ", area).strip()
    if not area or len(area.split()) > MAX_AREA_WORDS:
        return None
    return area


def parse_question(
    question: str,
    cuisines: list[str],
    previous: SearchIntent | None = None,
) -> SearchIntent:
    """keywords in the question -> SearchIntent.

    a follow-up starts from the previous search: a new category or cuisine
    replaces the old one, features are added, and the area is kept unless a new
    one is named. the caller still runs clean_intent, and only uses a new area
    if the geocoder knows it by exactly that name.
    """
    words = _words(question)

    categories = [
        category
        for category, phrases in CATEGORY_WORDS.items()
        if any(_has(words, phrase) for phrase in phrases)
    ]
    # "a museum café" is ambiguous; search every category.
    category = categories[0] if len(categories) == 1 else None

    found_cuisines = [
        cuisine
        for cuisine in cuisines
        # osm has cuisines named like categories ("cafe", "ice_cream"); those
        # words already chose the category.
        if cuisine.replace("_", " ") not in _CATEGORY_PHRASES
        and any(
            _has(words, form)
            for form in {cuisine.replace("_", " "), cuisine.replace("_", " ") + "s"}
        )
    ]

    features = [
        feature
        for feature, phrases in FEATURE_WORDS.items()
        if any(_has(words, phrase) for phrase in phrases)
    ]
    # asking for vegan already implies vegetarian food.
    if Feature.VEGAN in features and Feature.VEGETARIAN in features:
        features.remove(Feature.VEGETARIAN)

    area = _area(question)

    base = previous or SearchIntent()
    changed_what = bool(categories) or bool(found_cuisines)
    return SearchIntent(
        category=category if categories else base.category,
        cuisines=found_cuisines or base.cuisines,
        features=list(dict.fromkeys([*base.features, *features])),
        # the model's name words were hints for the old category or cuisine.
        name_words=[] if changed_what else base.name_words,
        area=area or base.area,
    )


def area_is_new(intent: SearchIntent, previous: SearchIntent | None) -> bool:
    """whether the intent's area came from this question rather than the last."""
    return intent.area is not None and (
        previous is None or intent.area != previous.area
    )
