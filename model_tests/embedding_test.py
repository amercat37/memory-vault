#!/usr/bin/env python3
"""
Embedding Model Test Script
-----------------------------
Tests semantic search quality across multiple embedding models.
Assumes Ollama is already running (it runs permanently via the main
docker-compose stack, alongside CouchDB and Qdrant — no longer started
or stopped by this script). Pulls each model, runs tests, then deletes
it unless it matches EMBEDDING_MODEL in .env when EMBEDDING_PROVIDER=ollama.
If EMBEDDING_PROVIDER=openai, all local models are deleted after testing.

OpenAI is tested separately if OPENAI_API_KEY is configured —
no pull/delete needed.

Configure via environment variables:
  EMBEDDING_PROVIDER=ollama or openai
  EMBEDDING_MODEL=text-embedding-3-small (kept only if EMBEDDING_PROVIDER=ollama)
  EMBEDDING_DIMENSIONS=1536
  OLLAMA_BASE=http://memory-vault-ollama:11434
  OPENAI_API_KEY=sk-... (or OPENAI_API_KEY_FILE)
  VAULT_MY=my-vault
  PIPELINE_USER=...
  PIPELINE_PASSWORD=... (or PIPELINE_PASSWORD_FILE)

Results are saved to embedding_results.json for comparison across models.
Already-tested models are skipped — remove entries from the file to re-test.

Score distribution tracking (added after discovering nomic-embed-text's
top-1 scores for genuinely correct matches can land well below the
production score_threshold of 0.7 — e.g. 0.65 for a near-exact paraphrase
of real note content). Every query's top-1 score is recorded regardless
of pass/fail, then summarized per model as min/max/avg for passing and
failing queries separately. This makes the real score ceiling visible
per model instead of only seeing binary pass/fail counts, so a future
threshold decision is based on measured data rather than assumption.
"""

import os
import sys
import json
import math
import time
import urllib.request
import urllib.error
import urllib.parse
import base64

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../pipeline"))
from secret_reader import read_secret

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE       = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
VAULT_DB           = os.environ["VAULT_MY"]
PIPELINE_USER      = os.environ["PIPELINE_USER"]
PIPELINE_PASSWORD  = read_secret("PIPELINE_PASSWORD")

EMBEDDING_PROVIDER = os.environ.get("EMBEDDING_PROVIDER", "openai")
EMBEDDING_MODEL    = os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small")
EMBEDDING_DIMS     = int(os.environ.get("EMBEDDING_DIMENSIONS", "1536"))
OLLAMA_BASE        = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")
OPENAI_API_KEY     = read_secret("OPENAI_API_KEY", default="")

RESULTS_FILE       = os.path.join(os.path.dirname(os.path.abspath(__file__)), "embedding_results.json")

# ---------------------------------------------------------------------------
# Local Ollama models to test.
# ---------------------------------------------------------------------------
OLLAMA_MODELS = [
    ("nomic-embed-text",      768),
    ("mxbai-embed-large",    1024),
    ("qwen3-embedding:0.6b", 1024),
    ("qwen3-embedding:4b",   2560),
]

# ---------------------------------------------------------------------------
# Notes to include in test (by path substring)
# ---------------------------------------------------------------------------
TEST_NOTE_PATHS = [
    "embed_test_fitness",
    "embed_test_work",
    "embed_test_cooking",
    "embed_test_home",
    "embed_test_finance",
]

# ---------------------------------------------------------------------------
# Progressive test queries
# ---------------------------------------------------------------------------
TEST_QUERIES = [
    # Level 1 — Exact keyword match
    ("protein shake",           "Fitness",  1, "Exact keyword: protein shake"),
    ("mortgage payment",        "Finance",  1, "Exact keyword: mortgage payment"),
    ("pull requests",           "Work",     1, "Exact keyword: pull requests"),
    ("sourdough starter",       "Cooking",  1, "Exact keyword: sourdough starter"),
    ("drum sander",             "Home",     1, "Exact keyword: drum sander"),

    # Level 2 — Synonym match
    ("working out at the gym",  "Fitness",  2, "Synonym: working out"),
    ("cooking dinner",          "Cooking",  2, "Synonym: cooking dinner"),
    ("saving money",            "Finance",  2, "Synonym: saving money"),
    ("software development",    "Work",     2, "Synonym: software development"),
    ("fixing things at home",   "Home",     2, "Synonym: fixing things"),

    # Level 3 — Semantic inference
    ("I want to get in shape",              "Fitness",  3, "Semantic: get in shape"),
    ("planning meals for the week",         "Cooking",  3, "Semantic: meal planning"),
    ("managing my money better",            "Finance",  3, "Semantic: managing money"),
    ("leading a technical team",            "Work",     3, "Semantic: leading a team"),
    ("keeping my house in good condition",  "Home",     3, "Semantic: house upkeep"),

    # Level 4 — Abstract reasoning
    ("I feel exhausted after physical activity",     "Fitness",  4, "Abstract: post-exercise fatigue"),
    ("preparing something special for guests",       "Cooking",  4, "Abstract: hosting guests"),
    ("planning for future financial security",       "Finance",  4, "Abstract: financial planning"),
    ("dealing with pressure to meet a deadline",     "Work",     4, "Abstract: work pressure"),
    ("things breaking down around the house",        "Home",     4, "Abstract: home problems"),

    # Level 5 — Cross-domain inference
    ("I need to track my macros",                   "Fitness",  5, "Cross-domain: tracking macros"),
    ("my pipes are making a strange noise",          "Home",     5, "Cross-domain: plumbing noise"),
    ("I need to negotiate a raise",                  "Work",     5, "Cross-domain: salary negotiation"),
    ("I went over budget again this month",          "Finance",  5, "Cross-domain: over budget"),
    ("my mise en place needs work",                  "Cooking",  5, "Cross-domain: culinary term"),

    # Level 6 — Indirect association
    ("I have been struggling to sleep lately",       "Fitness",  6, "Indirect: sleep issues → fitness note"),
    ("the permit is still not approved",             "Home",     6, "Indirect: permit → home reno"),
    ("the junior staff need more guidance",          "Work",     6, "Indirect: junior staff → work note"),
    ("my credit utilization is too high",            "Finance",  6, "Indirect: credit → finance note"),
    ("I need a sharper knife for this",              "Cooking",  6, "Indirect: knife → cooking note"),

    # Level 7 — Deliberately ambiguous
    ("I need to make some phone calls",              "Work",     7, "Ambiguous: calls → work not home"),
    ("I am spending way too much money",             "Finance",  7, "Ambiguous: spending → finance not cooking"),
    ("my body is tired and aching",                  "Fitness",  7, "Ambiguous: tired/sore → fitness not home"),
    ("planning a big event for the weekend",         "Cooking",  7, "Ambiguous: event → cooking not work"),
    ("I need to bring in a professional",            "Home",     7, "Ambiguous: professional → home not work"),
]

# ---------------------------------------------------------------------------
# Ollama lifecycle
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

# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------
def embed_ollama(text, model):
    data = {"model": model, "input": text}
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        f"{OLLAMA_BASE}/api/embed",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read())
        return result["embeddings"][0]

def embed_openai(text):
    data = {"input": text, "model": EMBEDDING_MODEL if EMBEDDING_PROVIDER == "openai" else "text-embedding-3-small"}
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/embeddings",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())["data"][0]["embedding"]

# ---------------------------------------------------------------------------
# Cosine similarity
# ---------------------------------------------------------------------------
def cosine_similarity(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(x * x for x in b))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)

def format_duration(seconds):
    if seconds < 60:
        return f"{seconds:.2f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.2f}s"

# ---------------------------------------------------------------------------
# CouchDB helpers
# ---------------------------------------------------------------------------
couch_creds = base64.b64encode(f"{PIPELINE_USER}:{PIPELINE_PASSWORD}".encode()).decode()
couch_headers = {
    "Authorization": f"Basic {couch_creds}",
    "Content-Type": "application/json"
}

def couch_request(url):
    req = urllib.request.Request(url, headers=couch_headers)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())

def encode_doc_id(doc_id):
    return urllib.parse.quote(doc_id, safe="")

def get_chunks(doc):
    children = doc.get("children", [])
    if not children:
        return []
    chunks = []
    for chunk_id in children:
        try:
            chunk = couch_request(f"{COUCHDB_BASE}/{VAULT_DB}/{encode_doc_id(chunk_id)}")
            chunks.append(chunk.get("data", ""))
        except urllib.error.HTTPError:
            continue
    return chunks

def get_test_notes(note_paths=None):
    if note_paths is None:
        note_paths = TEST_NOTE_PATHS
    result = couch_request(f"{COUCHDB_BASE}/{VAULT_DB}/_all_docs?include_docs=true")
    notes = []
    for row in result.get("rows", []):
        doc = row.get("doc", {})
        if doc.get("type") not in ("plain", "newnote"):
            continue
        if doc.get("deleted") or doc.get("_deleted"):
            continue
        path = doc.get("path", doc["_id"])
        if not any(p in path for p in note_paths):
            continue
        if not path.endswith(".md"):
            continue
        chunks = get_chunks(doc)
        content = "".join(chunks)
        if content:
            notes.append({"path": path, "content": content})
    return notes

# ---------------------------------------------------------------------------
# Results persistence
# ---------------------------------------------------------------------------
def load_results():
    if os.path.exists(RESULTS_FILE):
        with open(RESULTS_FILE) as f:
            return json.load(f)
    return {}

def save_results(results):
    with open(RESULTS_FILE, "w") as f:
        json.dump(results, f, indent=2)

# ---------------------------------------------------------------------------
# Score distribution helper
# ---------------------------------------------------------------------------
def summarize_scores(scores):
    if not scores:
        return {"min": None, "max": None, "avg": None}
    return {
        "min": round(min(scores), 4),
        "max": round(max(scores), 4),
        "avg": round(sum(scores) / len(scores), 4),
    }

def format_score_range(summary):
    if summary["min"] is None:
        return "n/a"
    return f"{summary['min']:.4f} – {summary['max']:.4f} (avg {summary['avg']:.4f})"

# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------
def test_model(model_key, embed_fn, dims, notes, queries=None, label="Synthetic"):
    if queries is None:
        queries = TEST_QUERIES

    print(f"\nTesting: {model_key}  [{label}]")
    print("─" * 60)

    print("Embedding notes...")
    embed_start = time.time()
    embed_times = []
    for note in notes:
        t = time.time()
        note["vector"] = embed_fn(note["content"])
        elapsed = time.time() - t
        embed_times.append(elapsed)
        print(f"  Embedded: {note['path'].split('/')[-1]} ({format_duration(elapsed)})")

    embed_total = time.time() - embed_start
    avg_embed = embed_total / len(notes) if notes else 0
    # Report the embedding's ACTUAL dimensionality rather than a caller-supplied
    # constant, which can be wrong (e.g. EMBEDDING_DIMS=1536 passed to a 768-dim
    # ollama model). Falls back to the passed value only when there are no notes
    # to measure.
    if notes:
        dims = len(notes[0]["vector"])
    print(f"  ✓ All {len(notes)} notes embedded ({dims} dims)")
    print(f"    Total: {format_duration(embed_total)} | Avg: {format_duration(avg_embed)}")
    print()

    results_by_level = {}
    query_times = []
    passing_scores = []
    failing_scores = []
    all_score_records = []

    for query, expected_substr, level, description in queries:
        level_key = str(level)
        if level_key not in results_by_level:
            results_by_level[level_key] = {"passed": 0, "total": 0}

        t = time.time()
        query_vector = embed_fn(query)
        scored = []
        for note in notes:
            sim = cosine_similarity(query_vector, note["vector"])
            scored.append((sim, note["path"]))
        scored.sort(reverse=True)
        elapsed = time.time() - t
        query_times.append(elapsed)

        top_path = scored[0][1]
        top_score = scored[0][0]
        passed = expected_substr.lower() in top_path.lower()

        results_by_level[level_key]["total"] += 1
        if passed:
            results_by_level[level_key]["passed"] += 1
            passing_scores.append(top_score)
        else:
            failing_scores.append(top_score)

        all_score_records.append({
            "level":     level,
            "query":     query,
            "top_score": round(top_score, 4),
            "passed":    passed,
        })

        status = "✓ PASS" if passed else "✗ FAIL"
        print(f"  L{level} {status} | {description} ({format_duration(elapsed)})")
        print(f"         Query:    \"{query}\"")
        print(f"         Expected: {expected_substr}")
        print(f"         Got:      {top_path.split('/')[-1]} (score: {top_score:.4f})")
        if not passed:
            for i, (score, path) in enumerate(scored[:3], 1):
                print(f"           {i}. {path.split('/')[-1]} ({score:.4f})")
        print()

    avg_query = sum(query_times) / len(query_times) if query_times else 0
    total_pass = sum(v["passed"] for v in results_by_level.values())
    total_tests = sum(v["total"] for v in results_by_level.values())
    total_elapsed = embed_total + sum(query_times)

    passing_summary = summarize_scores(passing_scores)
    failing_summary = summarize_scores(failing_scores)

    print("=" * 60)
    print(f"Summary: {model_key}")
    for level_key in sorted(results_by_level.keys(), key=int):
        r = results_by_level[level_key]
        lbl = {
            "1": "Exact keyword  ",
            "2": "Synonym match  ",
            "3": "Semantic infer.",
            "4": "Abstract reason",
            "5": "Cross-domain   ",
            "6": "Indirect assoc.",
            "7": "Ambiguous      ",
        }.get(level_key, f"Level {level_key}     ")
        bar = "█" * r["passed"] + "░" * (r["total"] - r["passed"])
        print(f"  Level {level_key} ({lbl}): {r['passed']}/{r['total']} {bar}")

    print()
    overall_pct = (100 * total_pass // total_tests) if total_tests > 0 else 0
    print(f"Overall: {total_pass}/{total_tests} ({overall_pct}%)")
    print(f"Timing:  embed {format_duration(avg_embed)} avg | query {format_duration(avg_query)} avg | total {format_duration(total_elapsed)}")
    print()
    print("Score distribution (top-1 score per query):")
    print(f"  Passing queries ({len(passing_scores)}): {format_score_range(passing_summary)}")
    print(f"  Failing queries ({len(failing_scores)}): {format_score_range(failing_summary)}")
    if passing_summary["min"] is not None:
        print()
        print(f"  → A score_threshold above {passing_summary['min']:.4f} would reject")
        print(f"    at least one genuinely correct top-1 match for this model.")

    return {
        "provider":           "openai" if "openai" in model_key else "ollama",
        "model":              model_key.split("/")[-1],
        "dimensions":         dims,
        "by_level":           results_by_level,
        "total_passed":       total_pass,
        "total_tests":        total_tests,
        "avg_embed_time":     format_duration(avg_embed),
        "avg_query_time":     format_duration(avg_query),
        "total_runtime":      format_duration(total_elapsed),
        "score_distribution": {
            "passing":    passing_summary,
            "failing":    failing_summary,
            "all_scores": all_score_records,
        },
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
        "1": "L1 Exact keyword  ",
        "2": "L2 Synonym match  ",
        "3": "L3 Semantic infer.",
        "4": "L4 Abstract reason",
        "5": "L5 Cross-domain   ",
        "6": "L6 Indirect assoc.",
        "7": "L7 Ambiguous      ",
    }

    model_labels = [m.split("/")[-1][:18] for m in models]
    header = f"  {'Level':<22}" + "".join(f"  {m:<14}" for m in model_labels)
    print(header)
    print("  " + "─" * (22 + 16 * len(models)))

    for level in levels:
        row = f"  {level_labels.get(level, f'Level {level}'):<22}"
        for model in models:
            by_level = all_results[model]["by_level"]
            if level in by_level:
                passed = by_level[level]["passed"]
                total = by_level[level]["total"]
                bar = "█" * passed + "░" * (total - passed)
                row += f"  {passed}/{total} {bar:<8}"
            else:
                row += f"  {'N/A':<14}"
        print(row)

    print("  " + "─" * (22 + 16 * len(models)))
    row = f"  {'Overall':<22}"
    for model in models:
        r = all_results[model]
        pct = (100 * r["total_passed"] // r["total_tests"]) if r["total_tests"] > 0 else 0
        row += f"  {r['total_passed']}/{r['total_tests']} ({pct}%)    "
    print(row)

    print()
    row = f"  {'Embed time (avg)':<22}"
    for model in models:
        row += f"  {all_results[model]['avg_embed_time']:<14}"
    print(row)
    row = f"  {'Query time (avg)':<22}"
    for model in models:
        row += f"  {all_results[model]['avg_query_time']:<14}"
    print(row)
    row = f"  {'Total runtime':<22}"
    for model in models:
        row += f"  {all_results[model]['total_runtime']:<14}"
    print(row)

    print()
    print("  " + "─" * (22 + 16 * len(models)))
    print("  Score distribution (top-1 score, passing queries only):")
    row = f"  {'Passing min':<22}"
    for model in models:
        dist = all_results[model].get("score_distribution", {})
        passing = dist.get("passing", {})
        val = passing.get("min")
        row += f"  {val:<14.4f}" if val is not None else f"  {'n/a':<14}"
    print(row)
    row = f"  {'Passing avg':<22}"
    for model in models:
        dist = all_results[model].get("score_distribution", {})
        passing = dist.get("passing", {})
        val = passing.get("avg")
        row += f"  {val:<14.4f}" if val is not None else f"  {'n/a':<14}"
    print(row)
    print()
    print("  → 'Passing min' is the lowest score a genuinely correct match")
    print("    received. Setting score_threshold above this value for a")
    print("    given model will silently reject valid results.")

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    print("Embedding Model Test")
    print("=" * 60)
    print(f"Vault:            {VAULT_DB}")
    print(f"Embedding model:  {EMBEDDING_MODEL} (configured in environment)")
    print(f"Provider:         {EMBEDDING_PROVIDER}")
    if EMBEDDING_PROVIDER == "ollama":
        print(f"  → Keeping {EMBEDDING_MODEL} after testing, deleting all others")
    else:
        print(f"  → Deleting ALL local models after testing (provider is openai)")
    print(f"Ollama models:    {', '.join(m for m, _ in OLLAMA_MODELS)}")
    print(f"OpenAI:           {'yes' if OPENAI_API_KEY else 'no (OPENAI_API_KEY not set)'}")
    print()

    print("Loading test notes from CouchDB...")
    notes = get_test_notes()
    if not notes:
        print("ERROR: No test notes found. Check TEST_NOTE_PATHS and VAULT_MY.")
        return
    print(f"  Found {len(notes)} note(s):")
    for n in notes:
        print(f"    - {n['path']} ({len(n['content'])} chars)")
    print()

    all_results = load_results()

    ollama_needed = [
        (m, d) for m, d in OLLAMA_MODELS
        if f"ollama/{m}" not in all_results
    ]
    ollama_skip = [
        m for m, _ in OLLAMA_MODELS
        if f"ollama/{m}" in all_results
    ]

    if ollama_skip:
        print(f"Skipping already-tested Ollama models: {', '.join(ollama_skip)}")
        print(f"  (remove from embedding_results.json to re-test)")
        print()

    if ollama_needed:
        if not ollama_check():
            print("ERROR: Ollama not reachable. Aborting Ollama tests.")
        else:
            print()
            for model, dims in ollama_needed:
                model_key = f"ollama/{model}"
                print(f"Preparing {model}...")
                # Snapshot presence BEFORE pulling — only delete models we pulled ourselves
                already_present = is_model_available(model)
                if already_present:
                    print(f"  ✓ {model} already available — skipping pull.")
                else:
                    if not pull_model(model):
                        print(f"  ✗ Skipping {model} — pull failed.")
                        continue
                print()

                test_notes = [{"path": n["path"], "content": n["content"]} for n in notes]
                result = test_model(
                    model_key,
                    lambda text, m=model: embed_ollama(text, m),
                    dims,
                    test_notes
                )
                all_results[model_key] = result
                save_results(all_results)
                print(f"\nResults saved.")

                print()
                keep_model = EMBEDDING_PROVIDER == "ollama" and model == EMBEDDING_MODEL
                if keep_model:
                    print(f"Keeping {model} — matches EMBEDDING_MODEL.")
                elif already_present:
                    print(f"Keeping {model} — was already present before test, not deleting.")
                else:
                    print(f"Cleaning up {model} (we pulled it)...")
                    delete_model(model)
                print()
    else:
        print("All Ollama models already tested — skipping Ollama.")
        print()

    openai_model_name = EMBEDDING_MODEL if EMBEDDING_PROVIDER == "openai" else "text-embedding-3-small"
    openai_key = f"openai/{openai_model_name}"

    if not OPENAI_API_KEY:
        print("Skipping OpenAI — OPENAI_API_KEY not set.")
    elif openai_key in all_results:
        print(f"Skipping {openai_key} — already tested.")
        print(f"  (remove from embedding_results.json to re-test)")
    else:
        print(f"Testing OpenAI: {openai_model_name}")
        print()
        test_notes = [{"path": n["path"], "content": n["content"]} for n in notes]
        dims = EMBEDDING_DIMS if EMBEDDING_PROVIDER == "openai" else 1536
        result = test_model(openai_key, embed_openai, dims, test_notes)
        all_results[openai_key] = result
        save_results(all_results)
        print(f"\nResults saved.")

    print_comparison(all_results)
    print()
    print(f"Full results saved to embedding_results.json")
    print()
    print("Done.")

if __name__ == "__main__":
    main()
