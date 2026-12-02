import logging
import traceback
from typing import Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from vault import VaultFetcher

logger = logging.getLogger("memory-vault-mcp")


def register_search_tools(mcp: FastMCP, vault: VaultFetcher) -> None:
    """Register semantic search tools."""

    @mcp.tool()
    async def search_notes(
        query: str,
        vault_filter: Optional[str] = None,
        root: Optional[str] = None,
        category: Optional[str] = None,
        include_archive: bool = False,
        ctime_from: Optional[str] = None,
        ctime_to: Optional[str] = None,
        mtime_from: Optional[str] = None,
        mtime_to: Optional[str] = None,
    ) -> list[dict]:
        """Search your personal notes semantically and return the 5 most relevant passages.

        Uses vector similarity search (via Qdrant) to find notes that are
        semantically related to your query — not just keyword matching.
        Returns parent chunks (~1,000 tokens each) with their source metadata.

        Use this as your first step whenever you need context from the user's
        notes. Each result includes a similarity score — higher is more relevant,
        but the absolute value varies by embedding model, so judge relevance
        by content, not score alone.

        Scope: by default this searches the user's CURRENT notes only — old
        material the user has filed under an "Archived/" folder is hidden. To
        also search archived notes, set include_archive=True; to search ONLY
        archived notes, pass root="archived". You can narrow to a top-level
        folder with `root` (e.g. "projects", "daily", "tasks") and to a
        sub-folder with `category` (e.g. root="projects", category="<project
        name>"). Omit both to search every current folder.

        If the first 5 results don't fully answer the question, call
        search_notes_more with the same query text (and the SAME scope/date
        filters) to get the next 5.

        Date filtering: compute the actual date range YOURSELF from today's
        date — this tool takes exact dates, not phrases like "last week".
        For example, if today is 2026-06-22 and the user asks about "last
        week," you would pass ctime_from="2026-06-15T00:00:00Z",
        ctime_to="2026-06-22T00:00:00Z". Bounds are INCLUSIVE and compared
        against each note's full timestamp (date AND time of day), so to
        cover an entire end-day, use the NEXT day's midnight as the upper
        bound — e.g. to include everything written on June 22, pass
        ctime_to="2026-06-23T00:00:00Z", not "2026-06-22T00:00:00Z" (which
        stops at the very start of the 22nd). ctime is when a note was originally
        created — use this for "what did I write about in [time period]"
        questions. mtime is when a note was last edited — use this for
        "what have I been actively working on/updating" questions, since a
        long-running note (e.g. a project file) can have an old ctime but a
        recent mtime. Both default to no limit if omitted; you can set just
        one side of a range (e.g. ctime_from alone means "on or after this
        date", no upper bound).

        Args:
            query:        Natural language question or topic to search for.
                          Use the same phrasing you'd use if asking the user
                          "did you ever write about X?"
            vault_filter: Optional vault name to restrict search to one vault.
                          Valid values: the vault names configured in .env
                          (e.g. "my-vault" for daily notes, "llm-memory" for
                          AI context). Omit to search across all vaults.
            root:         Optional top-level folder facet to restrict to, e.g.
                          "projects", "daily", "tasks". Pass "archived" to
                          search ONLY archived notes. Omit to search all
                          current folders.
            category:     Optional sub-folder facet (the folder directly under
                          `root`), e.g. "<project name>" when root="projects".
                          Omit to span all sub-folders of the chosen root.
            include_archive: If True, also include notes under "Archived/"
                          (which are hidden by default). Leave False unless the
                          user explicitly wants their old/archived material.
            ctime_from:   Optional RFC3339 datetime string (e.g.
                          "2026-06-15T00:00:00Z") — only include notes
                          CREATED on or after this date.
            ctime_to:     Optional RFC3339 datetime string — only include
                          notes CREATED on or before this date.
            mtime_from:   Optional RFC3339 datetime string — only include
                          notes last MODIFIED on or after this date.
            mtime_to:     Optional RFC3339 datetime string — only include
                          notes last MODIFIED on or before this date.

        Returns:
            List of up to 5 dicts, each containing:
              parent_id, doc_id, vault, ctime, mtime, score, content
        """
        try:
            logger.info({
                "message": "search_notes",
                "query": query,
                "vault": vault_filter,
                "root": root,
                "category": category,
                "include_archive": include_archive,
                "ctime_from": ctime_from,
                "ctime_to": ctime_to,
                "mtime_from": mtime_from,
                "mtime_to": mtime_to,
            })
            return await vault.search_notes(
                query=query, vault=vault_filter,
                root=root, category=category, include_archive=include_archive,
                ctime_from=ctime_from, ctime_to=ctime_to,
                mtime_from=mtime_from, mtime_to=mtime_to,
            )
        except Exception as e:
            error_msg = f"Error searching notes: {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)

    @mcp.tool()
    async def search_notes_more(
        query: str,
        vault_filter: Optional[str] = None,
        root: Optional[str] = None,
        category: Optional[str] = None,
        include_archive: bool = False,
        ctime_from: Optional[str] = None,
        ctime_to: Optional[str] = None,
        mtime_from: Optional[str] = None,
        mtime_to: Optional[str] = None,
    ) -> list[dict]:
        """Return the next 5 relevant passages beyond what search_notes already returned.

        Call this only after search_notes, using the EXACT SAME query text AND
        the exact same vault_filter/root/category/include_archive/ctime_from/
        ctime_to/mtime_from/mtime_to values. Changing any of these — like
        changing the query text — changes the candidate set and reshuffles the
        ranking, so the "more" results won't be a true continuation.

        This returns ONE extra page only (results 6–10). Calling it again with
        the same query returns the same 5 results, not the next ones. If you
        need a whole note, call get_note with its doc_id instead of paging.

        Returns an empty list if there are no more relevant passages for this
        query (and filters) in the vault. This is normal, not an error.

        Args:
            query:        Must be the exact same query string passed to search_notes.
            vault_filter: Must match the vault_filter used in search_notes (or omit both).
            root:         Must match the root used in search_notes (or omit both).
            category:     Must match the category used in search_notes (or omit both).
            include_archive: Must match the include_archive used in search_notes.
            ctime_from:   Must match the ctime_from used in search_notes (or omit both).
            ctime_to:     Must match the ctime_to used in search_notes (or omit both).
            mtime_from:   Must match the mtime_from used in search_notes (or omit both).
            mtime_to:     Must match the mtime_to used in search_notes (or omit both).

        Returns:
            List of 0–5 dicts with the same shape as search_notes results.
        """
        try:
            logger.info({
                "message": "search_notes_more",
                "query": query,
                "vault": vault_filter,
                "root": root,
                "category": category,
                "include_archive": include_archive,
                "ctime_from": ctime_from,
                "ctime_to": ctime_to,
                "mtime_from": mtime_from,
                "mtime_to": mtime_to,
            })
            return await vault.search_notes_more(
                query=query, vault=vault_filter,
                root=root, category=category, include_archive=include_archive,
                ctime_from=ctime_from, ctime_to=ctime_to,
                mtime_from=mtime_from, mtime_to=mtime_to,
            )
        except Exception as e:
            error_msg = f"Error in search_notes_more: {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)
