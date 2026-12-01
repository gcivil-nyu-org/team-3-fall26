"""MenuStat helpers: chain name matching, qualifying meals, calorie stats.

Linking is by normalized restaurant *name*, not CAMIS. Menus are historical
(often 2017–2018) and may not match today's offerings.
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from functools import lru_cache

from django.db.models import Max

from restaurants.boroughs import BOROUGHS
from search.models import MenuItem

MEAL_CATEGORIES = frozenset(
    {
        "Entrees",
        "Sandwiches",
        "Salads",
        "Burgers",
        "Pizza",
        "Soup",
    }
)
MIN_PROTEIN_G = 15.0
MIN_MEALS_FOR_SCORE = 3
CALORIE_SCORE_HIGH_KCAL = 200.0  # → 1.0
CALORIE_SCORE_LOW_KCAL = 800.0  # → 0.0
# Menus strictly before this year are treated as stale (medium confidence).
STALE_MENU_YEAR = 2019
# Fewer than this many qualifying meals → medium confidence.
THIN_MEAL_COUNT = 5

# Alternative brand names mapped to normalized names in the historical data.
CHAIN_ALIASES = {
    "chipotle mexican grill": "chipotle",
    "dominos pizza": "dominos",
    "dunkin": "dunkin donuts",
    "jersey mikes": "jersey mikes subs",
    "popeyes louisiana kitchen": "popeyes",
    "potbelly": "potbelly sandwich shop",
    "qdoba mexican eats": "qdoba",
}
BRANCH_AREAS = frozenset(boro.casefold() for boro in BOROUGHS) | {
    "downtown",
    "financial district",
    "grand central",
    "midtown",
    "penn station",
    "times square",
    "union square",
    "uptown",
}
BRANCH_NUMBER = re.compile(r"(?:(?:store|location) )?[0-9]+")


def normalize_name(value):
    """Normalize chain names while keeping word boundaries."""
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.replace("'", "").replace("’", "")
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


@lru_cache(maxsize=1)
def _menustat_restaurant_index():
    """Map normalized MenuStat restaurant name → canonical display name."""
    names = (
        MenuItem.objects.exclude(restaurant="")
        .values_list("restaurant", flat=True)
        .distinct()
    )
    return build_restaurant_index(names)


def build_restaurant_index(names):
    index = {}
    for name in names:
        key = normalize_name(name)
        if key and key not in index:
            index[key] = name
    for alias, chain in CHAIN_ALIASES.items():
        if chain in index:
            index.setdefault(alias, index[chain])
    return index


def clear_menustat_cache():
    """Drop cached restaurant index (tests / after re-import)."""
    _menustat_restaurant_index.cache_clear()


def match_menustat_restaurant_detail(name, *, index=None):
    """Match a full chain name or alias, optionally with a branch qualifier."""
    key = normalize_name(name)
    if not key:
        return None, None
    if index is None:
        index = _menustat_restaurant_index()
    if key in index:
        return index[key], "exact"

    matches = set()
    for chain, display in index.items():
        prefix = chain + " "
        if key.startswith(prefix):
            suffix = key.removeprefix(prefix)
            if suffix in BRANCH_AREAS or BRANCH_NUMBER.fullmatch(suffix):
                matches.add(display)
    if len(matches) == 1:
        return matches.pop(), "prefix"
    return None, None


def match_menustat_restaurant(name):
    """Return the matched MenuStat restaurant label, or None."""
    matched, _kind = match_menustat_restaurant_detail(name)
    return matched


def qualifying_meals(restaurant_name):
    """Return deduplicated qualifying meal rows for a MenuStat restaurant name.

    Filters: meal categories, protein ≥ 15 g, not kids' meal, calories present,
    latest year for that restaurant. One row per item_name (lowest calories).
    """
    if not restaurant_name:
        return []
    years = MenuItem.objects.filter(restaurant=restaurant_name).aggregate(
        latest=Max("year")
    )
    latest = years["latest"]
    if latest is None:
        return []

    rows = (
        MenuItem.objects.filter(
            restaurant=restaurant_name,
            year=latest,
            food_category__in=MEAL_CATEGORIES,
            kids_meal=False,
            calories__isnull=False,
            protein__gte=MIN_PROTEIN_G,
        )
        .exclude(item_name="")
        .order_by("item_name", "calories")
    )
    by_name = {}
    for row in rows:
        if row.item_name not in by_name:
            by_name[row.item_name] = row
    return list(by_name.values())


def median_meal_calories(restaurant_name):
    """Median calories among qualifying meals, or None if too few meals."""
    meals = qualifying_meals(restaurant_name)
    if len(meals) < MIN_MEALS_FOR_SCORE:
        return None
    return statistics.median(float(m.calories) for m in meals)


def calorie_score_from_median(median):
    """Map median kcal to [0, 1]: 200 → 1.0, 800 → 0.0."""
    if median is None:
        return None
    try:
        value = float(median)
    except (TypeError, ValueError):
        return None
    span = CALORIE_SCORE_LOW_KCAL - CALORIE_SCORE_HIGH_KCAL
    return max(0.0, min(1.0, (CALORIE_SCORE_LOW_KCAL - value) / span))


def menu_nutrition_for_name(name):
    """Resolve a chain match to nutrition data when enough meals are available.

    Keys: ``score`` (0–1), ``match_kind``, ``menu_year``, ``meal_count``,
    ``menustat_name``, ``median_calories``.
    """
    matched, kind = match_menustat_restaurant_detail(name)
    if not matched:
        return None
    meals = qualifying_meals(matched)
    if len(meals) < MIN_MEALS_FOR_SCORE:
        return None
    median = statistics.median(float(m.calories) for m in meals)
    score = calorie_score_from_median(median)
    if score is None:
        return None
    return {
        "score": score,
        "match_kind": kind,
        "menu_year": meals[0].year,
        "meal_count": len(meals),
        "menustat_name": matched,
        "median_calories": median,
    }


def calorie_score_for_name(name):
    """Return the chain's calorie score if enough meals are available."""
    info = menu_nutrition_for_name(name)
    return None if info is None else info["score"]


def top_low_calorie_meals(name, limit=5):
    """Top-*limit* lowest-calorie qualifying meals for a matched chain."""
    matched = match_menustat_restaurant(name)
    if not matched:
        return [], None
    meals = qualifying_meals(matched)
    meals.sort(key=lambda m: (m.calories is None, m.calories or 0, m.item_name))
    return meals[:limit], matched
