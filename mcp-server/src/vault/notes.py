import datetime
import logging

import httpx

import telemetry as tel

from .client import VaultClient
from .chunking import make_chunk_id, split_chunks, chunks_to_tombstone

logger = logging.getLogger("memory-vault-mcp.notes")


async def get_note(client: VaultClient, doc_id: str) -> dict:
    """
    Fetch the full SANITIZED text of a note by doc_id, from PIPELINE_DB —
    never from the raw vault (vault_my/vault_llm) directly.

    This is the only correct read path: pipeline-state holds sanitized
    parent chunks written by sanitize.py, and the raw vaults can contain
    PII that hasn't been through redaction yet. A note's raw vault
    content can be ahead of its pipeline-state content in two ways:
      1. A brand-new note hasn't been through a sanitize.py run yet —
         pipeline-state has NO parent chunks for it at all. By design,
         new notes are not available here until the next nightly
         sanitize + embed run — there is no "early" path.
      2. An EDITED note's vault content has changed since the last
         sanitize.py run — pipeline-state still has the OLDER sanitized
         version, which is safe to return (it went through redaction),
         just not the very latest edit.
    In both cases, this function returns only what is actually in
    pipeline-state. It never falls back to the raw vault — a fallback
    would defeat the entire purpose of this fix, since it would mean
    any newly-written or newly-edited note becomes briefly readable in
    raw, unsanitized form via this tool.

    This matters concretely for the documented update_project_note flow
    (list_notes_by_metadata -> get_note -> compose -> update_project_note),
    since update_project_note's own writes land in the raw vault and
    aren't reflected here until the next sanitize.py run. Calling
    get_note again on the SAME DAY as an earlier update_project_note
    call will return the content from BEFORE that earlier update, not
    after — there is no safe way to show the newer content without
    reading the raw vault, which would reopen the exact leak this fix
    closes. sanitized_at is included in the response specifically so
    the caller (and the person) can see how old the returned content is
    and decide whether to proceed, rather than silently treating it as
    current.

    Args:
        doc_id: The note's CouchDB document ID / path-style identifier,
                e.g. "daily/2026/06/13/a.md" or "briefs/memory-vault.md".

    Returns:
        doc_id, vault, path, ctime, mtime, sanitized_at, content (the
        concatenated, sanitized parent chunk content, in parent_index
        order). sanitized_at is when this content was last processed by
        sanitize.py — use it to judge whether the content might be
        behind a more recent edit that hasn't been sanitized yet.
        Returns an error field if no parent chunks exist for this doc_id
        yet (note not sanitized — available after tonight's pipeline run)
        or if parent chunks exist but are incomplete (a sign of a
        problem, not just "not yet processed").
    """
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("get_note") as span:
        tel.set_kind(span, tel.TOOL)
        tel.set_metadata(span, doc_id=doc_id)
        result = await _get_note_inner(client, doc_id)
        # get_note returns {"error": ...} on its expected failure paths (not
        # sanitized yet / malformed or incomplete parent set) rather than
        # raising. Inspecting the RESULT annotates every one of those paths in
        # one place, instead of touching each early return.
        if "error" in result:
            tel.record_error(span, result["error"])
        else:
            tel.set_text(span, tel.OUTPUT_VALUE, result.get("content"))
        return result


async def _get_note_inner(client: VaultClient, doc_id: str) -> dict:
    """Body of get_note (unchanged logic). Attributes for the surrounding span
    are set via the ambient current span, so no plumbing is threaded through."""
    selector: dict = {"type": "parent_chunk", "doc_id": doc_id}
    docs = await client.couch_find(client.pipeline_db, selector, limit=1000)
    logger.debug("get_note[%s]: fetched %d parent_chunk doc(s) from %s",
                 doc_id, len(docs), client.pipeline_db)

    if not docs:
        logger.info("get_note[%s]: no parent chunks in pipeline-state — not "
                    "sanitized yet (new/edited note, available after next run).",
                    doc_id)
        return {
            "error": (
                f"Note '{doc_id}' is not available yet — it has not been "
                f"sanitized by the nightly pipeline. If this note is brand "
                f"new or was just edited, it will become available after "
                f"tonight's pipeline run. This is expected behavior, not "
                f"an error — notes are never read from the raw vault, "
                f"since unsanitized content may contain PII."
            )
        }

    # Integrity guard: refuse to return a note assembled from a broken or
    # partial set of parent chunks. Every parent_chunk must carry an integer
    # parent_index, and together they must cover exactly 0..total_parents-1 with
    # no gaps or duplicates. (#14) Previously this used inconsistent defaults —
    # the sort defaulted a missing parent_index to 0 while the membership set
    # defaulted it to None — so a malformed doc produced a confusing/false
    # "missing index" report (and two docs both defaulting to 0 could collapse a
    # complete note into a false positive). Now malformed docs are flagged
    # explicitly and the diagnostics are accurate.
    indices: list[int] = []
    for d in docs:
        pi = d.get("parent_index")
        # bool is a subclass of int — exclude it explicitly.
        if not isinstance(pi, int) or isinstance(pi, bool):
            logger.warning("get_note[%s]: malformed parent chunk — parent_index=%r "
                           "is not an integer (%d docs fetched). Refusing to "
                           "reassemble.", doc_id, pi, len(docs))
            return {
                "error": (
                    f"Note '{doc_id}' has a malformed parent chunk in "
                    f"pipeline-state (parent_index={pi!r}, expected an integer). "
                    f"This indicates a problem with the last sanitize run — "
                    f"refusing to return misassembled content."
                )
            }
        indices.append(pi)

    total_parents = docs[0].get("total_parents", len(docs))
    expected = list(range(total_parents))
    if sorted(indices) != expected:
        problems = []
        missing = sorted(set(expected) - set(indices))
        duplicates = sorted({i for i in indices if indices.count(i) > 1})
        out_of_range = sorted(set(indices) - set(expected))
        if missing:
            problems.append(f"missing {missing}")
        if duplicates:
            problems.append(f"duplicate {duplicates}")
        if out_of_range:
            problems.append(f"out-of-range {out_of_range}")
        logger.warning("get_note[%s]: incomplete/inconsistent parent set "
                       "(parent_index %s; have %d of expected %d). Refusing to "
                       "return partial content.",
                       doc_id, "; ".join(problems), len(indices), total_parents)
        return {
            "error": (
                f"Note '{doc_id}' has incomplete or inconsistent parent chunks "
                f"in pipeline-state (parent_index {'; '.join(problems)}; expected "
                f"exactly {total_parents} parents 0..{total_parents - 1}). This "
                f"indicates a problem with the last sanitize run, not a timing "
                f"issue — refusing to return partial content rather than guessing."
            )
        }

    docs_sorted = sorted(docs, key=lambda d: d["parent_index"])
    # Reassemble the note by concatenating parents in order, stripping each
    # parent's recorded overlap prefix — the leading chars it duplicates from the
    # previous parent's tail (written by sanitize.py's apply_overlap as
    # `overlap_prefix_len`). Without this, every inter-parent boundary's overlap
    # (~600 chars at parent scale) would appear TWICE in the returned note.
    #
    # Exactness gate: only strip when overlap_prefix_len is a sane int in range
    # AND the leading bytes actually equal the previous parent's tail. A parent
    # written before this field existed (missing → 0), a backfill-pending parent,
    # or a corrupt value therefore degrades to "don't strip" — safe (at worst a
    # visible duplicate, exactly today's behavior) rather than eating real
    # content. For correctly-written parents the gate always holds, so
    # reassembly is byte-perfect.
    parts = [docs_sorted[0].get("content", "")]
    stripped  = 0   # boundaries where the recorded overlap was removed cleanly
    anomalies = 0   # boundaries with a real overlap length that could NOT be stripped
    legacy    = 0   # boundaries with absent/zero overlap (parents predating this fix)
    for prev, cur in zip(docs_sorted, docs_sorted[1:]):
        cur_content  = cur.get("content", "")
        prev_content = prev.get("content", "")
        ol = cur.get("overlap_prefix_len", 0)
        pi = cur.get("parent_index")
        valid_int = isinstance(ol, int) and not isinstance(ol, bool)
        if valid_int and 0 < ol <= len(cur_content):
            if cur_content[:ol] == prev_content[-ol:]:
                cur_content = cur_content[ol:]
                stripped += 1
            else:
                # In range but the leading bytes don't match the previous parent's
                # tail — a stale parent, a backfill gap, or a split regression.
                # Fail safe (don't strip) and flag it loudly for diagnosis.
                anomalies += 1
                logger.warning(
                    "get_note[%s]: overlap strip SKIPPED at parent_index=%s — "
                    "overlap_prefix_len=%d is in range but the leading %d chars do "
                    "not match the previous parent's tail (prev_len=%d, cur_len=%d). "
                    "Returned WITHOUT stripping (no data loss); this note likely "
                    "needs re-sanitize.",
                    doc_id, pi, ol, ol, len(prev_content), len(cur_content))
        elif valid_int and ol > len(cur_content):
            anomalies += 1
            logger.warning(
                "get_note[%s]: overlap_prefix_len=%d OUT OF RANGE at parent_index=%s "
                "(content is only %d chars) — ignoring, no strip.",
                doc_id, ol, pi, len(cur_content))
        elif "overlap_prefix_len" in cur and not valid_int:
            anomalies += 1
            logger.warning(
                "get_note[%s]: overlap_prefix_len=%r is not a valid integer at "
                "parent_index=%s — ignoring, no strip.", doc_id, ol, pi)
        else:
            legacy += 1   # field absent or 0 → legacy parent / first real boundary
        parts.append(cur_content)
    content = "".join(parts)
    first = docs_sorted[0]

    # Reassembly health, on the ambient get_note span: how many overlap
    # boundaries were stripped cleanly vs. could not be (an anomaly means the
    # returned note may contain duplicated seams and wants a re-sanitize).
    _span = tel.trace.get_current_span()
    _span.set_attribute("memory_vault.parents", len(docs_sorted))
    _span.set_attribute("memory_vault.overlap_stripped", stripped)
    _span.set_attribute("memory_vault.overlap_anomalies", anomalies)
    _span.set_attribute("memory_vault.overlap_legacy", legacy)

    if anomalies:
        logger.warning(
            "get_note[%s]: reassembled %d parent(s) → %d chars, but %d overlap "
            "boundary(ies) could NOT be stripped — returned note may contain "
            "duplicated seams. Re-sanitize this note to resolve.",
            doc_id, len(docs_sorted), len(content), anomalies)
    else:
        logger.info(
            "get_note[%s]: reassembled %d parent(s) → %d chars "
            "(overlap stripped on %d boundary(ies), %d legacy/none).",
            doc_id, len(docs_sorted), len(content), stripped, legacy)

    return {
        "doc_id":       doc_id,
        "vault":        first.get("vault", ""),
        "path":         first.get("path", doc_id),       # original Obsidian casing from sanitize.py
        "title":        first.get("title", doc_id), # human-readable title extracted by sanitize.py
        "ctime":        first.get("ctime", ""),
        "mtime":        first.get("mtime", ""),
        "sanitized_at": first.get("sanitized_at", ""),
        "content":      content,
    }


async def list_notes_by_metadata(
    client: VaultClient,
    vault: str,
    path_prefix: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """
    Browse vault structure by folder path without semantic search.

    vault is required — prevents accidentally returning hundreds of notes
    across all vaults and wasting tokens.

    path_prefix matches against the CouchDB `path` field (Obsidian-style,
    e.g. "Daily/2026/06") rather than doc_id (lowercase internal ID),
    so the LLM can use natural folder names as they appear in Obsidian.

    Returns one entry per note (deduped by doc_id), not per parent chunk.
    Same as get_note, this only sees notes that have been through
    sanitize.py — brand-new notes won't appear until after the next
    nightly run.

    Uses an expanding-query loop (same pattern as search.py's
    _search_unique_parents) rather than a single fixed-size fetch. A
    single-shot "limit * 10" fetch could under-return: if one note has
    enough parent chunks (e.g. 20+, from a very long note) to fill that
    entire fetch on its own, every other note gets starved out of the
    result before deduplication even has a chance to run. Expanding the
    query and re-deduping until either `limit` unique notes are found or
    a ceiling is hit avoids that failure mode the same way search.py
    already does for semantic search results.
    """
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("list_notes_by_metadata") as span:
        tel.set_kind(span, tel.TOOL)
        tel.set_metadata(span, vault=vault, path_prefix=path_prefix, limit=limit)
        results = await _list_notes_inner(client, vault, path_prefix, limit)
        span.set_attribute("memory_vault.result_count", len(results))
        return results


async def _list_notes_inner(
    client: VaultClient,
    vault: str,
    path_prefix: str | None,
    limit: int,
) -> list[dict]:
    """Body of list_notes_by_metadata (unchanged logic)."""
    if limit <= 0:
        # Explicit "return nothing" rather than letting limit=0 reach
        # CouchDB as an ambiguous query parameter (some Mango _find
        # implementations treat limit=0 as "no limit" rather than zero
        # results) or letting the loop below append one result before
        # its own limit check ever fires.
        return []

    selector: dict = {"type": "parent_chunk", "vault": vault}

    # Page through ALL parent_chunks for this vault via bookmark pagination
    # (couch_find_all), then dedup to unique notes. This replaces an
    # expanding-limit loop that capped at a fetch_ceiling (max(limit*50, 1000))
    # and could silently miss notes once the vault held more parent chunks than
    # the ceiling — the truncation #5 flagged. A note has many parent chunks, so
    # we still need to scan past `limit` rows to find `limit` distinct notes;
    # pagination makes that bounded by the vault size, not by a fixed ceiling.
    docs = await client.couch_find_all(client.pipeline_db, selector)
    tel.trace.get_current_span().set_attribute("memory_vault.parents_scanned", len(docs))

    seen: set[str] = set()
    results: list[dict] = []

    for doc in docs:
        if len(results) >= limit:
            break
        doc_id = doc.get("doc_id", "")
        if not doc_id or doc_id in seen:
            continue
        # Match path_prefix against the real `path` field (Obsidian casing,
        # e.g. "Daily/2026/06"), case-insensitively, so natural
        # folder names work. sanitize.py writes `path` on every parent_chunk;
        # for any doc written before that field existed, fall back to doc_id
        # (the lowercased path) — a case-insensitive prefix match on doc_id is
        # equivalent to one on the lowercased path. Previously this matched
        # `title`, a SHORT human title like "13B" (NOT a path), which caused
        # false positives (prefix "13B" matched a note titled "13B").
        note_path = doc.get("path", doc_id)
        if path_prefix:
            prefix_lower = path_prefix.lower()
            if not (note_path.lower().startswith(prefix_lower) or
                    doc_id.lower().startswith(prefix_lower)):
                continue
        seen.add(doc_id)
        results.append({
            "doc_id":        doc_id,
            "vault":         doc.get("vault", ""),
            "path":          note_path,
            "title":         doc.get("title", doc_id),
            "ctime":         doc.get("ctime", ""),
            "mtime":         doc.get("mtime", ""),
            "total_parents": doc.get("total_parents", 1),
        })

    return results


async def update_project_note(
    client: VaultClient,
    doc_id: str,
    content: str,
) -> dict:
    """
    Overwrite a brief in llm-memory/Briefs/ with new content.

    Scoped exclusively to llm-memory/Briefs/ — refuses to write anywhere
    else. Uses proper LiveSync chunk writes (same as save_chat_history).
    The nightly pipeline will re-sanitize and re-embed it automatically.

    doc_id must start with "Briefs/" (e.g. "Briefs/memory-vault.md").
    (Briefs/ is the assistant-maintained synthesis folder, renamed from the
    former Projects/. Raw project transcripts live in my-vault/Projects/,
    which this tool does NOT write to.)

    IMPORTANT — read-before-write staleness: get_note reads exclusively
    from pipeline-state (sanitized content), never from this raw vault
    write. If update_project_note is called more than once before the
    next sanitize.py run (e.g. twice in the same conversation, or twice
    in one day), a subsequent get_note call will NOT see the most recent
    write — it will still return whatever was sanitized as of the LAST
    completed sanitize.py run, which may be from BEFORE today's update.
    Composing "full updated content" by merging get_note's result with
    new changes can therefore silently discard an earlier same-day
    update_project_note call. This is intentional — get_note never
    reads the raw vault, since doing so would reopen the exact PII leak
    this design prevents — but it means within a single session, track
    what you've already written to a given project note yourself rather
    than relying on get_note to reflect your own most recent write.
    """
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("update_project_note") as span:
        tel.set_kind(span, tel.TOOL)
        tel.set_metadata(span, doc_id=doc_id)
        # WRITE PATH: content here is what the assistant just composed. It is
        # pre-sanitize, but it is also already written verbatim into the raw
        # llm-memory vault and synced to every device, so recording it
        # (truncated) adds no new class of exposure. See telemetry.py.
        tel.set_text(span, tel.INPUT_VALUE, content)
        result = await _update_project_note_inner(client, doc_id, content)
        if "error" in result:
            tel.record_error(span, result["error"])
            span.set_attribute("memory_vault.locked", bool(result.get("locked")))
        return result


async def _update_project_note_inner(
    client: VaultClient,
    doc_id: str,
    content: str,
) -> dict:
    """Body of update_project_note (unchanged logic)."""
    if not doc_id.startswith("Briefs/"):
        return {
            "error": f"update_project_note only writes to Briefs/ in llm-memory. "
                     f"Got: '{doc_id}'"
        }

    db = client.vault_llm
    # L5g: refuse to write while LiveSync has the DB locked (rebuild/fetch in
    # progress) — reads stay ungated. Missing/clear flag = proceed normally.
    if await client.is_locked(db):
        return {"error": "LiveSync is locked (rebuild/fetch in progress) — refusing "
                         "to write to avoid a split-brain. Try again once it completes.",
                "locked": True}
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    doc_id_lower = doc_id.lower()  # _id stored lowercase; lookups must use this

    # Fetch existing doc for _rev and old children
    existing_rev: str | None = None
    existing_children: list[str] = []
    existing: dict = {}
    try:
        existing = await client.couch_get(db, doc_id_lower, vault=True)
        existing_rev = existing.get("_rev")
        existing_children = existing.get("children", [])
        logger.info("Updating project note: %s", doc_id)
    except Exception:
        logger.info("Creating new project note: %s", doc_id)

    # Write chunk(s) — split at LiveSync's ~100KB granularity, same as
    # save_chat_history. A large project note must NOT become one oversized
    # leaf; both write paths now share split_chunks/make_chunk_id.
    raw_chunks = split_chunks(content)
    new_chunk_ids = []
    for chunk_content in raw_chunks:
        chunk_id = make_chunk_id(chunk_content)
        chunk_doc = {"_id": chunk_id, "data": chunk_content, "type": "leaf"}
        try:
            await client.couch_get(db, chunk_id, vault=True)
        except Exception:
            await client.couch_put(db, chunk_id, chunk_doc)
        new_chunk_ids.append(chunk_id)
    _span = tel.trace.get_current_span()
    _span.set_attribute("memory_vault.chunks", len(new_chunk_ids))
    _span.set_attribute("memory_vault.content_bytes", len(content.encode("utf-8")))

    # Reference-count before deleting stale chunks: a content-addressed chunk
    # may be shared by other notes. chunks_to_tombstone returns only true
    # orphans (in old children, not in new, not referenced elsewhere). Delete
    # via a native CouchDB _deleted tombstone (not the LiveSync file-level
    # `deleted` field). Skip the referenced-set scan when nothing fell out.
    if [c for c in existing_children if c not in new_chunk_ids]:
        referenced = await client.referenced_chunk_ids(db, exclude_doc_id=doc_id_lower)
        for stale_id in chunks_to_tombstone(existing_children, new_chunk_ids, referenced):
            try:
                stale = await client.couch_get(db, stale_id, vault=True)
                stale["_deleted"] = True
                await client.couch_put(db, stale_id, stale)
            except httpx.HTTPStatusError as e:
                # 404 = already gone (another writer tombstoned it / never synced)
                # — benign. Anything else (409 conflict, 5xx) is a real failure
                # that would otherwise silently accumulate orphan chunks. (#8)
                if e.response.status_code == 404:
                    logger.debug("Stale chunk %s already gone (404) — skipping", stale_id)
                else:
                    logger.warning("Failed to tombstone stale chunk %s: HTTP %s",
                                   stale_id, e.response.status_code)
            except Exception as e:
                logger.warning("Failed to tombstone stale chunk %s: %s", stale_id, e)

    # Write metadata doc
    path = doc_id  # original case — Obsidian uses this for the actual filename on disk
    meta: dict = {
        "_id":      doc_id_lower,    # LiveSync requires lowercase _id on case-insensitive filesystems
        "path":     path,             # original case — Obsidian uses this for the actual filename
        "type":     "plain",
        "children": new_chunk_ids,
        "ctime":    existing.get("ctime", now_ms) if existing_rev else now_ms,
        "mtime":    now_ms,
        "size":     len(content.encode("utf-8")),
        "eden":     {},
    }
    if existing_rev:
        meta["_rev"] = existing_rev

    result = await client.couch_put(db, doc_id_lower, meta)
    if not result.get("ok"):
        return {"error": "Failed to write project note.", "detail": str(result)}

    return {
        "doc_id": doc_id,
        "vault":  client.vault_llm,
        "status": (
            "updated — sanitized version available after tonight's "
            "pipeline run, not immediately"
        ),
    }
