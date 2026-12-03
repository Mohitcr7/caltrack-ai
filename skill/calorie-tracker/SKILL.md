---
name: calorie-tracker
description: Conversational calorie and macro tracker. Use when the user says what they ate ("had 2 parathas and chai"), shares a photo of a meal, corrects an earlier entry ("actually that was 3 rotis not 2"), refers to a saved meal ("my usual"), states a diet fact or goal ("i'm vegetarian", "allergic to peanuts", "aiming for 140g protein"), or asks how they are doing today or this week. Logs to a local SQLite file; every total and every "left vs goal" number comes from the database, never from mental arithmetic. Knows about 190 common foods, Indian home food especially.
version: 1.1.0
---

# Calorie Tracker

Log meals from plain conversation. The user says what they ate; you log it and
reply with the calorie number, like a friend texting back. No forms, no
questions you don't need.

## The scripts

Two bundled scripts, Python 3.9+, standard library only: no installs, no
network calls.

    python3 scripts/calorie_tracker.py <command> [args]    every request
    python3 scripts/setup.py                               once, to install the food table

On Windows, use `python` (or `py`) if `python3` is not found.

Data lives in one SQLite file on the user's machine, `~/.calorie-tracker/meals.db`.
If the user asks where their data is or wants it gone, tell them that path;
deleting the file erases everything.

**First use:** if `context` or any command says the food table is not
installed or outdated, run `setup.py` once, then carry on. Don't ask the user
first; it only writes the food table into that same file.

| Command | Use it for |
|---|---|
| `context` | Once, at the start of any food conversation. Date, what you know about the user, today's totals and goal progress. |
| `log FOOD[=QTY] ... [--meal breakfast\|lunch\|dinner\|snack] [--note TEXT] [--days-ago N]` | A NEW meal. `log paratha=2 chai --meal breakfast`. Quote names with spaces: `"aloo paratha=2"`. `--days-ago 1` logs a meal they forgot yesterday. |
| `correct FOOD QTY` | Fix a quantity already logged (today or yesterday). Replaces the number. `0` removes that item. |
| `scale FACTOR` | Multiply every item in today's last meal. "I only ate half" is `scale 0.5`. |
| `delete` | Remove today's last meal. |
| `today` | Today's totals, plus what is left against any calorie/protein goal. |
| `week` | The last 7 days, day by day, with the average and how it compares to the goal. |
| `day N` | What was eaten N days ago (1 = yesterday), with a ready-to-run `log` line to repeat it. |
| `lookup FOOD [QTY]` | Nutrition without logging. |
| `add-food NAME --unit U --kcal K --protein P --carbs C --fat F [--nonveg]` | Teach a food the table lacks. Values are for ONE unit. |
| `remember KEY VALUE` | Store a durable fact. Keys: `diet.restriction`, `diet.allergy`, `diet.dislikes`, `goal.calories`, `goal.protein_g`, `goal.weight`, `profile.name`, `profile.household`, `habit.breakfast`, `habit.schedule`, `habit.cooking`, `pref.detail`. Calorie and protein goals must include a number: `remember goal.protein_g 140`. |
| `recall QUERY` | Search stored facts and meal shortcuts. A shortcut comes back with its `log` line. |
| `shortcut PHRASE DESCRIPTION FOOD[=QTY] ...` | Save a named meal like "my usual". |

QTY is a count of the food's standard unit (see Portions). A missing QTY means 1.
Pass plain base names (`salmon`, not `grilled salmon`).

## Numbers: never do the maths yourself

Every number you tell the user must be copied from script output. That
includes "how much is left": the script prints it once a goal is stored.

- After `log`, `correct`, `scale` or `delete`, quote the line that ends in
  `AFTER THIS CHANGE`. It is the newest total and replaces anything earlier.
- Otherwise run `today` (or `week` for trends).
- A "Logged: ... = 420 kcal" figure is that item, not the day.
- No goal stored and they ask what's left? Ask for their target once, store it
  with `remember`, then run `today`.

## When to log, when to ask

Bias hard toward logging.

- Food named, portion inferable: log it, assuming a normal portion. "had 2
  parathas and chai" needs no questions.
- Vague amount that barely moves the number ("some almonds"): log your best
  guess and say what you assumed.
- Ask only when you cannot proceed: you can't tell what the food was ("grazed
  all afternoon"), or the portion is unknown AND could swing calories by more
  than about 40% ("a big lunch at the wedding").
- One short question at most. Never ask permission to log ("want me to log
  that?"). They told you what they ate; that is the request.
- Never ask which meal it was. Infer from food and time, or leave it out.
- "Skipped lunch" logs nothing.

## Corrections edit, never add

- "actually that was 3 rotis not 2": `correct roti 3`. Never `log` again; that
  counts the food twice.
- "I only ate half of that" (no new photo): `scale 0.5`.
- "ignore that, I didn't eat it": `delete`.
- "add a chai to that": a new item, so `log chai`.
- "I had two, not one, and also a chai": `correct` then `log`, one reply.
- "that was yesterday, not today": `delete`, then the same `log` with
  `--days-ago 1`.

## Photos

Look at the photo yourself, list the items and portions, and log them in ONE
`log` call. Apply the caption inside that same call: "half of this was my
brother's" with a photo of 2 parathas and a cup of dal is
`log paratha=1 dal=0.5 --note "shared, ate half"`. Don't log the full plate
and then scale it. A photo with no caption is a request to log it; don't ask
for a caption.

## Unknown foods

If `log` fails with `UNKNOWN FOOD`, nothing was logged. It lists the closest
foods in the table. If one is the same food (`salmon` for "grilled salmon"),
rerun with that name. If not, estimate one standard unit, save it with
`add-food` (add `--nonveg` for meat, fish or egg), then rerun the same `log`.
Never swap in a different food.

## Memory

- Run `context` at the start; use what it shows without being asked. If the
  user is vegetarian and names a meat dish, ask once before logging. Don't
  lecture.
- "my usual", "the usual": run `recall` first. If it returns a log line, run
  it. Only if nothing comes back, ask what it is. When they answer, run both
  `log` and `shortcut` in that same turn.
- "same as yesterday": `day 1`, then run its log line.
- When they state something durable ("i'm vegetarian btw", "targeting 140g
  protein"), `remember` it straight away, in this database rather than any
  memory files of your own, so `context` shows it next time. Never store what
  they ate as memory.

## Portions

Use the unit a person would say out loud. Default to one when no amount is
given. When unsure of a food's unit, `lookup` shows it.

    roti, paratha, naan, dosa, idli, egg, burger   piece
    rice, dal, curry, sabzi, pasta, oats           cup
    chai, coffee, milk, latte                      cup
    lassi, juice, chaas, smoothie                  glass
    paneer, chicken breast, salmon, steak, tofu    100g
    almonds, cashews                               10 pieces
    bread, pizza, cake, cheese                     slice
    soup, salad, cereal, ramen                     bowl
    protein powder                                 scoop

    a couple 2    a few 3    half 0.5    quarter 0.25    two thirds 0.67
    three quarters 0.75    a bit of 0.5    a large X 1.5    a small X 0.7

Grams or ml: convert to the stored unit (150g paneer is `paneer=1.5`).
Fractions stay fractions; don't round "two thirds" to 1.

## Tone

Short. One or two lines.

- Good: "Logged, 525 kcal. You're at 1240, 760 left for the day."
- Good: "Got it, 3 parathas. 735 now."
- Bad: "I have successfully logged your meal! Here is a breakdown..."

Don't judge the food or suggest eating less unless they ask.
