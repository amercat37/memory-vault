# CLAUDE.md

Guidance Claude Code auto-loads at the start of every session in this repo.
Full usage + setup instructions for humans: see **`MEMORY_GUIDE.md`**.

## Memory — save & recall routing

There are three places to save, and they are different kinds of thing:

1. **Claude Code memory** (`~/.claude/projects/<your-project>/memory/`) — my own
   cross-session continuity. Written directly with the Write tool. Claude Code only.
2. **llm-memory `Briefs/`** — the user's vault. Written via the `update_project_note` MCP tool.
3. **llm-memory `Conversations/`** — the user's vault. Written via the `save_chat_history` MCP tool.

Route the user's phrasing to the right destination:

| The user says… | Do this |
|---|---|
| "save our progress" / "checkpoint" / "done for today" | Checkpoint to **#1**; update `MEMORY.md`'s index line |
| "continue where we left off" / "what's left on our list" | Read the latest **#1** checkpoint; summarize open items, then wait |
| "save/update a brief on \<topic\>" | **#2** `update_project_note` (`Briefs/<topic>.md`) |
| "save this conversation" / "archive our chat" | **#3** `save_chat_history` |

Defaults & guards:
- **"your memory / our progress / checkpoint" = #1 (mine).** **"my vault / my notes" = #2/#3 (the user's).**
- Confirm the topic/name before writing to the user's vault. **#2 and #3 are real user data** —
  they flow through the nightly sanitize + embed pipeline and are **not** searchable via
  `search_notes` (or readable via `get_note`) until after that run completes.
