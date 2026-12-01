"""
seeded_error.py

Tier 1 seeded-error work sample for C1 Data & AI Output Validation (and C8/H1 at B4 and above). No model
call: a reproducible retailer extract with planted errors, and an arithmetic scorer.

  build_pack(band_id, seed)      -> (rows the candidate sees, answer key). Same seed, same pack.
  score_attempt(key, flags, cut) -> {"caught", "missed", "false_flags", "recall", "score"}

A flag matches a key entry when its row and column both match. recall = caught / len(key); the
1-5 score comes from cut["recall_to_score"], minus cut["false_flag_penalty"] once false flags
exceed cut["max_false_flags"], never below 1. The answer key is kept server-side only.
"""
from __future__ import annotations

import random

ERROR_TYPES = ("wrong_unit", "duplicate_row", "out_of_range", "mismatched_total", "stale_period", "wrong_mapping")
COLUMNS = ("store_id", "period", "product", "category", "uom", "units", "unit_price", "value")
FLAG_COLUMNS = ("product", "category", "uom", "units", "value", "period")
ERROR_COLUMN = {"wrong_unit": "uom", "duplicate_row": "product", "out_of_range": "units", "mismatched_total": "value",
                "stale_period": "period", "wrong_mapping": "category"}
ERROR_HINT = {"wrong_unit": "unit of measure", "duplicate_row": "duplicate record", "out_of_range": "implausible quantity",
              "mismatched_total": "value does not equal units x price", "stale_period": "wrong period",
              "wrong_mapping": "product mapped to the wrong category"}
# What the candidate picks per row: the problem in plain words; the value is the column the scorer matches.
FLAG_CHOICES = tuple((ERROR_COLUMN[t], ERROR_HINT[t]) for t in ERROR_TYPES)

# A synthetic retailer extract (no real data). Each product: (name, category, price, uom).
PRODUCTS = (
    ("Sparkling Water 1L", "Beverages", 0.89, "EA"), ("Cola 330ml x6", "Beverages", 3.49, "EA"),
    ("Orange Juice 1L", "Beverages", 1.99, "EA"), ("Green Tea 20 bags", "Hot Drinks", 2.29, "EA"),
    ("Ground Coffee 250g", "Hot Drinks", 4.79, "EA"), ("Shampoo 400ml", "Personal Care", 3.99, "EA"),
    ("Toothpaste 75ml", "Personal Care", 1.59, "EA"), ("Laundry Liquid 1.5L", "Household", 6.49, "EA"),
    ("Dish Soap 500ml", "Household", 1.29, "EA"), ("Rice 1kg", "Food Cupboard", 1.79, "EA"),
    ("Pasta 500g", "Food Cupboard", 0.99, "EA"), ("Breakfast Cereal 375g", "Food Cupboard", 2.89, "EA"),
)
CURRENT_PERIOD, STALE_PERIOD = "2026-W47", "2026-W31"


def _base_rows(rng: random.Random, n: int) -> list[dict]:
    rows = []
    seen = set()
    while len(rows) < n:
        store = f"S{rng.randint(1, 60):03d}"
        name, category, price, uom = PRODUCTS[rng.randrange(len(PRODUCTS))]
        if (store, name) in seen:
            continue
        seen.add((store, name))
        units = rng.randint(4, 240)
        rows.append({"store_id": store, "period": CURRENT_PERIOD, "product": name, "category": category, "uom": uom,
                     "units": units, "unit_price": price, "value": round(units * price, 2)})
    return rows


def build_pack(band_id: str, seed: int, *, rows: int = 40, errors: int = 6, base: list[dict] | None = None):
    """Returns (rows_for_candidate, answer_key). rows carry a 1-based "row" number; the key lists
    {"row", "col", "type"} for each planted error. base: masked real rows (same columns) to use instead."""
    rng = random.Random(f"{band_id}:{int(seed)}")
    data = [dict(r) for r in base][:rows] if base else _base_rows(rng, rows)
    errors = max(1, min(errors, len(ERROR_TYPES), len(data) // 4))
    kinds = list(ERROR_TYPES)
    rng.shuffle(kinds)
    kinds = kinds[:errors]
    targets = rng.sample(range(1, len(data)), errors)  # never row 0, so a duplicate always has an earlier original
    key = []
    for kind, index in zip(kinds, targets):
        row = data[index]
        if kind == "wrong_unit":
            row["uom"] = rng.choice(("KG", "L", "CS"))
        elif kind == "duplicate_row":
            original = data[rng.randrange(0, index)]
            row.update({k: original[k] for k in COLUMNS})
        elif kind == "out_of_range":
            row["units"] = rng.choice((-row["units"], row["units"] * 1000))
            row["value"] = round(row["units"] * row["unit_price"], 2)
        elif kind == "mismatched_total":
            row["value"] = round(row["value"] * rng.choice((10, 0.1, 1.5)), 2)
        elif kind == "stale_period":
            row["period"] = STALE_PERIOD
        elif kind == "wrong_mapping":
            row["category"] = rng.choice([c for c in {p[1] for p in PRODUCTS} if c != row["category"]])
        key.append({"row": index + 1, "col": ERROR_COLUMN[kind], "type": kind})
    shown = [{"row": i + 1, **{k: r[k] for k in COLUMNS}} for i, r in enumerate(data)]
    return shown, sorted(key, key=lambda k: k["row"])


def _score_from(thresholds, value) -> int:
    score = 1
    for threshold, mapped in thresholds:
        if value + 1e-9 >= threshold:
            score = mapped
    return int(score)


def score_attempt(key: list[dict], flags: list[dict], cut: dict) -> dict:
    planted = {(int(k["row"]), k["col"]) for k in key}
    flagged = set()
    for flag in flags or []:
        try:
            flagged.add((int(flag["row"]), str(flag["col"])))
        except (KeyError, TypeError, ValueError):
            continue
    caught = len(planted & flagged)
    false_flags = len(flagged - planted)
    recall = caught / len(planted) if planted else 0.0
    score = _score_from(cut.get("recall_to_score") or [[0, 1], [0.5, 2], [0.7, 3], [0.85, 4], [1.0, 5]], recall)
    if false_flags > int(cut.get("max_false_flags", 3)):
        score -= int(cut.get("false_flag_penalty", 1))
    return {"caught": caught, "missed": len(planted) - caught, "false_flags": false_flags,
            "recall": round(recall, 3), "score": max(1, min(5, score))}
