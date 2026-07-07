"""
text_split.py — shared recursive text splitter for the memory-vault pipeline.

Both the PARENT split (sanitize.py, ~4000/600/2000) and the CHILD split
(embed.py, ~800/120/400) use this exact logic, so the two can never drift.
The split is three stages, deliberately separated so each is exact:

  1. split_raw       — cut text into a CONTIGUOUS, LOSSLESS partition of raw
                       pieces, recording the separator dropped at each boundary.
                       No overlap yet; no raw piece exceeds max_size.
  2. apply_overlap   — prepend each piece's overlap ONCE (the previous piece's
                       tail), recording the exact overlap_prefix_len. max_size is
                       a SOFT target here — overlap is ALWAYS added (never dropped
                       to stay under max_size), so overlap is guaranteed at every
                       internal boundary.
  3. enforce_minimum — merge pieces under min_size, carrying overlap_prefix_len
                       via inherit-the-left-most, stripping by tracked length,
                       and joining with NO injected separator.

Parents STORE overlap_prefix_len so get_note can strip it and reassemble a note
byte-for-byte (reconstruct() is the exact inverse; sanitize.py uses it as a
write-time exactness gate). Children DISCARD the length — they are embedded-only
and never reassembled, so overlap exists purely to carry neighbour context into
each child's vector for retrieval recall.
"""

# Recursive separators, tried in priority order: paragraph, line, sentence,
# word, then a raw character cut as the last resort.
SEPARATORS = ["\n\n", "\n", ". ", " ", ""]


def split_raw(text, max_size, separators):
    """Cut `text` into a contiguous, lossless partition of raw pieces (no
    overlap). Returns a list of [content, sep_before], where sep_before is the
    separator(s) dropped between this piece and the previous one (None for the
    first). Invariant:

        text == pieces[0][0] + Σ(pieces[i][1] + pieces[i][0])   for i >= 1

    i.e. concatenating the pieces with their recorded separators reproduces the
    input byte-for-byte. Greedy: accumulate whole separator-delimited segments
    until the next would exceed max_size, then start a new piece; an oversized
    single segment recurses to the next-lower-priority separator, and a run with
    no separators at all is hard-cut on character count (sep_before "").

    Guarantees NO empty-content piece (see _fold_empty): a piece that came out
    empty — from a leading/consecutive separator producing an empty segment
    ahead of an oversized one — is folded away, its separators carried onto the
    neighbour. That matters because the piece AFTER an empty one would otherwise
    get a zero-length overlap in apply_overlap (dropping the overlap). NEVER
    drops a whitespace-only segment mid-text — every character survives. A text
    that is ENTIRELY whitespace is handled one level up (in
    split_text_with_overlap, which returns zero pieces for it)."""
    return _fold_empty(_split_raw(text, max_size, separators))


def _split_raw(text, max_size, separators):
    """Recursive core of split_raw. May emit empty-content pieces at boundaries
    with consecutive/leading separators; split_raw() folds them away."""
    if text == "":
        return []
    if len(text) <= max_size:
        return [[text, None]]
    for si, sep in enumerate(separators):
        if sep == "":
            # No separator anywhere in an oversized run (long token / base64 /
            # hex): hard-cut on character count. Nothing is dropped between
            # hard-cut pieces, so their sep_before is the empty string.
            pieces, start = [], 0
            while start < len(text):
                pieces.append([text[start:start + max_size],
                               None if start == 0 else ""])
                start += max_size
            return pieces
        if sep not in text:
            continue
        segments = text.split(sep)
        pieces, current, cur_sep, started = [], "", None, False
        for seg in segments:
            if len(seg) > max_size:
                # An oversized single segment (first or not) must recurse to the
                # next-lower separator — never be kept whole, or a raw piece
                # could exceed max_size. Flush any buffered piece first; the
                # recursed block's first piece inherits the boundary before it
                # (None if this is the very first segment of the text, else sep).
                boundary = cur_sep if not started else sep
                if started:
                    pieces.append([current, cur_sep])
                sub = _split_raw(seg, max_size, separators[si + 1:])
                if sub:
                    sub[0][1] = boundary
                    pieces.extend(sub[:-1])
                    current, cur_sep, started = sub[-1][0], sub[-1][1], True
                else:
                    current, cur_sep, started = seg, boundary, True
            elif not started:
                # First segment of this piece — cur_sep already holds the correct
                # boundary (None for the very first piece of the text).
                current, started = seg, True
            else:
                candidate = current + sep + seg
                if len(candidate) <= max_size:
                    current = candidate
                else:
                    pieces.append([current, cur_sep])
                    current, cur_sep = seg, sep
        if started:
            pieces.append([current, cur_sep])
        return pieces
    return [[text, None]]


def _fold_empty(pieces):
    """Remove empty-content pieces while preserving the lossless invariant. An
    empty piece contributes only its separator(s); fold those onto the NEXT real
    piece's sep_before (or, for empties before the very first real piece / after
    the last, onto that piece's content, since the first piece has sep_before
    None). No-op on the common case where no piece is empty."""
    if not any(content == "" for content, _ in pieces):
        return pieces
    result, pending = [], ""
    for content, sep_before in pieces:
        s = sep_before if sep_before is not None else ""
        if content == "":
            pending += s
            continue
        if not result:
            # First real piece keeps sep_before None; carried separators + this
            # piece's own separator become leading content.
            result.append([pending + s + content, None])
        else:
            result.append([content, pending + s])
        pending = ""
    if pending and result:          # trailing empty pieces: keep their separators
        result[-1][0] = result[-1][0] + pending
    elif pending and not result:
        # Every piece was empty (a pure-separator input — only reachable when
        # split_raw is called directly, e.g. in tests; split_text_with_overlap
        # drops whitespace-only text before this). Keep the separators as one
        # piece so nothing is lost.
        result.append([pending, None])
    return result


def apply_overlap(raw, overlap):
    """Prepend the overlap ONCE, on top of split_raw's lossless partition. Each
    non-first piece gets the last `overlap` chars of the PREVIOUS piece's
    content, then that piece's recorded separator, then its own content. Returns
    a list of (content, overlap_prefix_len) where overlap_prefix_len is the exact
    count of leading chars duplicated from the previous piece's tail (0 for the
    first piece; < overlap when the previous piece is shorter than overlap).

    max_size is a SOFT target: the overlap is ALWAYS prepended even if it pushes
    the piece past max_size (the only hard bound is the embedding input, far
    above this). This is the key difference from a naive splitter that drops the
    overlap to stay under the size limit — dropping it loses context at exactly
    the dense boundaries where it matters most."""
    if not raw:
        return []
    pieces = [(raw[0][0], 0)]
    for i in range(1, len(raw)):
        prev_content = raw[i - 1][0]
        sep_before = raw[i][1] or ""
        # overlap == 0 must mean NO prefix. Do NOT write prev_content[-overlap:]
        # here: prev[-0:] is prev[0:] == the WHOLE previous piece, not "". For
        # overlap > 0, slicing already clamps to the whole string when the
        # previous piece is shorter than overlap (that's the "< overlap" case).
        prefix = prev_content[-overlap:] if overlap > 0 else ""
        content = prefix + sep_before + raw[i][0]
        pieces.append((content, len(prefix)))
    return pieces


def enforce_minimum(pieces, min_size):
    """Merge any piece whose content is under min_size into a neighbour so no
    tiny orphan pieces remain. Operates on (content, overlap_prefix_len) pairs
    from apply_overlap. Two rules keep reassembly byte-perfect across a merge:

      1. The merged piece INHERITS the LEFT-most participant's overlap_prefix_len.
         Every merge preserves the earlier chunk's head, and the other chunk's
         leading overlap is exactly what gets removed — so keep one length and
         drop the other. (Never ADD the two: that would over-strip real content.)
      2. The right participant's overlap is stripped by its OWN tracked length,
         and the two are joined with NO inserted separator — the right piece's
         content already begins with the real boundary separator (put there by
         apply_overlap), so injecting one would duplicate it.

    Scans every position and repeats until no piece is under min_size (a merge
    can create a new under-min neighbour). A merged piece may exceed max_size — by
    design. A lone piece under min_size is returned as-is (no partner to merge)."""
    if len(pieces) <= 1:
        return list(pieces)
    work = [list(p) for p in pieces]
    changed = True
    while changed:
        changed = False
        for i in range(len(work)):
            if len(work[i][0]) < min_size and len(work) > 1:
                if i == 0:
                    left_i, right_i = 0, 1
                elif i == len(work) - 1:
                    left_i, right_i = i - 1, i
                else:
                    left_i, right_i = (i - 1, i) \
                        if len(work[i - 1][0]) <= len(work[i + 1][0]) \
                        else (i, i + 1)
                left_content, left_ol = work[left_i]
                right_content, right_ol = work[right_i]
                merged = [left_content + right_content[right_ol:], left_ol]
                work = work[:left_i] + [merged] + work[right_i + 1:]
                changed = True
                break
    return [tuple(p) for p in work]


def split_text_with_overlap(text, max_size, overlap, min_size, separators=SEPARATORS):
    """Full split pipeline (split_raw → apply_overlap → enforce_minimum), shared
    by parent and child chunking. Returns a list of (content, overlap_prefix_len).
    Empty or whitespace-only text yields ZERO pieces (nothing to embed);
    whitespace INSIDE content is never dropped."""
    if not text or not text.strip():
        return []
    raw = split_raw(text, max_size, separators)
    pieces = apply_overlap(raw, overlap)
    return enforce_minimum(pieces, min_size)


def reconstruct(pieces):
    """Exact inverse of split_text_with_overlap: strip each piece's
    overlap_prefix_len and concatenate to reproduce the original text
    byte-for-byte. Used by sanitize.py's get_note reassembly and its write-time
    exactness gate. The `0 < ol <= len` guard makes a missing/corrupt length a
    safe no-op (no strip) rather than a data-eating slice."""
    if not pieces:
        return ""
    out = [pieces[0][0]]
    for content, ol in pieces[1:]:
        out.append(content[ol:] if isinstance(ol, int) and 0 < ol <= len(content) else content)
    return "".join(out)
