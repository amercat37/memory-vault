---
description: Save or update a Brief in the memory-vault (llm-memory)
argument-hint: <topic>
---
Update the Brief on "$ARGUMENTS" in the user's llm-memory vault via the
`update_project_note` MCP tool (writes `Briefs/<topic>.md`). If the topic is ambiguous,
confirm the exact note first. Reminder: a saved Brief is not searchable via `search_notes`
or readable via `get_note` until the next nightly pipeline run.
