#!/usr/bin/env python3
"""Calorie Tracker: meal log for an AI agent. Python 3.9+, standard library only.

Day totals are never stored and never computed by the model: every total is a
SUM() over logged items, read fresh after each change, so a correction is one
UPDATE and cannot double-count. Food data comes from setup.py, run once.

    python3 calorie_tracker.py [--db PATH] <command> [args]
"""

import argparse
import json
import math
import re
import shlex
import sqlite3
import sys
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

FOODS_VERSION = 1  # setup.py stamps this into PRAGMA user_version
SETUP = "Food table not installed or outdated. Run scripts/setup.py once, then rerun this command."
GOALS = (("goal.calories", " kcal", "calorie"), ("goal.protein_g", "g", "protein"))
FACT_KEYS = (
    "diet.restriction", "diet.allergy", "diet.dislikes", "goal.calories",
    "goal.protein_g", "goal.weight", "profile.name", "profile.household",
    "habit.breakfast", "habit.schedule", "habit.cooking", "pref.detail",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS meals (id INTEGER PRIMARY KEY, meal_date TEXT NOT NULL,
  logged_at TEXT NOT NULL, meal_type TEXT, note TEXT, deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, meal_id INTEGER NOT NULL,
  food TEXT NOT NULL, name TEXT NOT NULL, qty REAL NOT NULL, unit TEXT NOT NULL,
  kcal REAL NOT NULL, protein REAL NOT NULL, carbs REAL NOT NULL, fat REAL NOT NULL);
CREATE TABLE IF NOT EXISTS foods (food TEXT PRIMARY KEY, display TEXT NOT NULL, unit TEXT NOT NULL,
  kcal REAL NOT NULL, protein REAL NOT NULL, carbs REAL NOT NULL, fat REAL NOT NULL,
  veg INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'user');
CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, food TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memories (key TEXT PRIMARY KEY, kind TEXT NOT NULL,
  value TEXT NOT NULL, payload TEXT, updated_at TEXT NOT NULL);
"""


def today(days_ago=0):
    return (date.today() - timedelta(days=abs(days_ago))).isoformat()


def number(s):
    """A finite number >= 0, for quantities, factors and nutrition values."""
    try:
        v = float(s)
    except ValueError:
        v = -1.0
    if not (math.isfinite(v) and v >= 0):
        raise argparse.ArgumentTypeError(f"expected a number >= 0, got {s!r}")
    return v


def set_up(c):
    return c.execute("PRAGMA user_version").fetchone()[0] >= FOODS_VERSION


def foods(c):
    if not set_up(c):
        sys.exit(SETUP)
    table = {r[0]: tuple(r)[1:] for r in
             c.execute("SELECT food, display, unit, kcal, protein, carbs, fat, veg FROM foods")}
    return table, dict(c.execute("SELECT alias, food FROM aliases").fetchall())


def norm(name, aliases):
    n = " ".join(re.sub(r"[^a-z0-9 ]", " ", name.lower()).split())
    return aliases.get(n, n)


def similarity(a, b):
    return SequenceMatcher(None, a, b).ratio()


def resolve(table, aliases, name):
    """Food key for an exact, alias or near-spelling ('samosas') match, else None.

    Looser matches ('grilled salmon' -> salmon) are refused on purpose: the
    agent gets suggestions and decides, rather than the script guessing.
    """
    n = norm(name, aliases)
    if n in table:
        return n
    # ponytail: linear scan over every food; fine to a few thousand rows.
    best = max(table, key=lambda k: similarity(k, n))
    return best if n and similarity(best, n) >= 0.85 else None


def closest(table, name):
    words = set(name.lower().split())
    return sorted(table, key=lambda k: -len(words & set(k.split())) - similarity(k, name.lower()))[:3]


def parse_items(c, tokens):
    """'food' or 'food=qty' tokens -> [(key, row, qty)]. All of them or none."""
    table, aliases = foods(c)
    out, missing = [], []
    for t in tokens:
        name, _, q = t.rpartition("=") if "=" in t else (t, "", "1")
        try:
            q = number(q)
        except argparse.ArgumentTypeError as e:
            sys.exit(f"{t}: {e}")
        key = resolve(table, aliases, name)
        if key:
            out.append((key, table[key], q))
        else:
            missing.append(f"{name.strip()} (closest: {', '.join(closest(table, name))})")
    if missing:
        sys.exit("UNKNOWN FOOD: " + "; ".join(missing) + ". Nothing was logged. If a closest name "
                 "is the same food, rerun using it. Otherwise estimate ONE standard unit, save it "
                 "with add-food, then rerun.")
    return out


def loggable(pairs):
    return "log " + shlex.join(f"{k}={q:g}" for k, q in pairs)


def sums(c, day):
    return c.execute(
        "SELECT COALESCE(SUM(i.qty*i.kcal),0), COALESCE(SUM(i.qty*i.protein),0),"
        " COALESCE(SUM(i.qty*i.carbs),0), COALESCE(SUM(i.qty*i.fat),0), COUNT(DISTINCT m.id)"
        " FROM meals m JOIN items i ON i.meal_id = m.id WHERE m.meal_date = ? AND m.deleted = 0",
        (day,)).fetchone()


def goals(c):
    g = {}
    for key, *_ in GOALS:
        r = c.execute("SELECT value FROM memories WHERE key = ?", (key,)).fetchone()
        m = r and re.search(r"\d+(?:\.\d+)?", r[0])
        if m:
            g[key] = float(m.group())
    return g


def vs(goal, have, unit, under):
    d = goal - have
    return f"{abs(d):.0f}{unit} {under if d >= 0 else 'over'}"


def summary(c, day):
    k, p, cb, f, n = sums(c, day)
    s = f"{k:.0f} kcal, {p:.0f}g protein, {cb:.0f}g carbs, {f:.0f}g fat across {n} meal(s)"
    g = goals(c)
    for (key, unit, label), have in zip(GOALS, (k, p)):
        if key in g:
            s += f"; {label} goal {g[key]:g}{unit}, {vs(g[key], have, unit, 'left')}"
    return s


def after_change(c, day):
    label = "DAY TOTAL" if day == today() else f"TOTAL FOR {day}"
    return f"\n{label} AFTER THIS CHANGE (quote these, never recompute): {summary(c, day)}"


def last_meal(c):
    r = c.execute("SELECT id FROM meals WHERE meal_date = ? AND deleted = 0 ORDER BY id DESC LIMIT 1",
                  (today(),)).fetchone()
    if not r:
        sys.exit("No meal logged today. Nothing changed.")
    return r[0]


def cmd_context(c, a):
    rows = c.execute("SELECT key, kind, value FROM memories ORDER BY updated_at DESC").fetchall()
    out = [f"Date: {today()}"] + ([] if set_up(c) else [SETUP])
    facts = [r["value"] for r in rows if r["kind"] == "fact"]
    shortcuts = [r["key"].removeprefix("alias.") for r in rows if r["kind"] == "alias"]
    if facts:
        out.append("Known about the user: " + "; ".join(facts))
    if shortcuts:
        out.append("Saved meal shortcuts (expand with recall): " + ", ".join(shortcuts))
    return "\n".join(out + [f"Today so far: {summary(c, today())}."])


def cmd_log(c, a):
    items, day = parse_items(c, a.items), today(a.days_ago)
    mid = c.execute("INSERT INTO meals (meal_date, logged_at, meal_type, note) VALUES (?,?,?,?)",
                    (day, datetime.now().isoformat(timespec="seconds"), a.meal, a.note)).lastrowid
    c.executemany(
        "INSERT INTO items (meal_id, food, name, qty, unit, kcal, protein, carbs, fat)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        [(mid, key, d, q, u, k, p, cb, f) for key, (d, u, k, p, cb, f, _), q in items])
    return "Logged: " + "; ".join(f"{q:g} {r[1]} {r[0]} = {q * r[2]:.0f} kcal" for _, r, q in items) \
        + "." + after_change(c, day)


def cmd_correct(c, a):
    frag = a.food.lower().strip()
    if not frag:
        sys.exit("Say which food to correct.")
    key = resolve(*foods(c), a.food)
    rows = c.execute(
        "SELECT i.id, i.food, i.name, i.qty, i.unit, m.meal_date FROM items i JOIN meals m"
        " ON m.id = i.meal_id WHERE m.deleted = 0 AND m.meal_date >= ? ORDER BY i.id DESC",
        (today(1),)).fetchall()
    item = next((r for r in rows if r["food"] == key or frag in r["name"].lower()), None)
    if not item:
        sys.exit(f"Nothing matching '{a.food}' logged since yesterday. Nothing changed.")
    c.execute("UPDATE items SET qty = ? WHERE id = ?", (a.qty, item["id"]))
    return f"Updated {item['name']}: was {item['qty']:g}, now {a.qty:g} {item['unit']}." \
        + after_change(c, item["meal_date"])


def cmd_scale(c, a):
    c.execute("UPDATE items SET qty = qty * ? WHERE meal_id = ?", (a.factor, last_meal(c)))
    return f"Scaled today's last meal by {a.factor:g}." + after_change(c, today())


def cmd_delete(c, a):
    c.execute("UPDATE meals SET deleted = 1 WHERE id = ?", (last_meal(c),))
    return "Removed today's last meal." + after_change(c, today())


def cmd_today(c, a):
    return f"Today: {summary(c, today())}."


def cmd_day(c, a):
    d = today(a.days_ago)
    meals = c.execute("SELECT id, meal_type FROM meals WHERE meal_date = ? AND deleted = 0 ORDER BY id",
                      (d,)).fetchall()
    out = [f"{d}:"]
    for m in meals:
        its = c.execute("SELECT food, name, qty, unit FROM items WHERE meal_id = ? AND qty > 0 ORDER BY id",
                        (m["id"],)).fetchall()
        if its:
            out.append(f"- {m['meal_type']}: " + ", ".join(f"{i['qty']:g} {i['unit']} {i['name']}" for i in its)
                       + "   [to repeat: " + loggable((i["food"], i["qty"]) for i in its) + "]")
    return "\n".join(out + [f"Total: {summary(c, d)}."]) if len(out) > 1 else f"Nothing logged for {d}."


def cmd_week(c, a):
    rows = {r[0]: r[1:] for r in c.execute(
        "SELECT m.meal_date, SUM(i.qty*i.kcal), SUM(i.qty*i.protein) FROM meals m JOIN items i"
        " ON i.meal_id = m.id WHERE m.deleted = 0 AND m.meal_date > ? GROUP BY m.meal_date", (today(7),))}
    out = [f"{d}: " + (f"{rows[d][0]:.0f} kcal, {rows[d][1]:.0f}g protein" if d in rows else "nothing logged")
           for d in map(today, range(6, -1, -1))]
    if rows:
        avg = [sum(v[i] for v in rows.values()) / len(rows) for i in (0, 1)]
        line = f"Average over {len(rows)} logged day(s): {avg[0]:.0f} kcal, {avg[1]:.0f}g protein"
        g = goals(c)
        for (key, unit, label), have in zip(GOALS, avg):
            if key in g:
                line += f"; {label} goal {g[key]:g}{unit}, {vs(g[key], have, unit, 'under')} on average"
        out.append(line + ". Days with nothing logged are left out of the average.")
    return "\n".join(out)


def cmd_lookup(c, a):
    _, (d, u, k, p, cb, f, veg), _ = parse_items(c, [a.food])[0]
    q = a.qty
    return (f"{q:g} {u} {d}: {q * k:.0f} kcal, {q * p:.1f}g protein, {q * cb:.1f}g carbs, "
            f"{q * f:.1f}g fat" + ("" if veg else " (non-vegetarian)"))


def cmd_add_food(c, a):
    key = norm(a.name, foods(c)[1])
    if not key:
        sys.exit("Food name is empty.")
    c.execute("INSERT OR REPLACE INTO foods VALUES (?,?,?,?,?,?,?,?,'user')",
              (key, a.name.strip(), a.unit, a.kcal, a.protein, a.carbs, a.fat, int(not a.nonveg)))
    return f"Saved {a.name.strip()}: {a.kcal:g} kcal per {a.unit}. Used from now on."


def remember(c, key, kind, value, payload=None):
    c.execute("INSERT OR REPLACE INTO memories VALUES (?,?,?,?,?)",
              (key, kind, value, payload, datetime.now().isoformat(timespec="seconds")))


def cmd_remember(c, a):
    if a.key in {k for k, *_ in GOALS} and not re.search(r"\d", a.value):
        sys.exit(f"{a.key} needs a number, e.g. remember goal.calories 2000")
    remember(c, a.key, "fact", a.value)
    return f"Noted: {a.value}"


def cmd_shortcut(c, a):
    items = parse_items(c, a.items)
    remember(c, "alias." + a.phrase.lower().strip(), "alias", a.description,
             json.dumps([[k, q] for k, _, q in items]))
    return f"Saved '{a.phrase}' as {a.description}."


def cmd_recall(c, a):
    stop = {"my", "the", "a", "an", "your", "our"}
    toks = [t for t in re.sub(r"[^a-z0-9 ]", " ", a.query.lower()).split() if t not in stop]
    hits = []
    for r in c.execute("SELECT * FROM memories"):
        hay = f"{r['key']} {r['value']} {r['payload'] or ''}".lower()
        if s := sum(t in hay for t in toks):
            hits.append((s, r))
    out = []
    for _, r in sorted(hits, key=lambda h: -h[0])[:5]:
        out.append(f"{r['key']}: {r['value']}"
                   + (f"   [to log it: {loggable(json.loads(r['payload']))}]" if r["payload"] else ""))
    return "\n".join(out) or "Nothing stored matches that."


def main(argv=None):
    ap = argparse.ArgumentParser(description="Calorie tracker meal log. See SKILL.md.")
    ap.add_argument("--db", default="~/.calorie-tracker/meals.db")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cmd(name, fn, *args):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        for a in args:
            p.add_argument(a)
        return p

    cmd("context", cmd_context)
    p = cmd("log", cmd_log)
    p.add_argument("items", nargs="+")
    p.add_argument("--meal", default="unknown", choices=("breakfast", "lunch", "dinner", "snack", "unknown"))
    p.add_argument("--note", default="")
    p.add_argument("--days-ago", type=int, default=0)
    cmd("correct", cmd_correct, "food").add_argument("qty", type=number)
    cmd("scale", cmd_scale).add_argument("factor", type=number)
    cmd("delete", cmd_delete)
    cmd("today", cmd_today)
    cmd("day", cmd_day).add_argument("days_ago", type=int)
    cmd("week", cmd_week)
    cmd("lookup", cmd_lookup, "food").add_argument("qty", nargs="?", type=number, default=1.0)
    p = cmd("add-food", cmd_add_food, "name")
    p.add_argument("--unit", required=True)
    for f in ("kcal", "protein", "carbs", "fat"):
        p.add_argument(f"--{f}", required=True, type=number)
    p.add_argument("--nonveg", action="store_true")
    cmd("remember", cmd_remember).add_argument("key", choices=FACT_KEYS)
    sub.choices["remember"].add_argument("value")
    cmd("recall", cmd_recall, "query")
    cmd("shortcut", cmd_shortcut, "phrase", "description").add_argument("items", nargs="+")

    a = ap.parse_args(argv)
    path = Path(a.db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    with c:  # commits on success; any exit or error rolls the whole command back
        print(a.fn(c, a))
    c.close()


if __name__ == "__main__":
    main()
