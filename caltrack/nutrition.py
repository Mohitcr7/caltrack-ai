"""Nutrition resolution: seeded table first, LLM estimate as fallback.

Lookup order, fastest to slowest:

1. exact match on the normalised name          (~0.1 ms)
2. hand-written alias map                       (~0.1 ms)
3. near-spelling match on the table, "samosas"   (~1 ms)
4. LLM estimate, written back to the table so it is never paid for twice

Steps 1-3 cover the overwhelming majority of real messages, so the nutrition
lookup is effectively free on the latency path. Step 4 is the only branch that
costs a model call, and it caches.
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

from . import db
from .nutrition_seed import SEED_ALIASES as ALIASES, SEED_FOODS

# Fractional / vague portion words -> multiplier.
QUANTITY_WORDS = {
    "a": 1.0, "an": 1.0, "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0,
    "five": 5.0, "six": 6.0, "half": 0.5, "quarter": 0.25,
    "a couple": 2.0, "couple": 2.0, "a few": 3.0, "few": 3.0,
    "two thirds": 0.667, "third": 0.333, "one third": 0.333,
    "three quarters": 0.75, "most": 0.8, "some": 0.5,
}

_SEEDED = False


def ensure_seeded() -> None:
    """Load the hardcoded table into SQLite once. Idempotent."""
    global _SEEDED
    if _SEEDED:
        return
    conn = db.connect()
    have = conn.execute("SELECT COUNT(*) c FROM foods WHERE source='seed'").fetchone()["c"]
    if have < len(SEED_FOODS):
        with db.tx() as c:
            for norm, (display, unit, kcal, p, carb, fat, veg) in SEED_FOODS.items():
                c.execute(
                    "INSERT OR REPLACE INTO foods (name_norm,display,unit,kcal,protein_g,"
                    "carbs_g,fat_g,veg,source) VALUES (?,?,?,?,?,?,?,?,'seed')",
                    (norm, display, unit, kcal, p, carb, fat, veg),
                )
    _SEEDED = True


def normalise(name: str) -> str:
    n = re.sub(r"[^a-z0-9 ]", " ", name.lower()).strip()
    n = re.sub(r"\s+", " ", n)
    return ALIASES.get(n, n)


def parse_quantity(text: str) -> float | None:
    """Pull a numeric quantity out of a phrase. Returns None when absent.

    Handles digits ("2 rotis"), number words ("two parathas") and the vague
    fractions people actually use ("two thirds of the box").
    """
    t = text.lower().strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", t)  # "1/2"
    if m:
        return float(m.group(1)) / float(m.group(2))
    m = re.search(r"\b(\d+(?:\.\d+)?)\b", t)
    if m:
        return float(m.group(1))
    for phrase in sorted(QUANTITY_WORDS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase)}\b", t):
            return QUANTITY_WORDS[phrase]
    return None


def _row_to_dict(row) -> dict:
    return {
        "name": row["display"],
        "unit": row["unit"],
        "kcal_per_unit": row["kcal"],
        "protein_per_unit": row["protein_g"],
        "carbs_per_unit": row["carbs_g"],
        "fat_per_unit": row["fat_g"],
        "veg": bool(row["veg"]),
        "source": row["source"],
    }


def lookup_local(name: str) -> dict | None:
    """Steps 1-3: table lookup with no model call."""
    ensure_seeded()
    norm = normalise(name)
    conn = db.connect()

    # by display name too: a logged item is stored as "roti / chapati"
    row = conn.execute("SELECT * FROM foods WHERE name_norm=? OR LOWER(display)=? ORDER BY name_norm=? DESC",
                       (norm, name.lower().strip(), norm)).fetchone()
    if row:
        return _row_to_dict(row)

    # Near-spellings only ("samosas", "paratha's"). No substring matching: it
    # logged "eggplant curry" as egg. A real miss goes to the LLM estimate.
    # ponytail: linear scan over every food; fine to a few thousand rows.
    best = max(conn.execute("SELECT * FROM foods").fetchall(),
               key=lambda r: SequenceMatcher(None, r["name_norm"], norm).ratio(), default=None)
    if best is not None and SequenceMatcher(None, best["name_norm"], norm).ratio() >= 0.85:
        return _row_to_dict(best)
    return None


ESTIMATE_PROMPT = """Estimate nutrition for ONE standard serving of this food: "{name}"
The people logging are mostly in India: if the name is an Indian dish, that is the one meant.

Reply with ONLY a JSON object, no prose, no markdown fence:
{{"unit": str, "kcal": number, "protein_g": number,
  "carbs_g": number, "fat_g": number, "veg": true|false}}

"unit" must be the natural counting unit a person would use (piece, cup, plate,
glass, slice, bowl, 100g). Values are for ONE of that unit."""


def estimate_with_llm(name: str) -> dict:
    """Step 4. Only reached on a genuine table miss. The result is cached under the name
    the user gave; a failed call is not, or one outage would fix that food at 250 kcal for everyone."""
    from .llm import quick_json  # local import keeps db/nutrition importable without a key

    norm = normalise(name)
    try:
        data = quick_json(ESTIMATE_PROMPT.format(name=name))
        row = (norm, name.strip().lower(), str(data["unit"]), float(data["kcal"]), float(data["protein_g"]),
               float(data["carbs_g"]), float(data["fat_g"]), int(bool(data.get("veg", True))))
    except Exception:
        return {"name": name, "unit": "serving", "kcal_per_unit": 250.0, "protein_per_unit": 8.0,
                "carbs_per_unit": 30.0, "fat_per_unit": 10.0, "veg": True, "source": "guess"}
    with db.tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO foods (name_norm,display,unit,kcal,protein_g,"
            "carbs_g,fat_g,veg,source) VALUES (?,?,?,?,?,?,?,?,'llm')", row)
    row = db.connect().execute("SELECT * FROM foods WHERE name_norm=?", (norm,)).fetchone()
    return _row_to_dict(row)


def resolve(name: str) -> dict:
    """Public entry point. Always returns macros for one unit of `name`."""
    return lookup_local(name) or estimate_with_llm(name)


# --------------------------------------------------------------------------
# units: "150 g", "a plate", "8 almonds"
# --------------------------------------------------------------------------
# Every food is stored per one unit (paneer per 100g, biryani per cup). Before
# this, a different unit was ignored: 150 g of paneer was logged as 150 x 100g,
# 39,750 kcal, and a plate of biryani as one cup.

MACROS = ("kcal_per_unit", "protein_per_unit", "carbs_per_unit", "fat_per_unit")
_SPELLINGS = {"gram": "g", "gm": "g", "gr": "g", "kilo": "kg", "kilogram": "kg", "millilitre": "ml",
              "milliliter": "ml", "litre": "l", "liter": "l", "tablespoon": "tbsp", "teaspoon": "tsp",
              "glasse": "glass", "pc": "piece", "nos": "piece", "portion": "serving"}
_METRIC = {"g": ("100g", 0.01), "kg": ("100g", 10), "ml": ("100ml", 0.01), "l": ("100ml", 10)}
_ML = {"100ml": 100, "cup": 240, "glass": 250, "bowl": 250, "katori": 150, "tbsp": 15, "tsp": 5}

WEIGH_PROMPT = """Food: {name}, as eaten in an Indian home or restaurant.
1. kcal_per_100g: calories in 100 g of it, from standard food composition tables. Cooked, unless
   it is a food people weigh dry, like oats or muesli.
2. grams: what one "{want}" of it weighs.

Things to know: a plate of rice, biryani or another main dish is about 300 g. A piece of chicken,
mutton or fish curry is one piece with some gravy, about 60 g. A piece of pizza, cake or bread is
one slice. A handful of nuts is 28 g. A cup is 240 ml.

Reply with ONLY a JSON object: {{"kcal_per_100g": number, "grams": number}}"""


def _unit(text: str) -> str:
    u = " ".join(text.lower().replace(".", " ").split())
    u = u if u.endswith("ss") else u.removesuffix("s")
    return _SPELLINGS.get(u, u)


def units_in(info: dict, unit: str, name: str) -> float | None:
    """How many of the food's own units are in one `unit`. None if it can't be worked out."""
    have = _unit(info["unit"])
    want, scale = _METRIC.get(_unit(unit), (_unit(unit), 1))
    if want in ("", "serving", have) or have.startswith(want + " ("):  # "handful (28g)"
        return scale
    size = re.search(r"(\d+)\s*(g|ml)\b", have)
    if size and want == "100" + size[2]:
        return scale * 100 / int(size[1])
    if (count := re.fullmatch(r"(\d+) piece", have)) and want == "piece":
        return 1 / int(count[1])
    ml = int(size[1]) if size and size[2] == "ml" else _ML.get(have)
    if ml and want in _ML:
        return scale * _ML[want] / ml

    key = (normalise(name), want)
    row = db.connect().execute("SELECT ratio FROM portions WHERE food=? AND unit=?", key).fetchone()
    if row:
        return scale * row["ratio"]
    from .llm import quick_json
    try:
        # Asked for the ratio itself, it said 100 g of almost anything is 100 kcal. Told what our table
        # has per cup, it said a plate is one cup. So it is asked for density and weight, and told neither.
        said = quick_json(WEIGH_PROMPT.format(name=name, want=want))
        density = float(said["kcal_per_100g"])
        ratio = density * (100 if want == "100g" else float(said["grams"])) / 100 / info["kcal_per_unit"]
    except Exception:
        return None
    # nothing edible has more than 900 kcal in 100 g, which is pure fat
    if not 0.01 <= ratio <= 50 or density > 900:
        return None
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO portions VALUES (?,?,?)", (*key, ratio))
    return scale * ratio


def portion(name: str, unit: str = "") -> dict | None:
    """Macros for one `unit` of a food, in the unit the user said. None if the unit makes no sense."""
    info = resolve(name)
    ratio = units_in(info, unit, name)
    if ratio is None:
        return None
    return {**info, **{m: info[m] * ratio for m in MACROS}, "unit": _unit(unit) or info["unit"]}
