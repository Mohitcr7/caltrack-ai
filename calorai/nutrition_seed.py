"""Hardcoded nutrition table, shared with the calorie-tracker skill.

The 193 foods and 72 aliases live in skill/calorie-tracker/scripts/setup.py,
because the skill has to ship them inside one standalone script. The app loads
that same file rather than keeping a second copy that would drift.

Why a table instead of a nutrition API: users mostly eat Indian home food
(paratha, roti, chai, biryani), which USDA-style APIs cover poorly, and a local
table is a sub-millisecond lookup with no network round trip. Values are
typical portions, good to roughly +/-15-20%.

Fields: (display, unit, kcal, protein_g, carbs_g, fat_g, veg)
"""

import importlib.util
from pathlib import Path

_SETUP = Path(__file__).resolve().parent.parent / "skill" / "calorie-tracker" / "scripts" / "setup.py"
_spec = importlib.util.spec_from_file_location("calorie_tracker_setup", _SETUP)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

SEED_FOODS: dict[str, tuple[str, str, float, float, float, float, int]] = _mod.FOODS
SEED_ALIASES: dict[str, str] = _mod.ALIASES
