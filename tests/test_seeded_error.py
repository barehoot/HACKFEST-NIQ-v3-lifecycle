"""
Seeded-error pack (design 4.6): reproducible packs, arithmetic scoring, and an answer key that
never reaches the browser.
"""
import re
import sys
import uuid
from pathlib import Path

import pytest

from test_lifecycle import CSRF, PASSWORD, _load, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agents"))
import seeded_error as se  # noqa: E402

CUT = {"recall_to_score": [[0, 1], [0.5, 2], [0.7, 3], [0.85, 4], [1.0, 5]], "false_flag_penalty": 1, "max_false_flags": 3}


def test_pack_reproducible_from_seed():  # SE-01
    rows_a, key_a = se.build_pack("P5", 1234)
    rows_b, key_b = se.build_pack("P5", 1234)
    rows_c, key_c = se.build_pack("P5", 9876)
    assert rows_a == rows_b and key_a == key_b
    assert key_a != key_c
    assert len(rows_a) == 40 and len(key_a) == 6 and {k["type"] for k in key_a} == set(se.ERROR_TYPES)


def test_score_all_caught_no_false_flags():  # SE-02
    _, key = se.build_pack("B2", 7)
    result = se.score_attempt(key, [{"row": k["row"], "col": k["col"]} for k in key], CUT)
    assert result == {"caught": 6, "missed": 0, "false_flags": 0, "recall": 1.0, "score": 5}


def test_false_flags_penalised_past_limit():  # SE-03
    key = [{"row": n, "col": "units", "type": "out_of_range"} for n in range(1, 21)]
    flags = [{"row": n, "col": "units"} for n in range(1, 18)] + [{"row": 100 + n, "col": "value"} for n in range(4)]
    result = se.score_attempt(key, flags, CUT)
    assert result["recall"] == 0.85 and result["false_flags"] == 4 and result["score"] == 3  # 4 - 1


def test_score_floor_is_one():  # SE-04
    _, key = se.build_pack("P3", 11)
    result = se.score_attempt(key, [{"row": 200 + n, "col": "units"} for n in range(10)], CUT)
    assert result["caught"] == 0 and result["false_flags"] == 10 and result["score"] == 1


def test_key_never_rendered(portal):  # noqa: F811 -- SE-05
    seed = _load("seed_capability_for_se_test", ROOT / "scripts" / "seed_capability.py")
    seed.load()
    from services import capability, capability_store as store
    store.set_band("E-B", "B3", "M-ONE")  # C1 is DEEP at B3, so the data pack is part of Tier 1
    for c in store.list_cycles(user_ids=["E-B"], statuses=("tier1", "tier2", "confirming")):
        store.update_cycle(c["cap_cycle_id"], status="cancelled")
    cid = capability.start_cycle(user_id="E-B", target_band=None, assessor_id="L-ONE",
                                 user={"id": "M-ONE", "role": "manager", "roles": ["manager"]})
    paper = capability._paper(store.get_cycle(cid))
    pack = store.get_pack(paper["pack_id"])
    page = portal.login("emp.b").get(f"/cap/cycles/{cid}/tier1")
    assert page.status_code == 200 and "seeded-error data pack" in page.text
    for error_type in se.ERROR_TYPES:
        assert error_type not in page.text
    assert '"type"' not in page.text and "key_json" not in page.text
    assert len(pack["key"]) == 6  # the key exists server-side only
    # Another person can't open someone else's Tier 1 paper.
    assert portal.login("emp.a").get(f"/cap/cycles/{cid}/tier1").status_code == 403
