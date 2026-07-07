from .conversation_tools import register_conversation_tools
from .note_tools import register_note_tools
from .search_tools import register_search_tools


def register_all_tools(mcp, vault) -> None:
    register_search_tools(mcp, vault)
    register_note_tools(mcp, vault)
    register_conversation_tools(mcp, vault)


__all__ = [
    "register_all_tools",
    "register_search_tools",
    "register_note_tools",
    "register_conversation_tools",
]
