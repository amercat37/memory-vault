---
description: Save this conversation to the memory-vault (llm-memory)
---
Save this conversation to the user's llm-memory vault via the `save_chat_history` MCP tool
(writes `Conversations/YYYY/MM/DD/`). Ask for a short conversation name if it isn't obvious
from context. Reminder: it is not searchable via `search_notes` (or readable via `get_note`) until the
next nightly pipeline run.
