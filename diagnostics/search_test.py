#!/usr/bin/env python3
"""
search_test.py — Semantic Search Test
--------------------------------------
Embeds a question and searches Qdrant for matching parent chunks.
Fetches matching parent content from pipeline-state and prints results.

Mirrors the production search behavior the MCP server's search_notes
tool will use: top 3 results, score_threshold 0.7.

Usage:
  ./search_test.py "what medication am I taking"
  ./search_test.py "who is my accountant"
  ./search_test.py "what is my bank account number"

Configure via environment variables:
  EMBEDDING_PROVIDER, EMBEDDING_MODEL, OPENAI_API_KEY (or OPENAI_API_KEY_FILE)
  QDRANT_URL, QDRANT_COLLECTION
  PIPELINE_DB, MCP_USER, MCP_PASSWORD (or MCP_PASSWORD_FILE)
"""

import os
import sys
import json
import urllib.request
import urllib.error
import urllib.parse
import base64
import argparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../pipeline"))
from secret_reader import read_secret

# ---------------------------------------------------------------------------
# Config — from environment (12-factor). Inside the container, docker-compose
# env_file populates os.environ before startup. Secrets come from
# secret_reader.py which checks _FILE variants first.
# ---------------------------------------------------------------------------
COUCHDB_BASE       = os.environ.get("COUCHDB_BASE", "http://memory-vault-couchdb:5984")
QDRANT_URL         = os.environ.get("QDRANT_URL", "http://memory-vault-qdrant:6333")
QDRANT_COLLECTION  = os.environ.get("QDRANT_COLLECTION", "memory_vault")
OLLAMA_BASE        = os.environ.get("OLLAMA_BASE", "http://memory-vault-ollama:11434")

PIPELINE_DB        = os.environ["PIPELINE_DB"]

EMBEDDING_PROVIDER = os.environ.get("EMBEDDING_PROVIDER", "ollama")
EMBEDDING_MODEL    = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text")
OPENAI_API_KEY     = read_secret("OPENAI_API_KEY", default="")

# Mirrors the MCP server's search_notes read path, which reads pipeline-state
# as the MCP user (see mcp-server/src/vault/client.py).
MCP_USER           = os.environ["MCP_USER"]
MCP_PASSWORD       = read_secret("MCP_PASSWORD")

TOP_K            = 3     # number of results to return — matches MCP search_notes design
SCORE_THRESHOLD  = 0.7   # matches production threshold

# ---------------------------------------------------------------------------
# HTTP helpers — CouchDB
# ---------------------------------------------------------------------------
credentials = base64.b64encode(f"{MCP_USER}:{MCP_PASSWORD}".encode()).decode()
couch_headers = {
    "Authorization": f"Basic {credentials}",
    "Content-Type": "application/json"
}

def encode_doc_id(doc_id):
    return urllib.parse.quote(doc_id, safe="")

def couch_request(method, url, data=None):
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(url, data=body, headers=couch_headers, method=method)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())

# ---------------------------------------------------------------------------
# HTTP helpers — Qdrant
# ---------------------------------------------------------------------------
def qdrant_request(method, path, data=None):
    body = json.dumps(data).encode() if data else None
    req  = urllib.request.Request(
        f"{QDRANT_URL}{path}",
        data=body,
        headers={"Content-Type": "application/json"},
        method=method
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())

# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------
def embed_openai(text):
    data = {"input": text, "model": EMBEDDING_MODEL}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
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

def embed_ollama(text):
    data = {"model": EMBEDDING_MODEL, "input": text}
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        f"{OLLAMA_BASE}/api/embed",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())["embeddings"][0]

def embed(text):
    if EMBEDDING_PROVIDER == "openai":
        return embed_openai(text)
    return embed_ollama(text)

# ---------------------------------------------------------------------------
# pipeline-state — fetch parent content by parent_id
# ---------------------------------------------------------------------------
def get_parent_content(parent_id):
    try:
        doc = couch_request("GET", f"{COUCHDB_BASE}/{PIPELINE_DB}/{encode_doc_id(parent_id)}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return {
        "content": doc.get("content", ""),
        "title":   doc.get("title", "unknown"),
        "ctime":   doc.get("ctime", "unknown"),
        "mtime":   doc.get("mtime", "unknown"),
        "doc_id":  doc.get("doc_id", "unknown"),
    }

# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def search(question, top_k=TOP_K, score_threshold=SCORE_THRESHOLD):
    print("Embedding question...")
    vector = embed(question)
    print(f"  ✓ {len(vector)} dims")
    print()

    print(f"Searching Qdrant (top {top_k}, score_threshold {score_threshold})...")
    result = qdrant_request(
        "POST",
        f"/collections/{QDRANT_COLLECTION}/points/search",
        {
            "vector":          vector,
            "limit":           top_k,
            "score_threshold": score_threshold,
            "with_payload":    True
        }
    )

    hits = result.get("result", [])
    if not hits:
        print(f"  No results found above score_threshold {score_threshold}.")
        return

    print(f"  ✓ {len(hits)} result(s) found.")
    print()

    for i, hit in enumerate(hits, 1):
        score      = hit.get("score", 0)
        payload    = hit.get("payload", {})
        vault      = payload.get("vault", "unknown")
        doc_id     = payload.get("doc_id", "unknown")
        parent_id  = payload.get("parent_id", "unknown")
        ctime      = payload.get("ctime", "unknown")
        mtime      = payload.get("mtime", "unknown")
        child_idx  = payload.get("child_index", "unknown")

        print(f"{'─' * 60}")
        print(f"Result {i} — score: {score:.4f}")
        print(f"  Vault:        {vault}")
        print(f"  doc_id:       {doc_id}")
        print(f"  parent_id:    {parent_id}")
        print(f"  child_index:  {child_idx}")
        print(f"  ctime/mtime:  {ctime} / {mtime}")
        print()

        parent = get_parent_content(parent_id)
        if parent is None:
            print("  [parent not found in pipeline-state — may have been cleaned up]")
            print()
            continue

        content = parent["content"]
        if content:
            lines         = content.strip().split("\n")
            preview_lines = [l for l in lines if l.strip()][:20]
            for line in preview_lines:
                print(f"  {line}")
            non_empty = [l for l in lines if l.strip()]
            if len(non_empty) > 20:
                print(f"  ... ({len(non_empty) - 20} more lines)")
        else:
            print("  [parent found but content is empty]")
        print()

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Semantic search test against Qdrant + pipeline-state.",
        epilog='Examples:\n'
               '  ./search_test.py "what medication am I taking"\n'
               '  ./search_test.py "who is my accountant" --threshold 0.6\n'
               '  ./search_test.py "bank account number" -t 0.5 -k 5',
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("question", nargs="+", help="The question to search for")
    parser.add_argument(
        "-t", "--threshold",
        type=float,
        default=SCORE_THRESHOLD,
        help=f"Minimum cosine similarity score (default: {SCORE_THRESHOLD})"
    )
    parser.add_argument(
        "-k", "--top-k",
        type=int,
        default=TOP_K,
        help=f"Number of results to return (default: {TOP_K})"
    )
    args = parser.parse_args()

    question = " ".join(args.question)

    print("Semantic Search")
    print("=" * 60)
    print(f"Question:        {question}")
    print(f"Provider:        {EMBEDDING_PROVIDER}")
    print(f"Model:           {EMBEDDING_MODEL}")
    print(f"Qdrant:          {QDRANT_URL}")
    print(f"Collection:      {QDRANT_COLLECTION}")
    print(f"Pipeline DB:     {PIPELINE_DB}")
    print(f"Score threshold: {args.threshold}")
    print(f"Top K:           {args.top_k}")
    print()

    if EMBEDDING_PROVIDER == "openai" and not OPENAI_API_KEY:
        print("ERROR: EMBEDDING_PROVIDER=openai but OPENAI_API_KEY is not set.")
        sys.exit(1)

    search(question, top_k=args.top_k, score_threshold=args.threshold)
    print("Done.")

if __name__ == "__main__":
    main()
