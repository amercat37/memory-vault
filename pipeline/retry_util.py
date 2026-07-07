#!/usr/bin/env python3
"""
retry_util.py — shared transient-error retry for pipeline network calls
-----------------------------------------------------------------------
A single, small resilience primitive used by BOTH embed.py (embedding
provider — OpenAI/Ollama) and sanitize.py (phi4-mini via Ollama), so that a
transient blip in a remote dependency no longer kills a whole pipeline run.

Design (deliberately narrow):
  * Retry ONLY transient failures. A transient failure is one that a later,
    identical call has a real chance of surviving:
      - HTTP 429 (rate limited) and HTTP >= 500 (5xx server errors) — e.g. the
        OpenAI 503 that killed the 2026-07-06 embed run mid-way.
      - Connection-level errors (URLError/TimeoutError/OSError): DNS failure,
        connection refused/reset, read timeout — e.g. an owned Ollama container
        restarting or reloading its model.
  * NEVER retry a permanent failure — it would only delay the alert:
      - HTTP 4xx other than 429 (401 bad key, 400 bad request, 403) — config
        errors that every retry reproduces.
      - Any non-network exception (ValueError for an empty/oversized vector,
        KeyError on a malformed body, ...) — a logic/data condition, not a blip.
  * Honor a server's `Retry-After` header on 429/503 (seconds form), taking
    max(scheduled_wait, retry_after) but never more than RETRY_AFTER_MAX so a
    bogus/hostile header cannot stall the pipeline indefinitely.
  * `sleep` is injectable so the test suites drive the backoff logic without
    ever actually waiting.

The retry SCHEDULE lives with each caller (embed.py / sanitize.py read their own
env-configurable delay list and pass it in). This module owns the *mechanism*
only, which keeps it trivially unit-testable in isolation.

On exhaustion the last exception is re-raised unchanged, so each caller's
EXISTING error handling (Slack alert + exit / return False) fires exactly as it
does today — retry is purely additive, never a behavior change on real outages.
"""

import os
import time
import urllib.error

# Absolute ceiling for a server-provided Retry-After (seconds). A 429/503 may
# legitimately ask us to wait, but we never honor more than this so a wrong or
# hostile header can't wedge a nightly run. Env-overridable for ops.
RETRY_AFTER_MAX = int(os.environ.get("RETRY_AFTER_MAX", 300))


def parse_delays(env_value, default):
    """Parse a comma-separated backoff schedule from an env var into a list of
    positive floats (seconds). Falls back to `default` (a list) when the env var
    is unset/empty or malformed — a bad config must not silently disable retry.

    "15,30,60,120" -> [15.0, 30.0, 60.0, 120.0]
    len(list) == the number of RETRIES (initial attempt is not a retry), so
    [15,30,60,120] means 5 total attempts across up to 225s of waiting.
    """
    if not env_value:
        return list(default)
    out = []
    for tok in env_value.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            v = float(tok)
        except ValueError:
            return list(default)
        if v < 0:
            return list(default)
        out.append(v)
    return out or list(default)


def _parse_retry_after(exc):
    """Extract a Retry-After delay (seconds) from an HTTPError, or None.

    Only the integer-seconds form is supported (what OpenAI sends). The HTTP-date
    form is intentionally ignored — we simply fall back to the scheduled wait,
    which is always safe. Capped at RETRY_AFTER_MAX.
    """
    try:
        raw = exc.headers.get("Retry-After") if exc.headers else None
    except Exception:
        return None
    if not raw:
        return None
    raw = raw.strip()
    # Accept plain integer seconds (and tolerate a float like "1.5").
    try:
        secs = float(raw)
    except ValueError:
        return None
    if secs < 0:
        return None
    return min(secs, RETRY_AFTER_MAX)


def classify(exc):
    """Classify an exception for retry.

    Returns (retryable: bool, retry_after: float | None).
    retry_after is only ever set for a retryable HTTP 429/5xx that carried a
    parseable Retry-After header.
    """
    # HTTPError is a subclass of URLError (which is a subclass of OSError), so it
    # MUST be checked first / most-specific-first.
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429 or exc.code >= 500:
            return True, _parse_retry_after(exc)
        return False, None  # 4xx auth/bad-request — permanent, fail fast
    if isinstance(exc, urllib.error.URLError):
        return True, None   # DNS / refused / reset / connection-level timeout
    if isinstance(exc, (TimeoutError, OSError)):
        return True, None   # socket read timeout, other transient I/O
    return False, None      # ValueError, KeyError, ... — not a transient blip


def call_with_retry(fn, delays, classify_fn=classify, sleep=time.sleep,
                    on_retry=None):
    """Call `fn()` and retry it on transient failures per the `delays` schedule.

    delays      : list of wait-seconds; len(delays) == number of retries.
                  delays[i] is the wait BEFORE retry i+1.
    classify_fn : exc -> (retryable, retry_after). Injectable for tests.
    sleep       : sleep function (injected in tests so no real waiting happens).
    on_retry    : optional callback(attempt, total_retries, wait, exc) invoked
                  just before each sleep — callers use it to log a WARN so the
                  retry is visible in the pipeline log.

    Returns fn()'s value on the first success. On a non-retryable exception, or
    after the schedule is exhausted, the exception propagates UNCHANGED so the
    caller's existing failure handling runs.
    """
    total = len(delays)
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            retryable, retry_after = classify_fn(exc)
            if not retryable or attempt >= total:
                raise
            wait = delays[attempt]
            if retry_after is not None and retry_after > wait:
                wait = retry_after
            if on_retry is not None:
                on_retry(attempt + 1, total, wait, exc)
            sleep(wait)
            attempt += 1
