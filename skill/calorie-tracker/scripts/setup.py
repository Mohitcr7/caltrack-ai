#!/usr/bin/env python3
"""Calorie Tracker setup: writes the food table into the database. Run once.

Rerun after a skill update to pick up new foods. Safe to rerun: foods saved
with add-food are never overwritten. Python 3.9+, standard library only.

    python3 setup.py [--db PATH]
"""

import argparse
import sqlite3
from pathlib import Path

FOODS_VERSION = 1  # must match calorie_tracker.py

# Per ONE unit: (display, unit, kcal, protein_g, carbs_g, fat_g, veg).
# Typical home or restaurant portions. Estimates, good to roughly +/-15-20%.
FOODS = {
    # Indian breads
    "roti": ("roti / chapati", "piece", 104, 3.1, 20.0, 1.7, 1),
    "phulka": ("phulka", "piece", 85, 2.7, 17.0, 0.7, 1),
    "paratha": ("plain paratha", "piece", 210, 4.4, 27.0, 9.5, 1),
    "aloo paratha": ("aloo paratha", "piece", 290, 6.0, 38.0, 12.5, 1),
    "naan": ("naan", "piece", 260, 8.0, 45.0, 5.0, 1),
    "kulcha": ("kulcha", "piece", 260, 7.0, 45.0, 6.0, 1),
    "thepla": ("thepla", "piece", 120, 3.0, 16.0, 5.0, 1),
    "puri": ("puri", "piece", 140, 2.4, 14.0, 8.0, 1),
    "bhatura": ("bhatura", "piece", 300, 6.0, 40.0, 13.0, 1),
    "dosa": ("plain dosa", "piece", 165, 3.5, 27.0, 4.5, 1),
    "masala dosa": ("masala dosa", "piece", 290, 6.0, 45.0, 9.0, 1),
    "uttapam": ("uttapam", "piece", 200, 5.0, 32.0, 6.0, 1),
    "appam": ("appam", "piece", 120, 2.0, 25.0, 1.5, 1),
    "idli": ("idli", "piece", 58, 1.9, 12.0, 0.3, 1),
    "vada": ("medu vada", "piece", 145, 4.0, 15.0, 8.0, 1),
    "bread": ("bread slice", "slice", 75, 2.6, 14.0, 0.9, 1),
    # rice and grains
    "rice": ("cooked white rice", "cup", 205, 4.3, 45.0, 0.4, 1),
    "brown rice": ("cooked brown rice", "cup", 216, 5.0, 45.0, 1.8, 1),
    "jeera rice": ("jeera rice", "cup", 250, 4.5, 45.0, 6.0, 1),
    "fried rice": ("fried rice", "cup", 300, 7.0, 42.0, 11.0, 1),
    "pulao": ("veg pulao", "cup", 260, 5.5, 44.0, 7.0, 1),
    "veg biryani": ("veg biryani", "cup", 290, 6.5, 45.0, 9.0, 1),
    "chicken biryani": ("chicken biryani", "cup", 350, 17.0, 42.0, 13.0, 0),
    "biryani": ("biryani (mixed)", "cup", 320, 11.0, 44.0, 11.0, 1),
    "poha": ("poha", "cup", 250, 5.0, 45.0, 6.0, 1),
    "upma": ("upma", "cup", 230, 5.5, 38.0, 7.0, 1),
    "khichdi": ("khichdi", "cup", 210, 8.0, 34.0, 4.5, 1),
    "dal khichdi": ("dal khichdi", "cup", 220, 8.5, 35.0, 5.0, 1),
    "pongal": ("ven pongal", "cup", 300, 8.0, 40.0, 12.0, 1),
    "oats": ("cooked oats", "cup", 160, 6.0, 27.0, 3.2, 1),
    "quinoa": ("cooked quinoa", "cup", 222, 8.0, 39.0, 3.6, 1),
    "poori sabzi": ("poori with sabzi", "plate", 480, 9.0, 58.0, 24.0, 1),
    "thali": ("veg thali", "plate", 800, 22.0, 110.0, 30.0, 1),
    # dals, legumes, curries
    "dal": ("dal (tadka)", "cup", 180, 9.0, 24.0, 5.0, 1),
    "dal makhani": ("dal makhani", "cup", 330, 12.0, 30.0, 18.0, 1),
    "rajma": ("rajma curry", "cup", 230, 11.0, 33.0, 6.0, 1),
    "chole": ("chole", "cup", 260, 11.0, 35.0, 8.5, 1),
    "sambar": ("sambar", "cup", 140, 6.5, 20.0, 4.0, 1),
    "kadhi": ("kadhi", "cup", 150, 5.0, 12.0, 9.0, 1),
    "chana": ("boiled chana", "cup", 210, 11.0, 35.0, 3.5, 1),
    "sprouts": ("sprouts salad", "cup", 100, 7.0, 15.0, 1.0, 1),
    "beans": ("cooked beans", "cup", 230, 15.0, 40.0, 1.0, 1),
    "paneer curry": ("paneer curry", "cup", 320, 14.0, 12.0, 24.0, 1),
    "paneer": ("paneer", "100g", 265, 18.0, 3.4, 20.0, 1),
    "palak paneer": ("palak paneer", "cup", 290, 13.0, 11.0, 22.0, 1),
    "matar paneer": ("matar paneer", "cup", 300, 13.0, 15.0, 21.0, 1),
    "paneer tikka": ("paneer tikka", "piece", 70, 4.0, 2.0, 5.0, 1),
    "tofu": ("tofu", "100g", 145, 15.0, 3.0, 8.5, 1),
    "aloo sabzi": ("aloo sabzi", "cup", 180, 3.5, 26.0, 7.0, 1),
    "aloo gobi": ("aloo gobi", "cup", 170, 4.0, 20.0, 9.0, 1),
    "mixed veg": ("mixed veg sabzi", "cup", 150, 4.0, 18.0, 7.0, 1),
    "bhindi": ("bhindi masala", "cup", 160, 3.0, 15.0, 10.0, 1),
    "raita": ("raita", "cup", 100, 5.0, 8.0, 5.0, 1),
    "curd": ("curd / dahi", "cup", 150, 8.5, 11.0, 8.0, 1),
    "greek yogurt": ("greek yogurt (2%)", "170g pot", 140, 18.0, 7.0, 4.0, 1),
    # meat, fish, eggs
    "chicken curry": ("chicken curry", "cup", 290, 25.0, 8.0, 18.0, 0),
    "butter chicken": ("butter chicken", "cup", 380, 26.0, 12.0, 26.0, 0),
    "chicken tikka": ("chicken tikka", "piece", 50, 7.0, 1.0, 2.0, 0),
    "tandoori chicken": ("tandoori chicken", "piece", 260, 30.0, 4.0, 13.0, 0),
    "chicken breast": ("grilled chicken breast", "100g", 165, 31.0, 0.0, 3.6, 0),
    "chicken thigh": ("chicken thigh", "100g", 210, 26.0, 0.0, 11.0, 0),
    "chicken wings": ("chicken wing", "piece", 90, 7.0, 0.0, 6.5, 0),
    "fried chicken": ("fried chicken", "piece", 320, 25.0, 12.0, 19.0, 0),
    "chicken stir fry": ("chicken stir fry", "cup", 250, 22.0, 12.0, 12.0, 0),
    "egg": ("whole egg", "piece", 72, 6.3, 0.4, 4.8, 0),
    "boiled egg": ("boiled egg", "piece", 72, 6.3, 0.4, 4.8, 0),
    "fried egg": ("fried egg", "piece", 90, 6.3, 0.4, 7.0, 0),
    "omelette": ("2-egg omelette", "serving", 190, 13.0, 1.5, 14.0, 0),
    "scrambled eggs": ("scrambled eggs (2 eggs)", "serving", 200, 13.0, 2.0, 15.0, 0),
    "egg curry": ("egg curry", "cup", 250, 14.0, 8.0, 18.0, 0),
    "fish curry": ("fish curry", "cup", 240, 22.0, 7.0, 13.0, 0),
    "fish fry": ("fish fry", "piece", 200, 18.0, 6.0, 11.0, 0),
    "salmon": ("salmon", "100g", 208, 20.0, 0.0, 13.0, 0),
    "tuna": ("canned tuna", "100g", 116, 26.0, 0.0, 1.0, 0),
    "mutton curry": ("mutton curry", "cup", 350, 24.0, 6.0, 25.0, 0),
    "steak": ("steak", "100g", 250, 26.0, 0.0, 16.0, 0),
    "bacon": ("bacon", "slice", 45, 3.0, 0.1, 3.5, 0),
    "sausage": ("sausage", "link", 90, 5.0, 0.5, 7.5, 0),
    # breakfast and bakery
    "cereal": ("cereal with milk", "bowl", 230, 9.0, 38.0, 5.0, 1),
    "granola": ("granola", "half cup", 280, 7.0, 34.0, 13.0, 1),
    "pancake": ("pancake (4 inch)", "piece", 90, 2.5, 11.0, 4.0, 1),
    "waffle": ("waffle", "piece", 220, 6.0, 25.0, 11.0, 1),
    "bagel": ("plain bagel", "piece", 280, 11.0, 55.0, 1.5, 1),
    "croissant": ("butter croissant", "piece", 230, 4.7, 26.0, 12.0, 1),
    "muffin": ("muffin", "piece", 380, 6.0, 54.0, 16.0, 1),
    "avocado toast": ("avocado toast", "slice", 250, 6.0, 25.0, 14.0, 1),
    "butter": ("butter", "tbsp", 100, 0.1, 0.0, 11.5, 1),
    "ghee": ("ghee", "tsp", 45, 0.0, 0.0, 5.0, 1),
    "peanut butter": ("peanut butter", "tbsp", 95, 3.6, 3.5, 8.0, 1),
    "cream cheese": ("cream cheese", "tbsp", 50, 0.9, 0.8, 5.0, 1),
    "cheese": ("cheese", "slice", 110, 7.0, 0.4, 9.0, 1),
    "jam": ("jam", "tbsp", 55, 0.0, 14.0, 0.0, 1),
    "honey": ("honey", "tbsp", 64, 0.0, 17.0, 0.0, 1),
    "sugar": ("sugar", "tsp", 16, 0.0, 4.0, 0.0, 1),
    # mains and fast food
    "pasta": ("pasta with tomato sauce", "cup", 270, 9.0, 50.0, 4.0, 1),
    "spaghetti bolognese": ("spaghetti bolognese", "plate", 600, 30.0, 70.0, 20.0, 0),
    "mac and cheese": ("mac and cheese", "cup", 400, 15.0, 45.0, 17.0, 1),
    "lasagna": ("lasagna", "piece", 400, 22.0, 35.0, 19.0, 0),
    "pizza": ("pizza slice", "slice", 285, 12.0, 36.0, 10.0, 1),
    "burger": ("veg burger", "piece", 350, 12.0, 42.0, 15.0, 1),
    "beef burger": ("beef burger", "piece", 540, 30.0, 40.0, 28.0, 0),
    "cheeseburger": ("cheeseburger", "piece", 600, 32.0, 40.0, 33.0, 0),
    "hot dog": ("hot dog", "piece", 290, 10.0, 24.0, 17.0, 0),
    "fries": ("french fries", "medium serving", 365, 4.0, 48.0, 17.0, 1),
    "sandwich": ("veg sandwich", "piece", 280, 9.0, 38.0, 10.0, 1),
    "wrap": ("chicken wrap", "piece", 450, 28.0, 40.0, 18.0, 0),
    "burrito": ("chicken burrito", "piece", 650, 33.0, 75.0, 22.0, 0),
    "taco": ("beef taco", "piece", 200, 9.0, 15.0, 11.0, 0),
    "quesadilla": ("cheese quesadilla", "piece", 500, 20.0, 40.0, 28.0, 1),
    "shawarma": ("chicken shawarma wrap", "piece", 550, 35.0, 45.0, 25.0, 0),
    "falafel": ("falafel", "piece", 60, 2.3, 5.5, 3.3, 1),
    "hummus": ("hummus", "tbsp", 35, 1.0, 2.0, 2.5, 1),
    "sushi": ("sushi", "piece", 45, 1.5, 7.0, 1.0, 0),
    "ramen": ("ramen (restaurant bowl)", "bowl", 550, 25.0, 65.0, 20.0, 0),
    "pad thai": ("pad thai", "plate", 650, 25.0, 80.0, 25.0, 0),
    "momos": ("momos", "piece", 40, 1.5, 6.0, 1.0, 1),
    "maggi": ("maggi noodles", "packet", 310, 7.0, 43.0, 12.0, 1),
    "baked potato": ("baked potato", "piece", 160, 4.3, 37.0, 0.2, 1),
    "mashed potatoes": ("mashed potatoes", "cup", 230, 4.0, 35.0, 9.0, 1),
    "soup": ("vegetable soup", "bowl", 150, 5.0, 22.0, 4.0, 1),
    "tomato soup": ("tomato soup", "bowl", 160, 4.0, 25.0, 5.0, 1),
    "chicken soup": ("chicken noodle soup", "bowl", 180, 12.0, 20.0, 5.0, 0),
    "lentil soup": ("lentil soup", "bowl", 230, 13.0, 35.0, 4.0, 1),
    "salad": ("green salad", "bowl", 60, 2.0, 10.0, 1.5, 1),
    "caesar salad": ("chicken caesar salad", "bowl", 450, 30.0, 15.0, 30.0, 0),
    # Indian snacks and street food
    "samosa": ("samosa", "piece", 260, 4.0, 30.0, 14.0, 1),
    "kachori": ("kachori", "piece", 190, 4.0, 22.0, 10.0, 1),
    "pakora": ("pakora", "piece", 75, 2.0, 7.0, 4.5, 1),
    "vada pav": ("vada pav", "piece", 300, 6.0, 40.0, 13.0, 1),
    "pav bhaji": ("pav bhaji", "plate", 400, 9.0, 55.0, 16.0, 1),
    "bhel puri": ("bhel puri", "plate", 280, 6.0, 45.0, 9.0, 1),
    "pani puri": ("pani puri", "piece", 35, 0.7, 6.0, 1.0, 1),
    "dhokla": ("dhokla", "piece", 50, 2.0, 8.0, 1.2, 1),
    "makhana": ("roasted makhana", "cup", 100, 3.0, 18.0, 2.0, 1),
    "papad": ("roasted papad", "piece", 40, 2.5, 6.0, 0.3, 1),
    "chutney": ("coconut chutney", "tbsp", 30, 0.5, 1.5, 2.5, 1),
    "pickle": ("pickle / achar", "tsp", 25, 0.1, 0.5, 2.5, 1),
    # fruit and nuts
    "banana": ("banana", "piece", 105, 1.3, 27.0, 0.4, 1),
    "apple": ("apple", "piece", 95, 0.5, 25.0, 0.3, 1),
    "orange": ("orange", "piece", 62, 1.2, 15.0, 0.2, 1),
    "mango": ("mango", "piece", 200, 2.8, 50.0, 1.3, 1),
    "grapes": ("grapes", "cup", 104, 1.1, 27.0, 0.2, 1),
    "strawberries": ("strawberries", "cup", 50, 1.0, 12.0, 0.5, 1),
    "blueberries": ("blueberries", "cup", 85, 1.1, 21.0, 0.5, 1),
    "watermelon": ("watermelon", "cup", 46, 0.9, 11.5, 0.2, 1),
    "dates": ("dates", "piece", 66, 0.4, 18.0, 0.0, 1),
    "almonds": ("almonds", "10 pieces", 70, 2.6, 2.5, 6.0, 1),
    "cashews": ("cashews", "10 pieces", 90, 2.5, 5.0, 7.0, 1),
    "walnuts": ("walnuts", "handful (28g)", 185, 4.3, 4.0, 18.5, 1),
    "peanuts": ("peanuts", "handful (28g)", 160, 7.0, 4.6, 14.0, 1),
    # snacks and sweets
    "biscuit": ("tea biscuit", "piece", 45, 0.7, 7.0, 1.7, 1),
    "crackers": ("crackers", "5 pieces", 80, 1.3, 10.0, 4.0, 1),
    "chips": ("potato chips", "small packet", 150, 2.0, 15.0, 10.0, 1),
    "popcorn": ("popcorn", "cup", 45, 1.0, 6.0, 2.0, 1),
    "protein bar": ("protein bar", "bar", 210, 20.0, 22.0, 7.0, 1),
    "granola bar": ("granola bar", "bar", 120, 2.5, 19.0, 4.5, 1),
    "dark chocolate": ("dark chocolate", "square (10g)", 60, 0.8, 4.6, 4.3, 1),
    "chocolate": ("milk chocolate", "bar (45g)", 235, 3.4, 26.0, 13.0, 1),
    "cookie": ("chocolate chip cookie", "piece", 140, 1.5, 19.0, 7.0, 1),
    "donut": ("glazed donut", "piece", 260, 3.5, 31.0, 14.0, 1),
    "cake": ("cake", "slice", 350, 4.0, 50.0, 15.0, 1),
    "brownie": ("brownie", "piece", 230, 3.0, 30.0, 12.0, 1),
    "ice cream": ("ice cream", "scoop", 140, 2.5, 17.0, 7.0, 1),
    "gulab jamun": ("gulab jamun", "piece", 150, 2.0, 22.0, 6.0, 1),
    "laddu": ("laddu", "piece", 180, 3.0, 22.0, 9.0, 1),
    "jalebi": ("jalebi", "piece", 150, 1.0, 25.0, 5.0, 1),
    "rasgulla": ("rasgulla", "piece", 125, 2.5, 25.0, 1.5, 1),
    "barfi": ("barfi", "piece", 130, 3.0, 17.0, 6.0, 1),
    "kheer": ("kheer", "cup", 300, 8.0, 45.0, 9.0, 1),
    "halwa": ("sooji halwa", "small bowl", 250, 3.0, 33.0, 12.0, 1),
    # drinks
    "chai": ("chai (with milk & sugar)", "cup", 105, 2.5, 13.0, 4.5, 1),
    "green tea": ("green tea", "cup", 2, 0.0, 0.0, 0.0, 1),
    "black tea": ("black tea (no sugar)", "cup", 2, 0.0, 0.5, 0.0, 1),
    "black coffee": ("black coffee", "cup", 5, 0.3, 0.0, 0.0, 1),
    "coffee": ("coffee with milk", "cup", 90, 3.0, 10.0, 4.0, 1),
    "espresso": ("espresso", "shot", 3, 0.1, 0.5, 0.0, 1),
    "latte": ("latte (12 oz)", "cup", 180, 10.0, 15.0, 9.0, 1),
    "cappuccino": ("cappuccino", "cup", 110, 6.0, 9.0, 6.0, 1),
    "milk": ("whole milk", "cup", 150, 8.0, 12.0, 8.0, 1),
    "lassi": ("sweet lassi", "glass", 220, 7.0, 32.0, 6.0, 1),
    "buttermilk": ("chaas", "glass", 60, 3.0, 6.0, 2.5, 1),
    "milkshake": ("milkshake", "glass", 350, 9.0, 55.0, 10.0, 1),
    "smoothie": ("fruit smoothie", "glass", 220, 4.0, 45.0, 2.5, 1),
    "protein shake": ("whey protein shake", "scoop", 120, 24.0, 3.0, 1.5, 1),
    "orange juice": ("orange juice", "glass", 110, 1.7, 26.0, 0.5, 1),
    "apple juice": ("apple juice", "glass", 115, 0.2, 28.0, 0.3, 1),
    "coconut water": ("coconut water", "glass", 45, 0.5, 9.0, 0.5, 1),
    "soda": ("soda / cola", "can", 140, 0.0, 39.0, 0.0, 1),
    "diet soda": ("diet soda", "can", 0, 0.0, 0.0, 0.0, 1),
    "energy drink": ("energy drink", "can (250ml)", 110, 0.0, 27.0, 0.0, 1),
    "beer": ("beer", "bottle (330ml)", 145, 1.5, 12.0, 0.0, 1),
    "wine": ("wine", "glass (150ml)", 125, 0.1, 4.0, 0.0, 1),
    "spirits": ("spirits (whisky, vodka, rum)", "shot (30ml)", 70, 0.0, 0.0, 0.0, 1),
}

# Spellings and shorthands people type -> a key above.
ALIASES = {
    "chapati": "roti", "chapatti": "roti", "rotis": "roti", "roti s": "roti",
    "parathas": "paratha", "prantha": "paratha", "parantha": "paratha",
    "tea": "chai", "milk tea": "chai", "cutting chai": "chai", "masala chai": "chai",
    "curd rice": "curd", "dahi": "curd", "yogurt": "curd", "yoghurt": "curd",
    "greek yoghurt": "greek yogurt",
    "daal": "dal", "dhal": "dal", "toor dal": "dal", "moong dal": "dal",
    "chhole": "chole", "chana masala": "chole", "channa": "chana",
    "eggs": "egg", "anda": "egg", "bhurji": "omelette", "egg bhurji": "omelette",
    "omelet": "omelette",
    "chicken": "chicken curry", "mutton": "mutton curry", "fish": "fish curry",
    "veg biriyani": "veg biryani", "biriyani": "biryani",
    "noodles": "maggi", "instant noodles": "maggi",
    "whey": "protein shake", "protein powder": "protein shake",
    "kaju": "cashews", "cashew": "cashews", "nuts": "almonds", "badam": "almonds",
    "oatmeal": "oats", "porridge": "oats", "toast": "bread",
    "hamburger": "beef burger", "french fries": "fries",
    "coke": "soda", "cola": "soda", "pepsi": "soda", "soft drink": "soda", "diet coke": "diet soda",
    "whisky": "spirits", "whiskey": "spirits", "vodka": "spirits", "rum": "spirits", "gin": "spirits",
    "momo": "momos", "dumplings": "momos", "doughnut": "donut",
    "ladoo": "laddu", "laddoo": "laddu", "laddus": "laddu", "ladoos": "laddu",
    "golgappa": "pani puri", "puchka": "pani puri", "makhane": "makhana",
    "strawberry": "strawberries", "blueberry": "blueberries", "mangoes": "mango",
    "wings": "chicken wings", "kidney beans": "rajma", "black beans": "beans",
}


def main():
    ap = argparse.ArgumentParser(description="Install the Calorie Tracker food table.")
    ap.add_argument("--db", default="~/.calorie-tracker/meals.db")
    path = Path(ap.parse_args().db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    with c:
        c.executescript("""
CREATE TABLE IF NOT EXISTS foods (food TEXT PRIMARY KEY, display TEXT NOT NULL, unit TEXT NOT NULL,
  kcal REAL NOT NULL, protein REAL NOT NULL, carbs REAL NOT NULL, fat REAL NOT NULL,
  veg INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'user');
CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, food TEXT NOT NULL);
""")
        c.executemany(
            "INSERT INTO foods VALUES (?,?,?,?,?,?,?,?,'seed') ON CONFLICT(food) DO UPDATE SET"
            " display=excluded.display, unit=excluded.unit, kcal=excluded.kcal, protein=excluded.protein,"
            " carbs=excluded.carbs, fat=excluded.fat, veg=excluded.veg WHERE foods.source = 'seed'",
            [(k, *v) for k, v in FOODS.items()])
        c.executemany("INSERT OR REPLACE INTO aliases VALUES (?,?)", ALIASES.items())
        c.execute(f"PRAGMA user_version = {FOODS_VERSION}")
    c.close()
    print(f"Food table ready: {len(FOODS)} foods, {len(ALIASES)} aliases, in {path}.")


if __name__ == "__main__":
    main()
