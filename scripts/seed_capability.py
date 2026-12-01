"""
seed_capability.py

Loads the GDO capability framework (data/capability/gdo_capability_2026_10.json) into the
capability tables, in one transaction, after validating it. Idempotent by framework_id: running it
again writes nothing; a NEW framework_id (a recalibration) supersedes the active one.

Also loads the Tier 1 starter items (data/capability/starter_items.json): a small, labelled set of
policy, SJT and knowledge items so the C3 gate and Tier 1 work on day one. SMEs add and approve
more through the Capability Items queue. Then every skill is placed in its pillar / competency and
the capability training catalogue is generated from the framework (services/capability_training.py).
Work tasks (data/capability/work_tasks.json) are read when a cycle starts.

    python scripts/seed_capability.py                 # load the default seed + starter items
    python scripts/seed_capability.py path/to/seed.json --no-activate

Exit code 2 (SEED_INVALID) prints every validation failure, one per line, and writes nothing.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORTAL = ROOT / "Talent360i_phase11C_fixed_remote_hybrid"
DEFAULT_SEED = ROOT / "data" / "capability" / "gdo_capability_2026_10.json"
STARTER_ITEMS = ROOT / "data" / "capability" / "starter_items.json"

BANDS = ("B2", "B3", "B4", "P5", "P6", "P7", "M5", "M6", "M7")
CLUSTERS = ("VALIDATE", "OPERATE", "DECIDE", "IMPROVE", "LEAD")
DEPTHS = ("DEEP", "AI_INTERVIEW", "AUTOMATED", "GATE")
BEST_TESTS = ("work_sample", "knowledge", "sjt", "interview", "live_case", "simulation", "role_play", "record")


class SeedInvalid(ValueError):
    def __init__(self, failures):
        super().__init__("; ".join(failures))
        self.failures = failures


def validate_seed(doc: dict) -> list[str]:
    """One message per failure; [] when the seed is valid."""
    failures: list[str] = []
    if not isinstance(doc, dict):
        return ["the seed must be a JSON object"]
    for key in ("framework_id", "name", "source"):
        if not isinstance(doc.get(key), str) or not doc.get(key):
            failures.append(f"missing {key}")
    comps = doc.get("competencies") or []
    if len(comps) != 12:
        failures.append(f"there must be 12 competencies (found {len(comps)})")
    comp_ids = []
    for comp in comps:
        cid = comp.get("comp_id", "?")
        comp_ids.append(cid)
        if comp.get("cluster") not in CLUSTERS:
            failures.append(f"{cid}: unknown cluster {comp.get('cluster')!r}")
        codes = sorted(s.get("code") for s in comp.get("skills") or [])
        if codes != ["H1", "H2", "S1"]:
            failures.append(f"{cid}: skills must be exactly H1, H2 and S1 (found {', '.join(map(str, codes)) or 'none'})")
        for skill in comp.get("skills") or []:
            if skill.get("best_test") not in BEST_TESTS:
                failures.append(f"{cid}/{skill.get('code')}: unknown best_test {skill.get('best_test')!r}")
            expected_kind = "soft" if skill.get("code") == "S1" else "hard"
            if skill.get("kind") != expected_kind:
                failures.append(f"{cid}/{skill.get('code')}: kind must be {expected_kind}")
        levels = sorted(int(k) for k in (comp.get("anchors") or {}) if str(k).isdigit())
        if levels != list(range(8)):
            failures.append(f"{cid}: anchors must cover levels 0 to 7")
        for level, text in (comp.get("anchors") or {}).items():
            if not isinstance(text, dict) or not text.get("hard") or not text.get("soft"):
                failures.append(f"{cid}: anchor {level} needs hard and soft text")
    if len(set(comp_ids)) != len(comp_ids):
        failures.append("duplicate comp_id")
    gate_comps = [c.get("comp_id") for c in comps if c.get("is_gate")]
    if gate_comps not in ([], ["C3"]):
        failures.append("only C3 may be a gate competency")

    bands = doc.get("bands") or []
    band_ids = [b.get("band_id") for b in bands]
    if len(bands) != 9 or sorted(band_ids) != sorted(BANDS):
        failures.append(f"there must be 9 grades (B2, B3, B4, P5-P7, M5-M7); found {len(bands)}")
    expectations = doc.get("expectations") or {}
    for band_id in band_ids:
        row = expectations.get(band_id) or {}
        if len(row) != 12 or set(row) != set(comp_ids):
            failures.append(f"{band_id}: needs 12 expectations (found {len(row)})")
            continue
        deep = 0
        for cid, value in row.items():
            if not isinstance(value, list) or len(value) != 2:
                failures.append(f"{band_id}/{cid}: expectation must be [level, depth]")
                continue
            level, depth = value
            if not isinstance(level, int) or not 1 <= level <= 6:
                failures.append(f"{band_id}/{cid}: expected level must be 1-6")
            if depth not in DEPTHS:
                failures.append(f"{band_id}/{cid}: unknown depth {depth!r}")
            if (cid == "C3") != (depth == "GATE"):
                failures.append(f"{band_id}/{cid}: C3 must be GATE at every band, and only C3")
            deep += depth == "DEEP"
        if not 3 <= deep <= 6:
            failures.append(f"{band_id}: {deep} DEEP competencies (the guardrail is 3-6)")
    # No level drops from one band to the next on the same track.
    for track in ("P", "M"):
        ordered = sorted((b for b in bands if b.get("track") == track), key=lambda b: b.get("rank", 0))
        for prev, nxt in zip(ordered, ordered[1:]):
            for cid in comp_ids:
                a = (expectations.get(prev["band_id"]) or {}).get(cid)
                b = (expectations.get(nxt["band_id"]) or {}).get(cid)
                if a and b and isinstance(a[0], int) and isinstance(b[0], int) and b[0] < a[0]:
                    failures.append(f"{cid}: expected level drops from {prev['band_id']} (L{a[0]}) to {nxt['band_id']} (L{b[0]})")
    cut = doc.get("cut_scores") or {}
    thresholds = [p[0] for p in cut.get("pct_to_score") or []]
    if not thresholds or any(b <= a for a, b in zip(thresholds, thresholds[1:])):
        failures.append("cut_scores.pct_to_score must be strictly ascending")
    for gate in doc.get("gates") or []:
        for statement in gate.get("statements") or []:
            if not isinstance(statement, list) or len(statement) != 2 or not all(c in comp_ids for c in statement[1]):
                failures.append(f"gate {gate.get('from')}->{gate.get('to')}: statement needs text and known comp_ids")
    return failures


def _services():
    if str(PORTAL) not in sys.path:
        sys.path.insert(0, str(PORTAL))
    from services import capability_store  # noqa: E402

    return capability_store


def load(path: Path = DEFAULT_SEED, *, activate: bool = True, starter_items: bool = True) -> str:
    """Validates and loads the seed; returns the framework_id. Raises SeedInvalid (nothing written)."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    failures = validate_seed(doc)
    if failures:
        raise SeedInvalid(failures)
    store = _services()
    store.load_framework(doc, activate=activate)
    if starter_items and STARTER_ITEMS.exists():
        load_starter_items()
    apply_capability_taxonomy()
    generate_training_catalogue()
    return doc["framework_id"]


def generate_training_catalogue() -> int:
    """36 capability courses (C1-C12 x Foundation / Practitioner / Expert) from the active framework,
    mapped to the catalogue skills of each competency. Idempotent per framework."""
    _services()
    from services import capability_training  # noqa: E402

    return capability_training.generate()


def apply_capability_taxonomy() -> int:
    """Every skill's capability becomes its GDO pillar competency (C1-C12), replacing the dataset's
    old skill families. Idempotent."""
    store = _services()
    from services import capability_taxonomy, db  # noqa: E402

    conn = db.get_conn()
    try:
        changed = capability_taxonomy.migrate(conn)
        conn.commit()
    finally:
        conn.close()
    store.migrate_legacy_bands()
    return changed


def load_starter_items(path: Path = STARTER_ITEMS) -> int:
    store = _services()
    items = json.loads(Path(path).read_text(encoding="utf-8"))
    existing = {r["question_id"] for r in store.cap_items(status=None)}
    fresh = [i for i in items if i["question_id"] not in existing]
    if fresh:
        store.insert_cap_items(fresh, created_by=None, status="approved", source="starter")
    return len(fresh)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    activate = "--no-activate" not in args
    paths = [a for a in args if not a.startswith("--")]
    try:
        framework_id = load(Path(paths[0]) if paths else DEFAULT_SEED, activate=activate)
    except SeedInvalid as exc:
        for failure in exc.failures:
            print(f"SEED_INVALID: {failure}")
        return 2
    print(f"Capability framework {framework_id} is loaded{' and active' if activate else ''}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
