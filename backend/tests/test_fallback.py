"""simple search mode's keyword parser, on its own. no database, no model."""

import pytest

from app.fallback import area_is_new, parse_question
from app.models import Category
from app.schemas import Feature, SearchIntent

CUISINES = ["italian", "burger", "middle_eastern", "sushi", "pizza"]


def parse(question: str, previous: SearchIntent | None = None) -> SearchIntent:
    return parse_question(question, CUISINES, previous)


@pytest.mark.parametrize(
    ("question", "category"),
    [
        ("somewhere for dinner", Category.RESTAURANT),
        ("a good pizzeria", Category.RESTAURANT),
        ("coffee and cake", Category.CAFE),
        ("ice cream!", Category.CAFE),
        ("CAFÉ", Category.CAFE),  # case and accents don't matter
        ("art galleries", Category.SIGHT),
        ("a museum café", None),  # two categories: search both
        ("something nice", None),
    ],
)
def test_category_words(question: str, category: Category | None) -> None:
    assert parse(question).category == category


def test_cuisines_come_from_the_destination_including_plurals_and_spaces() -> None:
    intent = parse("burgers or middle eastern food")

    assert intent.cuisines == ["burger", "middle_eastern"]
    assert intent.category == Category.RESTAURANT


def test_a_category_word_is_not_also_a_cuisine() -> None:
    """regression test: lisbon has a "cafe" cuisine, and the reply read
    "1 cafe café near Alfama"."""
    intent = parse_question(
        "a café or ice cream", ["cafe", "ice_cream", "coffee_shop"]
    )

    assert intent.category == Category.CAFE
    assert intent.cuisines == []


def test_a_cuisine_must_be_a_whole_word() -> None:
    """"pizzeria" says restaurant, not the pizza cuisine; "thai" isn't offered."""
    intent = parse("a pizzeria or thai")

    assert intent.cuisines == []
    assert intent.category == Category.RESTAURANT


def test_feature_words() -> None:
    intent = parse("sushi with outdoor seating, gluten free, to go")

    assert intent.features == [
        Feature.OUTDOOR_SEATING, Feature.GLUTEN_FREE, Feature.TAKEAWAY,
    ]
    assert intent.cuisines == ["sushi"]


def test_vegan_covers_vegetarian() -> None:
    assert parse("vegetarian or vegan").features == [Feature.VEGAN]


def test_partial_words_do_not_count() -> None:
    assert parse("an outsider's eatery").features == []


def test_a_question_with_no_known_words_is_an_empty_search() -> None:
    assert parse("surprise me") == SearchIntent()


@pytest.mark.parametrize(
    ("question", "area"),
    [
        ("sushi near Alfama", "Alfama"),
        ("sushi near Alfama with a terrace", "Alfama"),
        ("coffee in the Old Town?", "Old Town"),
        ("dinner around Campo de Ourique", "Campo de Ourique"),
        ("museums close to Belém", "Belém"),
        ("pizza", None),
        # a sentence, not a name.
        ("food in a place where the locals go at night", None),
    ],
)
def test_the_area_is_the_name_after_in_near_or_around(
    question: str, area: str | None,
) -> None:
    assert parse(question).area == area


# --- follow-ups --------------------------------------------------------------

PREVIOUS = SearchIntent(
    category=Category.RESTAURANT,
    cuisines=["italian"],
    features=[Feature.OUTDOOR_SEATING],
    name_words=["trattoria"],
    area="Alfama",
)


def test_a_follow_up_adds_to_the_previous_search() -> None:
    intent = parse("only vegan ones", PREVIOUS)

    assert intent == PREVIOUS.model_copy(
        update={"features": [Feature.OUTDOOR_SEATING, Feature.VEGAN]}
    )
    assert not area_is_new(intent, PREVIOUS)


def test_a_follow_up_can_change_the_category() -> None:
    intent = parse("cafés instead", PREVIOUS)

    assert intent.category == Category.CAFE
    assert intent.cuisines == ["italian"]
    # the model's name hints were for the old category.
    assert intent.name_words == []


def test_a_follow_up_can_change_the_area() -> None:
    intent = parse("what about near Baixa?", PREVIOUS)

    assert intent.area == "Baixa"
    assert area_is_new(intent, PREVIOUS)
    assert intent.cuisines == ["italian"]


def test_a_new_question_names_a_new_area() -> None:
    assert area_is_new(parse("pizza near Rossio"), None)
    assert not area_is_new(parse("pizza"), None)
