"""The agent's tool surface.

How the surface is split, and why
---------------------------------
Tools are divided by SIDE EFFECT, not by topic. The model's hardest job is not
picking between "log" and "lookup"; it is not corrupting the day's totals. So
every operation that mutates a logged meal is its own narrow tool with a name
that says exactly what it does to the data:

    log_meal            creates a new meal, today or on a past day
    correct_item        changes an amount on an existing item    <- never creates
    scale_last_meal     multiplies an existing meal
    move_last_meal      changes the day an existing meal counts toward
    delete_last_meal    soft-deletes an existing meal

That separation is the whole reason "actually that was 3 rotis not 2" cannot
double-count. A single fat `update_meal` tool with an ambiguous signature would
be one bad model decision away from logging five rotis, and no amount of prompt
wording reliably prevents that. Making the wrong action *unrepresentable* is
cheaper than making it unlikely.

Reads are separate and cheap (`today_summary`, `week_summary`, `meals_on_day`,
`lookup_nutrition`) so the model can check state before mutating it.

Memory gets two tools, matching the two tiers in memory.py: `recall_memory`
pulls a stored shortcut on demand, `remember` writes a fact immediately when
the user states one outright. The background extractor still runs, but the
explicit tool exists because "i'm vegetarian btw" should be acknowledged in the
*same* turn, not the next one.

`user_id` is not a tool argument. It comes from a contextvar set per turn, so
the model cannot accidentally read or write another user's data.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import date
from typing import Annotated, Literal

from langchain_core.tools import tool
from pydantic import AfterValidator, BaseModel, Field

from . import db, memory, nutrition

CURRENT_USER: ContextVar[str] = ContextVar("current_user", default="default")


def _uid() -> str:
    return CURRENT_USER.get()


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _past_day(when: str) -> str:
    """'yesterday', 'monday', '3 days ago' or a date, as YYYY-MM-DD.

    The model passes on what the user said; the date arithmetic happens here.
    A ValueError goes back to the model as the tool's result.
    """
    said, today = when.lower().strip().removeprefix("last "), date.today()
    if said in ("", "today", "yesterday"):
        ago = int(said == "yesterday")
    elif said in _WEEKDAYS:
        ago = (today.weekday() - _WEEKDAYS.index(said)) % 7 or 7
    elif m := re.fullmatch(r"(\d{1,3}) days? ago", said):
        ago = int(m[1])
    else:
        try:
            ago = (today - date.fromisoformat(said)).days
        except ValueError:
            raise ValueError("use today, yesterday, a weekday, 'N days ago' or YYYY-MM-DD") from None
    if ago < 0:
        raise ValueError("that day is in the future")
    return db.today_str(-ago)


def _this_week(day: str) -> str:
    if day < db.today_str(-7):  # also catches a wrong year, which would make the meal vanish
        raise ValueError("meals can only be logged up to 7 days back")
    return day


Day = Annotated[str, AfterValidator(_past_day)]
RecentDay = Annotated[str, AfterValidator(_past_day), AfterValidator(_this_week)]
Meal = Literal["last", "breakfast", "lunch", "dinner", "snack"]  # Gemini refuses an empty string here


def _too_much(name: str, kcal: float) -> str:
    """Why an amount can't be right, or "". Catches a gram count sent as a number of cups."""
    if kcal <= 5000:
        return ""
    return (f"{name} comes to {kcal:.0f} kcal, which can't be right, so nothing was changed. Check the number "
            "and unit: 150 g is quantity=150, unit='g'.")


def _what(meal: dict) -> str:
    """Names the meal a tool changed, so the reply can't claim it changed another one."""
    return f"{(meal['meal_type'] or 'unknown').replace('unknown', 'meal')} ({meal['foods']})"


def _no_meal(meal: str) -> str:
    return f"No {'meal' if meal == 'last' else meal} was logged in the last 24 hours, so nothing was changed."


def _authoritative_total(uid: str, day: str = "") -> str:
    """Post-mutation totals, worded to win against the copy in the system prompt.

    Both the system prompt and this string carry the day's totals, and they must
    never disagree. The prompt's copy is built before the tool runs, so after a
    mutation it is stale by one change. Rather than remove it -- it is what lets
    "how am I doing?" answer with zero tool calls -- this string states
    precedence explicitly and sits immediately before generation, where a small
    model actually reads it. Observed failure without this: the model invents a
    plausible number instead of quoting either one.

    `day` is the day the changed meal counts toward, when that may not be today.
    """
    past = ""
    if day and day != db.today_str():
        p = db.daily_totals(uid, day)
        past = (f"This meal counts toward {'yesterday' if day == db.today_str(-1) else day}, not today; say so. "
                f"That day is now at {p['kcal']:.0f} kcal, {p['protein_g']:.0f}g protein. ")
    t = db.daily_totals(uid)
    # the line break marks where the user-facing part ends, see agent._changes_made
    return "\n" + past + (
        f"TODAY'S TOTAL AFTER THIS CHANGE (use exactly these numbers, they replace "
        f"any totals given earlier in your instructions): {t['kcal']:.0f} kcal, "
        f"{t['protein_g']:.0f}g protein, {t['carbs_g']:.0f}g carbs, {t['fat_g']:.0f}g fat."
        + db.goal_progress(uid, t)
    )


# --------------------------------------------------------------------------
# schemas
# --------------------------------------------------------------------------

class FoodItem(BaseModel):
    name: str = Field(description="Plain food name, e.g. 'paratha', 'chai', 'dal'")
    quantity: float = Field(default=1.0, description="How many units. Fractions are fine (0.5, 0.67)")
    unit: str = Field(default="", description="The unit they said, unconverted: piece, cup, bowl, plate, glass, "
                      "slice, g, ml. '150 g paneer' is quantity=150, unit='g'. Blank if they gave none")
    kcal: float | None = Field(default=None, description="ONLY if the user states the calories, e.g. from a "
                               "label: the total for what they ate of this item. Never your own estimate")
    protein_g: float | None = Field(default=None, description="Same, for grams of protein they state")


class LogMealArgs(BaseModel):
    items: list[FoodItem]
    meal_type: str = Field(default="unknown", description="breakfast, lunch, dinner, snack, or unknown")
    note: str = Field(default="", description="Anything worth keeping about this meal, e.g. 'shared, ate half'")
    day: RecentDay = Field(default="", description="When they ate it, if not today: 'yesterday' (also for "
                           "'last night'), a weekday like 'monday', or '3 days ago'. Leave blank for today.")


# --------------------------------------------------------------------------
# write tools
# --------------------------------------------------------------------------

def _state(info: dict, qty: float, kcal: float | None, protein_g: float | None) -> None:
    """Put calories or protein the user read off a label in place of the table's."""
    if kcal is not None:
        ratio = kcal / qty / info["kcal_per_unit"] if info["kcal_per_unit"] else 1
        for m in nutrition.MACROS:
            info[m] *= ratio
        info["kcal_per_unit"] = kcal / qty
    if protein_g is not None:
        info["protein_per_unit"] = protein_g / qty


@tool(args_schema=LogMealArgs)
def log_meal(items: list[FoodItem], meal_type: str = "unknown", note: str = "", day: str = "") -> str:
    """Log a NEW meal the user ate, today or on an earlier day. Do not use this to fix a
    meal already logged -- use correct_item, scale_last_meal, move_last_meal or
    delete_last_meal for that."""
    uid = _uid()
    resolved, lines = [], []
    for it in items:
        info = nutrition.portion(it.name, it.unit)
        if info is None:
            return f"Nothing was logged: can't tell how much a '{it.unit}' of {it.name} is. Ask for a rough amount."
        qty = float(it.quantity or 1)
        _state(info, qty, it.kcal, it.protein_g)
        kcal = qty * info["kcal_per_unit"]
        if wrong := _too_much(it.name, kcal):
            return wrong
        resolved.append({**info, "quantity": qty})
        lines.append(f"{qty:g} {info['unit']} {info['name']} = {kcal:.0f} kcal")

    if not resolved:
        return "Nothing to log -- no foods were given."

    db.insert_meal(uid, resolved, meal_type=meal_type, source="text", note=note, meal_date=day)
    return "Logged: " + "; ".join(lines) + "." + _authoritative_total(uid, day)


@tool
def correct_item(food: str, new_quantity: float | None = None, unit: str = "", kcal: float | None = None,
                 meal: Meal = "last") -> str:
    """Fix the amount of something ALREADY logged, e.g. 'that was 3 rotis not 2'. Finds the
    most recent matching item and changes it in place. This replaces the old number -- it
    does not add to it. new_quantity=0 removes the item. unit: only if they name a new one,
    e.g. 'it was 150 g'. kcal: only if they state the item's total calories. meal: only if
    they name one, e.g. 'the dal at lunch'."""
    uid = _uid()
    item = db.find_recent_item(uid, food, meal)
    if not item:
        return f"Couldn't find anything matching '{food}' logged {'recently' if meal == 'last' else 'as ' + meal}."
    qty = item["quantity"] if new_quantity is None else float(new_quantity)
    if qty < 0:
        return "A quantity can't be negative, so nothing was changed."
    info = nutrition.portion(item["name"], unit) if unit and unit != item["unit"] else dict(item)
    if info is None:
        return f"Nothing was changed: can't tell how much a '{unit}' of {food} is. Ask for a rough amount."
    if qty:
        _state(info, qty, kcal, None)
        if wrong := _too_much(food, qty * info["kcal_per_unit"]):
            return wrong
    db.update_item(item, qty, {k: info[k] for k in ("unit", *nutrition.MACROS)})
    was = f"{item['quantity']:g} {item['unit']}"
    now = f"{qty:g} {info['unit']} = {qty * info['kcal_per_unit']:.0f} kcal"
    return (f"Updated {item['name']}: was {was}, now {now}." if qty else f"Removed {item['name']}.") \
        + _authoritative_total(uid, item["meal_date"])


@tool
def scale_last_meal(factor: float, reason: str = "", meal: Meal = "last") -> str:
    """Multiply every item in the most recent meal by a factor. Use for
    'half of that was my brother's' (0.5) or 'I only ate two thirds' (0.67).
    meal: if they name one, 'only ate half my lunch' is meal='lunch', even if they ate since."""
    uid = _uid()
    if not 0 < factor <= 10:
        return "The factor must be above 0 and at most 10. To remove a meal, use delete_last_meal."
    last = db.last_meal(uid, meal)
    if not last:
        return _no_meal(meal)
    db.scale_meal(last["id"], float(factor))
    return (
        f"Changed your {_what(last)} to {factor:g}x{(' (' + reason + ')') if reason else ''}."
        + _authoritative_total(uid, last["meal_date"])
    )


@tool
def move_last_meal(day: RecentDay, meal: Meal = "last") -> str:
    """Change which day the most recently logged meal counts toward. Use for 'that was
    yesterday, not today'. day: 'today', 'yesterday', a weekday like 'monday', or '3 days ago'.
    meal: only if they name one."""
    uid = _uid()
    last = db.last_meal(uid, meal)
    if not last:
        return _no_meal(meal)
    db.move_meal(last["id"], day)
    return f"Moved your {_what(last)} to {day}." + _authoritative_total(uid, day)


@tool
def delete_last_meal(meal: Meal = "last") -> str:
    """Remove the most recently logged meal entirely. meal: only if they name one, e.g.
    'delete my lunch'. To remove one food from a meal, use correct_item with new_quantity=0."""
    uid = _uid()
    last = db.last_meal(uid, meal)
    if not last:
        return _no_meal(meal)
    db.soft_delete_meal(last["id"])
    return f"Removed your {_what(last)}." + _authoritative_total(uid, last["meal_date"])


# --------------------------------------------------------------------------
# read tools
# --------------------------------------------------------------------------

@tool
def today_summary() -> str:
    """Current running totals for today, plus progress against any stored goal.
    Use this for 'how am I doing', 'how much protein have I had', 'calories today'."""
    uid = _uid()
    t = db.daily_totals(uid)
    return (
        f"Today: {t['kcal']:.0f} kcal, {t['protein_g']:.0f}g protein, "
        f"{t['carbs_g']:.0f}g carbs, {t['fat_g']:.0f}g fat across {t['meals']} meal(s)."
        + db.goal_progress(uid, t)
    )


@tool
def week_summary() -> str:
    """The last 7 days including today: calories per day, the total, the daily average and which
    days have nothing logged. Use for 'how was my week' and 'my average calories'."""
    uid = _uid()
    days = db.logged_days(uid, db.today_str(-6))
    if not days:
        return "Nothing logged in the last 7 days."
    name = lambda k: f"{date.fromisoformat(db.today_str(-k)):%a %d %b}"  # noqa: E731
    week = [(name(k), days.get(db.today_str(-k))) for k in range(6, -1, -1)]
    total = {m: sum(d[m] for d in days.values()) for m in ("kcal", "protein_g")}
    return (f"Last 7 days: logged {len(days)} of 7. Average on logged days: {total['kcal'] / len(days):.0f} kcal, "
            f"{total['protein_g'] / len(days):.0f}g protein. Total: {total['kcal']:.0f} kcal. "
            + "; ".join(f"{n}: {d['kcal']:.0f} kcal" if d else f"{n}: nothing logged" for n, d in week)
            + ". Give the average and days logged; list the days only if asked.")


@tool
def meals_on_day(day: Day) -> str:
    """List what the user ate on a given day: 'today', 'yesterday', a weekday like
    'monday', '3 days ago', or YYYY-MM-DD. Use this for 'same as yesterday' and
    'what did I have Monday'."""
    uid = _uid()
    meals = db.get_meals(uid, day)
    if not meals:
        return f"Nothing logged for {day}."
    parts = []
    for m in meals:
        items = ", ".join(f"{i['quantity']:g} {i['unit']} {i['name']}" for i in m["items"])
        parts.append(f"{m['meal_type']}: {items}")
    t = db.daily_totals(uid, day)
    return f"{day} -- " + " | ".join(parts) + f" (total {t['kcal']:.0f} kcal)"


@tool
def lookup_nutrition(food: str, quantity: float = 1.0, unit: str = "") -> str:
    """Check calories and macros for a food WITHOUT logging it. unit: as the user
    said it, e.g. 'g' or 'plate'. Use when the
    user asks 'how many calories in X' or when you need the number to decide
    whether a portion guess matters."""
    info = nutrition.portion(food, unit)
    if info is None:
        return f"Can't tell how much a '{unit}' of {food} is."
    return (
        f"{quantity:g} {info['unit']} {info['name']}: "
        f"{quantity * info['kcal_per_unit']:.0f} kcal, "
        f"{quantity * info['protein_per_unit']:.1f}g protein, "
        f"{quantity * info['carbs_per_unit']:.1f}g carbs, "
        f"{quantity * info['fat_per_unit']:.1f}g fat"
        + ("" if info["veg"] else " (non-vegetarian)")
    )


# --------------------------------------------------------------------------
# memory tools
# --------------------------------------------------------------------------

@tool
def recall_memory(query: str) -> str:
    """Look up something stored about this user -- especially a saved meal
    shortcut like 'my usual'. Call this BEFORE asking the user what a shortcut
    means; they have probably told you already in an earlier session."""
    return memory.recall(_uid(), query)


@tool
def remember(key: str, value: str) -> str:
    """Store a durable fact the user just stated outright, e.g. they are
    vegetarian or targeting 140g of protein. Only for things still true next
    month -- never for what they ate today.

    key must be one of: diet.restriction, diet.allergy, diet.dislikes,
    goal.calories, goal.protein_g, goal.weight, profile.name,
    profile.household, habit.breakfast, habit.schedule, habit.cooking,
    pref.detail"""
    if key not in memory.FACT_KEYS:
        return f"'{key}' is not a valid memory key. Valid keys: {', '.join(memory.FACT_KEYS)}"
    memory.save_fact(_uid(), key, value, confidence=0.95)
    return f"Noted: {value}"


class SaveShortcutArgs(BaseModel):
    phrase: str = Field(description="What the user calls it, e.g. 'my usual'")
    description: str = Field(description="Short human description, e.g. '2 parathas and chai'")
    items: list[FoodItem]


@tool(args_schema=SaveShortcutArgs)
def save_shortcut(phrase: str, description: str, items: list[FoodItem]) -> str:
    """Teach a named meal shortcut so the user can say it again later, e.g.
    after they explain what 'my usual' is. Call this once you know the contents."""
    memory.save_alias(
        _uid(), phrase, description,
        [i.model_dump(exclude_none=True) for i in items],
    )
    return f"Saved '{phrase}' as {description}."


ALL_TOOLS = [
    log_meal, correct_item, scale_last_meal, move_last_meal, delete_last_meal,
    today_summary, week_summary, meals_on_day, lookup_nutrition,
    recall_memory, remember, save_shortcut,
]

EDIT_TOOLS = (correct_item, scale_last_meal, move_last_meal, delete_last_meal)

# A photo turn adds one meal and never edits an earlier one (see agent._assistant).
PHOTO_TOOLS = [x for x in ALL_TOOLS if x not in EDIT_TOOLS]
