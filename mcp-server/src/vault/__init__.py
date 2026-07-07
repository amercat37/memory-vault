from .client import VaultClient
from .conversations import save_chat_history
from .notes import get_note, list_notes_by_metadata, update_project_note
from .search import search_notes, search_notes_more


class VaultFetcher(VaultClient):
    async def search_notes(
        self,
        query: str,
        vault: str | None = None,
        root: str | None = None,
        category: str | None = None,
        include_archive: bool = False,
        ctime_from: str | None = None,
        ctime_to: str | None = None,
        mtime_from: str | None = None,
        mtime_to: str | None = None,
    ):
        return await search_notes(
            self, query, vault,
            root=root, category=category, include_archive=include_archive,
            ctime_from=ctime_from, ctime_to=ctime_to,
            mtime_from=mtime_from, mtime_to=mtime_to,
        )

    async def search_notes_more(
        self,
        query: str,
        vault: str | None = None,
        root: str | None = None,
        category: str | None = None,
        include_archive: bool = False,
        ctime_from: str | None = None,
        ctime_to: str | None = None,
        mtime_from: str | None = None,
        mtime_to: str | None = None,
    ):
        return await search_notes_more(
            self, query, vault,
            root=root, category=category, include_archive=include_archive,
            ctime_from=ctime_from, ctime_to=ctime_to,
            mtime_from=mtime_from, mtime_to=mtime_to,
        )

    async def get_note(self, doc_id: str):
        return await get_note(self, doc_id)

    async def list_notes_by_metadata(
        self, vault: str, path_prefix: str | None = None, limit: int = 50
    ):
        return await list_notes_by_metadata(self, vault, path_prefix, limit)

    async def update_project_note(self, doc_id: str, content: str):
        return await update_project_note(self, doc_id, content)

    async def save_chat_history(
        self,
        content: str,
        conversation_name: str | None = None,
    ):
        return await save_chat_history(self, content, conversation_name)
