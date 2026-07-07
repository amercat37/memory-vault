#!/usr/bin/env python3
"""
Benchmark Qdrant child-chunk search latency at different limits, and observe
how often top hits collapse onto the same parent_id (dedupe behavior).

Schema assumption (confirmed from embed.py source): every point in the
collection is a CHILD chunk. Parents are never embedded / never in Qdrant —
they live in CouchDB only. So there's no chunk_type filter needed; we search
the whole collection and group hits by their parent_id payload field.

Usage:
    python3 search_benchmark.py "your test query here"
    python3 search_benchmark.py "your test query here" --limits 3 5 7 10 15 20
    python3 search_benchmark.py "your test query here" --vault llm-memory
"""

import argparse
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
from secret_reader import read_secret

QDRANT_URL        = os.environ.get("QDRANT_URL", "http://memory-vault-qdrant:6333")
QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "memory_vault")
OLLAMA_BASE       = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")
EMBED_MODEL       = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text")
EMBEDDING_PROVIDER = os.environ.get("EMBEDDING_PROVIDER", "ollama")
OPENAI_API_KEY    = read_secret("OPENAI_API_KEY", default="")

COUCHDB_BASE     = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
PIPELINE_USER    = os.environ.get("PIPELINE_USER")
PIPELINE_PASSWORD = read_secret("PIPELINE_PASSWORD", default="")

DEFAULT_VAULT_DB_MAP = {
    "my-vault":   os.getenv("VAULT_MY", "my-vault"),
    "llm-memory": os.getenv("VAULT_LLM", "llm-memory"),
}

_doc_cache: dict[str, dict | None] = {}
_debug_lookup_printed = 0


def lookup_doc(parent_id: str, vault: str | None, vault_db_map: dict, debug: bool = False) -> dict | None:
    global _debug_lookup_printed
    cache_key = f"{vault}:{parent_id}"
    if cache_key in _doc_cache:
        return _doc_cache[cache_key]

    db = vault_db_map.get(vault) if vault else None
    candidate_dbs = [db] if db else list(vault_db_map.values())

    doc = None
    attempts = []
    for db_name in candidate_dbs:
        if not db_name:
            continue
        url = f"{COUCHDB_BASE}/{db_name}/{quote(parent_id, safe='')}"
        try:
            resp = httpx.get(
                url,
                auth=(PIPELINE_USER, PIPELINE_PASSWORD) if PIPELINE_USER else None,
                timeout=10,
            )
            attempts.append(f"{url} -> HTTP {resp.status_code}")
            if resp.status_code == 200:
                doc = resp.json()
                break
        except httpx.HTTPError as e:
            attempts.append(f"{url} -> EXCEPTION {type(e).__name__}: {e}")
            continue

    if doc is None and debug and _debug_lookup_printed < 5:
        _debug_lookup_printed += 1
        print(f"\n  [DEBUG lookup_doc] parent_id={parent_id!r} vault={vault!r}")
        print(f"  [DEBUG lookup_doc] PIPELINE_USER set: {bool(PIPELINE_USER)}")
        print(f"  [DEBUG lookup_doc] vault_db_map: {vault_db_map}")
        for a in attempts:
            print(f"  [DEBUG lookup_doc] tried: {a}")

    _doc_cache[cache_key] = doc
    return doc


def format_doc_label(parent_id: str, doc_id: str | None, vault: str | None, vault_db_map: dict, enabled: bool, debug: bool = False) -> str:
    if not enabled:
        return f"{parent_id[:8]}…"
    if not doc_id:
        return f"{parent_id[:8]}…[no doc_id in payload]"
    doc = lookup_doc(doc_id, vault, vault_db_map, debug=debug)
    if doc is None:
        return f"{parent_id[:8]}…[lookup failed, doc_id={doc_id[:20]}…]"
    path = doc.get("path", doc_id)
    flag = " [DELETED]" if doc.get("deleted") else ""
    short_path = path if len(path) <= 40 else path[:37] + "..."
    return f"{short_path}{flag}"


def embed_query(query: str) -> list[float]:
    if EMBEDDING_PROVIDER == "openai":
        return _embed_openai(query)
    else:
        return _embed_ollama(query)


def _embed_ollama(query: str) -> list[float]:
    t0 = time.perf_counter()
    resp = httpx.post(
        f"{OLLAMA_BASE}/api/embed",
        json={"model": EMBED_MODEL, "input": query},
        timeout=30,
    )
    resp.raise_for_status()
    vec = resp.json()["embeddings"][0]
    elapsed = time.perf_counter() - t0
    print(f"  embed time: {elapsed*1000:.1f}ms (dim={len(vec)})")
    return vec


def _embed_openai(query: str) -> list[float]:
    if not OPENAI_API_KEY:
        raise ValueError("OPENAI_API_KEY not set")
    t0 = time.perf_counter()
    resp = httpx.post(
        "https://api.openai.com/v1/embeddings",
        json={"model": EMBED_MODEL, "input": query},
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}",
        },
        timeout=30,
    )
    resp.raise_for_status()
    vec = resp.json()["data"][0]["embedding"]
    elapsed = time.perf_counter() - t0
    print(f"  embed time: {elapsed*1000:.1f}ms (dim={len(vec)})")
    return vec


def qdrant_search(vector: list[float], limit: int, vault: str | None = None):
    t0 = time.perf_counter()
    body = {
        "vector": vector,
        "limit": limit,
        "with_payload": True,
    }
    if vault:
        body["filter"] = {"must": [{"key": "vault", "match": {"value": vault}}]}
    resp = httpx.post(
        f"{QDRANT_URL}/collections/{QDRANT_COLLECTION}/points/search",
        json=body,
        timeout=30,
    )
    resp.raise_for_status()
    elapsed = time.perf_counter() - t0
    result = resp.json()["result"]
    return result, elapsed


def analyze(results: list[dict]) -> dict:
    parent_order = []
    parent_counts = {}
    parent_top_score = {}
    parent_doc_id = {}
    missing_parent_id = 0
    all_scores = []
    for r in results:
        payload = r.get("payload", {})
        parent_id = payload.get("parent_id")
        doc_id = payload.get("doc_id")
        score = r["score"]
        all_scores.append(score)
        if not parent_id:
            missing_parent_id += 1
            continue
        if parent_id not in parent_counts:
            parent_order.append(parent_id)
            parent_top_score[parent_id] = score
            parent_doc_id[parent_id] = doc_id
        parent_counts[parent_id] = parent_counts.get(parent_id, 0) + 1
    return {
        "unique_parents":      len(parent_order),
        "parent_order":        parent_order,
        "counts":              parent_counts,
        "top_score_per_parent": parent_top_score,
        "doc_id_per_parent":   parent_doc_id,
        "missing_parent_id":   missing_parent_id,
        "max_score":           max(all_scores) if all_scores else None,
        "min_score":           min(all_scores) if all_scores else None,
    }


def run_fixed_limits(vector, limits, vault, show_titles, vault_db_map, debug_lookup=False):
    print(f"{'limit':>6}  {'time(ms)':>10}  {'unique_parents':>15}  {'max_score':>9}  {'min_score':>9}  {'need_3':>7}  {'need_6':>7}  parent hit-counts w/ top score (rank order)")
    print("-" * 130)

    needed_3_at = None
    needed_6_at = None

    for limit in limits:
        results, elapsed = qdrant_search(vector, limit, vault=vault)
        analysis = analyze(results)
        parts = []
        for pid in analysis["parent_order"]:
            doc_id = analysis["doc_id_per_parent"].get(pid)
            label = format_doc_label(pid, doc_id, vault, vault_db_map, show_titles, debug=debug_lookup)
            parts.append(f"{label}={analysis['counts'][pid]}@{analysis['top_score_per_parent'][pid]:.3f}")
        counts_str = ", ".join(parts)
        if analysis["missing_parent_id"]:
            counts_str += f"  [WARNING: {analysis['missing_parent_id']} hits missing parent_id field!]"

        need_3 = "✓" if analysis["unique_parents"] >= 3 and needed_3_at is None else ""
        need_6 = "✓" if analysis["unique_parents"] >= 6 and needed_6_at is None else ""
        if need_3:
            needed_3_at = limit
        if need_6:
            needed_6_at = limit

        max_s = f"{analysis['max_score']:.3f}" if analysis["max_score"] is not None else "n/a"
        min_s = f"{analysis['min_score']:.3f}" if analysis["min_score"] is not None else "n/a"
        print(f"{limit:>6}  {elapsed*1000:>10.1f}  {analysis['unique_parents']:>15}  {max_s:>9}  {min_s:>9}  {need_3:>7}  {need_6:>7}  {counts_str}")

    print()
    print("Summary (fixed-limit, independent calls):")
    print(f"  Smallest tested limit that reached 3 unique parents: {needed_3_at if needed_3_at else 'NOT REACHED — try higher --limits'}")
    print(f"  Smallest tested limit that reached 6 unique parents: {needed_6_at if needed_6_at else 'NOT REACHED — try higher --limits'}")


def run_loop(vector, vault, target, start, step, ceiling, show_titles, vault_db_map, debug_lookup=False):
    print(f"Target: {target} unique parents | start={start} step={step} ceiling={ceiling}")
    print(f"{'round':>6}  {'limit':>6}  {'call_ms':>9}  {'cum_ms':>9}  {'unique_parents':>15}  {'max_score':>9}  {'min_score':>9}  parent hit-counts w/ top score")
    print("-" * 130)

    limit = start
    round_num = 0
    cumulative_ms = 0.0
    final_analysis = None

    while True:
        round_num += 1
        results, elapsed = qdrant_search(vector, limit, vault=vault)
        elapsed_ms = elapsed * 1000
        cumulative_ms += elapsed_ms
        analysis = analyze(results)
        final_analysis = analysis

        parts = []
        for pid in analysis["parent_order"]:
            doc_id = analysis["doc_id_per_parent"].get(pid)
            label = format_doc_label(pid, doc_id, vault, vault_db_map, show_titles, debug=debug_lookup)
            parts.append(f"{label}={analysis['counts'][pid]}@{analysis['top_score_per_parent'][pid]:.3f}")
        counts_str = ", ".join(parts)
        max_s = f"{analysis['max_score']:.3f}" if analysis["max_score"] is not None else "n/a"
        min_s = f"{analysis['min_score']:.3f}" if analysis["min_score"] is not None else "n/a"
        print(f"{round_num:>6}  {limit:>6}  {elapsed_ms:>9.1f}  {cumulative_ms:>9.1f}  {analysis['unique_parents']:>15}  {max_s:>9}  {min_s:>9}  {counts_str}")

        if analysis["unique_parents"] >= target:
            print(f"\nReached target ({target}) after {round_num} round-trip(s), {cumulative_ms:.1f}ms total Qdrant time.")
            break
        if limit >= ceiling:
            print(f"\nHit ceiling (limit={ceiling}) without reaching target. Got {analysis['unique_parents']} unique parents.")
            break
        limit += step

    return round_num, cumulative_ms, final_analysis


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("query", help="Test query string")
    parser.add_argument(
        "--mode", choices=["fixed", "loop", "both"], default="both",
        help="fixed = test each limit independently. loop = simulate while-loop strategy. both = run both (default)."
    )
    parser.add_argument("--limits", nargs="+", type=int, default=[3, 5, 7, 10, 15, 20])
    parser.add_argument("--loop-target", type=int, default=6)
    parser.add_argument("--loop-start", type=int, default=5)
    parser.add_argument("--loop-step", type=int, default=5)
    parser.add_argument("--loop-ceiling", type=int, default=30)
    parser.add_argument("--vault", default=None)
    parser.add_argument("--show-titles", action="store_true")
    parser.add_argument("--debug-lookup", action="store_true")
    args = parser.parse_args()

    vault_db_map = DEFAULT_VAULT_DB_MAP

    print(f"Query: {args.query!r}")
    print(f"Config: from os.environ (12-factor)")
    print(f"Qdrant: {QDRANT_URL}  Collection: {QDRANT_COLLECTION}")
    if EMBEDDING_PROVIDER == "openai":
        print(f"Embed model: {EMBED_MODEL} via OpenAI API")
    else:
        print(f"Embed model: {EMBED_MODEL} via {OLLAMA_BASE}")
    if args.vault:
        print(f"Vault filter: {args.vault}")
    if args.show_titles:
        print(f"CouchDB: {COUCHDB_BASE}  (note titles/paths enabled)")
        print(f"CouchDB auth configured: {bool(PIPELINE_USER)}")
        print(f"Vault -> DB name map: {vault_db_map}")
    print()

    print("Embedding query once (reused for all tests below)...")
    vector = embed_query(args.query)
    print()

    if args.mode in ("fixed", "both"):
        print("=" * 100)
        print("MODE: FIXED LIMITS (independent calls, shows dedupe shape + raw per-call latency)")
        print("=" * 100)
        run_fixed_limits(vector, args.limits, args.vault, args.show_titles, vault_db_map, debug_lookup=args.debug_lookup)
        print()

    if args.mode in ("loop", "both"):
        print("=" * 100)
        print("MODE: WHILE-LOOP SIMULATION (cumulative round-trip cost to actually GUARANTEE the target)")
        print("=" * 100)
        run_loop(
            vector, args.vault, args.loop_target, args.loop_start, args.loop_step,
            args.loop_ceiling, args.show_titles, vault_db_map, debug_lookup=args.debug_lookup
        )
        print()

    print("=" * 100)
    print("How to read this:")
    print("- FIXED mode tells you, for THIS query, what limit produces enough unique parents.")
    print("- LOOP mode tells you the actual cost (round-trips × latency) of guaranteeing the target.")
    print("- Run both against broad, narrow, and low-coverage queries to see if a fixed limit is safe.")


if __name__ == "__main__":
    main()
