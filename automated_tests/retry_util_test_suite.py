#!/usr/bin/env python3
"""
retry_util_test_suite.py
------------------------
Standalone test suite for pipeline/retry_util.py — the shared transient-error
retry used by embed.py (embedding provider) and sanitize.py (phi4-mini/Ollama).

Pure logic, no external services and no real waiting: the backoff `sleep` is
injected as a fake that only records the requested delays. Safe to run anytime.

Usage:
    python3 automated_tests/retry_util_test_suite.py
    docker exec memory-vault-tools python3 automated_tests/retry_util_test_suite.py

Sections:
    A  parse_delays        — env parsing, defaults, malformed fallback
    B  classify            — which errors retry, Retry-After extraction + cap
    C  call_with_retry     — success, backoff schedule, exhaustion, no-retry
    D  Retry-After honored — max(schedule, header), cap, on_retry callback
"""

import sys
import os
import email.message
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))

import retry_util
from retry_util import parse_delays, classify, call_with_retry, RETRY_AFTER_MAX

# ============================================================
# Test harness (same style as the other suites)
# ============================================================
passed = failed = section_passed = section_failed = 0

def section(name):
    global section_passed, section_failed
    print()
    print("=" * 65)
    print(f"  {name}")
    print("=" * 65)
    section_passed = section_failed = 0

def check(name, condition, detail=""):
    global passed, failed, section_passed, section_failed
    if condition:
        print(f"  ✓ {name}")
        passed += 1
        section_passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + detail) if detail else ''}")
        failed += 1
        section_failed += 1

def section_summary():
    print(f"  {'─' * 55}")
    tag = "✓ all passed" if section_failed == 0 else "✗ failures above"
    print(f"  Section: {section_passed} passed, {section_failed} failed  {tag}")

# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------
def http_error(code, retry_after=None):
    """Build a urllib HTTPError with an optional Retry-After header."""
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("http://x", code, "err", hdrs, None)

class Recorder:
    """A fake fn: fails `fail_times` with `exc`, then returns `value`.
    Records how many times it was called."""
    def __init__(self, fail_times, exc, value="OK"):
        self.fail_times = fail_times
        self.exc = exc
        self.value = value
        self.calls = 0
    def __call__(self):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return self.value

def fake_sleeper():
    """Returns (sleep_fn, recorded_delays_list). No real waiting."""
    recorded = []
    def _sleep(secs):
        recorded.append(secs)
    return _sleep, recorded

# ============================================================
# SECTION A: parse_delays
# ============================================================
section("A: parse_delays — env parsing + safe fallback")

check("normal list parses",            parse_delays("15,30,60,120", [1]) == [15.0, 30.0, 60.0, 120.0])
check("whitespace tolerated",          parse_delays(" 15 , 30 ,45 ", [1]) == [15.0, 30.0, 45.0])
check("single value",                  parse_delays("5", [1]) == [5.0])
check("floats allowed",               parse_delays("1.5,2", [1]) == [1.5, 2.0])
check("None → default",                parse_delays(None, [15, 30]) == [15.0, 30.0] or parse_delays(None, [15, 30]) == [15, 30])
check("empty string → default",        parse_delays("", [7]) == [7])
check("whitespace-only → default",     parse_delays("   ", [7]) == [7])
check("non-numeric → default",         parse_delays("abc", [7]) == [7])
check("negative → default",            parse_delays("10,-5", [7]) == [7])
check("trailing comma ignored",        parse_delays("10,20,", [1]) == [10.0, 20.0])
# Fallback must be a COPY of default, not the same object — mutating the result
# must never corrupt a caller's default list.
_default = [15, 30]
_result = parse_delays(None, _default)
_result.append(999)
check("default returned as a copy",    _default == [15, 30])

section_summary()

# ============================================================
# SECTION B: classify — retryable vs permanent
# ============================================================
section("B: classify — retryable classification")

# Retryable HTTP
check("HTTP 500 → retry",              classify(http_error(500)) == (True, None))
check("HTTP 502 → retry",              classify(http_error(502)) == (True, None))
check("HTTP 503 → retry",              classify(http_error(503)) == (True, None))
check("HTTP 504 → retry",              classify(http_error(504)) == (True, None))
check("HTTP 429 → retry",              classify(http_error(429)) == (True, None))

# Permanent HTTP — must NOT retry (would only delay the alert)
check("HTTP 400 → no retry",           classify(http_error(400)) == (False, None))
check("HTTP 401 → no retry",           classify(http_error(401)) == (False, None))
check("HTTP 403 → no retry",           classify(http_error(403)) == (False, None))
check("HTTP 404 → no retry",           classify(http_error(404)) == (False, None))
check("HTTP 422 → no retry",           classify(http_error(422)) == (False, None))

# Connection-level → retry
check("URLError → retry",              classify(urllib.error.URLError("refused")) == (True, None))
check("TimeoutError → retry",          classify(TimeoutError("timed out")) == (True, None))
check("ConnectionResetError → retry",  classify(ConnectionResetError("reset")) == (True, None))
check("generic OSError → retry",       classify(OSError("io")) == (True, None))

# Non-network / logic errors → never retry
check("ValueError → no retry",         classify(ValueError("empty vector")) == (False, None))
check("KeyError → no retry",           classify(KeyError("data")) == (False, None))
check("RuntimeError → no retry",       classify(RuntimeError("x")) == (False, None))

# Retry-After extraction
r, ra = classify(http_error(429, retry_after="30"))
check("Retry-After parsed (429)",      r is True and ra == 30.0)
r, ra = classify(http_error(503, retry_after="45"))
check("Retry-After parsed (503)",      r is True and ra == 45.0)
r, ra = classify(http_error(503, retry_after="1.5"))
check("Retry-After float parsed",      r is True and ra == 1.5)
r, ra = classify(http_error(503, retry_after="99999"))
check("Retry-After capped at MAX",     r is True and ra == float(RETRY_AFTER_MAX))
r, ra = classify(http_error(503, retry_after="Wed, 21 Oct 2026 07:28:00 GMT"))
check("Retry-After HTTP-date ignored", r is True and ra is None)
r, ra = classify(http_error(503, retry_after="-5"))
check("Retry-After negative ignored",  r is True and ra is None)
r, ra = classify(http_error(503))
check("no Retry-After header → None",  r is True and ra is None)
# A permanent 4xx that (oddly) carries Retry-After still must not retry.
check("429-only triggers RA, not 4xx", classify(http_error(400, retry_after="30")) == (False, None))

section_summary()

# ============================================================
# SECTION C: call_with_retry — control flow
# ============================================================
section("C: call_with_retry — success / backoff / exhaustion")

# Success on first try — no sleeps, one call.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=0, exc=ValueError("x"))
res = call_with_retry(fn, [15, 30, 60, 120], sleep=sleep)
check("success first try returns value", res == "OK")
check("success → fn called once",        fn.calls == 1)
check("success → no sleeps",             delays == [])

# Fail twice (retryable) then succeed — 3 calls, 2 sleeps following the schedule.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=2, exc=http_error(503))
res = call_with_retry(fn, [15, 30, 60, 120], sleep=sleep)
check("fail-twice-then-succeed returns", res == "OK")
check("fail-twice → 3 total calls",      fn.calls == 3)
check("fail-twice → slept [15,30]",      delays == [15, 30])

# Exhaust all retries — raises the last exception, exactly len(delays)+1 calls.
sleep, delays = fake_sleeper()
last = http_error(500)
fn = Recorder(fail_times=99, exc=last)
raised = None
try:
    call_with_retry(fn, [15, 30, 45], sleep=sleep)
except Exception as e:
    raised = e
check("exhaustion re-raises",            raised is last)
check("exhaustion → 4 calls (1+3)",      fn.calls == 4)
check("exhaustion → slept all 3",        delays == [15, 30, 45])

# Non-retryable error raises immediately — one call, no sleeps.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=99, exc=ValueError("bad"))
raised = None
try:
    call_with_retry(fn, [15, 30, 60, 120], sleep=sleep)
except ValueError as e:
    raised = e
check("non-retryable raises immediately", isinstance(raised, ValueError))
check("non-retryable → one call",         fn.calls == 1)
check("non-retryable → no sleeps",        delays == [])

# HTTP 401 (permanent) raises immediately even though schedule is long.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=99, exc=http_error(401))
raised = None
try:
    call_with_retry(fn, [15, 30, 60, 120], sleep=sleep)
except urllib.error.HTTPError as e:
    raised = e
check("HTTP 401 fails fast",              getattr(raised, "code", None) == 401)
check("HTTP 401 → no sleeps",             delays == [])

# Empty delays = no retries — a retryable error still raises after one call.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=99, exc=http_error(503))
raised = None
try:
    call_with_retry(fn, [], sleep=sleep)
except urllib.error.HTTPError as e:
    raised = e
check("empty schedule → one call",        fn.calls == 1)
check("empty schedule → raises",          getattr(raised, "code", None) == 503)
check("empty schedule → no sleeps",       delays == [])

section_summary()

# ============================================================
# SECTION D: Retry-After honored + on_retry callback
# ============================================================
section("D: Retry-After interaction + on_retry callback")

# Server asks for LONGER than the schedule → honor the server (max).
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=1, exc=http_error(503, retry_after="40"))
call_with_retry(fn, [15, 30], sleep=sleep)
check("Retry-After (40) > schedule (15) → 40", delays == [40])

# Server asks for SHORTER than the schedule → keep the (longer) schedule.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=1, exc=http_error(503, retry_after="5"))
call_with_retry(fn, [30, 60], sleep=sleep)
check("Retry-After (5) < schedule (30) → 30",  delays == [30])

# Retry-After above cap is clamped to RETRY_AFTER_MAX by classify.
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=1, exc=http_error(503, retry_after="100000"))
call_with_retry(fn, [15], sleep=sleep)
check("Retry-After clamped to MAX in flow",    delays == [float(RETRY_AFTER_MAX)])

# on_retry callback receives (attempt, total, wait, exc) for each retry.
events = []
def on_retry(attempt, total, wait, exc):
    events.append((attempt, total, wait, type(exc).__name__))
sleep, _ = fake_sleeper()
fn = Recorder(fail_times=2, exc=http_error(500))
call_with_retry(fn, [15, 30, 45], sleep=sleep, on_retry=on_retry)
check("on_retry called once per retry",        len(events) == 2)
check("on_retry attempt numbers 1,2",          [e[0] for e in events] == [1, 2])
check("on_retry reports total retries",        all(e[1] == 3 for e in events))
check("on_retry reports waits 15,30",          [e[2] for e in events] == [15, 30])

# A custom classify_fn is honored (mechanism is decoupled from the default rules).
sleep, delays = fake_sleeper()
fn = Recorder(fail_times=1, exc=ValueError("normally-permanent"))
call_with_retry(fn, [7], classify_fn=lambda e: (True, None), sleep=sleep)
check("custom classify_fn overrides default",  fn.calls == 2 and delays == [7])

section_summary()

# ============================================================
# Summary
# ============================================================
print()
print("=" * 65)
if failed == 0:
    print(f"  ✓ ALL {passed} TESTS PASSED — retry_util.py is production ready")
else:
    print(f"  ✗ {failed} of {passed + failed} tests FAILED")
print("=" * 65)
sys.exit(0 if failed == 0 else 1)
