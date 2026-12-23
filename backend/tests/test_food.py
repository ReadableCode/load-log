# %%
"""Food diary arithmetic and the Lose It importer's row building.

No database and no network: these check the rules the diary rests on (amounts,
modifications, portions, unknown values) and that the importer turns export
lines into the rows it claims to.
"""

# %%
# Imports #

import csv
import os
import sys
from datetime import date

import pytest

import food
import food_report

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
)

import import_loseit  # noqa: E402

# %%
# Fixtures #

# One serving of boxed mac and cheese, prepared; the box holds 3.5 of them.
MAC = {"calories": 350, "protein_g": 9, "fat_g": 12, "carbs_g": 47, "sodium_mg": None}
MAC_UNITS = {"box": 3.5, "g": 1 / 70}

BURGER = {"calories": 300, "protein_g": 15, "fat_g": 13, "carbs_g": 32}
BURGER_PARTS = [
    {"name": "Ketchup", "calories": 10, "carbs_g": 2},
    {"name": "Pickles", "calories": 0},
]


# %%
# Units #


def test_units_are_stored_one_way():
    assert food.normalize_unit("Fluid ounces") == "fl oz"
    assert food.normalize_unit(" Servings ") == "serving"
    assert food.normalize_unit("Boxes") == "box"
    assert food.normalize_unit("Dry Cup") == "dry cup"


def test_a_fraction_of_a_package_is_servings():
    assert food.resolve_servings(0.5, "box", MAC_UNITS) == 1.75
    assert food.resolve_servings(2, "Servings", MAC_UNITS) == 2


def test_a_weight_converts_through_the_one_the_food_defines():
    assert food.resolve_servings(140, "g", MAC_UNITS) == pytest.approx(2)
    assert food.resolve_servings(1, "oz", MAC_UNITS) == pytest.approx(28.349523 / 70)


def test_an_unknown_unit_names_the_ones_that_work():
    with pytest.raises(ValueError, match="box, g"):
        food.resolve_servings(1, "cup", MAC_UNITS)


# %%
# Entries #


def test_half_a_box_is_half_the_box():
    eaten = food.entry_nutrition(MAC, 1.75, 1, [])
    assert eaten["calories"] == 612.5
    assert eaten["protein_g"] == 15.75


def test_unknown_stays_unknown():
    assert food.entry_nutrition(MAC, 1.75, 1, [])["sodium_mg"] is None
    assert food.entry_nutrition(MAC, 1.75, 1, [])["fiber_g"] is None


def test_plain_and_dry_removes_each_named_part():
    mods = [
        food.build_mod({"action": "remove", "name": "ketchup"}, 2, BURGER_PARTS),
        food.build_mod({"action": "remove", "name": "mustard", "calories": 5}, 2),
    ]
    assert mods[0]["calories"] == -20 and mods[0]["carbs_g"] == -4
    assert mods[1]["calories"] == -10
    eaten = food.entry_nutrition(BURGER, 2, 1, mods)
    assert eaten["calories"] == 570
    assert eaten["carbs_g"] == 60
    assert eaten["protein_g"] == 30


def test_a_part_that_is_not_on_record_needs_its_numbers():
    with pytest.raises(ValueError, match="Ketchup, Pickles"):
        food.build_mod({"action": "remove", "name": "onions"}, 1, BURGER_PARTS)


def test_a_swap_keeps_its_sign():
    mod = food.build_mod(
        {"action": "swap", "name": "fries for salad", "calories": -250}, 1
    )
    assert mod["calories"] == -250


def test_a_share_of_someone_elses_plate():
    eaten = food.entry_nutrition(MAC, 1, 0.5, [])
    assert eaten["calories"] == 175
    entry = {"quantity": 1, "unit": "serving", "portion": 0.5, "portion_of": "wife"}
    assert food.describe_amount(entry) == "0.5 of wife's 1 serving"
    assert (
        food.describe_amount({"quantity": 0.5, "unit": "box", "portion": 1})
        == "0.5 box"
    )


def test_day_totals_count_what_is_unknown():
    day = food.totals(
        [
            {"calories": 100, "protein_g": 10},
            {"calories": 200, "protein_g": None},
        ]
    )
    assert day["calories"] == 300
    assert day["protein_g"] == 10 and day["protein_g_unknown"] == 1
    assert day["fiber_g"] is None


# %%
# Budget #


def test_a_workout_adds_its_calories_to_the_day():
    goal = {"calories": 1900, "protein_g": 200}
    eaten = [{"calories": 1500, "protein_g": 120}]
    rest_day = food.day_budget(goal, [], eaten)
    assert (rest_day["budget"], rest_day["remaining"]) == (1900, 400)
    gym_day = food.day_budget(goal, [{"calories": 328}], eaten)
    assert (gym_day["activity"], gym_day["budget"], gym_day["remaining"]) == (
        328,
        2228,
        728,
    )
    assert gym_day["protein_goal_g"] == 200 and gym_day["protein_eaten_g"] == 120


def test_no_goal_is_not_a_goal_of_zero():
    day = food.day_budget(None, [{"calories": 300}], [{"calories": 500}])
    assert day["goal"] is None and day["budget"] is None and day["remaining"] is None
    assert day["activity"] == 300 and day["eaten"] == 500


def test_the_meal_plan_leaves_dinner_the_rest_of_the_budget():
    goal = {"calories": 1600}
    breakfast = {"meal": "breakfast", "calories": 290}
    lunch = {"meal": "lunch", "calories": 928}
    # morning, nothing logged: lunch's 500 is held back from dinner
    day = food.day_budget(goal, [{"calories": 215}], [breakfast])
    plan = {row["meal"]: row for row in food.meal_plan(day, [breakfast])}
    assert (plan["breakfast"]["target"], plan["breakfast"]["left"]) == (400, 110)
    assert plan["lunch"]["target"] == 500 and not plan["lunch"]["logged"]
    rest = plan[food.REST_OF_DAY]
    assert rest["target"] == 915 and rest["left"] == 1815 - 290 - 500
    # a big lunch comes straight out of dinner
    day = food.day_budget(goal, [], [breakfast, lunch])
    plan = {row["meal"]: row for row in food.meal_plan(day, [breakfast, lunch])}
    assert plan["lunch"]["left"] == -428 and plan[food.REST_OF_DAY]["left"] == 382
    assert food.meal_plan(food.day_budget(None, [], [lunch]), [lunch]) is None


def test_an_activity_is_worth_what_its_recent_sessions_were():
    newest_first = [
        {"minutes": 40, "calories": 292},
        {"minutes": 40, "calories": 0},
        {"minutes": 30, "calories": 216},
        {"minutes": 30, "calories": 129},
    ]
    assert food.activity_rate(newest_first) == pytest.approx(7.2)
    assert food.activity_rate(newest_first, recent=1) == pytest.approx(7.3)
    assert food.activity_rate([{"minutes": 40, "calories": 0}]) is None


# %%
# Lose It import #

LOG_HEADER = [
    "Date",
    "Name",
    "Icon",
    "Meal",
    "Quantity",
    "Units",
    "Calories",
    "Deleted",
    *list(import_loseit.COLUMNS.values())[1:],
]


def log_line(day, name, meal, quantity, units, calories, deleted="0", protein="n/a"):
    return [
        day,
        name,
        "",
        meal,
        quantity,
        units,
        calories,
        deleted,
        "n/a",
        protein,
        "n/a",
        "n/a",
        "n/a",
        "n/a",
        "n/a",
        "n/a",
    ]


@pytest.fixture
def export_dir(tmp_path):
    folder = tmp_path / "2026-01-02"
    folder.mkdir()

    def write(name, rows):
        with open(folder / name, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)

    write(
        "food-logs.csv",
        [
            LOG_HEADER,
            log_line("01/01/2026", "Mac", "Dinner", "0.5", "Box", "612.5"),
            log_line("01/02/2026", "Mac", "Dinner", "0.5", "Box", "612.5"),
            log_line("01/02/2026", "Mac", "Lunch", "0.75", "Box", "918.75"),
            log_line(
                "01/02/2026", "Mac", "Lunch", "140.0", "Grams", "700", deleted="1"
            ),
            log_line(
                "01/02/2026",
                "Big Dinner",
                "Dinner",
                "1.0",
                "Serving",
                "1,070",
                protein="34",
            ),
            log_line(
                "01/02/2026", "Yogurt", "Snacks", "150.0", "Grams", "90", protein="15"
            ),
        ],
    )
    write(
        "custom-foods.csv",
        [["Name", "UniqueId", "Brand"], ["Big Dinner", "x", "Some Place"]],
    )
    write(
        "weights.csv",
        [
            ["Date", "Weight", "Last Updated", "Deleted"],
            ["01/02/2026", "180.5", "2026-01-02T08:00:00-0000", "false"],
        ],
    )
    write(
        "exercise-logs.csv",
        [
            [
                "Date",
                "Name",
                "Icon",
                "Type",
                "Quantity",
                "Units",
                "Calories",
                "Deleted",
            ],
            [
                "01/02/2026",
                "Weight Lifting",
                "",
                "Exercise",
                "40",
                "minutes",
                "-291.605",
                "0",
            ],
            ["01/02/2026", "Steps Bonus", "", "Exercise", "-1", "minutes", "-7.3", "0"],
            [
                "01/02/2026",
                "HealthKit Workout",
                "",
                "Exercise",
                "26",
                "minutes",
                "-0.0",
                "4",
            ],
        ],
    )
    write(
        "daily-calorie-summary.csv",
        [["Date", "Food cals"], ["01/01/2026", "612.5"], ["01/02/2026", "2691.25"]],
    )
    return str(folder)


def test_import_builds_one_row_per_export_line(export_dir):
    payload = import_loseit.build_payload(export_dir)
    assert payload["weights"] == [
        {
            "measured_on": "2026-01-02",
            "weight_lbs": 180.5,
            "source": "loseit",
            "source_updated_at": "2026-01-02T08:00:00-0000",
        }
    ]
    assert len(payload["entries"]) == 6
    assert [e["deleted"] for e in payload["entries"]] == [
        False,
        False,
        False,
        True,
        False,
        False,
    ]
    assert payload["entries"][4]["calories"] == 1070
    assert payload["entries"][4]["fat_g"] is None
    assert payload["entries"][0]["source_ref"] == "2026-01-02/food-logs.csv:1"
    assert import_loseit.calorie_check(export_dir, payload["entries"]) == []


def test_import_takes_workouts_and_leaves_step_bonuses(export_dir):
    sessions = import_loseit.build_payload(export_dir)["activities"]
    assert [
        (s["activity"], s["minutes"], s["calories"], s["deleted"]) for s in sessions
    ] == [
        ("Weight Lifting", 40, 291.6, False),
        ("HealthKit Workout", 26, 0, True),
    ]
    assert sessions[1]["source_ref"] == "2026-01-02/exercise-logs.csv:3"


def test_import_keeps_the_usual_amount_apart_from_one_big_day(export_dir):
    payload = import_loseit.build_payload(export_dir)
    mac = next(f for f in payload["foods"] if f["name"] == "Mac")
    assert (mac["usual_quantity"], mac["usual_unit"]) == (0.5, "box")
    assert mac["serving_label"] == "1 box" and mac["calories"] == 1225
    assert payload["units"]["Mac"] == {
        "box": 1.0,
        "g": pytest.approx(700 / 140 / 1225, abs=1e-6),
    }


def test_import_makes_a_weighed_food_one_serving_of_its_usual_weight(export_dir):
    payload = import_loseit.build_payload(export_dir)
    yogurt = next(f for f in payload["foods"] if f["name"] == "Yogurt")
    assert yogurt["serving_label"] == "150 g" and yogurt["calories"] == 90
    assert payload["entries"][5]["servings"] == 1
    assert (
        next(f for f in payload["foods"] if f["name"] == "Big Dinner")["brand"]
        == "Some Place"
    )


# %%
# The week #

WEEK_GOALS = [
    {"effective_from": "2001-01-03", "calories": 1600, "protein_g": None},
    {"effective_from": "2001-01-05", "calories": 2000, "protein_g": 150},
]
WEEK_SESSIONS = [{"done_on": "2001-01-04", "calories": 300, "minutes": 45}]
WEEK_ENTRIES = [
    {"eaten_on": "2001-01-02", "meal": "lunch", "calories": 900, "protein_g": 40},
    {"eaten_on": "2001-01-03", "meal": "lunch", "calories": 1700, "protein_g": 60},
    {"eaten_on": "2001-01-04", "meal": "lunch", "calories": 1800, "protein_g": None},
    {
        "eaten_on": "2001-01-05",
        "meal": "dinner",
        "calories": 500,
        "protein_g": 30,
        "name": "Soup <hot>",
        "quantity": 2,
        "unit": "cup",
    },
]


def week():
    return food.week_days(
        WEEK_GOALS, WEEK_SESSIONS, WEEK_ENTRIES, date(2001, 1, 1), date(2001, 1, 5)
    )


def test_each_day_of_a_week_is_judged_against_its_own_budget():
    days = week()
    assert [d["date"] for d in days][0] == "2001-01-01" and len(days) == 5
    assert [d["logged"] for d in days] == [False, True, True, True, True]
    # before any goal: eaten is known, the budget is not
    assert days[1]["eaten"] == 900 and days[1]["budget"] is None
    assert days[2]["remaining"] == -100
    # the session's calories raise that day's budget only
    assert days[3]["budget"] == 1900 and days[3]["remaining"] == 100
    assert days[4]["budget"] == 2000 and days[4]["protein_goal_g"] == 150


def test_a_week_total_counts_only_days_with_food_and_a_goal():
    total = food.week_total(week())
    assert total["days_counted"] == 3
    assert (total["days_over"], total["days_under"], total["days_not_logged"]) == (
        1,
        2,
        1,
    )
    assert (
        total["budget"] == 5500
        and total["eaten"] == 4000
        and total["remaining"] == 1500
    )
    # the day whose protein is unknown is left out of the average, not counted as zero
    assert total["protein_average_g"] == pytest.approx(43.33, abs=0.01)


def test_the_summary_page_says_over_under_and_what_is_left():
    days = week()
    page = food_report.render(days, [WEEK_ENTRIES[3]])
    assert "1,500 <small>cal left</small>" in page and "Protein 30 g of 150 g" in page
    assert (
        "100 over" in page
        and "100 under" in page
        and "1,500 left" in page
        and "not logged" in page
        and "no goal" in page
    )
    assert "Soup &lt;hot&gt;, 2 cup" in page and "Soup <hot>" not in page
    # 2,000 plans breakfast 500 and lunch 600, both still open; dinner ate 500 of its 900
    assert "Meal plan" in page and "<b>500 left</b>" in page and "500 of 900" in page


# %%
