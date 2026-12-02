import logging
import traceback
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from vault import VaultFetcher

logger = logging.getLogger("memory-vault-mcp")


def register_note_tools(mcp: FastMCP, vault: VaultFetcher) -> None:

    @mcp.tool()
    async def get_note(doc_id: str) -> dict[str, Any]:
        """Fetch the full SANITIZED text of a specific note by its doc_id.

        Reads exclusively from the processed pipeline archive — never the
        raw vault. Use this when you have a specific doc_id from
        search_notes results, or when the user asks about a named note.

        A note is NOT available here until it has been through the
        nightly sanitize + embed run. This includes notes you JUST wrote
        via update_project_note or save_chat_history earlier in this
        same conversation — they won't show up here until after tonight's
        run. This is expected, not a bug: it guarantees PII is always
        redacted before reaching you.

        Args:
            doc_id: Path-style identifier from search_notes or
                    list_notes_by_metadata results, e.g.
                    "daily/2026/06/13/a.md" or "briefs/memory-vault.md"

        Returns:
            Dict with doc_id, vault, path, ctime, mtime, sanitized_at,
            content. sanitized_at shows when this content was last
            processed — use it to judge if it might be behind a more
            recent edit. Returns an error field if the note has not been
            sanitized yet (available after tonight's pipeline run).
        """
        try:
            logger.info({"message": "get_note", "doc_id": doc_id})
            return await vault.get_note(doc_id=doc_id)
        except Exception as e:
            error_msg = f"Error fetching note '{doc_id}': {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)

    @mcp.tool()
    async def list_notes_by_metadata(
        vault_filter: str,
        path_prefix: Optional[str] = None,
        limit: Optional[int] = 50,
    ) -> list[dict]:
        """Browse vault structure by folder path without semantic search.

        vault_filter is required to prevent returning too many notes at once.
        Use this for structural discovery before deciding whether to search
        semantically — e.g. "what project notes exist?" or "list June daily notes".

        Path prefix matching is case-insensitive and works with Obsidian-style
        folder names (e.g. "Daily/2026/06" or "Projects/").

        Reads exclusively from the processed pipeline archive, same as
        get_note — a note created or edited today will not appear here
        until after tonight's nightly pipeline run.

        Args:
            vault_filter: Required. The vault to browse: "my-vault" for daily
                          notes, journals, projects, and tasks; "llm-memory"
                          for briefs and saved conversations.
            path_prefix:  Optional folder path prefix to narrow results.
                          Examples: "Daily/2026/06", "Projects/",
                          "Tasks/", "Briefs/", "Conversations/2026/06"
            limit:        Max notes to return (default 50, max 200).

        Returns:
            List of dicts: doc_id, vault, title, ctime, mtime, total_parents.
        """
        try:
            # limit=None means "not specified" -> use default 50.
            # limit=0 is a real, explicit value (caller wants zero
            # results) and must NOT be coerced to 50 by `limit or 50`,
            # since 0 is falsy in Python and would otherwise silently
            # become the default.
            if limit is None:
                limit = 50
            limit = min(max(limit, 0), 200)
            logger.info({
                "message": "list_notes_by_metadata",
                "vault": vault_filter,
                "path_prefix": path_prefix,
                "limit": limit,
            })
            return await vault.list_notes_by_metadata(
                vault=vault_filter,
                path_prefix=path_prefix,
                limit=limit,
            )
        except Exception as e:
            error_msg = f"Error listing notes: {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)

    @mcp.tool()
    async def update_project_note(
        doc_id: str,
        content: str,
    ) -> dict[str, Any]:
        """Update an existing brief in llm-memory/Briefs/.

        Use this to append new context, update status, or record decisions
        for an ongoing topic. Only writes to Briefs/ in llm-memory —
        any other path is rejected. (Briefs/ holds the assistant's distilled
        synthesis; raw transcripts live in my-vault/Projects/, which this tool
        does NOT write to.) The nightly pipeline will re-sanitize and re-embed
        the updated note automatically — the sanitized version is NOT
        available via get_note until after that run completes.

        Typical workflow:
          1. list_notes_by_metadata(vault_filter="llm-memory", path_prefix="Briefs/")
          2. get_note(doc_id) to read the current content — do this ONCE,
             before your first edit in this conversation
          3. Compose the updated content (append new section or revise existing)
          4. update_project_note(doc_id, updated_content)

        If you call update_project_note AGAIN for the same note later in
        this same conversation, do NOT call get_note again first — it will
        not show your own most recent write yet (it only reflects content
        through the last completed nightly run). Track what you already
        wrote yourself and build on that directly instead.

        The entire note content is replaced — include the existing content
        you want to keep, not just the new additions.

        Args:
            doc_id:  Must start with "Briefs/", e.g. "Briefs/memory-vault.md"
            content: Full updated note content in markdown.

        Returns:
            Dict with doc_id, vault, and status.
        """
        try:
            logger.info({"message": "update_project_note", "doc_id": doc_id})
            return await vault.update_project_note(doc_id=doc_id, content=content)
        except Exception as e:
            error_msg = f"Error updating project note '{doc_id}': {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)
