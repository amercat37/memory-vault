import logging
import traceback
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from vault import VaultFetcher

logger = logging.getLogger("memory-vault-mcp")


def register_conversation_tools(mcp: FastMCP, vault: VaultFetcher) -> None:
    """Register conversation persistence tools."""

    @mcp.tool()
    async def save_chat_history(
        content: str,
        conversation_name: Optional[str] = None,
        title: Optional[str] = None,
        tags: Optional[list] = None,
        date: Optional[str] = None,
    ) -> dict[str, Any]:
        """Save this conversation to the llm-memory vault for future reference.

        Writes the conversation to Conversations/<year>/<month>/<day>/<name>.md
        in the llm-memory vault using the server's current date (UTC). The
        nightly pipeline will sanitize and embed it automatically — no inline
        processing happens here, and this content will NOT be readable via
        get_note or findable via search_notes until after that run completes.

        Call this at the end of a meaningful conversation, especially when:
        - Important decisions or plans were discussed
        - The user shared significant personal context
        - Technical work was completed that should be remembered

        Args:
            content:           The conversation text to save. Format as markdown.
                               Include a summary at the top if the full conversation
                               is very long.
            conversation_name: Short descriptive name used as the filename AND the
                               note's title (e.g. "memory-vault mcp design" or
                               "homelab network planning"). Spaces are fine — it's
                               slugified automatically. Falls back to a timestamp if
                               omitted. This is the ONLY way to name the note.
            title, tags, date: NOT SUPPORTED — do not pass these. They exist only
                               to catch an older calling convention: if provided,
                               the call is rejected with guidance instead of
                               silently dropping them (which is what used to
                               happen). Put the title in conversation_name; the
                               date folder is set automatically from the server
                               clock; tags are not stored.

        Returns:
            Dict with doc_id, path, vault, chunks, and status message.
        """
        # #9: FastMCP silently drops arguments that aren't declared on this
        # function, so an LLM that called with title/tags/date (an old/guessed
        # signature) used to "succeed" while losing them — the user got a
        # timestamp-named note and never knew the title was ignored. These
        # params are declared solely so such a call reaches us and can be
        # rejected loudly with a corrective message the model can act on.
        rejected = [n for n, v in (("title", title), ("tags", tags), ("date", date))
                    if v is not None]
        if rejected:
            raise ToolError(
                f"save_chat_history does not accept {', '.join(rejected)}. It takes "
                f"only `content` and `conversation_name`. Put the title in "
                f"`conversation_name` (e.g. \"homelab network planning\"); tags and "
                f"explicit dates are not stored (the date folder is set from the "
                f"server clock). Re-call with just `content` and `conversation_name`."
            )
        try:
            logger.info({
                "message": "save_chat_history",
                "conversation_name": conversation_name,
                "content_length": len(content),
            })
            return await vault.save_chat_history(
                content=content,
                conversation_name=conversation_name,
            )
        except Exception as e:
            error_msg = f"Error saving chat history: {str(e)}"
            logger.error({"message": error_msg})
            logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
            raise ToolError(error_msg)
