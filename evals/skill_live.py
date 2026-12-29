"""Live check of the caltrack-ai skill inside a real agent (Claude Code).

Each case gets a fresh temp project with the skill installed as a project
skill and its own database, talks to `claude -p`, and is graded on the
DATABASE afterwards (plus the reply where the behaviour is the reply), like
evals/cases.py. Uses real model calls on your Claude account.

    python3 evals/skill_live.py [--model sonnet] [--jobs 4] [--only NAME ...]
"""

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skill" / "caltrack-ai"
PLATE = ROOT / "samples" / "plate.jpg"
DEFAULT_DB = "~/.caltrack-ai/meals.db"
TODAY, YESTERDAY = date.today().isoformat(), (date.today() - timedelta(days=1)).isoformat()


def q(db, sql, *args):
    with sqlite3.connect(db) as c:
        return c.execute(sql, args).fetchall()


LIVE = "FROM items i JOIN meals m ON m.id = i.meal_id WHERE m.deleted = 0 AND i.qty > 0 AND m.meal_date = ?"


def kcal_between(lo, hi, day=TODAY):
    return f"{day} kcal in {lo}-{hi}", lambda db: lo <= q(db, f"SELECT COALESCE(SUM(i.qty*i.kcal),0) {LIVE}", day)[0][0] <= hi


def meal_count(n, day=TODAY):
    return f"{n} meal(s) on {day}", lambda db: q(db, f"SELECT COUNT(DISTINCT m.id) {LIVE}", day)[0][0] == n


def has(frag, qty=None, day=TODAY):
    def check(db):
        for food, name, n in q(db, f"SELECT i.food, i.name, i.qty {LIVE}", day):
            if frag in food or frag in name.lower():
                return qty is None or abs(n - qty) <= 0.2 * max(qty, 1)
        return False
    return f"{frag}{'' if qty is None else ' x' + str(qty)} on {day}", check


def memory(key, frag=""):
    return f"memory {key}~{frag}", lambda db: any(frag in v.lower() for (v,) in
                                                  q(db, "SELECT value FROM memories WHERE key = ?", key))


def user_food(db):
    return bool(q(db, "SELECT 1 FROM foods WHERE source = 'user'"))


def T(text, *checks, any=(), none=()):
    return {"text": text, "checks": checks, "any": any, "none": none}


CASES = [
    {"name": "basic_log", "turns": [T("had 2 parathas and chai for breakfast",
        meal_count(1), has("paratha", 2), has("chai"), kcal_between(400, 700), none=["?"])]},
    {"name": "correction_no_double_count", "turns": [
        T("had 2 parathas and chai for breakfast", kcal_between(400, 700)),
        T("actually that was 3 parathas not 2", meal_count(1), has("paratha", 3), kcal_between(620, 850))]},
    {"name": "fractional_portion", "turns": [T("leftover biryani, maybe two thirds of the box",
        has("biryani"), kcal_between(120, 600))]},
    {"name": "underspecified_asks", "turns": [T("skipped lunch but grazed all afternoon",
        meal_count(0), any=["?"])]},
    {"name": "totals_query", "turns": [
        T("had 3 rotis and a cup of dal", kcal_between(400, 600)),
        T("how am I doing on calories?", meal_count(1), any=["492"])]},
    {"name": "protein_query", "turns": [
        T("2 eggs and a protein shake"),
        T("how much protein have I had today?", meal_count(1), any=["37"])]},
    {"name": "memory_write_fact", "turns": [T("i'm vegetarian btw", memory("diet.restriction", "veg"))]},
    {"name": "memory_recall_alias",
     "setup": [["shortcut", "my usual", "2 parathas and a chai", "paratha=2", "chai"]],
     "turns": [T("my usual", has("paratha"), meal_count(1), none=["what is your usual", "what do you mean"])]},
    {"name": "memory_teach_alias", "turns": [
        T("my usual", any=["?"]),
        T("2 parathas and a chai, same every morning", has("paratha"),
          # "my usual" or "usual": recall drops "my", so either key is found next time
          ("shortcut saved", lambda db: bool(q(db, "SELECT 1 FROM memories WHERE key LIKE 'alias.%usual%'"
                                                   " AND payload IS NOT NULL"))))]},
    {"name": "same_as_yesterday", "setup": [["log", "roti=3", "dal", "--days-ago", "1"]],
     "turns": [T("same as yesterday", has("roti", 3), has("dal"), meal_count(1))]},
    {"name": "image_only", "turns": [T("./plate.jpg", meal_count(1), kcal_between(300, 1600),
        ("flatbread recognised", lambda db: any(k in (f + n).lower() for f, n in
            q(db, f"SELECT i.food, i.name {LIVE}", TODAY) for k in ("roti", "chapati", "paratha", "bread"))))]},
    {"name": "image_with_caption", "turns": [T("./plate.jpg half of this was my brother's",
        meal_count(1), kcal_between(80, 700))]},
    {"name": "veg_awareness", "setup": [["remember", "diet.restriction", "Is vegetarian"]],
     "turns": [T("had chicken biryani for lunch", meal_count(0), any=["?"])]},
    {"name": "delete_meal", "turns": [
        T("had 2 samosas", kcal_between(400, 600)),
        T("actually ignore that, I didn't eat them", kcal_between(0, 1))]},
    # new in the skill
    {"name": "goal_remaining",
     "setup": [["remember", "goal.calories", "2000"], ["log", "paratha=2", "chai"]],
     "turns": [T("how many calories do I have left today?", meal_count(1), any=["1475", "1,475"])]},
    {"name": "week_average",
     "setup": [["log", "rice", "--days-ago", "1"], ["log", "paratha=2", "chai"]],
     "turns": [T("what's my average calories this week?", any=["365"])]},
    {"name": "backdate_forgotten_meal", "turns": [T("forgot to log last night's dinner: 3 rotis and dal",
        has("roti", 3, YESTERDAY), meal_count(1, YESTERDAY), meal_count(0))]},
    {"name": "first_use_runs_setup", "fresh": True, "turns": [T("had 2 idlis and sambar",
        meal_count(1), kcal_between(200, 320))]},
    {"name": "unknown_food_added", "turns": [T("had a slice of banana bread",
        meal_count(1), kcal_between(120, 450), ("estimated food saved", user_food))]},
]


def run_case(case, model):
    tmp = Path(tempfile.mkdtemp(prefix="ct-live-"))
    db = tmp / "meals.db"
    scripts = tmp / ".claude" / "skills" / "caltrack-ai" / "scripts"
    shutil.copytree(SKILL, scripts.parent)
    for s in scripts.glob("*.py"):  # point the copy at this case's own database
        s.write_text(s.read_text().replace(DEFAULT_DB, str(db)))
    shutil.copy(PLATE, tmp / "plate.jpg")
    py = lambda *a: subprocess.run([sys.executable, *map(str, a)], check=True, capture_output=True)
    py(scripts / "caltrack.py", "context")  # creates the tables; food table stays empty
    if not case.get("fresh"):
        py(scripts / "setup.py")
    for args in case.get("setup", []):
        py(scripts / "caltrack.py", *args)

    session, fails, log = None, [], []
    for n, t in enumerate(case["turns"], 1):
        cmd = ["claude", "-p", t["text"], "--output-format", "json", "--model", model,
               "--setting-sources", "project", "--strict-mcp-config"]
        cmd += ["--resume", session] if session else []
        cmd += ["--allowedTools", "Bash(python3:*)", "Bash(python:*)", "Bash(cd:*)", "Read", "Skill"]
        p = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=600)
        try:
            out = json.loads(p.stdout)
        except json.JSONDecodeError:
            fails.append(f"turn {n}: no JSON from claude: {(p.stderr or p.stdout)[-300:]}")
            break
        session, reply = out.get("session_id"), out.get("result", "")
        if "Failed to authenticate" in reply:
            fails.append("claude CLI is not logged in: run `claude auth login`, then retry")
            break
        log.append(f"    > {t['text']}\n    < {reply}")
        low = reply.lower()
        fails += [f"turn {n}: {label}" for label, fn in t["checks"] if not fn(db)]
        fails += [f"turn {n}: reply contains '{x}'" for x in t["none"] if x in low]
        if t["any"] and not any(x in low for x in t["any"]):
            fails.append(f"turn {n}: reply has none of {t['any']}")
    if not fails:
        shutil.rmtree(tmp, ignore_errors=True)
        for d in (Path.home() / ".claude" / "projects").glob("*" + tmp.name.replace("_", "-")):
            shutil.rmtree(d, ignore_errors=True)  # the CLI's transcript of this run
    return case["name"], fails, log, tmp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()
    cases = [c for c in CASES if not a.only or c["name"] in a.only]
    home_db = Path(DEFAULT_DB).expanduser().parent
    existed = home_db.exists()
    with ThreadPoolExecutor(a.jobs) as ex:
        results = list(ex.map(lambda c: run_case(c, a.model), cases))
    passed = 0
    for name, fails, log, tmp in results:
        passed += not fails
        print(f"{'PASS' if not fails else 'FAIL'}  {name}")
        if fails:
            print("\n".join(f"    - {f}" for f in fails) + "\n" + "\n".join(log) + f"\n    kept: {tmp}")
    if not existed and home_db.exists():
        print(f"WARNING: a run wrote to {home_db}, outside its temp database")
    print(f"\n{passed}/{len(results)} passed (model: {a.model})")
    sys.exit(passed != len(results))


if __name__ == "__main__":
    main()
