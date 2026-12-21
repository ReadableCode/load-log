# %%
"""Import a Lose It data export: weigh-ins, the food log and the foods in it.

Reads the unpacked export folder (weights.csv, food-logs.csv, custom-foods.csv)
and never writes to it. Without --apply it is a dry run: it builds every row it
would write, prints the counts, a sample and a check against the export's own
daily calorie totals, and touches nothing. --dump saves the full payload as JSON
to read before a real run.

    cd backend && uv run python scripts/import_loseit.py --export-dir <folder>
    cd backend && uv run python scripts/import_loseit.py --export-dir <folder> --apply

The export folder can also come from LOSEIT_EXPORT_DIR.

With --apply it converges the schema, logs in as LOAD_LOG_USERNAME and writes
through PostgREST like every other client. Every row carries the export's name
and its position in the file, and inserts skip rows that are already there, so
a second run adds nothing and a row changed in load-log since is left alone.

What the export gives and what becomes of it:

- weights.csv: one body_weights row per day.
- food-logs.csv: one food_entries row per line, deleted lines included (kept
  hidden), with the numbers exactly as Lose It had them.
- The foods: the export has no food table, only names on log lines, so one
  food is made per distinct name. Its serving is 'serving' when the log ever
  used that unit, else its most-logged amount; its other units come from the
  ratio between log lines; its usual amount is the most-logged amount.
  custom-foods.csv supplies the brand.
- exercise-logs.csv: one activity_sessions row per workout (weight lifting,
  hiking, the watch's workouts), with Lose It's minutes and calories. Its
  "Steps Bonus" and "Calorie Burn Bonus" lines are not workouts but daily
  adjustments from a step counter, and are left out.
- recipes.csv is not imported: its columns are shifted in the export (the
  calories column is missing), so its numbers cannot be trusted.
"""

# %%
# Imports #

import argparse
import collections
import csv
import json
import os
import sys
import time
from datetime import datetime

import requests

# allow `uv run python scripts/import_loseit.py` from backend/
sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

import api_client  # noqa: E402  (side effect: config loads the repo .env)
import bootstrap  # noqa: E402
import food  # noqa: E402

# %%
# Config #

SOURCE = "loseit"
BATCH = 500

# exercise-logs.csv lines that are a step counter's daily adjustment, not a workout.
BONUS_LINES = ("Steps Bonus", "Calorie Burn Bonus")

# Export column for each nutrient.
COLUMNS = {
    "calories": "Calories",
    "fat_g": "Fat (g)",
    "protein_g": "Protein (g)",
    "carbs_g": "Carbohydrates (g)",
    "sat_fat_g": "Saturated Fat (g)",
    "sugars_g": "Sugars (g)",
    "fiber_g": "Fiber (g)",
    "cholesterol_mg": "Cholesterol (mg)",
    "sodium_mg": "Sodium (mg)",
}


# %%
# Reading #


def read_csv(export_dir: str, name: str) -> list[dict]:
    with open(os.path.join(export_dir, name), encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def number(text: str | None) -> float | None:
    """A number from the export: 'n/a' and blank are unknown, and thousands
    carry a comma ('1,070')."""
    cleaned = (text or "").strip().replace(",", "")
    if cleaned in ("", "n/a"):
        return None
    return float(cleaned)


def iso_date(text: str) -> str:
    return datetime.strptime(text.strip(), "%m/%d/%Y").date().isoformat()


def nutrition(row: dict) -> dict:
    return {key: number(row.get(column)) for key, column in COLUMNS.items()}


def is_deleted(row: dict) -> bool:
    return (row.get("Deleted") or "").strip().lower() in ("1", "true")


# %%
# Building #


def build_weights(rows: list[dict]) -> list[dict]:
    return [
        {
            "measured_on": iso_date(r["Date"]),
            "weight_lbs": number(r["Weight"]),
            "source": SOURCE,
            "source_updated_at": r.get("Last Updated") or None,
        }
        for r in rows
        if not is_deleted(r)
    ]


def build_activities(rows: list[dict], export: str) -> list[dict]:
    """Workouts from exercise-logs.csv. Lose It stores calories burned as a
    negative number and marks removed lines with a non-zero Deleted."""
    sessions = []
    for position, row in enumerate(rows, start=1):
        if row["Name"].strip() in BONUS_LINES or (number(row["Quantity"]) or 0) <= 0:
            continue
        sessions.append(
            {
                "done_on": iso_date(row["Date"]),
                "activity": row["Name"].strip(),
                "minutes": number(row["Quantity"]),
                "calories": round(abs(number(row["Calories"]) or 0.0), 1),
                "deleted": (row.get("Deleted") or "0").strip() not in ("0", "false"),
                "source": SOURCE,
                "source_ref": f"{export}/exercise-logs.csv:{position}",
            }
        )
    return sessions


def _per_unit(row: dict) -> dict:
    """A log line's nutrition for one of its unit."""
    return food.scaled(nutrition(row), 1.0 / number(row["Quantity"]))


def _ratio(per_unit: dict, per_serving: dict) -> float | None:
    """Servings in one unit, from the first nutrient both sides have."""
    for key in food.NUTRIENTS:
        a, b = per_unit.get(key), per_serving.get(key)
        if a and b:
            return a / b
    return None


def build_food(name: str, rows: list[dict], custom: dict | None) -> dict:
    """One food from every log line of that name.

    Returns the foods row, with its units under 'units' ({unit: servings per
    unit}) for the caller to split off.
    """
    live = [r for r in rows if not is_deleted(r)] or rows
    amounts = [(number(r["Quantity"]), food.normalize_unit(r["Units"])) for r in live]
    counts = collections.Counter(amounts)
    # The most-logged amount; among equals, the one logged most recently.
    usual_quantity, usual_unit = max(
        counts, key=lambda a: (counts[a], len(amounts) - amounts[::-1].index(a))
    )
    by_unit: dict[str, dict] = {}
    for r in rows:
        if r in live or food.normalize_unit(r["Units"]) not in by_unit:
            by_unit[food.normalize_unit(r["Units"])] = r

    units: dict[str, float] = {}
    if "serving" in by_unit:
        label, per_serving = "serving", _per_unit(by_unit["serving"])
    elif food.is_measure(usual_unit):
        # A weight or volume: the serving is the usual amount, not one gram.
        reference = next(
            r
            for r in reversed(live)
            if (number(r["Quantity"]), food.normalize_unit(r["Units"]))
            == (usual_quantity, usual_unit)
        )
        label, per_serving = f"{usual_quantity:g} {usual_unit}", nutrition(reference)
        units[usual_unit] = round(1.0 / usual_quantity, 10)
    else:
        label, per_serving = f"1 {usual_unit}", _per_unit(by_unit[usual_unit])
        units[usual_unit] = 1.0

    for unit, row in by_unit.items():
        if unit == "serving" or unit in units:
            continue
        ratio = _ratio(_per_unit(row), per_serving)
        if ratio:
            units[unit] = round(ratio, 10)

    return {
        "name": name,
        "brand": ((custom or {}).get("Brand") or "").strip() or None,
        "serving_label": label,
        **per_serving,
        "calories": per_serving["calories"] or 0.0,
        "usual_quantity": usual_quantity,
        "usual_unit": usual_unit,
        "source": SOURCE,
        "source_ref": name,
        "units": units,
    }


def build_payload(export_dir: str) -> dict:
    """Every row a real run would write, plus what could not be carried."""
    export = os.path.basename(os.path.normpath(export_dir))
    log_rows = read_csv(export_dir, "food-logs.csv")
    custom = {}
    for row in read_csv(export_dir, "custom-foods.csv"):
        custom.setdefault(row["Name"], row)

    by_name: dict[str, list[dict]] = {}
    for row in log_rows:
        by_name.setdefault(row["Name"], []).append(row)
    foods = [build_food(name, rows, custom.get(name)) for name, rows in by_name.items()]
    units = {f["name"]: f.pop("units") for f in foods}

    entries, unresolved = [], 0
    for position, row in enumerate(log_rows, start=1):
        unit = food.normalize_unit(row["Units"])
        quantity = number(row["Quantity"])
        try:
            servings = round(
                food.resolve_servings(quantity, unit, units[row["Name"]]), 4
            )
        except ValueError:
            servings, unresolved = None, unresolved + 1
        values = nutrition(row)
        entries.append(
            {
                "eaten_on": iso_date(row["Date"]),
                "meal": row["Meal"].strip().lower(),
                "food_name": row["Name"],
                "name": row["Name"],
                "quantity": quantity,
                "unit": unit,
                "servings": servings,
                **values,
                "calories": values["calories"] or 0.0,
                "deleted": is_deleted(row),
                "source": SOURCE,
                "source_ref": f"{export}/food-logs.csv:{position}",
            }
        )
    return {
        "export": export,
        "weights": build_weights(read_csv(export_dir, "weights.csv")),
        "activities": build_activities(
            read_csv(export_dir, "exercise-logs.csv"), export
        ),
        "foods": foods,
        "units": units,
        "entries": entries,
        "unresolved_units": unresolved,
    }


def calorie_check(export_dir: str, entries: list[dict]) -> list[tuple]:
    """Days where the entries' calories differ from the export's own daily
    total by more than rounding: (date, ours, theirs)."""
    ours: dict[str, float] = collections.defaultdict(float)
    for entry in entries:
        if not entry["deleted"]:
            ours[entry["eaten_on"]] += entry["calories"]
    off = []
    for row in read_csv(export_dir, "daily-calorie-summary.csv"):
        day, theirs = iso_date(row["Date"]), number(row["Food cals"]) or 0.0
        if abs(ours.get(day, 0.0) - theirs) > 2:
            off.append((day, round(ours.get(day, 0.0)), round(theirs)))
    return off


# %%
# Reporting #


def report(payload: dict, export_dir: str) -> None:
    weights, foods, entries = payload["weights"], payload["foods"], payload["entries"]
    hidden = sum(e["deleted"] for e in entries)
    unit_rows = sum(len(u) for u in payload["units"].values())
    print(f"export {payload['export']}")
    print(
        f"  body_weights  {len(weights)} rows, "
        f"{weights[0]['measured_on']} to {weights[-1]['measured_on']}, "
        f"{min(w['weight_lbs'] for w in weights)} to {max(w['weight_lbs'] for w in weights)} lb"
    )
    print(
        f"  foods         {len(foods)} rows ({sum(1 for f in foods if f['brand'])} with a brand)"
    )
    print(f"  food_units    {unit_rows} rows")
    print(
        f"  food_entries  {len(entries)} rows, {entries[0]['eaten_on']} to {entries[-1]['eaten_on']}: "
        f"{len(entries) - hidden} shown, {hidden} hidden (deleted in Lose It)"
    )
    print(
        f"  entries whose unit has no known size in servings: {payload['unresolved_units']} "
        "(kept with their amount and numbers; servings left empty)"
    )
    sessions = payload["activities"]
    print(
        f"  activity_sessions  {len(sessions)} rows "
        f"({sum(s['deleted'] for s in sessions)} hidden): "
        f"{dict(collections.Counter(s['activity'] for s in sessions))}"
    )
    for key in food.NUTRIENTS[1:]:
        missing = sum(1 for e in entries if e[key] is None)
        print(f"  entries with unknown {key}: {missing}")

    off = calorie_check(export_dir, entries)
    print(f"  days differing from the export's daily calorie total: {len(off)}")
    for day, ours, theirs in off[:10]:
        print(f"    {day}  entries {ours}  export {theirs}")

    print("  most-logged foods:")
    counts = collections.Counter(e["name"] for e in entries if not e["deleted"])
    by_name = {f["name"]: f for f in foods}
    for name, times in counts.most_common(8):
        item = by_name[name]
        print(
            f"    {times:>4}x {name}: {item['calories']:g} cal per {item['serving_label']}, "
            f"usual {item['usual_quantity']:g} {item['usual_unit']}, units {payload['units'][name]}"
        )


# %%
# Writing #


def _insert(token: str, table: str, rows: list[dict], conflict: str) -> int:
    """Insert rows in batches, skipping any already present. Returns how many
    were new."""
    added = 0
    for start in range(0, len(rows), BATCH):
        added += len(
            api_client._post(
                token,
                table,
                rows[start : start + BATCH],
                params={"on_conflict": conflict, "select": "id"},
                resolution="ignore-duplicates",
            )
        )
    return added


def _wait_for_tables(token: str) -> None:
    """PostgREST reloads its schema cache shortly after the bootstrap's NOTIFY;
    until then a table created seconds ago is a 404."""
    for _ in range(30):
        try:
            api_client._get(token, "food_entries", {"limit": "1"})
            return
        except requests.HTTPError:
            time.sleep(1)
    raise SystemExit(
        "PostgREST does not serve food_entries: the schema has not converged"
    )


def apply(payload: dict) -> None:
    username = os.environ.get("LOAD_LOG_USERNAME")
    password = os.environ.get("LOAD_LOG_PASSWORD")
    if not (username and password):
        raise SystemExit("LOAD_LOG_USERNAME / LOAD_LOG_PASSWORD are not set")
    bootstrap.apply_schema()
    token = api_client.login(username, password)
    _wait_for_tables(token)

    print(
        f"  body_weights  +{_insert(token, 'body_weights', payload['weights'], 'measured_on')}"
    )
    print(
        f"  foods         +{_insert(token, 'foods', payload['foods'], 'source,source_ref')}"
    )
    print(
        f"  activity_sessions  +{_insert(token, 'activity_sessions', payload['activities'], 'source,source_ref')}"
    )
    ids = {
        row["source_ref"]: row["id"]
        for row in api_client._get_all(
            token,
            "foods",
            {"select": "id,source_ref", "source": f"eq.{SOURCE}", "order": "id.asc"},
        )
    }
    unit_rows = [
        {"food_id": ids[name], "unit": unit, "servings_per_unit": per_unit}
        for name, units in payload["units"].items()
        for unit, per_unit in units.items()
    ]
    print(f"  food_units    +{_insert(token, 'food_units', unit_rows, 'food_id,unit')}")
    entries = [
        {
            **{k: v for k, v in e.items() if k != "food_name"},
            "food_id": ids[e["food_name"]],
        }
        for e in payload["entries"]
    ]
    print(
        f"  food_entries  +{_insert(token, 'food_entries', entries, 'source,source_ref')}"
    )


# %%
# Main #


def main() -> None:
    parser = argparse.ArgumentParser(description="Import a Lose It data export.")
    parser.add_argument(
        "--export-dir",
        default=os.environ.get("LOSEIT_EXPORT_DIR"),
        help="The unpacked export folder (default: LOSEIT_EXPORT_DIR)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Write the rows (default: dry run)"
    )
    parser.add_argument(
        "--dump", help="Also save every row that would be written, as JSON"
    )
    args, _ = parser.parse_known_args()
    if not args.export_dir:
        parser.error("give --export-dir or set LOSEIT_EXPORT_DIR")

    payload = build_payload(args.export_dir)
    report(payload, args.export_dir)
    if args.dump:
        with open(args.dump, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, ensure_ascii=False)
        print(f"payload saved to {args.dump}")
    if args.apply:
        print("writing:")
        apply(payload)
    else:
        print("dry run: nothing was written. Re-run with --apply to write.")


# %%
if __name__ == "__main__":
    main()

# %%
