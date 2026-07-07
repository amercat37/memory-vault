#!/usr/bin/env python3
"""
cleanup_test_suite.py — UNIT tests for pipeline/cleanup.py's helper + decision
functions. cleanup.py was previously exercised only indirectly via the live
chunk_gc / roundtrip integration tests; this covers its functions individually
with couch_request / qdrant_request mocked (no live services touched).

Run in the tools container:
    docker exec memory-vault-tools python3 automated_tests/cleanup_test_suite.py
"""
import os
import sys
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))
import cleanup  # noqa: E402

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        print(f"  ✓ {name}")
        passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + str(detail)) if detail else ''}")
        failed += 1


def section(n):
    print(f"\n=== {n} ===")


# ---------------------------------------------------------------------------
section("format_duration")
check("sub-minute -> Ns", cleanup.format_duration(5.5) == "5.5s", cleanup.format_duration(5.5))
check("exactly 60 -> 1m 0.0s", cleanup.format_duration(60) == "1m 0.0s", cleanup.format_duration(60))
check("90.5 -> 1m 30.5s", cleanup.format_duration(90.5) == "1m 30.5s", cleanup.format_duration(90.5))
check("0 -> 0.0s", cleanup.format_duration(0) == "0.0s")
check("125 -> 2m 5.0s", cleanup.format_duration(125) == "2m 5.0s", cleanup.format_duration(125))

# ---------------------------------------------------------------------------
section("encode_doc_id")
check("encodes slash", cleanup.encode_doc_id("a/b") == "a%2Fb")
check("encodes colon (parent ids)", cleanup.encode_doc_id("p:x:parent:0") == "p%3Ax%3Aparent%3A0")
check("leaves plain unchanged", cleanup.encode_doc_id("abc") == "abc")

# ---------------------------------------------------------------------------
section("couch_find_all — bookmark pagination (no silent truncation)")
_orig_couch = cleanup.couch_request


def _pages(pages):
    st = {"i": 0}

    def fake(method, url, data=None):
        i = st["i"]
        st["i"] += 1
        if i < len(pages):
            docs, bm = pages[i]
            return {"docs": docs, "bookmark": bm}
        return {"docs": [], "bookmark": None}
    return fake


try:
    PS = cleanup.COUCH_FIND_PAGE_SIZE
    cleanup.couch_request = _pages([([{"_id": str(i)} for i in range(PS)], "bm1"),
                                    ([{"_id": "x"}], "bm2")])
    docs = cleanup.couch_find_all("db", {"type": "parent_chunk"})
    check("collects full page then short page, then stops", len(docs) == PS + 1, f"got {len(docs)}")

    cleanup.couch_request = _pages([([{"_id": "a"}, {"_id": "b"}], "bmX")])
    check("single short page returns immediately", len(cleanup.couch_find_all("db", {})) == 2)

    cleanup.couch_request = _pages([([], None)])
    check("empty result -> []", cleanup.couch_find_all("db", {}) == [])

    # fields passthrough
    captured = {}
    def _cap(method, url, data=None):
        captured.update(data or {})
        return {"docs": [], "bookmark": None}
    cleanup.couch_request = _cap
    cleanup.couch_find_all("db", {"a": 1}, fields=["_id", "children"])
    check("passes fields through to the query", captured.get("fields") == ["_id", "children"], captured)
finally:
    cleanup.couch_request = _orig_couch

# ---------------------------------------------------------------------------
section("couch_bulk_get — filters deleted / error rows")
try:
    cleanup.couch_request = lambda m, u, d=None: {"rows": [
        {"id": "ok1", "doc": {"_id": "ok1", "x": 1}},
        {"id": "del1", "doc": {"_id": "del1", "_deleted": True}},   # chunk tombstone
        {"id": "del2", "doc": {"_id": "del2", "deleted": True}},    # note tombstone
        {"key": "missing", "error": "not_found"},
        {"id": "ok2", "doc": {"_id": "ok2"}},
    ]}
    got = cleanup.couch_bulk_get("db", ["ok1", "del1", "del2", "missing", "ok2"])
    check("keeps only live docs (drops _deleted/deleted/error)", set(got.keys()) == {"ok1", "ok2"}, list(got.keys()))
    no_call = {"hit": False}
    cleanup.couch_request = lambda *a, **k: no_call.update(hit=True) or {"rows": []}
    check("empty ids -> {} without a request", cleanup.couch_bulk_get("db", []) == {} and not no_call["hit"])
finally:
    cleanup.couch_request = _orig_couch

# ---------------------------------------------------------------------------
section("couch_doc_exists — 404 -> False, other errors raise")
try:
    cleanup.couch_request = lambda m, u, d=None: {"_id": "x"}
    check("present -> True", cleanup.couch_doc_exists("db", "x") is True)

    def _raise(code):
        def f(m, u, d=None):
            raise urllib.error.HTTPError(u, code, "err", {}, None)
        return f
    cleanup.couch_request = _raise(404)
    check("404 -> False", cleanup.couch_doc_exists("db", "x") is False)

    cleanup.couch_request = _raise(500)
    raised = False
    try:
        cleanup.couch_doc_exists("db", "x")
    except urllib.error.HTTPError:
        raised = True
    check("non-404 error propagates (not swallowed)", raised)
finally:
    cleanup.couch_request = _orig_couch

# ---------------------------------------------------------------------------
section("delete_qdrant_points / scroll_qdrant_all")
_orig_q = cleanup.qdrant_request
try:
    calls = []
    cleanup.qdrant_request = lambda m, p, d=None: calls.append((m, p, d)) or {}
    cleanup.delete_qdrant_points([])
    check("delete with empty list -> no qdrant call", calls == [])
    cleanup.delete_qdrant_points(["p1", "p2"])
    check("delete non-empty -> one call with the point ids",
          len(calls) == 1 and calls[0][2] == {"points": ["p1", "p2"]}, calls)

    pages = [
        {"result": {"points": [{"id": 1, "payload": {"parent_id": "pa"}},
                               {"id": 2, "payload": {}}],            # no parent_id -> skipped
                    "next_page_offset": "o1"}},
        {"result": {"points": [{"id": 3, "payload": {"parent_id": "pb"}}],
                    "next_page_offset": None}},
    ]
    st = {"i": 0}
    def _scroll(m, p, d=None):
        r = pages[st["i"]]
        st["i"] += 1
        return r
    cleanup.qdrant_request = _scroll
    pts = cleanup.scroll_qdrant_all()
    check("scroll paginates and extracts only points with a parent_id",
          [x["id"] for x in pts] == [1, 3] and {x["parent_id"] for x in pts} == {"pa", "pb"}, pts)
finally:
    cleanup.qdrant_request = _orig_q

# ---------------------------------------------------------------------------
print("\n" + "=" * 60)
if failed == 0:
    print(f"  ✓ ALL {passed} CLEANUP UNIT TESTS PASSED")
else:
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed}")
print("=" * 60)
sys.exit(0 if failed == 0 else 1)
