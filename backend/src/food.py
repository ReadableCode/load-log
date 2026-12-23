# %%
"""Food diary arithmetic: units, amounts, modifications and day totals.

Pure functions over plain dicts, with no HTTP and no database, so the web page,
the agent tools and the importer all compute an entry the same way.

The rule the whole diary rests on: a food holds nutrition for ONE serving, and
an entry is

    (food x servings + modifications) x portion

where servings comes from the amount as said (0.5 'box' of a 3.5-serving box is
1.75 servings), modifications are signed changes to that whole amount, and
portion is the share of it actually eaten. A nutrient that is unknown (None)
stays unknown; it is never counted as zero.
"""

# %%
# Imports #

import re
from datetime import date, timedelta

# %%
# Constants #

NUTRIENTS = (
    "calories",
    "fat_g",
    "protein_g",
    "carbs_g",
    "sat_fat_g",
    "sugars_g",
    "fiber_g",
    "cholesterol_mg",
    "sodium_mg",
)

MEALS = ("breakfast", "lunch", "dinner", "snacks")

# The share of the day's goal planned for each meal the user picks; dinner and
# snacks get the rest, plus whatever activity earned, because dinner is often
# not the user's choice. 1,600 a day plans 400 / 500 / 700, the shape of the
# 2025 stretch that lost weight without being hungry.
MEAL_SHARES = {"breakfast": 0.25, "lunch": 0.31}
MEAL_ROUND_TO = 50
REST_OF_DAY = "dinner and snacks"

MOD_ACTIONS = ("remove", "add", "swap")

# Spellings of a unit that mean the same thing, mapped to the one stored.
UNIT_ALIASES = {
    "servings": "serving",
    "gram": "g",
    "grams": "g",
    "milligram": "mg",
    "milligrams": "mg",
    "kilogram": "kg",
    "kilograms": "kg",
    "ounce": "oz",
    "ounces": "oz",
    "pound": "lb",
    "pounds": "lb",
    "lbs": "lb",
    "milliliter": "ml",
    "milliliters": "ml",
    "liter": "l",
    "liters": "l",
    "fluid ounce": "fl oz",
    "fluid ounces": "fl oz",
    "floz": "fl oz",
    "cups": "cup",
    "tablespoon": "tbsp",
    "tablespoons": "tbsp",
    "teaspoon": "tsp",
    "teaspoons": "tsp",
    "pint": "pt",
    "pints": "pt",
    "boxes": "box",
    "pouches": "pouch",
    "slices": "slice",
    "pieces": "piece",
    "packages": "package",
    "bottles": "bottle",
    "containers": "container",
    "cans": "can",
    "scoops": "scoop",
    "sticks": "stick",
}

# Units that measure the same thing convert through these: grams per unit of
# weight, milliliters per unit of volume. A food that defines one unit of a
# group can be logged in any other unit of that group.
WEIGHT_GRAMS = {"g": 1.0, "mg": 0.001, "kg": 1000.0, "oz": 28.349523, "lb": 453.59237}
VOLUME_ML = {
    "ml": 1.0,
    "l": 1000.0,
    "fl oz": 29.573530,
    "cup": 236.588237,
    "tbsp": 14.786765,
    "tsp": 4.928922,
    "pt": 473.176473,
}
MEASURE_GROUPS = (WEIGHT_GRAMS, VOLUME_ML)


# %%
# Units #


def normalize_unit(unit: str) -> str:
    """The stored spelling of a unit: lowercase, singular, abbreviated where a
    standard abbreviation exists ('Fluid ounces' is 'fl oz', 'Cans' is 'can')."""
    cleaned = re.sub(r"\s+", " ", (unit or "").strip().lower())
    if not cleaned:
        raise ValueError("a unit is required")
    return UNIT_ALIASES.get(cleaned, cleaned)


def is_measure(unit: str) -> bool:
    """True for a unit of weight or volume, false for a counted thing."""
    return any(unit in group for group in MEASURE_GROUPS)


def resolve_servings(quantity: float, unit: str, units: dict[str, float]) -> float:
    """How many servings `quantity` of `unit` is.

    `units` maps each unit the food defines to its servings per unit. The unit
    'serving' is always 1. A weight or volume the food does not define converts
    through one it does (a food defined per gram can be logged in ounces).
    Raises ValueError naming the units that would work.
    """
    if quantity <= 0:
        raise ValueError("quantity must be more than zero")
    unit = normalize_unit(unit)
    if unit == "serving":
        return float(quantity)
    if unit in units:
        return float(quantity) * float(units[unit])
    for group in MEASURE_GROUPS:
        if unit not in group:
            continue
        for known, per_unit in units.items():
            if known in group:
                return float(quantity) * group[unit] / group[known] * float(per_unit)
    usable = ", ".join(["serving", *sorted(units)])
    raise ValueError(
        f"this food has no unit '{unit}'. Units it can be logged in: {usable}"
    )


def units_map(unit_rows: list[dict]) -> dict[str, float]:
    """food_units rows as {unit: servings_per_unit}."""
    return {r["unit"]: float(r["servings_per_unit"]) for r in unit_rows or []}


# %%
# Nutrition #


def _number(value) -> float | None:
    return None if value is None else float(value)


def _tidy(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def scaled(source: dict, factor: float) -> dict:
    """The nutrition in `source` times `factor`. Unknown stays unknown."""
    out: dict = {}
    for key in NUTRIENTS:
        value = _number(source.get(key))
        out[key] = None if value is None else _tidy(value * factor)
    return out


def build_mod(mod: dict, servings: float, components: list[dict] | None = None) -> dict:
    """One food_entry_mods row from a modification as said.

    `mod` carries action, name and, optionally, nutrition for ONE serving of the
    food. For 'remove' and 'add' the numbers are plain amounts and the sign is
    applied here; for 'swap' they are already the signed net change. When no
    calories are given, the food's component of that name supplies the numbers.
    """
    action = (mod.get("action") or "").strip().lower()
    if action not in MOD_ACTIONS:
        raise ValueError(f"a modification's action is one of {', '.join(MOD_ACTIONS)}")
    name = (mod.get("name") or "").strip()
    if not name:
        raise ValueError("a modification needs a name")

    values = {key: _number(mod.get(key)) for key in NUTRIENTS}
    if values["calories"] is None:
        match = next(
            (c for c in components or [] if c["name"].strip().lower() == name.lower()),
            None,
        )
        if match is None:
            known = ", ".join(c["name"] for c in components or []) or "none recorded"
            raise ValueError(
                f"'{name}' needs its calories: it is not a recorded part of this food "
                f"(parts on record: {known})"
            )
        values = {key: _number(match.get(key)) for key in NUTRIENTS}

    sign = -1.0 if action == "remove" else 1.0
    row = {"action": action, "name": name}
    for key, value in values.items():
        if value is None:
            row[key] = None
        elif action == "swap":
            row[key] = _tidy(value * servings)
        else:
            row[key] = _tidy(abs(value) * sign * servings)
    return row


def entry_nutrition(
    food: dict, servings: float, portion: float, mod_rows: list[dict]
) -> dict:
    """What was eaten: (food x servings + modifications) x portion.

    `mod_rows` are build_mod() results. A nutrient the food does not know stays
    None; a modification that does not know a nutrient changes nothing for it.
    """
    if portion <= 0:
        raise ValueError("portion must be more than zero")
    out: dict = {}
    for key in NUTRIENTS:
        base = _number(food.get(key))
        if base is None:
            out[key] = None
            continue
        total = base * servings + sum(_number(m.get(key)) or 0.0 for m in mod_rows)
        out[key] = _tidy(max(total, 0.0) * portion)
    return out


def totals(entries: list[dict]) -> dict:
    """Sum of each nutrient across entries. A nutrient no entry knows is None;
    otherwise the unknowns are left out and `<nutrient>_unknown` counts them."""
    out: dict = {}
    for key in NUTRIENTS:
        known = [_number(e.get(key)) or 0.0 for e in entries if e.get(key) is not None]
        out[key] = _tidy(sum(known)) if known else None
        missing = len(entries) - len(known)
        if missing and key != "calories":
            out[f"{key}_unknown"] = missing
    return out


def activity_rate(sessions: list[dict], recent: int = 10) -> float | None:
    """Calories per minute for an activity, from its own past sessions: the
    median of the `recent` newest that recorded calories. None when there are
    none to go by. `sessions` are newest first."""
    rates = sorted(
        float(s["calories"]) / float(s["minutes"])
        for s in [s for s in sessions if float(s["calories"]) > 0][:recent]
    )
    if not rates:
        return None
    middle = len(rates) // 2
    return rates[middle] if len(rates) % 2 else (rates[middle - 1] + rates[middle]) / 2


def day_budget(goal: dict | None, sessions: list[dict], entries: list[dict]) -> dict:
    """The day's calories: the goal for a day with no activity, what activity
    added, the budget they make, what was eaten and what is left. Goal, budget
    and remaining are None when no goal is set."""
    earned = _tidy(sum(float(s["calories"]) for s in sessions)) or 0.0
    eaten = totals(entries)["calories"] or 0.0
    base = None if goal is None else float(goal["calories"])
    return {
        "goal": base,
        "activity": earned,
        "budget": None if base is None else _tidy(base + earned),
        "eaten": eaten,
        "remaining": None if base is None else _tidy(base + earned - eaten),
        "protein_goal_g": None if goal is None else _number(goal.get("protein_g")),
        "protein_eaten_g": totals(entries)["protein_g"],
    }


def meal_plan(day: dict, entries: list[dict]) -> list[dict] | None:
    """How the day's calories split across its meals: breakfast and lunch each
    get a fixed share of the goal, dinner and snacks the rest of the budget.
    Each row has its `target`, what was `eaten` and what is `left` (negative
    is over). A breakfast or lunch with nothing logged yet keeps its target
    out of what dinner and snacks have left. None when no goal is set."""
    if day["goal"] is None:
        return None
    eaten = {
        meal: totals(rows)["calories"] or 0.0 for meal, rows in by_meal(entries).items()
    }
    plan: list[dict] = []
    for meal, share in MEAL_SHARES.items():
        target = float(round(day["goal"] * share / MEAL_ROUND_TO) * MEAL_ROUND_TO)
        ate = eaten.get(meal, 0.0)
        plan.append(
            {
                "meal": meal,
                "target": target,
                "eaten": ate,
                "left": _tidy(target - ate),
                "logged": meal in eaten,
            }
        )
    held = sum(row["target"] for row in plan if not row["logged"])
    rest_eaten = sum(eaten.get(meal, 0.0) for meal in MEALS if meal not in MEAL_SHARES)
    plan.append(
        {
            "meal": REST_OF_DAY,
            "target": _tidy(day["budget"] - sum(row["target"] for row in plan)),
            "eaten": _tidy(rest_eaten),
            "left": _tidy(day["remaining"] - held),
            "logged": rest_eaten > 0,
        }
    )
    return plan


def week_days(
    goals: list[dict],
    sessions: list[dict],
    entries: list[dict],
    start: date,
    end: date,
) -> list[dict]:
    """One `day_budget` per day from `start` through `end`, each with its
    `date` and whether anything was `logged`. `goals` are every goal there has
    been, oldest first; a day uses the newest one that had started."""
    days = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        started = [g for g in goals if str(g["effective_from"]) <= day]
        eaten = [e for e in entries if str(e["eaten_on"]) == day]
        moved = [s for s in sessions if str(s["done_on"]) == day]
        days.append(
            {
                "date": day,
                "logged": bool(eaten),
                **day_budget(started[-1] if started else None, moved, eaten),
            }
        )
    return days


def week_total(days: list[dict]) -> dict:
    """How a run of days went against its budgets. Only days with food logged
    and a goal count: a day with nothing logged is not a day under budget."""
    counted = [d for d in days if d["logged"] and d["budget"] is not None]
    budget = _tidy(sum(d["budget"] for d in counted)) or 0.0
    eaten = _tidy(sum(d["eaten"] for d in counted)) or 0.0
    protein = [
        d["protein_eaten_g"]
        for d in days
        if d["logged"] and d["protein_eaten_g"] is not None
    ]
    return {
        "days_counted": len(counted),
        "days_over": len([d for d in counted if d["remaining"] < 0]),
        "days_under": len([d for d in counted if d["remaining"] >= 0]),
        "days_not_logged": len([d for d in days if not d["logged"]]),
        "budget": budget,
        "eaten": eaten,
        "remaining": _tidy(budget - eaten),
        "protein_average_g": _tidy(sum(protein) / len(protein)) if protein else None,
    }


def by_meal(entries: list[dict]) -> dict[str, list[dict]]:
    """Entries grouped by meal, in the order meals are eaten."""
    grouped: dict[str, list[dict]] = {meal: [] for meal in MEALS}
    for entry in entries:
        grouped.setdefault(entry["meal"], []).append(entry)
    return {meal: rows for meal, rows in grouped.items() if rows}


def describe_amount(entry: dict) -> str:
    """An entry's amount in words: '0.5 box', or "0.5 of wife's 1 serving"."""
    quantity = float(entry["quantity"])
    amount = f"{quantity:g} {entry['unit']}"
    portion = float(entry.get("portion") or 1)
    if portion == 1:
        return amount
    owner = (entry.get("portion_of") or "").strip()
    return f"{portion:g} of {owner}'s {amount}" if owner else f"{portion:g} of {amount}"


# %%
