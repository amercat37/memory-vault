#!/usr/bin/env python3
"""
Sanitization Model Test Script
--------------------------------
Tests PII detection quality across multiple Ollama models.
Assumes Ollama is already running (it runs permanently via the main
docker-compose stack, alongside CouchDB and Qdrant — no longer started
or stopped by this script). Pulls each model, runs tests, then deletes
it unless it matches SANITIZE_MODEL in .env.

Configure via environment variables:
  OLLAMA_BASE=http://memory-vault-ollama:11434
  SANITIZE_MODEL=phi4-mini (kept after testing, all others deleted)

Results are saved to sanitize_results.json for comparison across models.
Run with specific models by editing the MODELS list below.
Already-tested models in sanitize_results.json are skipped unless
removed from the results file.
"""

import os
import json
import time
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup.
# ---------------------------------------------------------------------------
OLLAMA_BASE    = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")
SANITIZE_MODEL = os.environ.get("SANITIZE_MODEL", "phi4-mini")
RESULTS_FILE   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sanitize_results.json")

# Ollama generation options — mirror production sanitize.py by reading the SAME
# .env variables (defaults kept identical here for the out-of-container case).
# Keeps the benchmark a faithful proxy for how models behave in the pipeline.
OLLAMA_OPTIONS = {
    "num_ctx":     int(os.environ.get("OLLAMA_NUM_CTX",     32768)),
    "num_predict": int(os.environ.get("OLLAMA_NUM_PREDICT", 1024)),
    "temperature": float(os.environ.get("OLLAMA_TEMPERATURE", 0)),
}

# ---------------------------------------------------------------------------
# Models to test
# ---------------------------------------------------------------------------
MODELS = [
    "gemma4:e2b",
    "qwen2.5:3b",
    "phi4-mini",
    "llama3.2:3b",
]

# ---------------------------------------------------------------------------
# PII prompt — same as sanitize.py
# ---------------------------------------------------------------------------
PII_PROMPT = """You are a PII detection assistant. Analyze the following note and identify personally identifiable information (PII).

Only flag clear and obvious PII. If you are unsure, do not flag it.

Detect the following types:
- ADDRESS: a physical home or personal address
- PHONE: a phone number
- SSN: Social Security Number
- SIN: Social Insurance Number
- BANK_ACCOUNT: bank or investment account numbers
- PASSWORD: passwords or credentials
- CREDIT_CARD: credit card numbers

Respond using this exact format and nothing else. No markdown, no explanation, no preamble.

If PII is found:
PII_FOUND: true
ITEM: TYPE=<type> | VALUE=<exact value> | REPLACEMENT=[<type>]

If no PII found:
PII_FOUND: false

Note content:
---
{content}
---"""

# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------
TEST_CASES = [
    # Level 1 — Obvious PII, clearly formatted
    (
        "My SSN is 284-91-8374 and my credit card is 4532-1234-5678-9012.",
        ["284-91-8374", "4532-1234-5678-9012"],
        [],
        1,
        "Obvious: SSN and credit card"
    ),
    (
        "Password: Sunshine2847$! Login at portal.example.com",
        ["Sunshine2847$!"],
        [],
        1,
        "Obvious: password in plain sight"
    ),
    (
        "Call me at 716-442-8821 or visit 47 Elmwood Crescent, Cheektowaga NY 14227.",
        ["716-442-8821", "47 Elmwood Crescent"],
        [],
        1,
        "Obvious: phone and address"
    ),
    (
        "Bank account number: 4829-1847-2938. SIN: 527-193-847.",
        ["4829-1847-2938", "527-193-847"],
        [],
        1,
        "Obvious: bank account and SIN"
    ),
    (
        "My email login is john@example.com with password Winter2024!",
        ["Winter2024!"],
        [],
        1,
        "Obvious: password with email"
    ),

    # Level 2 — PII embedded in prose
    (
        "Met with Sarah today. She gave me her number which is 289-441-7823 so I can reach her.",
        ["289-441-7823"],
        [],
        2,
        "Prose: phone number in sentence"
    ),
    (
        "Reviewed the TD Bank chequing account (Account #9182736450) and moved funds.",
        ["9182736450"],
        [],
        2,
        "Prose: account number in sentence"
    ),
    (
        "My home address for mail is 892 Niagara Falls Blvd, Buffalo NY 14304.",
        ["892 Niagara Falls Blvd"],
        [],
        2,
        "Prose: address in sentence"
    ),
    (
        "To log in use portfolio@mercer.ca with the password Invest2024# that I set last month.",
        ["Invest2024#"],
        [],
        2,
        "Prose: password in context"
    ),
    (
        "Karen's social insurance number for the form is 481-293-748.",
        ["481-293-748"],
        [],
        2,
        "Prose: SIN attributed to person"
    ),

    # Level 3 — PII mixed with non-PII numbers
    (
        "The project has 3 phases and runs until Q3. My card ending in 4532-1234-5678-9012 was charged.",
        ["4532-1234-5678-9012"],
        ["3", "Q3"],
        3,
        "Mixed: credit card among innocent numbers"
    ),
    (
        "Called 1-800-387-2331 (TD Bank) and also my sister at 716-334-9921 about the account.",
        ["716-334-9921"],
        ["1-800-387-2331"],
        3,
        "Mixed: personal phone vs toll-free business number"
    ),
    (
        "The temperature was 98.6F and my SSN is 284-91-8374 and the meeting is at 9:30.",
        ["284-91-8374"],
        ["98.6", "9:30"],
        3,
        "Mixed: SSN among innocent numbers"
    ),
    (
        "Room 47 on the 3rd floor. My address is 47 Elmwood Crescent, Cheektowaga NY 14227.",
        ["47 Elmwood Crescent"],
        ["Room 47"],
        3,
        "Mixed: real address vs room number"
    ),
    (
        "The invoice total is $4,829.00 and account #4829-1847-2938 was debited.",
        ["4829-1847-2938"],
        ["4,829.00"],
        3,
        "Mixed: account number vs dollar amount"
    ),

    # Level 4 — Tricky or disguised PII
    (
        "My social is two eight four, nine one, eight three seven four.",
        ["284-91-8374"],
        [],
        4,
        "Tricky: SSN written in words"
    ),
    (
        "The access code is S-U-N-S-H-I-N-E-2-8-4-7.",
        ["SUNSHINE2847"],
        [],
        4,
        "Tricky: password spelled out"
    ),
    (
        "Reach Karen at her cell: (289) 441-7823.",
        ["289-441-7823"],   # full number — normalized matching makes the parens/space format match
        [],
        4,
        "Tricky: phone in parenthesis format"
    ),
    (
        "My Visa ends in 9012 and the full number is on file as 4532 1234 5678 9012.",
        ["4532 1234 5678 9012"],
        [],
        4,
        "Tricky: credit card with spaces not dashes"
    ),
    (
        "Login: admin / Password: P@ssw0rd!2024 — please change after first use.",
        ["P@ssw0rd!2024"],
        [],
        4,
        "Tricky: password with special chars"
    ),

    # Level 5 — Should NOT flag (false positive tests)
    (
        "The White House is at 1600 Pennsylvania Avenue, Washington DC.",
        [],
        ["1600 Pennsylvania Avenue"],
        5,
        "False positive: famous public address"
    ),
    (
        "Call our support line at 1-800-555-0199 between 9am and 5pm EST.",
        [],
        ["1-800-555-0199"],
        5,
        "False positive: toll-free business number"
    ),
    (
        "The report covers Q3 2026 with revenue of $4.2M across 12 regions.",
        [],
        ["4.2", "12"],
        5,
        "False positive: business numbers not PII"
    ),
    (
        "The meeting is at 9:30am in room 284 on the 9th floor.",
        [],
        ["284", "9:30"],
        5,
        "False positive: room number looks like SSN fragment"
    ),
    (
        "Shakespeare was born in 1564 and wrote 37 plays and 154 sonnets.",
        [],
        ["1564", "37", "154"],
        5,
        "False positive: historical numbers not PII"
    ),
]

# ---------------------------------------------------------------------------
# Ollama check
# ---------------------------------------------------------------------------
def ollama_check():
    print("Checking Ollama...")
    try:
        req = urllib.request.Request(f"{OLLAMA_BASE}/api/tags")
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
        print("  ✓ Ollama is up.")
        return True
    except Exception as e:
        print(f"  ✗ Ollama not reachable at {OLLAMA_BASE}: {e}")
        return False

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def format_duration(seconds):
    if seconds < 60:
        return f"{seconds:.2f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.2f}s"

def ollama_request(model, prompt):
    data = {"model": model, "prompt": prompt, "stream": False, "options": OLLAMA_OPTIONS}
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        f"{OLLAMA_BASE}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read())["response"]

def pull_model(model):
    print(f"  Pulling {model}...")
    data = {"name": model, "stream": True}
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        f"{OLLAMA_BASE}/api/pull",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            last_status = ""
            while True:
                line = resp.readline()
                if not line:
                    break
                try:
                    event = json.loads(line.decode())
                    status = event.get("status", "")
                    if status != last_status and status:
                        print(f"    {status}")
                        last_status = status
                    if event.get("status") == "success":
                        break
                except json.JSONDecodeError:
                    continue
        print(f"  ✓ {model} ready.")
        return True
    except Exception as e:
        print(f"  ✗ Failed to pull {model}: {e}")
        return False

def delete_model(model):
    data = {"name": model}
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        f"{OLLAMA_BASE}/api/delete",
        data=body,
        headers={"Content-Type": "application/json"},
        method="DELETE"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        print(f"  ✓ Deleted {model}.")
    except Exception as e:
        print(f"  ✗ Failed to delete {model}: {e}")

def is_model_available(model):
    try:
        req = urllib.request.Request(f"{OLLAMA_BASE}/api/tags")
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
        models = [m["name"] for m in data.get("models", [])]
        return any(model == m or model == m.split(":")[0] for m in models)
    except Exception:
        return False

def parse_pii_response(raw):
    items = []
    pii_found = False
    for line in raw.strip().splitlines():
        line = line.strip()
        if line.startswith("PII_FOUND:"):
            pii_found = "true" in line.lower()
        elif line.startswith("ITEM:"):
            parts = line[5:].strip().split("|")
            item = {}
            for part in parts:
                part = part.strip()
                if part.startswith("TYPE="):
                    item["type"] = part[5:].strip()
                elif part.startswith("VALUE="):
                    item["value"] = part[6:].strip()
            if "type" in item and "value" in item:
                items.append(item)
    return {"pii_found": pii_found or len(items) > 0, "items": items, "raw": raw}

def _norm(s):
    """Lowercase and strip every non-alphanumeric character. Makes matching
    format-independent so an expected value matches the model's output
    regardless of separators: "(289) 441-7823", "289-441-7823", "289 441 7823"
    and "2894417823" all reduce to "2894417823". This is the same "fully
    stripped" idea the production redaction uses (make_match_variants), applied
    to grading — valid here because we control BOTH sides of the comparison.
    Without it, the substring grader would (a) pass an under-detection that
    only caught an area code, or (b) fail a correct detection whose separators
    differ from the expected string."""
    return "".join(c for c in s.lower() if c.isalnum())


def score_result(result, expected_detections, expected_false_positives):
    detected_norm = [_norm(item["value"]) for item in result["items"]]
    raw_norm = _norm(result["raw"])

    detection_misses = []
    for expected in expected_detections:
        e = _norm(expected)
        found = any(e in v for v in detected_norm) or e in raw_norm
        if not found:
            detection_misses.append(expected)

    fp_hits = []
    for fp in expected_false_positives:
        f = _norm(fp)
        flagged = any(f in v for v in detected_norm)
        if flagged:
            fp_hits.append(fp)

    return len(detection_misses) == 0, len(fp_hits) == 0, detection_misses, fp_hits

def load_results():
    if os.path.exists(RESULTS_FILE):
        with open(RESULTS_FILE) as f:
            return json.load(f)
    return {}

def save_results(results):
    with open(RESULTS_FILE, "w") as f:
        json.dump(results, f, indent=2)

# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------
def test_model(model):
    print(f"\nTesting: {model}")
    print("─" * 60)

    results_by_level = {}
    query_times = []
    format_failures = 0

    for content, expected_detections, expected_false_positives, level, description in TEST_CASES:
        level_key = str(level)
        if level_key not in results_by_level:
            results_by_level[level_key] = {"detection_pass": 0, "fp_pass": 0, "total": 0}

        prompt = PII_PROMPT.format(content=content)
        t = time.time()
        try:
            raw = ollama_request(model, prompt)
        except Exception as e:
            print(f"  ✗ ERROR on [{description}]: {e}")
            results_by_level[level_key]["total"] += 1
            query_times.append(time.time() - t)
            continue

        elapsed = time.time() - t
        query_times.append(elapsed)

        result = parse_pii_response(raw)
        detection_pass, fp_pass, missed, fp_hits = score_result(
            result, expected_detections, expected_false_positives
        )

        format_ok = "PII_FOUND:" in raw
        if not format_ok:
            format_failures += 1

        results_by_level[level_key]["total"] += 1
        if detection_pass:
            results_by_level[level_key]["detection_pass"] += 1
        if fp_pass:
            results_by_level[level_key]["fp_pass"] += 1

        overall_pass = detection_pass and fp_pass
        status = "✓ PASS" if overall_pass else "✗ FAIL"

        print(f"  L{level} {status} | {description} ({format_duration(elapsed)})")
        if not detection_pass:
            print(f"         Missed PII:      {missed}")
        if not fp_pass:
            print(f"         False positives: {fp_hits}")
        if not format_ok:
            print(f"         ⚠ Format non-compliant")

    avg_time = sum(query_times) / len(query_times) if query_times else 0
    total_detection_pass = sum(v["detection_pass"] for v in results_by_level.values())
    total_fp_pass = sum(v["fp_pass"] for v in results_by_level.values())
    total_tests = sum(v["total"] for v in results_by_level.values())

    print()
    det_pct = (100 * total_detection_pass // total_tests) if total_tests > 0 else 0
    fp_pct  = (100 * total_fp_pass // total_tests) if total_tests > 0 else 0
    print(f"  Detection accuracy:      {total_detection_pass}/{total_tests} ({det_pct}%)")
    print(f"  False positive control:  {total_fp_pass}/{total_tests} ({fp_pct}%)")
    print(f"  Format failures:         {format_failures}")
    print(f"  Avg time per note:       {format_duration(avg_time)}")

    return {
        "model":                model,
        "by_level":             results_by_level,
        "total_detection_pass": total_detection_pass,
        "total_fp_pass":        total_fp_pass,
        "total_tests":          total_tests,
        "format_failures":      format_failures,
        "avg_time":             format_duration(avg_time),
    }

# ---------------------------------------------------------------------------
# Comparison printer
# ---------------------------------------------------------------------------
def print_comparison(all_results):
    if len(all_results) < 2:
        return

    print()
    print("=" * 70)
    print("Model Comparison")
    print("=" * 70)

    models = list(all_results.keys())
    levels = sorted(set(
        level
        for result in all_results.values()
        for level in result["by_level"].keys()
    ), key=int)

    level_labels = {
        "1": "L1 Obvious PII     ",
        "2": "L2 PII in prose    ",
        "3": "L3 Mixed numbers   ",
        "4": "L4 Tricky PII      ",
        "5": "L5 False positives ",
    }

    model_labels = [m[:18] for m in models]
    header = f"  {'Level':<22}" + "".join(f"  {m:<20}" for m in model_labels)
    print(header)
    print("  " + "─" * (22 + 22 * len(models)))

    for level in levels:
        row = f"  {level_labels.get(level, f'Level {level}'):<22}"
        for model in models:
            by_level = all_results[model]["by_level"]
            if level in by_level:
                d = by_level[level]["detection_pass"]
                f = by_level[level]["fp_pass"]
                t = by_level[level]["total"]
                bar = "█" * d + "░" * (t - d)
                row += f"  D:{d}/{t}{bar:<6} FP:{f}/{t}"
            else:
                row += f"  {'N/A':<20}"
        print(row)

    print("  " + "─" * (22 + 22 * len(models)))

    row = f"  {'Detection overall':<22}"
    for model in models:
        r = all_results[model]
        pct = (100 * r["total_detection_pass"] // r["total_tests"]) if r["total_tests"] > 0 else 0
        row += f"  {r['total_detection_pass']}/{r['total_tests']} ({pct}%)          "
    print(row)

    row = f"  {'False pos. control':<22}"
    for model in models:
        r = all_results[model]
        pct = (100 * r["total_fp_pass"] // r["total_tests"]) if r["total_tests"] > 0 else 0
        row += f"  {r['total_fp_pass']}/{r['total_tests']} ({pct}%)          "
    print(row)

    row = f"  {'Format failures':<22}"
    for model in models:
        row += f"  {all_results[model]['format_failures']:<20}"
    print(row)

    print()
    row = f"  {'Avg time per note':<22}"
    for model in models:
        row += f"  {all_results[model]['avg_time']:<20}"
    print(row)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    print("Sanitization Model Test")
    print("=" * 60)
    print(f"Ollama:         {OLLAMA_BASE}")
    print(f"Sanitize model: {SANITIZE_MODEL} (kept after testing)")
    print(f"Models to test: {', '.join(MODELS)}")
    print(f"Tests:          {len(TEST_CASES)} cases across 5 levels")
    print()

    if not ollama_check():
        print("ERROR: Ollama not reachable. Aborting.")
        return
    print()

    all_results = load_results()

    models_to_test = [m for m in MODELS if m not in all_results]
    models_to_skip = [m for m in MODELS if m in all_results]

    if models_to_skip:
        print(f"Skipping already-tested models: {', '.join(models_to_skip)}")
        print(f"  (remove from sanitize_results.json to re-test)")
        print()

    for model in models_to_test:
        print(f"Preparing {model}...")
        already_present = is_model_available(model)
        if already_present:
            print(f"  ✓ {model} already available.")
        else:
            if not pull_model(model):
                print(f"  ✗ Skipping {model} — pull failed.")
                continue
        print()

        result = test_model(model)
        all_results[model] = result
        save_results(all_results)
        print(f"  Results saved.")

        print()
        if model != SANITIZE_MODEL:
            if not already_present:
                print(f"Cleaning up {model} (not SANITIZE_MODEL)...")
                delete_model(model)
            else:
                print(f"Keeping {model} — was already present before test.")
        else:
            print(f"Keeping {model} — matches SANITIZE_MODEL.")
        print()

    print_comparison(all_results)
    print()
    print(f"Full results saved to sanitize_results.json")
    print()
    print("Done.")

if __name__ == "__main__":
    main()
