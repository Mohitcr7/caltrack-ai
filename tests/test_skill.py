"""The Agensi skill scripts, end to end through their CLIs. Stdlib only.

    python3 tests/test_skill.py
"""

import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skill" / "calorie-tracker" / "scripts"
DB = Path(tempfile.mkdtemp()) / "test.db"


def run(*args, ok=True, script="calorie_tracker.py"):
    p = subprocess.run([sys.executable, "-I", str(SCRIPTS / script), "--db", str(DB), *args],
                       capture_output=True, text=True)
    out = p.stdout + p.stderr
    assert (p.returncode == 0) == ok, f"{args}: exit {p.returncode}\n{out}"
    return out


def total(out):
    return out.split("AFTER THIS CHANGE")[1].split(":", 1)[1].split(" kcal")[0].strip()


assert "setup.py" in run("log", "chai", ok=False)              # no food table yet: refuses, explains
run(script="setup.py")
with sqlite3.connect(DB) as c:
    assert not c.execute("SELECT alias FROM aliases WHERE food NOT IN (SELECT food FROM foods)").fetchall()

assert total(run("log", "paratha=2", "chai")) == "525"
assert total(run("correct", "parathas", "3")) == "735"         # replaces 2 with 3, never adds
assert "roti / chapati" in run("lookup", "chapati")
assert "samosa" in run("lookup", "samosas")                     # near spelling resolves
out = run("log", "chai", "grilled salmon", ok=False)            # loose match refused, with a hint
assert "UNKNOWN FOOD" in out and "salmon" in out.split("closest:")[1]
assert "735 kcal" in run("today")                               # refused log wrote nothing

run("add-food", "zzqx", "--unit", "piece", "--kcal", "50", "--protein", "1", "--carbs", "5", "--fat", "2")
assert total(run("log", "zzqx=2")) == "835"
assert total(run("scale", "0.5")) == "785"
assert total(run("delete")) == "735"

run("remember", "goal.calories", "lots", ok=False)              # goals must be numbers
run("remember", "goal.calories", "2000 kcal")
assert "calorie goal 2000 kcal, 1265 kcal left" in run("today")  # script does the subtraction

yesterday = (date.today() - timedelta(days=1)).isoformat()
out = run("log", "rice", "--days-ago", "1")
assert f"TOTAL FOR {yesterday}" in out and total(out) == "205"
assert "735 kcal" in run("today")
week = run("week")
assert "Average over 2 logged day(s): 470 kcal" in week and "1530 kcal under on average" in week

run("shortcut", "my usual", "2 parathas and chai", "paratha=2", "chai")
assert "log paratha=2 chai=1" in run("recall", "the usual")
run("remember", "diet.bogus", "x", ok=False)
run("remember", "diet.restriction", "Is vegetarian")
assert "Is vegetarian" in run("context")
assert "log paratha=3 chai=1" in run("day", "0")                # repeatable log line

run("add-food", "banana", "--unit", "piece", "--kcal", "1", "--protein", "0", "--carbs", "0", "--fat", "0")
run(script="setup.py")                                          # rerun must not clobber user foods
assert "1 kcal" in run("lookup", "banana")

print("skill checks passed")
