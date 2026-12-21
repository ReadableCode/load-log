# %%
# Imports #

import os
import re
from datetime import date, timedelta

import pandas as pd
import postgrest_auth
import psycopg2
import requests

import bootstrap
import config  # side effect: loads the repo .env into os.environ
import food

# %%
# Config #

# Shared client used by BOTH the Streamlit web app and the TUI. login() verifies
# the password in-process (postgrest-auth library, over the superuser connection)
# and returns a JWT; every data call then goes to PostgREST with that JWT as a
# Bearer token, so application data never touches Postgres directly. Tables are
# exposed at the schema root (e.g. /workout_sets) — paths are NOT prefixed with
# /load_log. Every request pins the schema via Accept-Profile/Content-Profile
# headers so nothing depends on load_log being first in the server's
# PGRST_DB_SCHEMAS.
POSTGREST_URL = os.environ.get("POSTGREST_URL", "https://pgrest.tinkernet.me").rstrip(
    "/"
)

# load-log's Postgres schema. login() reads load_log.users and mints the
# load_log_user role claim from it; it is also the profile PostgREST requests
# are pinned to (see _headers).
APP_SCHEMA = os.environ.get("APP_SCHEMA", "load_log")

# Network timeout (seconds) for every HTTP call.
TIMEOUT = 15


# %%
# Auth #


class LoginUnavailable(Exception):
    """Login could not be attempted: POSTGRES_* or the JWT secret is unset, the
    schema name is invalid, or the database is unreachable. str() carries the
    cause, for the web app's log and the TUI's exit message."""


def login(username: str, password: str, client_ip: str | None = None) -> str:
    """Verify credentials against load_log.users and return a signed JWT.

    Runs in-process through the postgrest-auth library over the superuser
    connection, the only role that can read load_log.users. The token is
    signed with PostgREST's secret (config.JWT_SECRET) and carries
    role=load_log_user, valid for 24 hours.

    Raises postgrest_auth.InvalidCredentials (wrong password, unknown or
    disabled user), postgrest_auth.LoginLocked (5 failures in 15 minutes per
    username or client IP; str() says how long the lock lasts), or
    LoginUnavailable.

    client_ip: the end user's IP, for the per-IP lockout key. The Streamlit
    app logs in server-side, so without it every visitor would share one key.
    """
    if not bootstrap.db_configured():
        raise LoginUnavailable(
            "POSTGRES_USER / POSTGRES_PASSWORD / POSTGRES_DB are not set"
        )
    if not config.JWT_SECRET:
        raise LoginUnavailable("POSTGREST_JWT_SECRET (or JWT_SECRET) is not set")
    try:
        return postgrest_auth.login(
            lambda: psycopg2.connect(bootstrap.superuser_dsn(), connect_timeout=10),
            APP_SCHEMA,
            username,
            password,
            jwt_secret=config.JWT_SECRET,
            client_ip=client_ip,
        )
    except (psycopg2.Error, ValueError) as exc:
        raise LoginUnavailable(str(exc).strip() or type(exc).__name__) from exc


# %%
# HTTP helpers #


def _headers(token: str, *, write: bool = False) -> dict:
    """Auth header for every PostgREST call. Pins the schema (Accept-Profile on
    reads, plus Content-Profile on writes) so requests never depend on schema
    order in PGRST_DB_SCHEMAS. On writes, ask PostgREST to return the affected
    rows so callers get the inserted/updated representation back."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept-Profile": APP_SCHEMA,
    }
    if write:
        headers["Content-Profile"] = APP_SCHEMA
        headers["Prefer"] = "return=representation"
        headers["Content-Type"] = "application/json"
    return headers


def _get(token: str, table: str, params: dict) -> list[dict]:
    resp = requests.get(
        f"{POSTGREST_URL}/{table}",
        headers=_headers(token),
        params=params,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _post(
    token: str,
    table: str,
    body,
    params: dict | None = None,
    resolution: str | None = None,
) -> list[dict]:
    """Insert one row or a list of rows. `resolution` turns the insert into an
    upsert on the columns named by params["on_conflict"]: 'ignore-duplicates'
    leaves an existing row alone, 'merge-duplicates' overwrites it."""
    headers = _headers(token, write=True)
    if resolution:
        headers["Prefer"] += f",resolution={resolution}"
    resp = requests.post(
        f"{POSTGREST_URL}/{table}",
        headers=headers,
        params=params or {},
        json=body,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else []


def _get_all(token: str, table: str, params: dict, page: int = 1000) -> list[dict]:
    """Every row a read matches, fetched a page at a time, so a server-side row
    cap (PostgREST's db-max-rows) cannot cut a long history short unnoticed.
    `params` must carry an `order` that is stable across pages."""
    rows: list[dict] = []
    while True:
        chunk = _get(
            token, table, {**params, "limit": str(page), "offset": str(len(rows))}
        )
        rows.extend(chunk)
        if len(chunk) < page:
            return rows


def _patch(token: str, table: str, params: dict, body: dict) -> list[dict]:
    resp = requests.patch(
        f"{POSTGREST_URL}/{table}",
        headers=_headers(token, write=True),
        params=params,
        json=body,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else []


def _delete(token: str, table: str, params: dict) -> list[dict]:
    resp = requests.delete(
        f"{POSTGREST_URL}/{table}",
        headers=_headers(token, write=True),
        params=params,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else []


# %%
# Habits CRUD (mirrors habits.py) #


def get_all_habits(token: str) -> list[dict]:
    """Habits in the user's chosen display order. Rows predating the
    sort_order column (NULL) sort last, then by creation order."""
    return _get(
        token,
        "habits",
        {
            "select": "id,name,created_at,sort_order",
            "order": "sort_order.asc.nullslast,created_at.asc,id.asc",
        },
    )


def add_habit(token: str, name: str) -> dict:
    """Insert a habit at the end of the display order (max sort_order + 1)."""
    existing = _get(
        token,
        "habits",
        {"select": "sort_order", "order": "sort_order.desc.nullslast", "limit": "1"},
    )
    next_order = (existing[0]["sort_order"] if existing else None) or 0
    rows = _post(
        token,
        "habits",
        {"name": name, "sort_order": next_order + 1},
        params={"select": "id,name,created_at,sort_order"},
    )
    return rows[0] if rows else {}


def move_habit(token: str, habit_id: int, direction: int) -> bool:
    """Swap a habit with its neighbor in the display order.

    direction is -1 (up) or +1 (down). Returns False when the habit is already
    at that edge (or unknown). Rewrites sort_order as the positional index
    1..N for any row that is off, which also normalizes NULLs/duplicates left
    over from before the column existed.
    """
    habits = get_all_habits(token)
    ids = [h["id"] for h in habits]
    if habit_id not in ids:
        return False
    i = ids.index(habit_id)
    j = i + direction
    if j < 0 or j >= len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]

    current = {h["id"]: h.get("sort_order") for h in habits}
    for position, hid in enumerate(ids, start=1):
        if current[hid] != position:
            _patch(token, "habits", {"id": f"eq.{hid}"}, {"sort_order": position})
    return True


def delete_habit(token: str, habit_id: int) -> None:
    _delete(token, "habits", {"id": f"eq.{habit_id}"})


# %%
# Completions (mirrors habits.py) #


def get_completions(token: str, habit_id: int, days: int = 365) -> list[date]:
    cutoff = date.today() - timedelta(days=days)
    rows = _get(
        token,
        "habit_completions",
        {
            "select": "completed_date",
            "habit_id": f"eq.{habit_id}",
            "completed_date": f"gte.{cutoff.isoformat()}",
            "order": "completed_date.asc",
        },
    )
    return [date.fromisoformat(r["completed_date"]) for r in rows]


def toggle_completion(token: str, habit_id: int, target_date: date) -> bool:
    """Toggle a completion. Returns True if now completed, False if removed.

    Mirrors habits.toggle_completion: delete-if-present, else insert.
    """
    deleted = _delete(
        token,
        "habit_completions",
        {
            "habit_id": f"eq.{habit_id}",
            "completed_date": f"eq.{target_date.isoformat()}",
            "select": "id",
        },
    )
    if deleted:
        return False
    _post(
        token,
        "habit_completions",
        {"habit_id": habit_id, "completed_date": target_date.isoformat()},
    )
    return True


def get_current_streak(token: str, habit_id: int, today: date | None = None) -> int:
    """Consecutive completed days ending today (or yesterday if today not done).

    Mirrors habits.get_current_streak but sources completions over HTTP.
    """
    completions = set(get_completions(token, habit_id, days=400))
    if today is None:
        today = date.today()
    if today not in completions and (today - timedelta(days=1)) not in completions:
        return 0
    cursor = today if today in completions else today - timedelta(days=1)
    streak = 0
    while cursor in completions:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


# %%
# Exercises (mirrors workouts.py) #


def get_all_exercises(token: str) -> list[dict]:
    return _get(token, "exercises", {"select": "id,name", "order": "name.asc"})


def get_or_create_exercise(token: str, name: str) -> dict:
    """Case-insensitive lookup, insert if missing. Mirrors workouts.get_or_create_exercise."""
    normalized = name.strip()
    # PostgREST `ilike` is case-insensitive; escape nothing fancy — exercise
    # names are plain words. Match the whole string (no wildcards).
    existing = _get(
        token,
        "exercises",
        {"select": "id,name", "name": f"ilike.{normalized}", "limit": "1"},
    )
    if existing:
        return existing[0]
    rows = _post(token, "exercises", {"name": normalized}, params={"select": "id,name"})
    return rows[0] if rows else {}


# %%
# Sets (mirrors workouts.py) #


def add_set(
    token: str,
    workout_date: date,
    exercise_id: int,
    reps: int,
    weight_lbs: float,
) -> dict:
    """Append one set, auto-assigning set_number as next within (date, exercise).

    Mirrors workouts.add_set. The next set_number is derived client-side from a
    read of the existing sets, then inserted.
    """
    existing = _get(
        token,
        "workout_sets",
        {
            "select": "set_number",
            "workout_date": f"eq.{workout_date.isoformat()}",
            "exercise_id": f"eq.{exercise_id}",
            "order": "set_number.desc",
            "limit": "1",
        },
    )
    next_num = (existing[0]["set_number"] if existing else 0) + 1
    rows = _post(
        token,
        "workout_sets",
        {
            "workout_date": workout_date.isoformat(),
            "exercise_id": exercise_id,
            "set_number": next_num,
            "reps": reps,
            "weight_lbs": weight_lbs,
        },
    )
    return rows[0] if rows else {}


def delete_set(token: str, set_id: int) -> None:
    """Delete a set and renumber the survivors so the visible 1..N stays
    sequential. Mirrors workouts.delete_set (the renumber is done client-side
    here since PostgREST has no window-function UPDATE)."""
    target = _get(
        token,
        "workout_sets",
        {
            "select": "workout_date,exercise_id",
            "id": f"eq.{set_id}",
            "limit": "1",
        },
    )
    if not target:
        return
    workout_date = target[0]["workout_date"]
    exercise_id = target[0]["exercise_id"]

    _delete(token, "workout_sets", {"id": f"eq.{set_id}"})

    survivors = _get(
        token,
        "workout_sets",
        {
            "select": "id,set_number",
            "workout_date": f"eq.{workout_date}",
            "exercise_id": f"eq.{exercise_id}",
            "order": "set_number.asc,id.asc",
        },
    )
    for new_num, row in enumerate(survivors, start=1):
        if row["set_number"] != new_num:
            _patch(
                token,
                "workout_sets",
                {"id": f"eq.{row['id']}"},
                {"set_number": new_num},
            )


def update_set(token: str, set_id: int, reps: int, weight_lbs: float) -> dict | None:
    """Patch reps/weight on an existing set. Mirrors workouts.update_set."""
    rows = _patch(
        token,
        "workout_sets",
        {"id": f"eq.{set_id}"},
        {"reps": reps, "weight_lbs": weight_lbs},
    )
    return rows[0] if rows else None


def get_sets_for_date(token: str, workout_date: date) -> list[dict]:
    """Sets on a date, joined to exercise name. Mirrors workouts.get_sets_for_date.

    Uses a PostgREST embedded resource (exercises!inner) to pull the exercise
    name in one request, then flattens it to match the dict shape callers expect.
    """
    rows = _get(
        token,
        "workout_sets",
        {
            "select": "id,exercise_id,set_number,reps,weight_lbs,exercises(name)",
            "workout_date": f"eq.{workout_date.isoformat()}",
            "order": "exercise_id.asc,set_number.asc",
        },
    )
    return [
        {
            "id": r["id"],
            "exercise_name": (r.get("exercises") or {}).get("name"),
            "exercise_id": r["exercise_id"],
            "set_number": r["set_number"],
            "reps": r["reps"],
            "weight_lbs": r["weight_lbs"],
        }
        for r in rows
    ]


def get_last_workout_for_exercise(
    token: str, exercise_id: int, before_date: date | None = None
) -> list[dict]:
    """Sets from the most recent prior date that included this exercise.

    Mirrors workouts.get_last_workout_for_exercise. PostgREST can't do a
    correlated MAX subquery, so we find the latest date with a small ordered
    read, then fetch that day's sets.
    """
    params = {
        "select": "workout_date",
        "exercise_id": f"eq.{exercise_id}",
        "order": "workout_date.desc",
        "limit": "1",
    }
    if before_date is not None:
        params["workout_date"] = f"lt.{before_date.isoformat()}"
    latest = _get(token, "workout_sets", params)
    if not latest:
        return []
    last_date = latest[0]["workout_date"]

    rows = _get(
        token,
        "workout_sets",
        {
            "select": "set_number,reps,weight_lbs,workout_date",
            "workout_date": f"eq.{last_date}",
            "exercise_id": f"eq.{exercise_id}",
            "order": "set_number.asc",
        },
    )
    return [
        {
            "set_number": r["set_number"],
            "reps": r["reps"],
            "weight_lbs": r["weight_lbs"],
            "workout_date": date.fromisoformat(r["workout_date"]),
        }
        for r in rows
    ]


def get_exercise_history(
    token: str, exercise_id: int, limit_days: int = 365
) -> pd.DataFrame:
    """Per-set history for an exercise. Mirrors workouts.get_exercise_history."""
    cutoff = date.today() - timedelta(days=limit_days)
    rows = _get(
        token,
        "workout_sets",
        {
            "select": "id,workout_date,set_number,reps,weight_lbs",
            "exercise_id": f"eq.{exercise_id}",
            "workout_date": f"gte.{cutoff.isoformat()}",
            "order": "workout_date.asc,set_number.asc",
        },
    )
    df = pd.DataFrame(
        rows, columns=["id", "workout_date", "set_number", "reps", "weight_lbs"]
    )
    if not df.empty:
        df["workout_date"] = pd.to_datetime(df["workout_date"])
    return df


# %%
# Volume (mirrors workouts.py) #


def get_volume_by_date(token: str, days: int = 365) -> dict[date, float]:
    """{date: sum(reps * weight_lbs)} across the window.

    Mirrors workouts.get_volume_by_date. PostgREST has no GROUP BY without a DB
    view, so we pull the raw sets in the window and aggregate client-side.
    """
    cutoff = date.today() - timedelta(days=days)
    rows = _get(
        token,
        "workout_sets",
        {
            "select": "workout_date,reps,weight_lbs",
            "workout_date": f"gte.{cutoff.isoformat()}",
        },
    )
    totals: dict[date, float] = {}
    for r in rows:
        d = date.fromisoformat(r["workout_date"])
        totals[d] = totals.get(d, 0.0) + float(r["reps"]) * float(r["weight_lbs"])
    return totals


def get_workout_dates(token: str, days: int = 365) -> list[date]:
    """Distinct dates with logged sets, ascending. Mirrors workouts.get_workout_dates."""
    cutoff = date.today() - timedelta(days=days)
    rows = _get(
        token,
        "workout_sets",
        {
            "select": "workout_date",
            "workout_date": f"gte.{cutoff.isoformat()}",
            "order": "workout_date.asc",
        },
    )
    return sorted({date.fromisoformat(r["workout_date"]) for r in rows})


# %%
# Progressive Overload (mirrors workouts.py) #


def suggest_next_weight(
    token: str, exercise_id: int, current_date: date
) -> float | None:
    """Compare current_date's sets to the prior workout's for this exercise.

    Mirrors workouts.suggest_next_weight exactly, sourcing data over HTTP.
    """
    previous = get_last_workout_for_exercise(
        token, exercise_id, before_date=current_date
    )
    if not previous:
        return None

    prev_max_weight = max(s["weight_lbs"] for s in previous)

    current = [
        s
        for s in get_sets_for_date(token, current_date)
        if s["exercise_id"] == exercise_id
    ]
    if not current:
        return prev_max_weight

    prev_by_set = {s["set_number"]: s for s in previous}
    for s in current:
        prev = prev_by_set.get(s["set_number"])
        if prev is not None and s["reps"] < prev["reps"]:
            return prev_max_weight
    return round(prev_max_weight + 5.0, 2)


# %%
# Body weight #


def get_weights(
    token: str, since: date | None = None, until: date | None = None
) -> list[dict]:
    """Weigh-ins, oldest first: measured_on, weight_lbs, source."""
    params = {
        "select": "measured_on,weight_lbs,source",
        "order": "measured_on.asc",
    }
    bounds = []
    if since is not None:
        bounds.append(f"measured_on.gte.{since.isoformat()}")
    if until is not None:
        bounds.append(f"measured_on.lte.{until.isoformat()}")
    if bounds:
        params["and"] = f"({','.join(bounds)})"
    return _get_all(token, "body_weights", params)


def set_weight(
    token: str, measured_on: date, weight_lbs: float, source: str = "manual"
) -> dict:
    """Record the weight for a day, replacing that day's earlier value."""
    rows = _post(
        token,
        "body_weights",
        {
            "measured_on": measured_on.isoformat(),
            "weight_lbs": weight_lbs,
            "source": source,
        },
        params={"on_conflict": "measured_on"},
        resolution="merge-duplicates",
    )
    return rows[0] if rows else {}


def delete_weight(token: str, measured_on: date) -> None:
    _delete(token, "body_weights", {"measured_on": f"eq.{measured_on.isoformat()}"})


# %%
# Foods #

FOOD_SELECT = "*,food_units(unit,servings_per_unit),food_components(*)"
ENTRY_SELECT = "*,food_entry_mods(*),foods(brand)"
FOOD_FIELDS = (
    "name",
    "brand",
    "serving_label",
    *food.NUTRIENTS,
    "usual_quantity",
    "usual_unit",
    "source",
    "source_ref",
    "note",
    "archived",
)


def _words_filter(query: str, columns: tuple[str, ...]) -> str | None:
    """A PostgREST `and` filter matching rows where every word of `query`
    appears in at least one of `columns`, case-insensitively."""
    words = re.findall(r"[\w'&%.-]+", query or "")
    if not words:
        return None
    clauses = []
    for word in words:
        alternatives = ",".join(f'{column}.ilike."*{word}*"' for column in columns)
        clauses.append(f"or({alternatives})")
    return f"({','.join(clauses)})"


def _in_list(ids) -> str:
    return f"in.({','.join(str(i) for i in ids)})"


def search_foods(token: str, query: str, limit: int = 10) -> list[dict]:
    """Foods whose name or brand holds every word of `query`, most-logged first.

    Each food carries its units and components, plus `times_logged` and
    `last_logged` (the newest diary entry's date, amount, meal and place) so a
    caller can tell the everyday food from a one-off of the same name."""
    params = {
        "select": FOOD_SELECT,
        "archived": "is.false",
        "order": "id.asc",
        "limit": "200",
    }
    words = _words_filter(query, ("name", "brand"))
    if words:
        params["and"] = words
    foods = _get(token, "foods", params)
    if not foods:
        return []
    entries = _get_all(
        token,
        "food_entries",
        {
            "select": "food_id,eaten_on,meal,quantity,unit,portion,place",
            "food_id": _in_list(f["id"] for f in foods),
            "deleted": "is.false",
            "order": "eaten_on.desc,id.desc",
        },
    )
    for item in foods:
        mine = [e for e in entries if e["food_id"] == item["id"]]
        item["times_logged"] = len(mine)
        item["last_logged"] = (
            {k: v for k, v in mine[0].items() if k != "food_id"} if mine else None
        )
    foods.sort(
        key=lambda f: (
            f["times_logged"],
            (f["last_logged"] or {}).get("eaten_on", ""),
        ),
        reverse=True,
    )
    return foods[:limit]


def get_food(token: str, food_id: int) -> dict | None:
    rows = _get(token, "foods", {"select": FOOD_SELECT, "id": f"eq.{food_id}"})
    return rows[0] if rows else None


def save_food(
    token: str,
    fields: dict,
    units: dict[str, float] | None = None,
    components: list[dict] | None = None,
    food_id: int | None = None,
) -> dict:
    """Create a food, or change the given fields of an existing one.

    `fields` holds foods columns; nutrition is for ONE serving. `units` maps a
    unit to its servings per unit and `components` lists the food's parts with
    their nutrition per serving. Both are added to what the food already has,
    replacing a unit or component of the same name and leaving the rest.
    """
    body = {k: v for k, v in fields.items() if k in FOOD_FIELDS}
    if "usual_unit" in body and body["usual_unit"]:
        body["usual_unit"] = food.normalize_unit(body["usual_unit"])
    if food_id is None:
        if not (body.get("name") or "").strip() or body.get("calories") is None:
            raise ValueError("a new food needs a name and its calories per serving")
        food_id = _post(token, "foods", body)[0]["id"]
    elif body:
        if not _patch(token, "foods", {"id": f"eq.{food_id}"}, body):
            raise ValueError(f"there is no food {food_id}")
    if units:
        _post(
            token,
            "food_units",
            [
                {
                    "food_id": food_id,
                    "unit": food.normalize_unit(unit),
                    "servings_per_unit": per_unit,
                }
                for unit, per_unit in units.items()
            ],
            params={"on_conflict": "food_id,unit"},
            resolution="merge-duplicates",
        )
    if components:
        _post(
            token,
            "food_components",
            [
                {
                    "food_id": food_id,
                    "name": part["name"].strip(),
                    **{key: part.get(key) for key in food.NUTRIENTS},
                }
                for part in components
            ],
            params={"on_conflict": "food_id,name"},
            resolution="merge-duplicates",
        )
    saved = get_food(token, food_id)
    if saved is None:
        raise ValueError(f"there is no food {food_id}")
    return saved


# %%
# Food diary #


def get_entries(
    token: str,
    start: date,
    end: date | None = None,
    include_deleted: bool = False,
) -> list[dict]:
    """Diary entries from `start` through `end` (one day when `end` is omitted),
    in the order they were logged, each with its modifications."""
    end = end or start
    params = {
        "select": ENTRY_SELECT,
        "and": f"(eaten_on.gte.{start.isoformat()},eaten_on.lte.{end.isoformat()})",
        "order": "eaten_on.asc,id.asc",
    }
    if not include_deleted:
        params["deleted"] = "is.false"
    return _get_all(token, "food_entries", params)


def find_entries(
    token: str,
    query: str = "",
    place: str = "",
    since: date | None = None,
    until: date | None = None,
    limit: int = 50,
) -> list[dict]:
    """Past diary entries, newest first. `query` matches words in the logged
    name; `place` matches anywhere in where it was eaten."""
    params = {
        "select": ENTRY_SELECT,
        "deleted": "is.false",
        "order": "eaten_on.desc,id.desc",
        "limit": str(limit),
    }
    clauses = []
    words = _words_filter(query, ("name",))
    if words:
        clauses.append(words[1:-1])
    if since is not None:
        clauses.append(f"eaten_on.gte.{since.isoformat()}")
    if until is not None:
        clauses.append(f"eaten_on.lte.{until.isoformat()}")
    if clauses:
        params["and"] = f"({','.join(clauses)})"
    if place.strip():
        params["place"] = f"ilike.*{place.strip()}*"
    return _get(token, "food_entries", params)


def _insert_entry(token: str, entry: dict, mod_rows: list[dict]) -> dict:
    """Insert an entry and its modifications. The two writes are separate
    requests, so an entry whose modifications fail to save is taken back out
    rather than left claiming numbers nothing explains."""
    saved = _post(token, "food_entries", entry)[0]
    if mod_rows:
        try:
            _post(
                token,
                "food_entry_mods",
                [{**row, "entry_id": saved["id"]} for row in mod_rows],
            )
        except requests.RequestException:
            _delete(token, "food_entries", {"id": f"eq.{saved['id']}"})
            raise
    rows = _get(
        token, "food_entries", {"select": ENTRY_SELECT, "id": f"eq.{saved['id']}"}
    )
    return rows[0]


def add_entry(
    token: str,
    food_id: int,
    quantity: float,
    unit: str,
    meal: str,
    eaten_on: date,
    portion: float = 1.0,
    portion_of: str | None = None,
    place: str | None = None,
    mods: list[dict] | None = None,
    note: str | None = None,
    source: str = "manual",
) -> dict:
    """Log one food: (food x amount + modifications) x portion.

    `quantity` and `unit` are the amount as said (0.5 'box'); the unit must be
    'serving', one the food defines, or a weight or volume convertible to one it
    defines. `portion` is the share of that amount eaten and `portion_of` whose
    plate it came from. `mods` are food.build_mod() inputs. Logging never
    changes the food's usual amount.
    """
    meal = (meal or "").strip().lower()
    if meal not in food.MEALS:
        raise ValueError(f"meal is one of {', '.join(food.MEALS)}")
    item = get_food(token, food_id)
    if item is None:
        raise ValueError(f"there is no food {food_id}")
    servings = food.resolve_servings(quantity, unit, food.units_map(item["food_units"]))
    mod_rows = [
        food.build_mod(mod, servings, item["food_components"]) for mod in mods or []
    ]
    entry = {
        "eaten_on": eaten_on.isoformat(),
        "meal": meal,
        "food_id": food_id,
        "name": item["name"],
        "quantity": quantity,
        "unit": food.normalize_unit(unit),
        "servings": round(servings, 4),
        "portion": portion,
        "portion_of": portion_of or None,
        "place": place or None,
        "note": note or None,
        "source": source,
        **food.entry_nutrition(item, servings, portion, mod_rows),
    }
    return _insert_entry(token, entry, mod_rows)


def update_entry(token: str, entry_id: int, changes: dict) -> dict:
    """Change an entry's quantity, portion, portion_of, meal, eaten_on, place or
    note. A new quantity (same unit) or portion rescales the entry's numbers and
    its modifications. To change the unit or the modifications, delete the entry
    and log it again."""
    allowed = {
        "quantity",
        "portion",
        "portion_of",
        "meal",
        "eaten_on",
        "place",
        "note",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise ValueError(f"an entry's {', '.join(sorted(unknown))} cannot be changed")
    rows = _get(token, "food_entries", {"select": ENTRY_SELECT, "id": f"eq.{entry_id}"})
    if not rows:
        raise ValueError(f"there is no entry {entry_id}")
    entry = rows[0]
    body = dict(changes)
    if "meal" in body:
        body["meal"] = (body["meal"] or "").strip().lower()
        if body["meal"] not in food.MEALS:
            raise ValueError(f"meal is one of {', '.join(food.MEALS)}")
    if isinstance(body.get("eaten_on"), date):
        body["eaten_on"] = body["eaten_on"].isoformat()

    amount = float(body.get("quantity", entry["quantity"])) / float(entry["quantity"])
    share = float(body.get("portion", entry["portion"])) / float(entry["portion"])
    if amount <= 0 or share <= 0:
        raise ValueError("quantity and portion must be more than zero")
    if amount != 1 or share != 1:
        body.update(food.scaled(entry, amount * share))
    if amount != 1:
        if entry["servings"] is not None:
            body["servings"] = round(float(entry["servings"]) * amount, 4)
        for mod in entry["food_entry_mods"]:
            _patch(
                token,
                "food_entry_mods",
                {"id": f"eq.{mod['id']}"},
                food.scaled(mod, amount),
            )
    if body:
        _patch(token, "food_entries", {"id": f"eq.{entry_id}"}, body)
    return _get(
        token, "food_entries", {"select": ENTRY_SELECT, "id": f"eq.{entry_id}"}
    )[0]


def set_entry_deleted(token: str, entry_id: int, deleted: bool = True) -> None:
    """Hide an entry from the diary, or bring it back. Nothing is removed."""
    if not _patch(
        token, "food_entries", {"id": f"eq.{entry_id}"}, {"deleted": deleted}
    ):
        raise ValueError(f"there is no entry {entry_id}")


def last_order(token: str, place: str, before: date | None = None) -> list[dict]:
    """Everything logged at the most recent meal at `place` (matched anywhere in
    the recorded place, case-insensitively), optionally before a date."""
    params = {
        "select": "eaten_on,meal,place",
        "deleted": "is.false",
        "place": f"ilike.*{place.strip()}*",
        "order": "eaten_on.desc,id.desc",
        "limit": "1",
    }
    if before is not None:
        params["eaten_on"] = f"lt.{before.isoformat()}"
    latest = _get(token, "food_entries", params)
    if not latest:
        return []
    return _get(
        token,
        "food_entries",
        {
            "select": ENTRY_SELECT,
            "deleted": "is.false",
            "eaten_on": f"eq.{latest[0]['eaten_on']}",
            "meal": f"eq.{latest[0]['meal']}",
            "place": f"eq.{latest[0]['place']}",
            "order": "id.asc",
        },
    )


def copy_entries(
    token: str,
    entries: list[dict],
    eaten_on: date,
    meal: str | None = None,
    source: str = "manual",
) -> list[dict]:
    """Log `entries` again on another day, exactly as they were: same amounts,
    portions, modifications, place and numbers. `meal` moves them to another
    meal; omitted, each keeps its own."""
    if meal is not None:
        meal = meal.strip().lower()
        if meal not in food.MEALS:
            raise ValueError(f"meal is one of {', '.join(food.MEALS)}")
    carried = (
        "food_id",
        "name",
        "quantity",
        "unit",
        "servings",
        "portion",
        "portion_of",
        "place",
        "note",
        *food.NUTRIENTS,
    )
    copies = []
    for entry in entries:
        body = {key: entry[key] for key in carried}
        body.update(
            eaten_on=eaten_on.isoformat(), meal=meal or entry["meal"], source=source
        )
        mod_rows = [
            {key: mod[key] for key in ("action", "name", *food.NUTRIENTS)}
            for mod in entry.get("food_entry_mods") or []
        ]
        copies.append(_insert_entry(token, body, mod_rows))
    return copies


# %%
# Calorie goal #


def get_goal(token: str, day: date) -> dict | None:
    """The calorie goal in force on `day`: the newest one that had started."""
    rows = _get(
        token,
        "calorie_goals",
        {
            "select": "effective_from,calories,protein_g,note",
            "effective_from": f"lte.{day.isoformat()}",
            "order": "effective_from.desc",
            "limit": "1",
        },
    )
    return rows[0] if rows else None


def get_goals(token: str) -> list[dict]:
    """Every calorie goal there has been, oldest first."""
    return _get_all(
        token,
        "calorie_goals",
        {
            "select": "effective_from,calories,protein_g,note",
            "order": "effective_from.asc",
        },
    )


def set_goal(
    token: str,
    calories: float,
    effective_from: date,
    protein_g: float | None = None,
    note: str | None = None,
) -> dict:
    """Set the calorie goal from a day onward (for a day with no activity).
    Earlier days keep the goal they had; a goal already starting that day is
    replaced."""
    if calories <= 0:
        raise ValueError("calories must be more than zero")
    rows = _post(
        token,
        "calorie_goals",
        {
            "effective_from": effective_from.isoformat(),
            "calories": calories,
            "protein_g": protein_g,
            "note": note or None,
        },
        params={"on_conflict": "effective_from"},
        resolution="merge-duplicates",
    )
    return rows[0] if rows else {}


# %%
# Activity #

ACTIVITY_SELECT = "id,done_on,activity,minutes,calories,note,source"


def get_activities(token: str, start: date, end: date | None = None) -> list[dict]:
    """Activity sessions from `start` through `end` (one day when omitted)."""
    end = end or start
    return _get_all(
        token,
        "activity_sessions",
        {
            "select": ACTIVITY_SELECT,
            "and": f"(done_on.gte.{start.isoformat()},done_on.lte.{end.isoformat()})",
            "deleted": "is.false",
            "order": "done_on.asc,id.asc",
        },
    )


def find_activities(
    token: str,
    activity: str = "",
    since: date | None = None,
    until: date | None = None,
    limit: int = 50,
) -> list[dict]:
    """Past sessions, newest first. `activity` matches words in the name."""
    params = {
        "select": ACTIVITY_SELECT,
        "deleted": "is.false",
        "order": "done_on.desc,id.desc",
        "limit": str(limit),
    }
    clauses = []
    words = _words_filter(activity, ("activity",))
    if words:
        clauses.append(words[1:-1])
    if since is not None:
        clauses.append(f"done_on.gte.{since.isoformat()}")
    if until is not None:
        clauses.append(f"done_on.lte.{until.isoformat()}")
    if clauses:
        params["and"] = f"({','.join(clauses)})"
    return _get(token, "activity_sessions", params)


def add_activity(
    token: str,
    done_on: date,
    activity: str,
    minutes: float,
    calories: float | None = None,
    note: str | None = None,
    source: str = "manual",
) -> dict:
    """Log a session. Without `calories`, they come from the rate of past
    sessions of the same activity (food.activity_rate) times the minutes."""
    activity = activity.strip()
    if not activity or minutes <= 0:
        raise ValueError("an activity needs a name and minutes above zero")
    if calories is None:
        past = _get(
            token,
            "activity_sessions",
            {
                "select": "minutes,calories",
                "activity": f"ilike.{activity}",
                "deleted": "is.false",
                "order": "done_on.desc,id.desc",
                "limit": "50",
            },
        )
        rate = food.activity_rate(past)
        if rate is None:
            raise ValueError(
                f"no past '{activity}' session has calories to go by: give calories"
            )
        calories = round(rate * minutes)
    rows = _post(
        token,
        "activity_sessions",
        {
            "done_on": done_on.isoformat(),
            "activity": activity,
            "minutes": minutes,
            "calories": calories,
            "note": note or None,
            "source": source,
        },
        params={"select": ACTIVITY_SELECT},
    )
    return rows[0]


def set_activity_deleted(token: str, session_id: int, deleted: bool = True) -> None:
    """Hide a session, or bring it back. Nothing is removed."""
    if not _patch(
        token, "activity_sessions", {"id": f"eq.{session_id}"}, {"deleted": deleted}
    ):
        raise ValueError(f"there is no activity session {session_id}")


def day_budget(token: str, day: date, entries: list[dict] | None = None) -> dict:
    """The day's goal, activity, budget, calories eaten and calories left."""
    if entries is None:
        entries = get_entries(token, day)
    return food.day_budget(get_goal(token, day), get_activities(token, day), entries)


# %%
