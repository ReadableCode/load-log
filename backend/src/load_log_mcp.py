# %%
"""Agent tools for the food diary and body weight, as an MCP stdio server.

The diary's main way in is an agent logging what the eater says, so these tools
are the same operations the web page uses (api_client), shaped for that: look
in the eater's own history first, log an amount the way it was said, repeat a
past order, record what was left off.

Logs in as LOAD_LOG_USERNAME / LOAD_LOG_PASSWORD from the environment, like the
TUI, and talks to PostgREST.

    cd backend && PYTHONPATH=src uv run python src/load_log_mcp.py
"""

# %%
# Imports #

# An MCP stdio server speaks JSON-RPC on stdout, so nothing else may print
# there. Every import that could goes through this redirect.
import contextlib
import functools
import os
import sys
import tempfile
import time
from datetime import date, timedelta

with contextlib.redirect_stdout(sys.stderr):
    import postgrest_auth
    import requests
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    import api_client
    import bootstrap
    import food
    import food_report

# %%
# Variables #

SERVER_INSTRUCTIONS = """
The user's own food diary and body weight, in their self-hosted load-log app.

Logging food, in this order:
1. food_search for it first. The user's history is the food database: most of
   what they eat they have eaten before, with numbers they already accepted.
2. Only when it is not there, find the nutrition elsewhere and food_save it,
   with the units it comes in (a box and how many servings the box holds, grams
   per serving) and, for a restaurant item that gets modified, its parts.
3. food_log the amount the way it was said. Give no quantity to use the food's
   usual amount. A different amount today does not change the usual amount;
   only food_save with usual_quantity does, and only when the user asks.

A food's nutrition is for ONE serving. An entry is
(food x amount + modifications) x portion:
- "plain and dry" is a 'remove' modification per topping, each with its numbers.
- Someone else's plate is their amount with a portion: half of a wife's one
  serving of mac and cheese is quantity 1, unit serving, portion 0.5,
  portion_of "wife".
- A restaurant meal carries `place`, which is what food_repeat finds again:
  "same as last time, different drink" is food_repeat with the old drink's
  entry id skipped, then food_log for the new drink.

Calories for the day: goal_set holds the goal for a day with NO exercise.
activity_log adds a session (45 minutes of weight training) and its calories
are added to that day's budget, so budget = goal + activity and remaining =
budget - eaten. food_day and food_log report all of it. Before logging an
activity, look at activity_history and reuse the name already there, so its
past sessions can supply the calories per minute.

food_summary is how the user is doing: today against the goal and the last 7
days, each over or under. It also writes a page (html_path); show it after
logging food.

Dates are YYYY-MM-DD and default to today. Meals are breakfast, lunch, dinner
and snacks. Deleting an entry hides it; nothing is ever removed. Unknown
nutrition is null, never zero. Say so when a number is an estimate.
""".strip()

server = MCPServer(name="load_log", instructions=SERVER_INSTRUCTIONS, version="0.1.0")

# Failures raised on purpose (bad input, login refused, PostgREST refusing a
# request). The SDK shows the model only "Error executing tool <name>" for any
# other exception type, so these are re-raised as ToolError with their reason.
ANTICIPATED_ERRORS = (
    ValueError,
    RuntimeError,
    requests.RequestException,
    postgrest_auth.InvalidCredentials,
    postgrest_auth.LoginLocked,
    api_client.LoginUnavailable,
)

# The JWT lasts 24 hours and this server can run for days.
TOKEN_SECONDS = 12 * 3600
_session: dict = {"token": "", "at": 0.0}


# %%
# Helpers #


def token() -> str:
    if not _session["token"] or time.time() - float(_session["at"]) > TOKEN_SECONDS:
        username = os.environ.get("LOAD_LOG_USERNAME")
        password = os.environ.get("LOAD_LOG_PASSWORD")
        if not (username and password):
            raise RuntimeError("LOAD_LOG_USERNAME / LOAD_LOG_PASSWORD are not set")
        _session["token"] = api_client.login(username, password)
        _session["at"] = time.time()
    return str(_session["token"])


def tool(description):
    def register(function):
        @functools.wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except requests.HTTPError as error:
                detail = error.response.text[:300] if error.response is not None else ""
                raise ToolError(f"{error} {detail}".strip()) from error
            except ANTICIPATED_ERRORS as error:
                raise ToolError(str(error) or type(error).__name__) from error

        return server.tool(description=description)(wrapped)

    return register


def day_of(text: str) -> date:
    return date.fromisoformat(text) if text else date.today()


def optional_day(text: str) -> date | None:
    return date.fromisoformat(text) if text else None


def nutrition_given(**values) -> dict:
    """The nutrition arguments a caller actually passed (-1 means not given)."""
    return {key: value for key, value in values.items() if value >= 0}


def day_summary(day: date) -> dict:
    """What a write reports back about its day: the totals eaten and where the
    calories stand against the goal."""
    entries = api_client.get_entries(token(), day)
    return {
        "day_totals": food.totals(entries),
        "day_calories": api_client.day_budget(token(), day, entries),
    }


def slim_entry(entry: dict) -> dict:
    """A diary entry as a tool shows it: what was eaten, in words and numbers."""
    out = {
        "entry_id": entry["id"],
        "date": entry["eaten_on"],
        "meal": entry["meal"],
        "food_id": entry["food_id"],
        "name": entry["name"],
        "brand": (entry.get("foods") or {}).get("brand"),
        "amount": food.describe_amount(entry),
        "place": entry["place"],
        "note": entry["note"],
        **{key: entry[key] for key in food.NUTRIENTS},
    }
    mods = entry.get("food_entry_mods") or []
    if mods:
        out["modifications"] = [
            {"action": m["action"], "name": m["name"], "calories": m["calories"]}
            for m in mods
        ]
    return {key: value for key, value in out.items() if value is not None}


def slim_food(item: dict) -> dict:
    out = {
        "food_id": item["id"],
        "name": item["name"],
        "brand": item["brand"],
        "one_serving": item["serving_label"],
        **{key: item[key] for key in food.NUTRIENTS},
        "units": {"serving": 1, **food.units_map(item["food_units"])},
        "usual_amount": (
            f"{float(item['usual_quantity']):g} {item['usual_unit']}"
            if item["usual_quantity"] is not None
            else None
        ),
        "parts": [
            {"name": c["name"], "calories": c["calories"]}
            for c in item["food_components"]
        ],
        "source": item["source"],
        "note": item["note"],
        "times_logged": item.get("times_logged"),
        "last_logged": item.get("last_logged"),
    }
    return {key: value for key, value in out.items() if value not in (None, [])}


# %%
# Food tools #


@tool(
    description=(
        "Search the user's own foods by words in the name or brand, most-logged first. Use this before "
        "anything else when logging: each result has the nutrition for one serving, the units it can be "
        "logged in, its usual amount, its removable parts, and when and how it was last logged."
    )
)
def food_search(query: str, max_results: int = 10) -> list:
    found = api_client.search_foods(token(), query, limit=max(1, min(max_results, 50)))
    return [slim_food(item) for item in found]


@tool(
    description=(
        "Create a food, or change one (pass food_id and only what changes). Nutrition is for ONE serving; "
        "say what a serving is in serving_label ('1 cup prepared'). units maps a unit to how many servings "
        'one of it is, e.g. {"box": 3.5, "g": 0.0143}; weights and volumes convert among themselves, so '
        "one of each kind is enough. parts lists what can be left off, each {name, calories, ...} per "
        "serving. usual_quantity and usual_unit set the amount suggested next time; set them only when the "
        "user says what they usually have. source names where the numbers came from (e.g. 'usda', "
        "'open food facts', 'restaurant site', 'estimate') and source_ref that source's id or URL."
    )
)
def food_save(
    food_id: int = 0,
    name: str = "",
    brand: str = "",
    serving_label: str = "",
    calories: float = -1,
    fat_g: float = -1,
    protein_g: float = -1,
    carbs_g: float = -1,
    sat_fat_g: float = -1,
    sugars_g: float = -1,
    fiber_g: float = -1,
    cholesterol_mg: float = -1,
    sodium_mg: float = -1,
    units: dict[str, float] | None = None,
    parts: list[dict] | None = None,
    usual_quantity: float = 0,
    usual_unit: str = "",
    source: str = "",
    source_ref: str = "",
    note: str = "",
) -> dict:
    fields: dict = nutrition_given(
        calories=calories,
        fat_g=fat_g,
        protein_g=protein_g,
        carbs_g=carbs_g,
        sat_fat_g=sat_fat_g,
        sugars_g=sugars_g,
        fiber_g=fiber_g,
        cholesterol_mg=cholesterol_mg,
        sodium_mg=sodium_mg,
    )
    text = {
        "name": name,
        "brand": brand,
        "serving_label": serving_label,
        "usual_unit": usual_unit,
        "source_ref": source_ref,
        "note": note,
    }
    fields.update({key: value.strip() for key, value in text.items() if value.strip()})
    if usual_quantity > 0:
        if not usual_unit.strip():
            raise ValueError("usual_quantity needs usual_unit")
        fields["usual_quantity"] = usual_quantity
    if source.strip() or not food_id:
        fields["source"] = source.strip() or "agent"
    saved = api_client.save_food(
        token(), fields, units=units, components=parts, food_id=food_id or None
    )
    return slim_food(saved)


@tool(
    description=(
        "Log a food the user ate. quantity and unit are the amount as said (0.5 'box', 150 'g', 2 'slice'); "
        "leave quantity 0 to use the food's usual amount. portion is the share of that amount eaten and "
        "portion_of whose it was (half of a wife's plate: portion 0.5, portion_of 'wife'). place is the "
        "restaurant, when there is one. modifications is a list of {action, name, calories, ...}: action "
        "'remove' or 'add' with the part's numbers for one serving, or 'swap' with the signed net change; "
        "a 'remove' naming one of the food's recorded parts needs no numbers. Returns the entry and the "
        "day's totals."
    )
)
def food_log(
    food_id: int,
    meal: str,
    quantity: float = 0,
    unit: str = "",
    day: str = "",
    portion: float = 1,
    portion_of: str = "",
    place: str = "",
    modifications: list[dict] | None = None,
    note: str = "",
) -> dict:
    if quantity <= 0:
        item = api_client.get_food(token(), food_id)
        if item is None:
            raise ValueError(f"there is no food {food_id}")
        if item["usual_quantity"] is None:
            raise ValueError(
                f"'{item['name']}' has no usual amount: give quantity and unit"
            )
        quantity, unit = float(item["usual_quantity"]), item["usual_unit"]
    entry = api_client.add_entry(
        token(),
        food_id,
        quantity,
        unit or "serving",
        meal,
        day_of(day),
        portion=portion,
        portion_of=portion_of.strip() or None,
        place=place.strip() or None,
        mods=modifications,
        note=note.strip() or None,
        source="agent",
    )
    return {
        "logged": slim_entry(entry),
        **day_summary(day_of(day)),
    }


@tool(
    description=(
        "One day of the diary: every entry grouped by meal, with totals per meal and for the day."
    )
)
def food_day(day: str = "") -> dict:
    entries = api_client.get_entries(token(), day_of(day))
    return {
        "date": day_of(day).isoformat(),
        "calories": api_client.day_budget(token(), day_of(day), entries),
        "activity": api_client.get_activities(token(), day_of(day)),
        "totals": food.totals(entries),
        "meals": {
            meal: {
                "totals": food.totals(rows),
                "entries": [slim_entry(e) for e in rows],
            }
            for meal, rows in food.by_meal(entries).items()
        },
    }


@tool(
    description=(
        "How the user is doing: the day's calories and protein against the goal, and the 7 days ending "
        "that day, each over or under its own budget (goal plus that day's activity). A day with nothing "
        "logged is not counted as under. meal_plan splits the day: breakfast and lunch each have a target, "
        "dinner and snacks get what is left, which is the number to pick dinner by. Also writes the same "
        "thing as a page and returns its path as html_path: show that page to the user after logging food, "
        "or when they ask how they are doing."
    )
)
def food_summary(day: str = "", days: int = 7) -> dict:
    end = day_of(day)
    start = end - timedelta(days=max(1, min(days, 31)) - 1)
    entries = api_client.get_entries(token(), start, end)
    week = food.week_days(
        api_client.get_goals(token()),
        api_client.get_activities(token(), start, end),
        entries,
        start,
        end,
    )
    today_entries = [e for e in entries if e["eaten_on"] == end.isoformat()]
    folder = os.path.join(tempfile.gettempdir(), "load_log")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"food_summary_{end.isoformat()}.html")
    with open(path, "w", encoding="utf-8") as page:
        page.write(food_report.render(week, today_entries))
    return {
        "date": end.isoformat(),
        "today": week[-1],
        "meal_plan": food.meal_plan(week[-1], today_entries),
        "meals": {
            meal: food.totals(rows)
            for meal, rows in food.by_meal(today_entries).items()
        },
        "week": week,
        "week_total": food.week_total(week),
        "html_path": path,
    }


@tool(
    description=(
        "Past diary entries, newest first. query matches words in the food name, place matches the "
        "restaurant; since / until are YYYY-MM-DD, both inclusive. Use it to answer 'what did I have at X' "
        "or 'how much of Y do I usually eat'."
    )
)
def food_history(
    query: str = "",
    place: str = "",
    since: str = "",
    until: str = "",
    max_results: int = 50,
) -> list:
    found = api_client.find_entries(
        token(),
        query=query,
        place=place,
        since=optional_day(since),
        until=optional_day(until),
        limit=max(1, min(max_results, 500)),
    )
    return [slim_entry(e) for e in found]


@tool(
    description=(
        "Log a past meal again, unchanged: amounts, portions, modifications and place. Name it by place "
        "(the most recent meal there) or by from_day and from_meal. skip_entry_ids leaves items out, which "
        "is how one item gets swapped: skip it here, then food_log the replacement. preview true shows what "
        "would be logged and writes nothing. day and meal say where the copy goes (default today, same meal)."
    )
)
def food_repeat(
    place: str = "",
    from_day: str = "",
    from_meal: str = "",
    day: str = "",
    meal: str = "",
    skip_entry_ids: list[int] | None = None,
    preview: bool = False,
) -> dict:
    if place.strip():
        original = api_client.last_order(token(), place)
    elif from_day and from_meal:
        original = [
            e
            for e in api_client.get_entries(token(), date.fromisoformat(from_day))
            if e["meal"] == from_meal.strip().lower()
        ]
    else:
        raise ValueError("give place, or from_day and from_meal")
    if not original:
        raise ValueError("nothing was logged there")
    chosen = [e for e in original if e["id"] not in (skip_entry_ids or [])]
    if preview:
        return {
            "would_log": [slim_entry(e) for e in chosen],
            "totals": food.totals(chosen),
        }
    copies = api_client.copy_entries(
        token(), chosen, day_of(day), meal=meal.strip() or None, source="agent"
    )
    return {
        "logged": [slim_entry(e) for e in copies],
        **day_summary(day_of(day)),
    }


@tool(
    description=(
        "Change an entry: quantity (same unit) or portion rescale its numbers; meal, day, place and note "
        "move or relabel it. Pass only what changes. To change the unit or the modifications, delete the "
        "entry and log it again."
    )
)
def food_entry_update(
    entry_id: int,
    quantity: float = 0,
    portion: float = 0,
    portion_of: str = "",
    meal: str = "",
    day: str = "",
    place: str = "",
    note: str = "",
) -> dict:
    changes: dict = {}
    if quantity > 0:
        changes["quantity"] = quantity
    if portion > 0:
        changes["portion"] = portion
    if day:
        changes["eaten_on"] = date.fromisoformat(day)
    text = {"portion_of": portion_of, "meal": meal, "place": place, "note": note}
    changes.update({key: value.strip() for key, value in text.items() if value.strip()})
    if not changes:
        raise ValueError("nothing to change")
    return slim_entry(api_client.update_entry(token(), entry_id, changes))


@tool(
    description=(
        "Hide an entry from the diary (restore true brings it back). Nothing is removed from the database."
    )
)
def food_entry_delete(entry_id: int, restore: bool = False) -> dict:
    api_client.set_entry_deleted(token(), entry_id, deleted=not restore)
    return {"entry_id": entry_id, "deleted": not restore}


# %%
# Goal and activity tools #


@tool(
    description=(
        "Set the user's daily calorie goal from a day onward (default today): the calories for a day with "
        "no exercise. Activity logged on a day is added on top. Earlier days keep the goal they had. "
        "protein_g is an optional daily protein goal; note says how the number was arrived at."
    )
)
def goal_set(
    calories: float, protein_g: float = -1, day: str = "", note: str = ""
) -> dict:
    return api_client.set_goal(
        token(),
        calories,
        day_of(day),
        protein_g=protein_g if protein_g >= 0 else None,
        note=note.strip() or None,
    )


@tool(
    description="Every calorie goal the user has had, oldest first, with the day each started."
)
def goal_history() -> list:
    return api_client.get_goals(token())


@tool(
    description=(
        "Log exercise: an activity and its minutes (weight lifting, 45). Its calories are added to that "
        "day's calorie budget. Leave calories out to work them out from the user's past sessions of the "
        "same activity (calories per minute x minutes); give them when the user states a number or the "
        "activity is new. Use the activity name activity_history already has. Returns the session and the "
        "day's calories."
    )
)
def activity_log(
    activity: str, minutes: float, calories: float = -1, day: str = "", note: str = ""
) -> dict:
    session = api_client.add_activity(
        token(),
        day_of(day),
        activity,
        minutes,
        calories=calories if calories >= 0 else None,
        note=note.strip() or None,
        source="agent",
    )
    return {
        "logged": session,
        "day_calories": api_client.day_budget(token(), day_of(day)),
    }


@tool(
    description=(
        "Past exercise sessions, newest first: activity, minutes and calories. activity matches words in "
        "the name; since / until are YYYY-MM-DD, both inclusive."
    )
)
def activity_history(
    activity: str = "", since: str = "", until: str = "", max_results: int = 50
) -> list:
    return api_client.find_activities(
        token(),
        activity=activity,
        since=optional_day(since),
        until=optional_day(until),
        limit=max(1, min(max_results, 500)),
    )


@tool(
    description="Hide an exercise session (restore true brings it back). Its calories leave that day's budget."
)
def activity_delete(session_id: int, restore: bool = False) -> dict:
    api_client.set_activity_deleted(token(), session_id, deleted=not restore)
    return {"session_id": session_id, "deleted": not restore}


# %%
# Weight tools #


@tool(
    description="Record the user's body weight in pounds for a day (default today), replacing that day's value."
)
def weight_log(weight_lbs: float, day: str = "") -> dict:
    if weight_lbs <= 0:
        raise ValueError("weight_lbs must be more than zero")
    return api_client.set_weight(token(), day_of(day), weight_lbs, source="agent")


@tool(
    description="The user's weigh-ins, oldest first. since / until are YYYY-MM-DD, both inclusive."
)
def weight_history(since: str = "", until: str = "") -> list:
    return api_client.get_weights(
        token(), since=optional_day(since), until=optional_day(until)
    )


# %%
# Entry point #


if __name__ == "__main__":
    with contextlib.redirect_stdout(sys.stderr):
        bootstrap.bootstrap_best_effort()
    server.run(transport="stdio")


# %%
