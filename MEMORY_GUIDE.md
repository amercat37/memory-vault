# memory-vault — Memory & Prompt Guide

A from-scratch guide to **saving things into**, and **getting them back out of**, your
memory-vault. If you need help setting up "slash commands" and a
"`CLAUDE.md` file," start at the top. If you just want the phrases, jump to the
[Prompt cookbook](#part-3--prompt-cookbook).

> **Where these prompts work.** Most prompts here work **anywhere** you use memory-vault —
> in Claude Code *and* in the Claude.ai / ChatGPT apps (the "connectors"). A few things —
> **slash commands**, **`CLAUDE.md`**, and the **"save our progress"** memory — are
> **Claude Code** concepts, and are labeled **(Claude Code only)** below. This project was built
> and tested mostly on Claude Code.

---

## Contents
- [Quick start: the three places to save](#quick-start-the-three-places-to-save)
- [Part 1 — Concepts](#part-1--concepts)
- [Part 2 — Setup (Claude Code)](#part-2--setup-claude-code)
- [Part 3 — Prompt cookbook](#part-3--prompt-cookbook)

---

## Quick start: the three places to save

There are **three separate places** you can save memories to. Here's each — and the exact words to say:

| Save to… | What it's for | Just say… |
|---|---|---|
| **Claude Code memory** *(This is Claude Code's local memory)* | so Claude Code remembers our work across dev sessions | **"save our progress"** · "checkpoint this" · "we're done for today" |
| **A Brief** (your llm-memory vault) | a project summary note that can be modified and updated when new details are learned | **"save a brief on \<topic\>"** |
| **A Conversation** (your llm-memory vault) | keep this whole chat for reference | **"save this conversation to my vault"** |

That's the core idea. If you ever get stuck remembering how to save to the *assistant's own*
memory, it's the first row — just say **"save our progress."** The rest of this guide explains
how each place works and how to get things back out.

---

## Part 1 — Concepts

### The three places memory lives

They're all called "memory," but they are different kinds of thing:

| # | Where | Whose it is | How it's written |
|---|---|---|---|
| 1 | **Claude Code memory** (`~/.claude/projects/<your-project>/memory/`) | the **assistant's** — its own notes so it remembers across your dev sessions | written directly *(Claude Code only)* |
| 2 | **`llm-memory/Briefs/`** | **yours** — distilled notes on a topic | the `update_project_note` tool |
| 3 | **`llm-memory/Conversations/`** | **yours** — saved chats | the `save_chat_history` tool |

- **#1** is the assistant's private scratchpad for continuity — it never enters your vault.
- **#2 and #3 are your real notes.** They flow through the nightly **sanitize → embed**
  pipeline, so they become searchable — but **not until the next nightly run** (see
  [freshness](#good-to-know-behaviors)).

### What is a slash command? *(Claude Code only)*

A **slash command is a named shortcut for a saved prompt.** You store an instruction in a
small file; then typing `/name` runs it. Think of it like a **keyboard macro** — press it,
and the saved action happens.

- You type it on purpose: nothing happens until you type `/save-progress`.
- The file's text *is* the instruction the assistant follows.
- Slash commands exist **only in Claude Code** — the Claude.ai / ChatGPT apps don't have them
  (there, use the plain-English prompts instead).

### What is `CLAUDE.md`? *(Claude Code only)*

**`CLAUDE.md` is a file of standing instructions the assistant reads at the start of every
Claude Code session and always follows** — no trigger needed. Think of it like a **rules
sheet posted on the wall** that it reads before every conversation.

In this project we use it to **route your natural wording** to the right memory — so "save
our progress" reliably means the assistant's memory, and "save a brief" means your vault,
with no ambiguity. `CLAUDE.md` is Claude Code only.

### Slash command vs. `CLAUDE.md`

| | Slash command | `CLAUDE.md` |
|---|---|---|
| How it fires | you type `/name` (on purpose) | always on, no trigger |
| Good for | an exact, one-tap shortcut | making your *natural* words work reliably |
| Example | `/save-progress` | you just say "save our progress" and it's routed right |

They complement each other: **`CLAUDE.md` makes plain phrasing reliable; slash commands give
you an exact shortcut when you want one.**

---

## Part 2 — Setup (Claude Code)

> **These steps are for Claude Code**, which memory-vault was built and tested on. In the
> Claude.ai / ChatGPT apps there are no slash commands or `CLAUDE.md`; use the natural-language
> prompts in [Part 3](#part-3--prompt-cookbook) instead.

This repo already ships working example files (`CLAUDE.md` and `.claude/commands/`), so you
can use them as-is. This section explains how they work and how to make your own.

### 2a · Create a slash command

1. **Make the folder** (once), in your project:
   ```bash
   mkdir -p .claude/commands
   ```
   *(Files here are project-specific. To make a command available in every project, put it in
   `~/.claude/commands/` instead.)*

2. **Add a command file.** The **filename is the command name** — `save-progress.md` becomes
   `/save-progress`. A command file has two parts:

   ```markdown
   ---
   description: Checkpoint our progress to Claude Code memory
   ---
   Write a checkpoint of our progress to the Claude Code memory vault: what we did,
   decisions, and open items. Update MEMORY.md's index line.
   ```

   - The block between the `---` lines is **frontmatter** (optional metadata).
     `description:` is the one-liner shown when you type `/`.
   - Everything **below** the second `---` is **the body — this IS the prompt** the assistant
     runs when you type the command.

3. **Commands that take input.** Add `argument-hint:` and use `$ARGUMENTS` in the body:
   ```markdown
   ---
   description: Save or update a Brief in your vault
   argument-hint: <topic>
   ---
   Update the Brief on "$ARGUMENTS" via the update_project_note tool.
   ```
   Then `/save-brief project-x` runs the body with `$ARGUMENTS` = `project-x`.

4. **Check it worked:** type `/` in Claude Code — your command appears in the list with its
   description.

The four commands this repo ships: `/save-progress`, `/continue`, `/save-brief <topic>`,
`/save-conversation`.

### 2b · Create `CLAUDE.md`

1. **What it does:** it's read automatically every session and always followed — so it's where
   you put rules like "when the user says X, save to Y."

2. **Create the file** `CLAUDE.md` at your **project root** (next to `README.md`).

3. **What to put in it** — the memory routing. This repo's `CLAUDE.md` maps your phrasing
   (it's a bit fuller than this — see the actual `CLAUDE.md` at the repo root for the
   complete version):
   ```markdown
   ## Memory — save & recall routing
   - "save our progress" / "checkpoint" / "done for today" → checkpoint to Claude Code memory
   - "continue where we left off" → read the latest checkpoint, summarize open items
   - "save/update a brief on <topic>" → update_project_note (Briefs/<topic>.md)
   - "save this conversation" → save_chat_history (Conversations/)
   Rule: "your memory / our progress" = the assistant's memory; "my vault / my notes" = the
   user's llm-memory. Confirm the topic/name before writing to the user's vault.
   ```

4. **Check it worked:** start a fresh session and ask *"how do I save a brief?"* — the routing
   above should shape the answer.

### 2c · Make them global (every project) — optional

By default the slash commands and `CLAUDE.md` above are **project-scoped** (they work only in
this repo). To use them in **every** project on your machine, put them in Claude Code's user
scope under `~/.claude/`:

1. **Slash commands** → copy them into `~/.claude/commands/`:
   ```bash
   mkdir -p ~/.claude/commands
   cp .claude/commands/*.md ~/.claude/commands/
   ```
   They now appear as `/save-progress` etc. in every project. (Where a project has its own
   command of the same name, the project one wins.)

2. **The routing `CLAUDE.md`** → Claude Code auto-loads `~/.claude/CLAUDE.md` in every session,
   on top of any project `CLAUDE.md`. Create it (or append to it) with the "Memory — save &
   recall routing" section from this repo's `CLAUDE.md`.

3. **The MCP server** → `/save-progress` and `/continue` write to Claude Code's own memory and
   work anywhere with no extra setup. `/save-brief` and `/save-conversation` call the
   memory-vault **MCP tools**, so the server has to be reachable in each project:
   - If you connected memory-vault as a **Claude connector** (in the Claude.ai / desktop app),
     it's **already available in every project** — nothing to do.
   - If you added it locally with `claude mcp add` at project scope, re-add it at **user scope**
     so it's global:
     ```bash
     claude mcp add --scope user --transport http memory-vault <your-mcp-url>
     ```

---

## Part 3 — Prompt cookbook

The phrases below. **Unless a line says *(Claude Code only)*, it works everywhere** — Claude
Code and the Claude.ai / ChatGPT apps.

### Saving

**To the assistant's memory** *(Claude Code only)*
- "Save our progress." / "Checkpoint this." / "We're done for today — save where we left off."
- Shortcut: `/save-progress`

**A Brief (your vault)**
- "Save a brief on \<topic\>." / "Update my \<topic\> brief with what we discussed."
- Shortcut *(Claude Code)*: `/save-brief <topic>`

**A Conversation (your vault)**
- "Save this conversation to my vault." / "Archive our chat, call it '\<name\>'."
- Shortcut *(Claude Code)*: `/save-conversation`

### Finding & reading

**Resume the assistant's memory** *(Claude Code only)*
- "Continue where we left off." / "What's left on our list?" (shortcut: `/continue`)

**Read a Brief**
- "Pull up my brief on \<topic\>." / "What briefs do I have?"

**Read a Conversation**
- "Find the conversation where we discussed \<X\>." / "List my conversations from June 2026."

**Open a specific note**
- "Open the note \<doc_id\>." (e.g. `briefs/memory-vault.md`)

**Browse a folder (no searching)**
- "What project notes do I have?" / "List my June daily notes."

### Searching

**By meaning (semantic — the default)**
- "Did I ever write about \<X\>?"  ·  "Show me more." (returns the next batch)

**By date — just say it naturally; the assistant works out the exact range**
- "What did I note **last week** about \<X\>?"
- "Anything on \<X\> from **yesterday** / **the last few days**?"
- "Anything from **June 2026** on \<X\>?"
- "What did I write about \<X\> **between April and June 2026**?"
- "Anything on \<X\> **since the start of the month**?"
- "What did I jot down about \<X\> in **Q2 2026**?"
- "What have I **edited recently** about \<X\>?" (uses *modified* date instead of *created*)
- "What did I **first write** about \<X\> last month?" (uses *created* date)

**By folder / project**
- "Search my **daily notes** for \<X\>."  ·  "Search my **\<name\> project** for \<X\>."
- "Check my **tasks** for \<X\>."  ·  "Search my saved **conversations** for \<X\>."

**Your archive (hidden unless you ask)**
- "Search my **archive** for \<X\>." / "**Only** look in my archived notes for \<X\>." (archive only)
- "Search \<X\>, and **include my archive**." / "Search everything, **archived too**, for \<X\>." (current + archived together)
- "Did I ever **archive** anything about \<X\>?"
- Reminder: your `Archived/` folder is **skipped by default** — you have to opt in every time.

**By person or topic** (if you tag notes with `attendees:` / `topics:` frontmatter)
- "Any meetings with the **QA team**?"  ·  "Notes about **\<topic\>**?"

### Good-to-know behaviors

- **Freshness:** anything you save to your vault (Briefs/Conversations) is **not searchable
  until the next nightly pipeline run** — it's sanitized (known secrets redacted, unknown PII
  flagged) and embedded first, by design.
- **Dates:** you speak naturally ("last week", "in June"); the assistant converts that to exact
  dates. Two date fields — **created** and **modified** ("edited recently" uses *modified*).
- **Archive is opt-in:** your `Archived/` folder is never searched unless you say "include my
  archive" or "search only my archive."
- **Semantic ≠ exact:** search finds by *meaning* — great for "did I write about X," weaker at
  exact IDs or literal strings. For exact keyword/filename search, use **Obsidian** itself
  (`Ctrl/Cmd+Shift+F` for content, `Ctrl/Cmd+O` for a note by name).
- **How many results:** 5 per search; say "show me more" for the next 5.

### Roots & categories (how folder-scoped search narrows)

Every note has a **root** (its top-level folder) and a **category** (the sub-folder inside it).
Naming either one in a prompt tells search where to look.

- **Root** = the big bucket. my-vault → `daily`, `projects`, `tasks`, `archived`; llm-memory →
  `conversations`, `briefs`.
- **Category** = the next level down — usually the **project name** (`projects/memory-vault`),
  or the date group for daily notes.
- Name just the **root** to scope broadly — *"search my **tasks** for \<X\>."*
- Name **root + category** to scope tight — *"search my **memory-vault project** for \<X\>."*
- Say nothing about folders and search looks **everywhere except your archive**.

### The tools, in one table

The plain-English prompts above map to these six tools under the hood:

| Tool | What it does |
|---|---|
| `search_notes` | semantic search — top 5 passages, with folder/date filters |
| `search_notes_more` | the next 5 (same query & filters) |
| `get_note` | full text of one note by id |
| `list_notes_by_metadata` | browse notes by folder path |
| `update_project_note` | save/update a Brief |
| `save_chat_history` | save this conversation |

### Where things live

```
my-vault/                          llm-memory/
  Daily/YYYY/MM/DD/                   Conversations/YYYY/MM/DD/   (saved chats)
  Projects/<name>/                   Briefs/<name>.md            (distilled notes)
  Tasks/
  Archived/   ← hidden from search   private-vault/ ← never indexed or searched
```

For how a search narrows to a root or category, see
[Roots & categories](#roots--categories-how-folder-scoped-search-narrows) above.
