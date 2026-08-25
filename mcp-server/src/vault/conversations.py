import datetime
import logging
import re
import httpx
import telemetry as tel
from .client import VaultClient
from .chunking import make_chunk_id, split_chunks, chunks_to_tombstone
logger = logging.getLogger("memory-vault-mcp.conversations")
def _slugify(name: str) -> str:
    name = name.strip().lower()
    name = re.sub(r"[^\w\s-]", "", name)
    name = re.sub(r"[\s_-]+", "-", name)
    return name[:80]
async def save_chat_history(
    client: VaultClient,
    content: str,
    conversation_name: str | None = None,
) -> dict:
    tracer = tel.get_tracer()
    with tracer.start_as_current_span("save_chat_history") as span:
        tel.set_kind(span, tel.TOOL)
        tel.set_metadata(span, conversation_name=conversation_name)
        # WRITE PATH — same reasoning as update_project_note: pre-sanitize, but
        # already written verbatim into the raw llm-memory vault regardless.
        tel.set_text(span, tel.INPUT_VALUE, content)
        result = await _save_chat_history_inner(client, content, conversation_name)
        if "error" in result:
            tel.record_error(span, result["error"])
            span.set_attribute("memory_vault.locked", bool(result.get("locked")))
        else:
            tel.set_metadata(span, doc_id=result.get("doc_id"), path=result.get("path"))
            span.set_attribute("memory_vault.chunks", result.get("chunks", 0))
            span.set_attribute("memory_vault.content_bytes",
                               len(content.encode("utf-8")))
        return result


async def _save_chat_history_inner(
    client: VaultClient,
    content: str,
    conversation_name: str | None = None,
) -> dict:
    """Body of save_chat_history (unchanged logic)."""
    # Date always comes from the server clock — never from the caller.
    # This ensures consistent, reliable folder placement regardless of
    # what date the caller thinks it is.
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    year  = now_dt.strftime("%Y")
    month = now_dt.strftime("%m")
    day   = now_dt.strftime("%d")
    slug   = _slugify(conversation_name) if conversation_name else now_dt.strftime("%Y-%m-%d-%H%M%S")
    # Guard against empty slug from punctuation-only conversation_name
    if not slug:
        slug = now_dt.strftime("%Y-%m-%d-%H%M%S")
    path   = f"Conversations/{year}/{month}/{day}/{slug}.md"
    doc_id = path.lower()  # LiveSync requires lowercase _id on case-insensitive filesystems
    db     = client.vault_llm
    # L5g: refuse to write while LiveSync has the DB locked (rebuild/fetch in
    # progress) — writing underneath that risks a split-brain. Reads are NOT
    # gated. A missing/clear lock flag lets the write proceed normally.
    if await client.is_locked(db):
        return {"error": "LiveSync is locked (rebuild/fetch in progress) — refusing "
                         "to write to avoid a split-brain. Try again once it completes.",
                "locked": True}
    now_ms = int(now_dt.timestamp() * 1000)
    existing_rev = None
    existing_children = []
    existing_ctime = None  # preserve ctime from existing doc on update
    try:
        existing = await client.couch_get(db, doc_id, vault=True)
        existing_rev = existing.get("_rev")
        existing_children = existing.get("children", [])
        existing_ctime = existing.get("ctime")  # preserve original creation time
    except Exception:
        pass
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
    # Only the chunks that fell out of this note are candidates for deletion;
    # skip the (potentially large) referenced-set scan when there are none.
    if [cid for cid in existing_children if cid not in new_chunk_ids]:
        # Reference-count before deleting: a content-addressed chunk can be
        # shared by other notes. chunks_to_tombstone returns only true orphans
        # (in old children, not in new, not referenced elsewhere). Delete via a
        # native CouchDB _deleted tombstone (not the LiveSync file-level
        # `deleted` field, which is for note docs, not chunks).
        referenced = await client.referenced_chunk_ids(db, exclude_doc_id=doc_id)
        for stale_id in chunks_to_tombstone(existing_children, new_chunk_ids, referenced):
            try:
                stale_doc = await client.couch_get(db, stale_id, vault=True)
                stale_doc["_deleted"] = True
                await client.couch_put(db, stale_id, stale_doc)
            except httpx.HTTPStatusError as e:
                # 404 = already gone (benign). Anything else is a real failure
                # that would otherwise silently leave orphan chunks behind. (#8)
                if e.response.status_code == 404:
                    logger.debug("Stale chunk %s already gone (404) — skipping", stale_id)
                else:
                    logger.warning("Failed to tombstone stale chunk %s: HTTP %s",
                                   stale_id, e.response.status_code)
            except Exception as e:
                logger.warning("Failed to tombstone stale chunk %s: %s", stale_id, e)
    meta_doc = {
        "_id":      doc_id,       # lowercase — LiveSync normalizes _id to lowercase
        "path":     path,          # original case — Obsidian uses this for the actual filename
        "type":     "plain",
        "children": new_chunk_ids,
        "ctime":    existing_ctime if existing_ctime is not None else now_ms,  # preserve on update
        "mtime":    now_ms,
        "size":     len(content.encode("utf-8")),
        "eden":     {},
    }
    if existing_rev:
        meta_doc["_rev"] = existing_rev
    result = await client.couch_put(db, doc_id, meta_doc)
    if not result.get("ok"):
        return {"error": "Failed to write metadata doc.", "detail": str(result)}
    return {
        "doc_id":  doc_id,
        "path":    path,
        "vault":   client.vault_llm,
        "chunks":  len(new_chunk_ids),
        "status":  "saved — nightly pipeline will sanitize and embed this note",
    }
