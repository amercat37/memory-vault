"""
chunking.py — shared LiveSync chunking + reference-counted GC helpers.

Both write paths (save_chat_history in conversations.py and
update_project_note in notes.py) split note content into content-addressed
leaf chunks and reference-count them before deleting. These helpers were
previously copy-pasted into both files; keeping them here means the hashing,
splitting, and — most importantly — the "never delete a shared chunk" GC
decision can never drift between the two paths, and the GC decision can be
unit-tested in isolation with no I/O.
"""

import xxhash

# ~100KB, matching LiveSync's own chunk granularity.
CHUNK_SIZE = 102400


def make_chunk_id(content: str) -> str:
    """Content-addressed chunk id: xxh64 of the UTF-8 bytes, base36-encoded,
    zero-padded to a fixed 13-char width, prefixed "h:". Identical content
    always yields the same id, which is what lets two notes share a chunk
    (and what reference-counted GC depends on)."""
    h = xxhash.xxh64(content.encode()).intdigest()
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while h:
        h, r = divmod(h, 36)
        result = chars[r] + result
    return f"h:{result.zfill(13)[:13]}"


def split_chunks(content: str) -> list[str]:
    """Split content into <=CHUNK_SIZE-byte pieces, never cutting a UTF-8
    character in half (continuation bytes are 0x80-0xBF; walk back to a
    boundary). Always returns at least [""] so an empty note still produces
    one leaf."""
    encoded = content.encode("utf-8")
    chunks = []
    start = 0
    while start < len(encoded):
        end = start + CHUNK_SIZE
        if end >= len(encoded):
            # Last chunk — take everything remaining
            chunks.append(encoded[start:].decode("utf-8"))
            break
        # Walk back to a safe UTF-8 boundary — continuation bytes are 0x80-0xBF
        while end > start and (encoded[end] & 0xC0) == 0x80:
            end -= 1
        chunks.append(encoded[start:end].decode("utf-8"))
        start = end
    return chunks or [""]


def chunks_to_tombstone(existing_children, new_chunk_ids, referenced) -> list[str]:
    """The reference-counted GC decision, isolated as a pure function so it
    can be exhaustively tested.

    Returns the chunk ids that are safe to delete: those that were in the
    note's OLD children, are NOT in its NEW children, and are NOT referenced
    by any other note (the `referenced` set, from
    VaultClient.referenced_chunk_ids). A chunk still shared by another note
    is never returned — deleting it would corrupt that other note.

    Order of `existing_children` is preserved in the output. Duplicates in
    `existing_children` are de-duplicated so a chunk is never returned twice.
    """
    new = set(new_chunk_ids)
    ref = set(referenced)
    out: list[str] = []
    seen: set[str] = set()
    for cid in existing_children:
        if cid in new or cid in ref or cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
    return out
