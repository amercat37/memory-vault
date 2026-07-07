import base64
import datetime
import logging
import os

import httpx

from secret_reader import read_secret

logger = logging.getLogger("memory-vault-mcp.client")

# The ONE reserved excluded token (path segment 1, lowercased). MUST match
# embed.py's ARCHIVED_ROOT — the embed step writes root=this for archived
# notes; the search step hides them unless explicitly opted in.
ARCHIVED_ROOT = "archived"


def build_search_filter(
    vault: str | None = None,
    root: str | None = None,
    category: str | None = None,
    include_archive: bool = False,
    ctime_from: str | None = None,
    ctime_to: str | None = None,
    mtime_from: str | None = None,
    mtime_to: str | None = None,
) -> dict | None:
    """
    Build the Qdrant filter body (pure function — no I/O, so it's unit-tested
    directly). Returns the dict to put under body["filter"], or None when no
    conditions apply.

    Scoping model — three independent dials (vault / root / category) plus the
    archived blocklist:

      * Default (no root, include_archive=False):  CURRENT ONLY.
        Injects `must_not root == "archived"` server-side, so archived notes
        are hidden even if the caller forgets — the safe failure mode. Points
        that predate the facet migration have no `root` field and are NOT
        "archived", so they stay visible (the migration never goes dark).
      * include_archive=True (no explicit root):   BOTH current + archived.
        No root condition at all.
      * root="archived":                           ARCHIVED ONLY.
        An explicit positive `must root == "archived"`. (Any explicit root
        suppresses the blocklist, since naming a root already scopes the search.)

    All conditions combine with AND (Qdrant `must`); the blocklist is the lone
    `must_not`. root/category are lowercased to match the case-normalized facets
    written by embed.derive_facets (doc_id is path.lower()).
    """
    must: list[dict] = []
    must_not: list[dict] = []

    if vault:
        must.append({"key": "vault", "match": {"value": vault}})

    if root:
        must.append({"key": "root", "match": {"value": root.lower()}})
    elif not include_archive:
        # Blocklist default: hide archived unless explicitly opted in. Cannot
        # leak — it does not depend on the caller remembering to exclude.
        must_not.append({"key": "root", "match": {"value": ARCHIVED_ROOT}})

    if category:
        must.append({"key": "category", "match": {"value": category.lower()}})

    if ctime_from or ctime_to:
        ctime_range: dict = {}
        if ctime_from:
            ctime_range["gte"] = ctime_from
        if ctime_to:
            ctime_range["lte"] = ctime_to
        must.append({"key": "ctime", "range": ctime_range})

    if mtime_from or mtime_to:
        mtime_range: dict = {}
        if mtime_from:
            mtime_range["gte"] = mtime_from
        if mtime_to:
            mtime_range["lte"] = mtime_to
        must.append({"key": "mtime", "range": mtime_range})

    flt: dict = {}
    if must:
        flt["must"] = must
    if must_not:
        flt["must_not"] = must_not
    return flt or None


def _validate_qdrant_datetime(value: str, param_name: str) -> None:
    """
    Raise ValueError with a clear, actionable message if `value` is not
    exactly "YYYY-MM-DDTHH:MM:SSZ".

    Checked BEFORE sending to Qdrant, since Qdrant's own rejection of an
    invalid datetime filter value is a low-level, confusing error
    ("Format error in JSON body: data did not match any variant of
    untagged enum Condition at line 1 column 96") that gives no signal
    the problem is specifically a malformed date — not useful for an LLM
    (or a person reading the error) to act on. This also catches the
    realistic failure mode where an LLM ignores its instructions and
    passes a phrase like "last week" literally, or a bare date without
    the required time component, rather than computing the exact
    RFC3339 string it was told to.
    """
    if not isinstance(value, str):
        raise ValueError(f"{param_name} must be a string, got {type(value).__name__}.")
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError(
            f'{param_name}={value!r} is not a valid date. Expected exact '
            f'format YYYY-MM-DDTHH:MM:SSZ (e.g. "2026-06-15T00:00:00Z"), '
            f'not a phrase like "last week" or a bare date without the '
            f'time component.'
        )


class VaultClient:
    """
    Base HTTP clients for all three backends: Qdrant, CouchDB, and embedding.

    Reads EMBEDDING_PROVIDER from .env and routes embed calls to Ollama or
    OpenAI accordingly — same logic as embed.py, so search_notes always uses
    the same model that built the Qdrant index.
    """

    def __init__(self):
        # Qdrant
        self.qdrant_url = os.environ["QDRANT_URL"]
        self.qdrant_collection = os.environ["QDRANT_COLLECTION"]

        # CouchDB base URL (same for all connections)
        couchdb_base = os.environ["COUCHDB_BASE"]
        self._couchdb_base = couchdb_base

        # MCP user — the ONLY CouchDB identity the server holds.
        # Reads pipeline-state (search_notes, get_note, list_notes_by_metadata)
        # and writes llm-memory (save_chat_history, update_project_note).
        # Deliberately has NO access to my-vault or private-vault, so a
        # compromised MCP server can never reach the raw, unsanitized vaults
        # — for reads OR writes.
        mcp_user = os.environ["MCP_USER"]
        mcp_password = read_secret("MCP_PASSWORD")
        mcp_creds = base64.b64encode(
            f"{mcp_user}:{mcp_password}".encode()
        ).decode()
        self._couch_headers = {
            "Authorization": f"Basic {mcp_creds}",
            "Content-Type": "application/json",
        }
        # Same MCP identity; retained so the vault=True call sites still work.
        self._couch_vault_headers = self._couch_headers

        # Vault names
        self.vault_my = os.environ["VAULT_MY"]
        self.vault_llm = os.environ["VAULT_LLM"]
        self.pipeline_db = os.environ["PIPELINE_DB"]

        # Embedding provider — mirrors embed.py
        self.embedding_provider = os.getenv("EMBEDDING_PROVIDER", "ollama")
        self.embedding_model = os.getenv("EMBEDDING_MODEL", "nomic-embed-text")
        self.embedding_dimensions = int(os.getenv("EMBEDDING_DIMENSIONS", "768"))
        self.ollama_base = os.getenv("OLLAMA_BASE", "http://memory-vault-ollama:11434")
        self.openai_api_key = read_secret("OPENAI_API_KEY", default="")

        logger.info(
            "VaultClient initialized (provider=%s model=%s dims=%d qdrant=%s)",
            self.embedding_provider,
            self.embedding_model,
            self.embedding_dimensions,
            self.qdrant_url,
        )

    # ── Qdrant ────────────────────────────────────────────────────────────

    async def qdrant_search(
        self,
        vector: list[float],
        limit: int,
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
        Vector similarity search against the Qdrant collection.

        Scoping (see build_search_filter for the full model): by default the
        search is CURRENT ONLY — archived notes (root=="archived") are hidden
        server-side. Pass include_archive=True to include them, or root="archived"
        to search archived only. root/category are exact-match folder facets
        (segment 1 / segment 2 of the path).

        ctime_from/ctime_to/mtime_from/mtime_to are optional RFC3339
        datetime strings (e.g. "2026-06-14T00:00:00Z") for date-range
        filtering. These rely on the "ctime"/"mtime" payload fields being
        indexed as Qdrant's "datetime" field type (created by embed.py's
        ensure_datetime_payload_indexes()) — without that index, a range
        filter on these fields silently returns zero results rather than
        an error, so an unindexed collection would make date-filtered
        searches appear to find nothing, not fail loudly.

        All positive conditions (vault/root/category match + date ranges) are
        combined with AND semantics (Qdrant's "must" clause); the archived
        blocklist is the lone "must_not".
        """
        if ctime_from is not None:
            _validate_qdrant_datetime(ctime_from, "ctime_from")
        if ctime_to is not None:
            _validate_qdrant_datetime(ctime_to, "ctime_to")
        if mtime_from is not None:
            _validate_qdrant_datetime(mtime_from, "mtime_from")
        if mtime_to is not None:
            _validate_qdrant_datetime(mtime_to, "mtime_to")

        # Telemetry only — no behavior change. Since ctime/mtime are stored as
        # full timestamps, an upper bound at exactly midnight ("...T00:00:00Z")
        # excludes notes written later that same day. The prompt tells the model
        # to use the NEXT day's midnight for an inclusive end-day, so this log
        # is purely to surface whether a midnight upper bound is ever actually
        # arriving — i.e. whether the prompt guidance is being followed. If this
        # shows up in practice, the proper fix is date-typed params, not a
        # silent bump here (a midnight bound is also legitimate for exclusive
        # ranges, so it must not be rewritten).
        for _name, _val in (("ctime_to", ctime_to), ("mtime_to", mtime_to)):
            if _val and _val.endswith("T00:00:00Z"):
                logger.info(
                    "date-filter %s=%s is a midnight upper bound — excludes "
                    "same-day notes under full-timestamp storage; expected "
                    "next-day midnight for an inclusive end-day", _name, _val
                )

        body: dict = {"vector": vector, "limit": limit, "with_payload": True}

        search_filter = build_search_filter(
            vault=vault, root=root, category=category,
            include_archive=include_archive,
            ctime_from=ctime_from, ctime_to=ctime_to,
            mtime_from=mtime_from, mtime_to=mtime_to,
        )
        if search_filter is not None:
            body["filter"] = search_filter

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.qdrant_url}/collections/{self.qdrant_collection}/points/search",
                json=body,
                timeout=30,
            )
            resp.raise_for_status()
        return resp.json()["result"]

    # ── CouchDB ───────────────────────────────────────────────────────────

    async def couch_get(self, db: str, doc_id: str, vault: bool = False) -> dict:
        """
        Fetch a single CouchDB document by ID.

        All CouchDB access uses the MCP user. The vault flag is retained for
        call-site readability (True = llm-memory, False = pipeline-state); both
        authenticate as the same MCP identity.
        """
        from urllib.parse import quote
        encoded = quote(doc_id, safe="")
        headers = self._couch_vault_headers if vault else self._couch_headers
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self._couchdb_base}/{db}/{encoded}",
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
        return resp.json()

    async def couch_put(self, db: str, doc_id: str, doc: dict) -> dict:
        """
        Create or update a CouchDB document in a vault database (llm-memory).
        Always uses MCP user credentials — couch_put only ever writes to
        llm-memory (save_chat_history, update_project_note), never to
        pipeline-state (which is written by the pipeline, not the MCP server).
        """
        from urllib.parse import quote
        encoded = quote(doc_id, safe="")
        async with httpx.AsyncClient() as client:
            resp = await client.put(
                f"{self._couchdb_base}/{db}/{encoded}",
                headers=self._couch_vault_headers,
                json=doc,
                timeout=15,
            )
            resp.raise_for_status()
        return resp.json()

    # LiveSync writes its cluster state to this _local doc; `locked: true` is set
    # while it performs a "rebuild everything"/"fetch everything", during which
    # every client must stop writing or risk a split-brain. Doc id + field
    # confirmed against the live vault DBs. (L5g)
    LIVESYNC_MILESTONE_ID = "_local/obsydian_livesync_milestone"

    async def is_locked(self, db: str) -> bool:
        """True if LiveSync has locked `db` (milestone doc `locked: true`). A
        missing milestone doc (404) or absent flag means NOT locked, so writes
        proceed normally. Used to gate MCP WRITES only — reads are never gated,
        so search/get_note keep working during a LiveSync rebuild. (L5g)"""
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self._couchdb_base}/{db}/{self.LIVESYNC_MILESTONE_ID}",
                headers=self._couch_vault_headers,
                timeout=15,
            )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return bool(resp.json().get("locked", False))

    async def couch_find(self, db: str, selector: dict, limit: int = 1000, vault: bool = False) -> list[dict]:
        """
        Mango query against a CouchDB database.

        All CouchDB access uses the MCP user. The vault flag is retained for
        call-site readability (True = llm-memory, False = pipeline-state); both
        authenticate as the same MCP identity.
        """
        headers = self._couch_vault_headers if vault else self._couch_headers
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self._couchdb_base}/{db}/_find",
                headers=headers,
                json={"selector": selector, "limit": limit},
                timeout=15,
            )
            resp.raise_for_status()
        return resp.json().get("docs", [])

    async def couch_find_all(
        self,
        db: str,
        selector: dict,
        fields: list[str] | None = None,
        page_size: int = 2000,
        vault: bool = False,
    ) -> list[dict]:
        """
        Mango query that pages through ALL matching docs via CouchDB's
        `bookmark`, so a large result set is never silently truncated at a
        single fixed limit. CouchDB returns a bookmark with every _find
        response; passing it back fetches the next page. Stops at the first
        page shorter than page_size (the last one).
        """
        headers = self._couch_vault_headers if vault else self._couch_headers
        docs: list[dict] = []
        bookmark: str | None = None
        async with httpx.AsyncClient() as client:
            while True:
                body: dict = {"selector": selector, "limit": page_size}
                if fields is not None:
                    body["fields"] = fields
                if bookmark is not None:
                    body["bookmark"] = bookmark
                resp = await client.post(
                    f"{self._couchdb_base}/{db}/_find",
                    headers=headers,
                    json=body,
                    timeout=15,
                )
                resp.raise_for_status()
                data = resp.json()
                page = data.get("docs", [])
                docs.extend(page)
                bookmark = data.get("bookmark")
                if len(page) < page_size or not bookmark:
                    break
        return docs

    async def referenced_chunk_ids(self, db: str, exclude_doc_id: str) -> set[str]:
        """Set of chunk IDs referenced by the children[] of every note in `db`
        except `exclude_doc_id`. Used before deleting a content-addressed chunk
        so we never remove one another note still shares — mirrors LiveSync's
        own reference-counted GC (its allChunks() used-set logic).

        Uses a paginated _find returning ONLY each note's _id + children, rather
        than _all_docs?include_docs=true, which streamed every doc's full body
        (including every chunk's `data`) over the wire on every orphaning update
        — an unbounded transfer and a 30s-timeout risk as the vault grows. We
        only ever need the children[] arrays. (#7)

        L5a: the `{"children": {"$exists": True}}` selector is a deliberately
        unindexed full scan. We do NOT add a Mango index for it: this runs against
        llm-memory, a LiveSync-synced DB whose indexes we leave to LiveSync (a
        rogue index can interfere with its replication/compaction), and at
        single-user scale the scan is trivially cheap. It is also reached only on
        an orphaning write (a chunk fell out of a note), so it is not a hot path."""
        docs = await self.couch_find_all(
            db,
            {"children": {"$exists": True}},
            fields=["_id", "children"],
            vault=True,
        )
        referenced: set[str] = set()
        for doc in docs:
            if doc.get("_id") == exclude_doc_id:
                continue
            ch = doc.get("children")
            if isinstance(ch, list):
                referenced.update(ch)
        return referenced

    async def couch_get_chunks(self, db: str, children: list[str]) -> str | None:
        """
        Reassemble LiveSync chunk docs into full note text.
        Returns None if any chunk is missing (not yet synced).
        Returns "" for empty notes (no children).
        Mirrors sanitize.py's get_note_content pattern.
        """
        if not children:
            return ""
        parts = []
        for chunk_id in children:
            try:
                chunk = await self.couch_get(db, chunk_id, vault=True)
                parts.append(chunk.get("data", ""))
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    logger.warning("Chunk %s missing — note not fully synced", chunk_id)
                    return None
                raise
        return "".join(parts)

    # ── Embedding ─────────────────────────────────────────────────────────

    async def embed(self, text: str) -> list[float]:
        """
        Embed a text string using the configured provider.
        Routes to Ollama or OpenAI based on EMBEDDING_PROVIDER in .env.
        Mirrors embed.py's embed_text() routing exactly.
        """
        if self.embedding_provider == "openai":
            return await self._embed_openai(text)
        return await self._embed_ollama(text)

    async def _embed_ollama(self, text: str) -> list[float]:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.ollama_base}/api/embed",
                json={"model": self.embedding_model, "input": text},
                timeout=60,
            )
            resp.raise_for_status()
        vectors = resp.json().get("embeddings", [])
        if not vectors or not vectors[0]:
            raise ValueError(
                f"Ollama returned empty embedding for model {self.embedding_model}"
            )
        return vectors[0]

    async def _embed_openai(self, text: str) -> list[float]:
        if not self.openai_api_key:
            raise ValueError("OPENAI_API_KEY not set")
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://api.openai.com/v1/embeddings",
                json={"model": self.embedding_model, "input": text},
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.openai_api_key}",
                },
                timeout=30,
            )
            resp.raise_for_status()
        data = resp.json()["data"]
        if not data or not data[0]["embedding"]:
            raise ValueError(
                f"OpenAI returned empty embedding for model {self.embedding_model}"
            )
        return data[0]["embedding"]
