#!/usr/bin/env python3
"""
sanitize_scorer_test.py — pure unit tests for score_result / _norm (#28).

The phi4 benchmark (sanitize_test.py) needs Ollama and is non-deterministic,
but its GRADER is pure logic and must not regress: it has to FAIL an
under-detection (only the area code) and PASS a full detection regardless of
the separator format. This guards exactly that. No Ollama required.

    python3 model_tests/sanitize_scorer_test.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sanitize_test import score_result, _norm   # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        print(f"  ✓ {name}"); passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + detail) if detail else ''}"); failed += 1


def det_ok(items_value, expected):
    res = {"items": [{"value": items_value}], "raw": f"ITEM: VALUE={items_value}"}
    ok, _, _, _ = score_result(res, [expected], [])
    return ok


check("_norm strips separators to alnum", _norm("(289) 441-7823") == "2894417823")
check("_norm lowercases", _norm("José-García") == "joségarcía")

# THE bug #28 fixes: area-code-only must NOT satisfy the full-number expectation.
check("under-detection (area code only) FAILS the full-number expected",
      det_ok("289", "289-441-7823") is False)

# A correct full detection passes regardless of the separator format the model used.
for fmt in ["(289) 441-7823", "289-441-7823", "289 441 7823", "289.441.7823", "2894417823"]:
    check(f"full detection in '{fmt}' PASSES", det_ok(fmt, "289-441-7823") is True)

# Raw-text fallback still works (model didn't use the ITEM format).
res = {"items": [], "raw": "the number (289) 441-7823 appears in prose"}
ok, _, _, _ = score_result(res, ["289-441-7823"], [])
check("raw-text fallback matches across formats", ok is True)

# False positives are detected across formats too.
res = {"items": [{"value": "1-800-555-0000"}], "raw": "x"}
_, fp_ok, _, _ = score_result(res, [], ["18005550000"])
check("false-positive flagged across formats", fp_ok is False)

print("\n" + "=" * 56)
if failed == 0:
    print(f"  ✓ ALL {passed} SCORER TESTS PASSED")
    sys.exit(0)
print(f"  ✗ {failed} FAILURE(S) out of {passed + failed}")
sys.exit(1)
