# %%
"""The food diary's summary as one self-contained HTML page.

Today (calories left, what was eaten in each meal, protein) and the days
before it (each day's calories against its own budget, over or under). No
database and no network: it draws the rows `food.week_days` already worked
out, so an agent can show the page it gets back from the `food_summary` tool.
"""

# %%
# Imports #

from datetime import date
from html import escape

import food

# %%
# Variables #

BAR_AREA_PX = 120

STYLE = """
:root { color-scheme:light dark; --text:var(--foreground, #191919);
  --muted:var(--muted-foreground, #666666); --line:var(--border, #e7e7e7);
  --accent:#257de0; --track:#d7e7fa; --good:#0aac23; --over:#dc3c3d; --over-track:#f8d8d8;
  --plain:#9c9c9c; }
@media (prefers-color-scheme: dark) { :root { --text:var(--foreground, #efefef);
  --muted:var(--muted-foreground, #9c9c9c); --line:var(--border, #303030);
  --accent:#338ced; --track:#1c3350; --over-track:#4a2021; --plain:#666666; } }
* { box-sizing:border-box; }
body { margin:0; color:var(--text);
  font:15px/1.4 var(--font-sans, -apple-system, "Segoe UI", Roboto, sans-serif); }
main { max-width:560px; margin:0 auto; }
h1 { font-size:14px; font-weight:600; color:var(--muted); margin:0 0 4px; }
h2 { font-size:14px; font-weight:600; margin:24px 0 8px; }
.hero { font-size:40px; font-weight:700; line-height:1.1; }
.hero small { font-size:16px; font-weight:500; color:var(--muted); }
.sub { color:var(--muted); font-size:13px; margin-top:2px; }
.meter { height:8px; border-radius:4px; background:var(--track); margin:10px 0 4px; overflow:hidden; }
.meter i { display:block; height:100%; border-radius:4px; background:var(--accent); }
.meter.is-over { background:var(--over-track); }
.meter.is-over i { background:var(--over); }
.row { display:flex; justify-content:space-between; gap:12px; padding:3px 0; }
.row span:last-child { white-space:nowrap; font-variant-numeric:tabular-nums; }
.plan { border-top:1px solid var(--line); padding:6px 0; }
.over-text { color:var(--over); font-weight:600; }
.meal { border-top:1px solid var(--line); padding:8px 0 4px; }
.meal .head { font-weight:600; }
.meal .item { color:var(--muted); font-size:13px; }
.week { display:flex; gap:6px; align-items:flex-end; }
.day { flex:1; min-width:0; text-align:center; font-size:11px; color:var(--muted); }
.plot { position:relative; height:120px; display:flex; align-items:flex-end; justify-content:center;
  border-bottom:1px solid var(--line); }
.bar { width:60%; max-width:24px; border-radius:4px 4px 0 0; background:var(--plain); }
.day.under .bar { background:var(--good); }
.day.over .bar { background:var(--over); }
.tick { position:absolute; left:8%; right:8%; height:2px; background:var(--text); }
.day b { display:block; color:var(--text); font-size:12px; font-variant-numeric:tabular-nums; }
.day.today .name { color:var(--text); font-weight:700; }
.key { font-size:12px; color:var(--muted); margin-top:8px; }
.key i { display:inline-block; width:14px; height:2px; background:var(--text); vertical-align:middle; }
""".strip()


# %%
# Functions #


def _n(value, unit: str = "") -> str:
    """A number as the page shows it; unknown is a question mark, never zero."""
    return "?" if value is None else f"{round(float(value)):,}{unit}"


def _state(day: dict, last: bool = False) -> tuple[str, str]:
    """A day's CSS class and its words: over, under, no goal or not logged.
    The last day is still being eaten, so what is not used yet is 'left'."""
    if not day["logged"]:
        return "empty", "not logged"
    if day["remaining"] is None:
        return "nogoal", "no goal"
    if day["remaining"] < 0:
        return "over", f"&#9650; {_n(-day['remaining'])} over"
    return "under", f"&#10003; {_n(day['remaining'])} {'left' if last else 'under'}"


def _today(day: dict, entries: list[dict]) -> str:
    when = date.fromisoformat(day["date"]).strftime("%A, %B %-d")
    budget, remaining = day["budget"], day["remaining"]
    if budget is None:
        hero = f"{_n(day['eaten'])} <small>cal eaten, no goal set</small>"
        sub, meter = "", ""
    else:
        over = remaining < 0
        hero = (
            f"&#9650; {_n(-remaining)} <small>cal over</small>"
            if over
            else f"{_n(remaining)} <small>cal left</small>"
        )
        sub = f"{_n(day['eaten'])} eaten of {_n(budget)} (goal {_n(day['goal'])} + activity {_n(day['activity'])})"
        filled = 100 if over or not budget else round(100 * day["eaten"] / budget)
        meter = f'<div class="meter{" is-over" if over else ""}"><i style="width:{filled}%"></i></div>'
    protein = f"Protein {_n(day['protein_eaten_g'], ' g')}"
    if day["protein_goal_g"] is not None:
        protein += f" of {_n(day['protein_goal_g'], ' g')}"
    meals = ""
    for meal, rows in food.by_meal(entries).items():
        items = "".join(
            f'<div class="row item"><span>{escape(e["name"])}, {escape(food.describe_amount(e))}</span>'
            f"<span>{_n(e['calories'])}</span></div>"
            for e in rows
        )
        total = food.totals(rows)
        meals += (
            f'<div class="meal"><div class="row head"><span>{meal.capitalize()}</span>'
            f"<span>{_n(total['calories'])} cal &middot; {_n(total['protein_g'], ' g')} protein</span></div>"
            f"{items}</div>"
        )
    if not meals:
        meals = '<div class="meal sub">Nothing logged yet.</div>'
    return (
        f'<h1>{when}</h1><div class="hero">{hero}</div>'
        f'<div class="sub">{sub}</div>{meter}<div class="sub">{protein}</div>'
        f"{_plan(food.meal_plan(day, entries))}<h2>Today</h2>{meals}"
    )


def _plan(plan: list[dict] | None) -> str:
    """Each meal's share of the day: what it was planned at and how it went.
    Dinner and snacks show what is left for them, which is the number to
    order by."""
    if plan is None:
        return ""
    rows = ""
    for row in plan:
        left = row["left"]
        if left < 0:
            # dinner's number is the day's, so say so: it is not dinner alone that is over
            scope = " for the day" if row["meal"] == food.REST_OF_DAY else ""
            state = f'<span class="over-text">&#9650; {_n(-left)} over{scope}</span>'
        elif row["meal"] == food.REST_OF_DAY or not row["logged"]:
            state = f"<b>{_n(left)} left</b>"
        else:
            state = f"{_n(left)} under"
        eaten = f"{_n(row['eaten'])} of " if row["logged"] else ""
        rows += (
            f'<div class="row plan"><span>{row["meal"].capitalize()}</span>'
            f"<span>{eaten}{_n(row['target'])} &middot; {state}</span></div>"
        )
    return f"<h2>Meal plan</h2>{rows}"


def _week(days: list[dict]) -> str:
    top = max([d["eaten"] for d in days] + [d["budget"] or 0 for d in days] + [1])
    columns = ""
    for index, day in enumerate(days):
        state, words = _state(day, last=index == len(days) - 1)
        when = date.fromisoformat(day["date"])
        height = round(BAR_AREA_PX * day["eaten"] / top)
        tick = (
            ""
            if day["budget"] is None
            else f'<div class="tick" style="bottom:{round(BAR_AREA_PX * day["budget"] / top)}px"></div>'
        )
        tip = f"{when:%a %b %-d}: {_n(day['eaten'])} eaten, budget {_n(day['budget'])}"
        today = " today" if index == len(days) - 1 else ""
        columns += (
            f'<div class="day {state}{today}" title="{tip}"><div class="plot">'
            f'<div class="bar" style="height:{height}px"></div>{tick}</div>'
            f'<div class="name">{when:%a}</div><b>{_n(day["eaten"]) if day["logged"] else "&ndash;"}</b>'
            f"<div>{words}</div>"
            f'<div>{_n(day["protein_eaten_g"], " g") if day["logged"] else "&nbsp;"}</div></div>'
        )
    total = food.week_total(days)
    lines = [
        f"{total['days_under']} under, {total['days_over']} over, {total['days_not_logged']} not logged"
    ]
    if total["days_counted"]:
        gap = total["remaining"]
        lines.append(
            f"{_n(abs(gap))} cal {'over' if gap < 0 else 'under'} budget across "
            f"{total['days_counted']} counted day{'s' if total['days_counted'] != 1 else ''}"
        )
    if total["protein_average_g"] is not None:
        lines.append(
            f"protein averages {_n(total['protein_average_g'], ' g')} a logged day"
        )
    return (
        f'<h2>Last {len(days)} days</h2><div class="week">{columns}</div>'
        '<div class="key"><i></i> that day\'s budget &middot; bar is calories eaten, '
        "last line is protein</div>"
        f'<div class="sub" style="margin-top:8px">{" &middot; ".join(lines)}</div>'
    )


def render(days: list[dict], today_entries: list[dict]) -> str:
    """The page for the last day in `days`, with the days before it as its week."""
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Food summary {days[-1]['date']}</title><style>{STYLE}</style></head>"
        f"<body><main>{_today(days[-1], today_entries)}{_week(days)}</main></body></html>"
    )


# %%
