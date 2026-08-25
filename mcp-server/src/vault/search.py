import logging
import os

import telemetry as tel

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
    rounds = 0

    while True:
        rounds += 1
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

    # Telemetry on the CURRENT span (the RETRIEVER span opened by the caller):
    # how many expansion rounds the dedupe loop actually needed, and whether it
    # stopped because it hit the target or ran into the ceiling. This is the
    # loop's behaviour that is otherwise invisible from outside.
    span = tel.trace.get_current_span()
    span.set_attribute("memory_vault.retrieval.rounds", rounds)
    span.set_attribute("memory_vault.retrieval.final_limit", limit)
    span.set_attribute("memory_vault.retrieval.target", target)
    span.set_attribute("memory_vault.retrieval.unique_parents", len(ordered_results))
    span.set_attribute("memory_vault.retrieval.hit_ceiling", limit >= _LOOP_CEILING)

    return ordered_results


def _scope_metadata(vault, root, category, include_archive,
                    ctime_from, ctime_to, mtime_from, mtime_to) -> dict:
    """The search's scope, as plain non-content fields for the span's metadata.
    Kept in one place so search_notes and search_notes_more can never describe
    the same filters differently."""
    return {
        "vault": vault,
        "root": root,
        "category": category,
        "include_archive": include_archive,
        "ctime_from": ctime_from,
        "ctime_to": ctime_to,
        "mtime_from": mtime_from,
        "mtime_to": mtime_to,
    }


async def _embed_query(client: VaultClient, query: str) -> list[float]:
    """Embed the query inside an EMBEDDING span. The query TEXT is recorded
    (truncated); the resulting VECTOR is not — 1536 floats per call is noise in
    a trace, so only its dimensionality is kept."""
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("embed_query") as span:
        tel.set_kind(span, tel.EMBEDDING)
        span.set_attribute(tel.EMBEDDING_MODEL_NAME, client.embedding_model)
        tel.set_text(span, f"{tel.EMBEDDING_EMBEDDINGS}.0.{tel.EMBEDDING_TEXT}", query)
        vector = await client.embed(query)
        span.set_attribute("memory_vault.embedding.dimensions", len(vector))
        return vector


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


async def _fetch_all_parents(client: VaultClient, results: list[dict],
                             tracer) -> list[dict]:
    """Fetch each result's parent content from PIPELINE_DB and shape the output
    rows. Wrapped in its own span because this is N sequential CouchDB round
    trips — the span makes that cost visible rather than hiding it inside the
    parent's total."""
    with tracer.start_as_current_span("fetch_parents") as span:
        tel.set_kind(span, tel.CHAIN)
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
        span.set_attribute("memory_vault.parents_fetched", len(output))
        span.set_attribute("memory_vault.returned_chars",
                           sum(len(o["content"] or "") for o in output))
        return output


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
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("search_notes") as span:
        tel.set_kind(span, tel.CHAIN)
        tel.set_text(span, tel.INPUT_VALUE, query)
        tel.set_metadata(span, **_scope_metadata(
            vault, root, category, include_archive,
            ctime_from, ctime_to, mtime_from, mtime_to))

        vector = await _embed_query(client, query)

        with tracer.start_as_current_span("retrieve") as retrieve_span:
            tel.set_kind(retrieve_span, tel.RETRIEVER)
            results = await _search_unique_parents(
                client, vector, target=_INITIAL_COUNT, vault=vault,
                root=root, category=category, include_archive=include_archive,
                ctime_from=ctime_from, ctime_to=ctime_to,
                mtime_from=mtime_from, mtime_to=mtime_to,
            )
        results = results[:_INITIAL_COUNT]

        output = await _fetch_all_parents(client, results, tracer)
        tel.set_documents(span, output)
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
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("search_notes_more") as span:
        tel.set_kind(span, tel.CHAIN)
        tel.set_text(span, tel.INPUT_VALUE, query)
        tel.set_metadata(span, **_scope_metadata(
            vault, root, category, include_archive,
            ctime_from, ctime_to, mtime_from, mtime_to))

        vector = await _embed_query(client, query)
        total_target = _INITIAL_COUNT + _MORE_COUNT

        with tracer.start_as_current_span("retrieve") as retrieve_span:
            tel.set_kind(retrieve_span, tel.RETRIEVER)
            results = await _search_unique_parents(
                client, vector, target=total_target, vault=vault,
                root=root, category=category, include_archive=include_archive,
                ctime_from=ctime_from, ctime_to=ctime_to,
                mtime_from=mtime_from, mtime_to=mtime_to,
            )
        next_results = results[_INITIAL_COUNT:total_target]

        if not next_results:
            # A real "no more results" state, not an error — record it as such
            # so an empty page is distinguishable from a failed one.
            tel.set_documents(span, [])
            span.set_attribute("memory_vault.exhausted", True)
            return []

        output = await _fetch_all_parents(client, next_results, tracer)
        tel.set_documents(span, output)
        return output
