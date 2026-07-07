import logging
import os

from .client import VaultClient

logger = logging.getLogger("memory-vault-mcp.search")

# Loop parameters — confirmed from benchmark testing:
# start=5, step=5, ceiling=30. Two rounds always sufficient in practice
# (~15ms cumulative Qdrant time) since embed dominates latency (~375ms OpenAI).
_LOOP_START = 5
_LOOP_STEP = 5
_LOOP_CEILING = 30

# Result counts — configurable via .env so the result size can be tuned
# without touching code. search_notes returns SEARCH_RESULTS_INITIAL results;
# search_notes_more returns the next SEARCH_RESULTS_MORE results beyond that.
_INITIAL_COUNT = int(os.getenv("SEARCH_RESULTS_INITIAL", "5"))
_MORE_COUNT = int(os.getenv("SEARCH_RESULTS_MORE", "5"))


async def _search_unique_parents(
    client: VaultClient,
    vector: list[float],
    target: int,
    vault: str | None = None,
    root: str | None = None,
    category: str | None = None,
    include_archive: bool = False,
    ctime_from: str | None = None,
    ctime_to: str | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
) -> list[dict]:
    """
    Core search loop: expand Qdrant limit until `target` unique parent_ids
    are collected or the ceiling is hit.

    Dedupe key is parent_id (identifies a specific 1,000-token parent chunk
    within a note). This preserves multiple distinct sections of a long note
    as separate results — intentional, since each section may contain
    different relevant content.

    ctime_from/ctime_to/mtime_from/mtime_to are optional RFC3339 datetime
    strings passed straight through to qdrant_search's date-range filter.
    Narrowing by date can mean FEWER total matching points exist in the
    collection than the loop's ceiling assumes — this is fine and expected:
    the loop still terminates correctly at _LOOP_CEILING even if it never
    reaches `target`, same as it already does for an unfiltered query
    against a vault with few notes.

    Returns a list of result dicts, each containing:
        parent_id, doc_id, vault, ctime, mtime, child_index, score
    """
    limit = _LOOP_START
    seen_parent_ids: set[str] = set()
    ordered_results: list[dict] = []

    while True:
        hits = await client.qdrant_search(
            vector, limit, vault=vault,
            root=root, category=category, include_archive=include_archive,
            ctime_from=ctime_from, ctime_to=ctime_to,
            mtime_from=mtime_from, mtime_to=mtime_to,
        )

        # Rebuild ordered_results from scratch each round (Qdrant re-ranks).
        seen_parent_ids = set()
        ordered_results = []
        for hit in hits:
            payload = hit.get("payload", {})
            parent_id = payload.get("parent_id")
            if not parent_id or parent_id in seen_parent_ids:
                continue
            seen_parent_ids.add(parent_id)
            ordered_results.append({
                "parent_id":   parent_id,
                "doc_id":      payload.get("doc_id", ""),
                "vault":       payload.get("vault", ""),
                "root":        payload.get("root", ""),
                "category":    payload.get("category", ""),
                "ctime":       payload.get("ctime", ""),
                "mtime":       payload.get("mtime", ""),
                "child_index": payload.get("child_index", 0),
                "score":       round(hit.get("score", 0.0), 4),
            })

        if len(ordered_results) >= target or limit >= _LOOP_CEILING:
            break
        limit += _LOOP_STEP

    return ordered_results


async def _fetch_parent_fields(client: VaultClient, result: dict) -> tuple[str, str]:
    """
    Fetch the parent chunk's content AND path from PIPELINE_DB.
    The parent chunk doc lives at p:{doc_id}:parent:{index} in PIPELINE_DB.

    Returns (content, path). `path` is the original Obsidian casing written by
    sanitize.py; for a parent doc that predates that field, fall back to the
    result's doc_id (the lowercased path) so a path is always present.
    """
    parent_id = result["parent_id"]
    try:
        doc = await client.couch_get(client.pipeline_db, parent_id)
        return doc.get("content", ""), doc.get("path", result.get("doc_id", ""))
    except Exception as e:
        logger.warning("Could not fetch parent chunk %s: %s", parent_id, e)
        return "", result.get("doc_id", "")


async def search_notes(
    client: VaultClient,
    query: str,
    vault: str | None = None,
    root: str | None = None,
    category: str | None = None,
    include_archive: bool = False,
    ctime_from: str | None = None,
    ctime_to: str | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
) -> list[dict]:
    """
    Semantic search returning up to SEARCH_RESULTS_INITIAL unique parent
    chunks (default 5, configurable via .env).

    Embeds the query, runs the deduping loop until SEARCH_RESULTS_INITIAL
    unique parent_ids are found (or ceiling), then fetches each parent's
    content from PIPELINE_DB and returns the results with content +
    metadata + score.

    The vault filter is optional — omit to search across my-vault and
    llm-memory simultaneously.

    Scoping: by default the search is CURRENT ONLY (archived notes hidden).
    root/category restrict to a top-level folder / sub-folder facet. Pass
    include_archive=True to also include archived notes, or root="archived"
    to search archived only.

    ctime_from/ctime_to/mtime_from/mtime_to are optional date-range
    filters, as RFC3339 datetime strings (e.g. "2026-06-14T00:00:00Z").
    ctime is when a note was originally created — use this for "what did
    I write about last week" style queries. mtime is when a note was last
    edited — use this for "what have I been actively updating" style
    queries, since a note's ctime can be old even if it's still being
    revised regularly (e.g. a long-running Projects/ note). All four are
    independent and can be combined; each is optional on its own (e.g.
    ctime_from alone means "on or after this date", no upper bound).
    These rely on embed.py having created datetime payload indexes for
    ctime/mtime — without that index, Qdrant returns zero results for
    any range condition rather than an error, so a date-filtered search
    against an un-indexed collection looks like "no notes found", not a
    clear failure.
    """
    vector = await client.embed(query)
    results = await _search_unique_parents(
        client, vector, target=_INITIAL_COUNT, vault=vault,
        root=root, category=category, include_archive=include_archive,
        ctime_from=ctime_from, ctime_to=ctime_to,
        mtime_from=mtime_from, mtime_to=mtime_to,
    )
    results = results[:_INITIAL_COUNT]

    output = []
    for r in results:
        content, path = await _fetch_parent_fields(client, r)
        output.append({
            "parent_id": r["parent_id"],
            "doc_id":    r["doc_id"],
            "path":      path,
            "vault":     r["vault"],
            "root":      r.get("root", ""),
            "category":  r.get("category", ""),
            "ctime":     r["ctime"],
            "mtime":     r["mtime"],
            "score":     r["score"],
            "content":   content,
        })
    return output


async def search_notes_more(
    client: VaultClient,
    query: str,
    vault: str | None = None,
    root: str | None = None,
    category: str | None = None,
    include_archive: bool = False,
    ctime_from: str | None = None,
    ctime_to: str | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
) -> list[dict]:
    """
    Return the next SEARCH_RESULTS_MORE unique parent chunks beyond what
    search_notes returned (default 5, configurable via .env).

    Re-embeds the same query text (same model, ~375ms cost) and runs the loop
    to target=SEARCH_RESULTS_INITIAL + SEARCH_RESULTS_MORE unique parents,
    then slices to return only the new ones beyond the initial batch. The
    same query text is required — using different phrasing reshuffles the
    entire ranked list, making "more" meaningless.

    Must also pass the EXACT SAME date-range / vault filters used in the
    original search_notes call — changing them, like changing the query
    text, reshuffles which results are "first" vs "more", since the
    filter changes what the candidate set even is.

    Returns fewer results (or an empty list) if the vault doesn't have
    enough distinct relevant parent chunks for this query. This is a real
    "no more results" state, not an error.
    """
    vector = await client.embed(query)
    total_target = _INITIAL_COUNT + _MORE_COUNT
    results = await _search_unique_parents(
        client, vector, target=total_target, vault=vault,
        root=root, category=category, include_archive=include_archive,
        ctime_from=ctime_from, ctime_to=ctime_to,
        mtime_from=mtime_from, mtime_to=mtime_to,
    )
    next_results = results[_INITIAL_COUNT:total_target]

    if not next_results:
        return []

    output = []
    for r in next_results:
        content, path = await _fetch_parent_fields(client, r)
        output.append({
            "parent_id": r["parent_id"],
            "doc_id":    r["doc_id"],
            "path":      path,
            "vault":     r["vault"],
            "root":      r.get("root", ""),
            "category":  r.get("category", ""),
            "ctime":     r["ctime"],
            "mtime":     r["mtime"],
            "score":     r["score"],
            "content":   content,
        })
    return output
