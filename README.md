# memory-vault

Private, AI-searchable memory over your own notes and meeting transcripts.

memory-vault is a **self-hosted, private memory** for everything you write down. You keep your
notes in [Obsidian](https://obsidian.md) — journals, meeting transcripts, projects, to-do lists
— and memory-vault makes them **searchable by meaning** by an AI assistant like **Claude**,
which reaches it over the open [Model Context Protocol (MCP)](https://modelcontextprotocol.io/).
Ask a question in plain English — *"what did the contractor recommend for the roof?"*, *"what meds
did the doctor change?"* — and the assistant finds the relevant notes and answers from them,
instead of you scrolling back through months of pages. It's **self-hosted** — the pipeline,
databases, and your notes all live on your own server — and before any note is indexed a
sanitization pass **redacts known secrets and flags unknown PII** (and, with a Slack webhook,
summarizes what it did). Your **raw** notes never leave your machine. The **sanitized** text does
reach an outside service in two expected places: (1) if you *opt into* **OpenAI** for embeddings
(the search-by-meaning step; see [No CPU or GPU](#no-cpu-or-gpu--nothing-to-run-the-llm-on)), and
(2) whenever you ask a question — searching *means* letting an AI read your notes, so **your
assistant receives the (already-redacted) notes it retrieves**, which a cloud assistant like
Claude or ChatGPT sends to its provider. Use local models for both and nothing leaves at all.

Only ingest notes, messages, recordings, and transcripts that you are authorized to store and process. Follow applicable consent laws, privacy requirements, and workplace policies.

You feed it just by writing in Obsidian — OneNote exports, meeting transcripts, anything
Markdown — and memory-vault does the rest.

**Folders are how you narrow a search.** memory-vault keeps the folder structure you already
use: a note's **top-level folder becomes its `root`** and the **next folder down its
`category`**. So daily notes (filed by date) or a `Projects/home-renovation/` folder can be searched on
their own — *"search my home-renovation project"*, *"what did I write last week?"* — or all together.
(Details in [Vault structure & search scoping](#vault-structure--search-scoping).)

## Contents

**Understand it** — [Why](#why) · [How it works](#how-it-works) · [Vault structure & search scoping](#vault-structure--search-scoping) · [Using it](#using-it)

**Install & first run** — [Prerequisites](#prerequisites) · [Bootstrap](#bootstrap) · [Setting up LiveSync](#setting-up-livesync-per-device) · [No CPU or GPU](#no-cpu-or-gpu--nothing-to-run-the-llm-on) · [Redaction context](#redaction-context-the-known-secrets-list) · [Simplest setup](#simplest-setup-local-docker)

**Tune & operate** — [PII scan sizing](#pii-scan-sizing-ollama_num_ctx--ollama_num_predict--ollama_temperature) · [Provider retry](#provider-retry-transient-errors) · [Nightly pipeline](#nightly-pipeline-cron) · [Slack alerts](#slack-alerts-optional) · [Tracing](#tracing-the-mcp-server-optional) · [On a server](#on-a-server) · [OAuth with Authentik](#oauth-with-authentik-optional) · [Backups & updates](#backups--updates)

**Reference** — [Tools](#tools) · [Testing](#testing) · [Troubleshooting](#troubleshooting) · [Layout](#layout) · [Future enhancements](#future-enhancements) · [License](#license)

## Why

I've been using OneNote for over ten years, and lately I've been capturing far more information across personal notes and permitted meeting transcripts. I never liked keeping my notes in the cloud, but I wanted to search them semantically and have an AI act on them without scrolling forever. So I built this.

## How it works

memory-vault runs on **three Obsidian vaults**, all synced to **CouchDB** (the database that
stores your synced notes) by the Self-hosted LiveSync plugin:

- **`my-vault`** — your real notes: daily journals, meeting transcripts, projects, tasks.
- **`private-vault`** — never embedded or searched. Holds `Pipeline/redaction_context.md`, your
  encrypted list of known secrets to strip from notes (see
  [Redaction context](#redaction-context-the-known-secrets-list)).
- **`llm-memory`** — where the assistant writes briefs and saved conversations back to you.

```
Obsidian  ──(Self-hosted LiveSync)──>  CouchDB           ┐
                                       my-vault          │ raw notes
                                       private-vault     │ (never embedded; holds redaction_context.md)
                                                         │
        nightly pipeline (tools container):              │
          sanitize.py  redact/scan ───>  pipeline-state  │ sanitized chunks
          embed.py     vectorize   ───>  Qdrant          │ vectors
          cleanup.py   prune deletes                     │
                                                         │
        MCP server (mcp container)  <── search/get ──────┘
          search_notes · get_note · list_notes_by_metadata
          save_chat_history · update_project_note  ──> llm-memory ──(LiveSync)──> Obsidian
```

On a schedule (cron), the pipeline processes new or changed notes in **`my-vault` and
`llm-memory`** (never `private-vault`):

1. **Redact known secrets** — every value in `private-vault`'s encrypted
   `Pipeline/redaction_context.md` is masked out of the note.
2. **Scan for unknown PII** with a local LLM and flag anything new for your review (surfaced as a
   Slack alert, if configured — see [Slack alerts](#slack-alerts-optional)) — skipped if
   `SANITIZE_SKIP_LLM=true` in `.env`, or if the note sets `skip_pii: true` in its frontmatter.
3. **Chunk** the redacted note into overlapping pieces: big **parent** chunks (\~4000 chars) that
   are what gets returned to the assistant, and small **child** chunks (\~800 chars) that get
   searched.
4. **Embed** each child chunk with the model from `.env` — turn it into a *vector*, a numeric
   fingerprint of its meaning — and store those in **Qdrant** (a *vector database*). Comparing
   fingerprints is what makes *search by meaning* work. The original note text is kept in
   `pipeline-state` (memory-vault's internal CouchDB database of sanitized notes) so any note can
   be reassembled byte-for-byte later (`cleanup.py` prunes vectors for notes you've deleted).

Then your **AI assistant** talks to the **MCP server**: a semantic search matches your query
against the child chunks and returns the **5 best-matching _unique_ parent notes** (a note whose
several chunks all match still counts once). The assistant reads those, picks the most relevant,
and acts on it — answers, summarizes, or writes a brief / conversation back into `llm-memory`,
which syncs back into Obsidian.

**The MCP tools** the assistant drives:

| Tool | What it does |
|---|---|
| `search_notes` | semantic search — up to 5 unique parent notes, with optional folder/date filters |
| `search_notes_more` | the next 5 for the same query and filters |
| `get_note` | full text of one note by id, reassembled byte-perfect |
| `list_notes_by_metadata` | browse notes by folder path (no search) |
| `update_project_note` | create/update a Brief in `llm-memory` |
| `save_chat_history` | save the current conversation into `llm-memory` |

For the natural-language prompts that map to these tools, see [`MEMORY_GUIDE.md`](MEMORY_GUIDE.md).

## Vault structure & search scoping

Notes are organized by their **top-level folder**, and search is scoped by it:

```
my-vault/                     llm-memory/
  Daily/YYYY/MM/DD/             Conversations/YYYY/MM/DD/   (saved chat history)
  Projects/<name>/             Briefs/<name>.md            (assistant synthesis)
  Tasks/
  Archived/   <- hidden from search by default to make searches more precise

private-vault/   (never indexed or searched)
  Pipeline/redaction_context.md   <- known secrets the sanitizer redacts
```

The embed step derives two exact-match facets from each note's path and stores
them on every Qdrant point: **`root`** (segment 1, e.g. `projects`) and
**`category`** (segment 2, e.g. the project name). `search_notes` uses them:

- **Current vs archived (default = current).** Anything under `Archived/` is
  hidden from search unless you opt in. This is enforced **server-side**
  (`root != archived`), so it can't leak if the model forgets. Pass
  `include_archive=true` to also search archived, or `root="archived"` to search
  *only* the archive. (Points embedded before this feature have no `root` field
  and are treated as current, so upgrading never hides existing notes.)
- **Folder scoping.** `root` narrows to a top-level folder (`projects`, `daily`,
  `tasks`); `category` narrows to the sub-folder under it (e.g. a single
  project). Omit both to span all current folders.

`Briefs/` (assistant-maintained summaries, written by `update_project_note`) is
deliberately distinct from `my-vault/Projects/` (your raw transcripts) —
disambiguated by the `vault` facet. `private-vault` is never embedded or searched.

### Making a note findable by topic or attendee (frontmatter)

Beyond the path-derived facets, a note can carry two **optional** YAML frontmatter
lists that improve semantic recall:

```yaml
---
topics: [parallel pipelines, vector search]
attendees: [Alice, Bob]
---
```

When present, these are appended to every child chunk's embedding header (as
`| Attendees: … | Topics: …`), so a search like *"my meeting with the QA team"*
can match even when those words never appear in the note's title or body. They are
**embedded only** — not stored in the Qdrant payload — so they influence ranking,
not filtering (there's no `topics=` search filter). Both are optional and additive:
a note without them embeds **byte-identically** to before, so untagged notes are
never diluted. Tag only the associations the **title doesn't already carry** (a note
titled "QA sync" needn't repeat `topics: [QA]`). Newly tagged or edited notes are
picked up on the next nightly pipeline run.

### Keeping a folder out of the index (e.g. `Templates/`)

Everything that syncs from a vault is embedded and searchable — the pipeline has no
per-folder ignore. To keep a folder (a `Templates/` folder, scratch drafts, an
attachments dump) out of the index, exclude it at **LiveSync** so it never reaches
CouchDB in the first place:

1. Obsidian → **LiveSync → Sync Settings → "Non-Synchronising files (RegExp)"**.
2. Add an **anchored, no-leading-slash** pattern: `^Templates/`. Separate multiple
   folders with the literal `|[]|` delimiter, e.g. `^Templates/|[]|^Drafts/`.
3. **Set this before creating the folder** — it stops future syncs but does not
   retroactively remove a note already in CouchDB.

> This is *not* the same as the **Hidden Files** ignore patterns, which are
> comma-separated and use the slash-wrapped `\/node_modules\/` style. That
> leading-slash convention won't match a top-level folder here, because a root path
> has no leading slash.

A useful case is a meeting template that stamps consistent frontmatter on every
meeting:

```markdown
---
skip_pii: true
topics: []
attendees: []
---
Tickets:
```

`skip_pii: true` keeps the attendee names you list from being redacted as PII; fill
`topics`/`attendees` per meeting so it's findable by subject/person.

## Using it

> **New here?** [`MEMORY_GUIDE.md`](MEMORY_GUIDE.md) is a from-scratch guide to saving and
> retrieving — the three places to save, ready-to-use prompts, and (for Claude Code) how
> slash commands and `CLAUDE.md` work. No prior knowledge assumed.

Once the MCP server is connected to your assistant, you drive it in natural
language; the prompts map to the MCP tools.

For example, ask “what did the contractor recommend for the roof last month?” The assistant runs `search_notes`, retrieves the most relevant notes, and answers from them while identifying the sources it used. Or ask “summarize my recent notes about the home-renovation project and save them as a brief.” It searches, synthesizes, and writes the result back into `llm-memory` with `update_project_note`, which syncs into Obsidian as a note you own.

## Prerequisites

- **Docker Engine** + **Docker Compose v2** (the `docker compose` plugin — not the
  legacy `docker-compose` v1). Verify with `docker compose version`.
- A Linux/macOS host with `bash`, `curl`, `python3`, and `openssl` — used by the
  bootstrap scripts and the redaction-key setup step. (On Windows, run these inside **WSL2**.)
- **Obsidian** with the **Self-hosted LiveSync** plugin — the client that syncs
  your vault into CouchDB.
- *Optional:* a local **Ollama** install (software that runs AI models on your own machine) for
  PII detection and/or local embeddings. Not needed if you set `SANITIZE_SKIP_LLM=true` and use
  OpenAI embeddings.

**Rough resource footprint.** CouchDB, Qdrant, the MCP server, and the tools container are all
lightweight. The heavy part is the **local models**: Ollama's default `phi4-mini` wants roughly
**4 CPU cores and ~4–6 GB RAM** (mostly the model's KV cache) plus a few GB of disk per model. On
a small host, set `SANITIZE_SKIP_LLM=true` and use OpenAI embeddings (see
[No CPU or GPU](#no-cpu-or-gpu--nothing-to-run-the-llm-on)) to run lean — OpenAI's
`text-embedding-3-small` costs on the order of a few cents to a couple of dollars to embed
thousands of notes.

## Bootstrap

memory-vault configures CouchDB itself; you only configure the Obsidian side.

1. `cp .env.example .env` and fill it in (see comments in the file).
2. Create the secret files in `secrets/` (see `secrets/README.md`).
3. Create the redaction key — the AES-256 key for `redaction_context.md`. Unlike
   the `secrets/` files it lives in `pipeline/` (baked into the pipeline image at
   build time, also read by the host PII tools). It is **not** in `.env`:
   ```bash
   openssl rand -hex 32 > pipeline/redaction_key.txt
   ```
   Keep a recovery copy (e.g. in a password manager). Rotating it requires re-encrypting
   `redaction_context.md` — see `secrets/README.md` for details and caveats (including an
   optional step to delete the host key copy after building the image).
4. `bash bootstrap/generate_couchdb_ini.sh` — writes CouchDB config from templates
   (run **before** `docker compose up`, on the host).
5. `docker compose up -d`
6. `docker exec -it memory-vault-tools bash bootstrap/bootstrap_all.sh` runs the
   CouchDB + Qdrant (+ Ollama) bootstrap in one shot — creates users, databases,
   security, and indexes, and sets up Qdrant for your text-embedding model (run
   **after** CouchDB is up; idempotent). This runs **inside the tools container** —
   the default `.env` URLs are Docker service names (`memory-vault-couchdb:5984`, …)
   that only resolve on the Compose network, and the server override strips Qdrant's
   and Ollama's host ports, so bootstrapping from the host would fail to connect.
   (Step 4's `generate_couchdb_ini.sh` is the exception — it makes no network calls
   and must run on the host, before `compose up`.)
7. In Obsidian, install and configure **Self-hosted LiveSync** on each device —
   see **[Setting up LiveSync](#setting-up-livesync-per-device)** below.

## Setting up LiveSync (per device)

Each Obsidian vault syncs to its **own CouchDB database** — memory-vault uses
three, so you repeat this setup once per vault, on every device (desktop, Mac,
iPhone):

| Obsidian vault | CouchDB database | Role |
|----------------|------------------|------|
| your main notes | `my-vault` | indexed + sanitized by the pipeline |
| AI write-back | `llm-memory` | where the assistant saves notes; also indexed |
| private notes | `private-vault` | **never** touched by the pipeline (secrets, private notes that an LLM will never see) |

> To keep a specific **folder** (e.g. `Templates/`) out of the search index, exclude it
> here via LiveSync's *Non-Synchronising files* setting — see
> [Keeping a folder out of the index](#keeping-a-folder-out-of-the-index-eg-templates).

Install the **Self-hosted LiveSync** plugin ([docs](https://github.com/vrtmrz/obsidian-livesync)).
The sequence below takes a brand-new vault all the way to a synced, permission-correct
state. Steps 1–4 (create the vault, enable community plugins, install the plugin) are
**once per device**; the connection and wizard steps (8 onward) repeat **per vault**.

Self-hosted LiveSync is a beast to set up and has a lot going on. This is the method that I
use to set it up and remove any lingering console errors. You may have a better way to set it
up if you have used it before. Use whatever method works for you.

**Connection values** (entered in step 8):

- **URI** — your CouchDB URL. On a LAN this is `http://<host>:5984`.
- **Username / password** — **`couchdblivesync`** (the least-privilege DB admin created by
  bootstrap from your .env file) and its password from `secrets/livesync_password` — *not* the CouchDB super-admin.
- **Database name** — the vault's database from the table above (`my-vault`, `llm-memory`,
  or `private-vault`).
- **Leave End-to-End Encryption OFF.** The pipeline reads note content directly from CouchDB
  to sanitize and index it, and has no decryption key — so E2EE (which encrypts content at
  rest) would leave it unable to process anything.

1. **Create the vault** — Obsidian → **Manage Vaults** → **Create**, give it a name and a
   location, then **Create**.
2. **Enable community plugins** — Settings → **Community Plugins** → turn on Community Plugins.
3. **Install the plugin** — **Browse** → **Self-hosted LiveSync** → **Install** → **Enable**.
4. On the welcome screen, click **"No, please take me back."**
5. Settings → **Self-hosted LiveSync**.
6. **Setup** tab → **Enable advanced features**, then **Enable poweruser features**. (This
   reveals the tabs used below.)
7. **Remote Configuration** tab → **Remote Servers / Remote Databases** → click **➕**.
8. Enter a **Display Name** for the server, select **CouchDB**, and fill in the **URI**,
   **Username**, **Password**, and **Database name** from above. Leave **E2EE OFF**.
9. Click **Detect and Fix CouchDB Issues**, then **Fix** any issues found.
10. Click **Test Settings**, then **Continue**.
11. **Sync Settings** tab → set **Sync Mode** to **Periodic and on events**, and enable
    **Sync on Save**, **Sync on Editor Save**, **Sync on File Open**, **Sync on Startup**,
    and **Sync after merging file**.
12. **Hatch** tab → **Run Doctor**, then work through its dialogs:
    - **Self-hosted LiveSync Conf Doctor** → **Yes** to continue.
    - **Fix it** on any issues.
    - Tick all three confirmation boxes and **"I understand the risks and will proceed
      without a backup."**
    - **Fetch Remote Configuration Failed** → **Skip and proceed**.
    - **Send all chunks** → **Yes** → **OK** → **No, never warn about the database size.**
13. Back to Settings → **Self-hosted LiveSync**.
14. **Maintenance** tab → **Lock**, then **Perform Garbage Collection** → **Apply and
    continue** → **Proceed Garbage Collection**.
15. Back in Settings → **Self-hosted LiveSync**, **Unlock** the databases.
16. **Setup** tab → **Rerun Wizard** → **Enter the server information manually** → **Skip
    End-to-End encryption** → select **CouchDB** → **Detect and Fix CouchDB Issues** →
    **Test Settings** → **Continue**.
17. Choose **Restart and Fetch Data**.
18. **Compare time and take newer** → **Keep local files even if deleted on remote** → **No,
    never warn**.
19. **Hatch** tab → **Run Doctor** one more time.
20. **Re-run the CouchDB bootstrap** to restore the least-privilege users the Doctor runs
    stripped (see the warning below):
    ```bash
    docker exec -it memory-vault-tools bash bootstrap/bootstrap_couchdb.sh
    ```

> ⚠️ **Step 20 is mandatory — every time.** The **Run Doctor** passes (steps 12 and 19)
> reset each vault database's `_security` to `_admin`-only, stripping the least-privilege
> pipeline/MCP users. Sync keeps working (LiveSync connects as a DB admin, which bypasses
> security), which **masks** the problem — but the pipeline can no longer read the vault, so
> `sanitize.py` fails on it. The bootstrap re-run is idempotent; run it after initial setup
> and after onboarding any new device. Verify with `GET /<db>/_security` that
> `couchdbpipeline` is back under `members.names`.

### Adding another device (join an existing setup)

For the **second and later** devices you don't re-enter the server details — you join
using a **Setup URI** generated on an already-configured device (LiveSync's **Copy
setup URI**, shown as a **QR code** for mobile). The URI carries the connection and
sync settings, so there's no manual URI/username/password entry and no full wizard:

1. **Create the vault** — Obsidian → **Create new vault** → name it → **Create**.
2. **Install the plugin** — Settings → **Community Plugins** → **Browse** →
   **Self-hosted LiveSync** → **Install** → **Enable**.
3. Choose **"I am adding a device to an existing synchronization setup."**
4. **Mobile:** **Scan QR Code** and follow the instructions. **Desktop/other:** choose
   **Use a Setup URI** and paste the URI instead.
5. Choose **"My remote server is already set up."** → **"I want to join this device."**
6. **Restart and Fetch Data.**
7. **Overwrite all with remote files, and delete local files not on remote.** (The new
   device's vault is empty, so remote is the source of truth — the opposite of the
   first-device choice.)
8. **No, never warn.**
9. **Sync Settings** tab → set the same options as the first-device flow above (Sync
   Mode **Periodic and on events** + the five **Sync on …** toggles).

> **iOS needs an HTTPS CouchDB URL** — the Setup URI must point at a TLS route, not plain
> HTTP (see "On a server"). And as with any onboarding, **re-run the CouchDB bootstrap
> afterward** (see the warning above) — joining a device can reset `_security`.

## No CPU or GPU / nothing to run the LLM on?

The PII sanitization step uses a local Ollama model (`SANITIZE_MODEL`, default
`phi4-mini`), which I run on a 4 CPU server. If you can't run Ollama, set in `.env`:

```ini
SANITIZE_SKIP_LLM=true          # skip LLM PII detection (context redaction still runs)
EMBEDDING_PROVIDER=openai       # embed via OpenAI instead of a local model
EMBEDDING_MODEL=text-embedding-3-small
EMBEDDING_DIMENSIONS=1536
```

With both of those set, **nothing needs Ollama** — delete the `ollama`
service from `docker-compose.yaml` and the `OLLAMA_*` lines from `.env`.

To compare models before committing to one, see **Testing the models** below.

## Redaction context (the known-secrets list)

`redaction_context.md` is how you tell the sanitizer about PII it can't be expected to guess —
the specific names, addresses, account numbers, phone numbers, and passwords that must
**always** be masked before a note is embedded. Unlike the phi4-mini scan (which only *flags*
unknown PII for you to review), every value listed here is **deterministically redacted** on
every run, over the whole note, regardless of the context-window limits above.

It's a single note — `Pipeline/redaction_context.md` — that lives **only in your
`private-vault`** (never embedded, never searched). Each value is stored **encrypted**
(AES-256-GCM), so the note stays safe even though it syncs through CouchDB like any other. A
ready-to-copy template ships at
[`pipeline/redaction_context.md.example`](pipeline/redaction_context.md.example) — copy it into
`private-vault` as `Pipeline/redaction_context.md` and add your entries.

**1. Create the key** (once — this is Bootstrap step 3). A 32-byte AES-256 key at
`pipeline/redaction_key.txt`:

```bash
openssl rand -hex 32 > pipeline/redaction_key.txt
```

The same file is read both inside the pipeline image and by the host-side `tools/` scripts.
Keep a recovery copy (e.g. a password manager) — **regenerating the key invalidates every
existing entry**, so you'd have to re-encrypt them all. See `secrets/README.md` for rotation
details.

**2. Add a value.** Run the interactive encrypter in the tools container; it prompts for the
value (and an optional label) and prints an encrypted bullet line:

```bash
docker exec -it memory-vault-tools python3 tools/encrypt_pii.py
```

Paste that line into `redaction_context.md` in your **private-vault**, under an `## Entries`
heading. The file is just a list of hyphen-bullet lines — one encrypted value each, with an
optional `# comment` for your own reference:

```markdown
## Entries
- <base64-encrypted-value>  # home address
- <base64-encrypted-value>  # primary SSN
```

The sanitizer reads **every `- ` line** (a wrong bullet like `*`, or a missing space after the
dash, is skipped with a warning), decrypts it, and redacts all matches — it derives a few
casing/spacing variants per value so near-matches are caught too. New entries take effect on
the next pipeline run.

**3. Read a value back.** Decrypt a single stored line to confirm what it holds:

```bash
docker exec memory-vault-tools python3 tools/decrypt_pii.py "<base64-encrypted-value>"
```

> **Fail-closed:** if **any** entry fails to decrypt (wrong/rotated key, or a corrupted line),
> the sanitize run stops with a FATAL error rather than silently embedding un-redacted notes.

## Simplest setup (local Docker)

After the bootstrap steps above you have a working stack on `localhost`. The MCP server listens
on `:8000` — add it to your assistant as a **custom/remote MCP server** at
`http://localhost:8000/mcp`:

- **Claude Code:** `claude mcp add --transport http memory-vault http://localhost:8000/mcp`
- **Claude Desktop:** add it under **Settings → Connectors → Add custom connector**.
- **Remote clients (claude.ai, ChatGPT):** connect the same way, but they need the server exposed
  over **HTTPS with OAuth** first — see [On a server](#on-a-server) and
  [OAuth with Authentik](#oauth-with-authentik-optional).

> **Set up your redaction list first.** Before this first index, add any known secrets/PII to
> `redaction_context.md` (see [Redaction context](#redaction-context-the-known-secrets-list)). The
> pipeline only redacts what's listed **at the time a note is processed** — secrets you add later
> won't retroactively scrub already-indexed notes (you'd have to rewind with `reset_sanitize_seq.py`
> and re-run). Setting them up now avoids that.

Run the pipeline once by hand to index existing notes:

```bash
docker exec memory-vault-tools /app/tools-server/run_pipeline.sh
```

That's the whole loop: write in Obsidian → it syncs → the pipeline indexes it →
ask your AI assistant.

**Confirm it worked.** A clean run ends with no `ERROR`/`FATAL` line and a per-vault processed
count. Check the server and its dependencies are healthy:

```bash
curl http://localhost:8000/ready   # CouchDB + Qdrant reachable -> all "ok"
```

Then ask your assistant something you already know is in your notes. If a search comes back
empty, the most common reason is timing: **a note isn't searchable until a pipeline run has
processed it** — add notes, then run the pipeline (or wait for the nightly cron).

## PII scan sizing (`OLLAMA_NUM_CTX` / `OLLAMA_NUM_PREDICT` / `OLLAMA_TEMPERATURE`)

The LLM PII scan (`phi4-mini`) runs on the **full note text**, so three `.env`
knobs bound each Ollama call (the same three are read by the `model_tests`
benchmark, so it stays a faithful proxy for the pipeline):

| Var | Default | What it does |
|-----|---------|--------------|
| `OLLAMA_NUM_CTX` | `32768` | Context window in **tokens** (\~95–125k chars). Notes larger than this have their tail truncated and left unscanned by the LLM — but the pipeline detects this (from the note's length) and posts a **Slack heads-up** naming the note, so it isn't silent. phi4-mini supports up to `131072`; raise it if you keep very long notes. Costs \~128 KB of KV-cache RAM per token, allocated whenever the model is loaded (e.g. `32768` ≈ 4 GB). |
| `OLLAMA_NUM_PREDICT` | `1024` | Max **output** tokens. Bounds a runaway/looping model to 1024 tokens (\~2 min on a CPU-only host at \~9 tok/s) instead of letting it run to the `OLLAMA_TIMEOUT` ceiling (the 10-min stall seen on some inputs). A real PII result is a `PII_FOUND` line plus a few `ITEM` lines — far under 1024 — so legitimate findings are never clipped. |
| `OLLAMA_TEMPERATURE` | `0` | Decoding temperature. `0` = greedy/deterministic: the **same note always yields the same redaction**, which is what a privacy tool wants. PII detection is an extraction task, not creative generation, so sampling only adds run-to-run variance; `0` also removes flip-flopping on borderline cases and lets the `model_tests` benchmark act as a real regression gate. Leave at `0` unless you have a specific reason to sample. |

Ollama's *runtime* default context (\~2–4k tokens) is far below phi4-mini's
capacity, which used to truncate any note over \~7k chars. Note that
**context-based redaction** (known names/addresses from `redaction_context.md`)
always runs over the whole note regardless of these limits — truncation only
affects the phi4-mini scan for *unknown* PII.

## Provider retry (transient errors)

Both remote calls in the pipeline — the embedding provider (`embed.py`, OpenAI or
Ollama) and the phi4-mini PII scan (`sanitize.py`, Ollama) — **retry transient
failures with backoff** before failing a run, so a momentary blip no longer stops
the nightly pipeline (a single OpenAI `503` mid-run used to kill it and require a
manual rerun). What's transient vs fatal:

- **Retried:** HTTP `429` (rate limited) and `5xx` (server errors), plus
  connection resets / timeouts (e.g. an owned Ollama container restarting or
  reloading its model). A server `Retry-After` header is honored (capped).
- **Fails fast, no retry:** HTTP `4xx` other than `429` (bad API key/request) and
  any non-network error — retrying those only delays the alert. On exhaustion the
  run alerts to Slack and stops; because the pipeline is resumable, a rerun skips
  already-completed parents.

| Var | Default | What it does |
|-----|---------|--------------|
| `EMBED_RETRY_DELAYS` | `15,30,60,120` | Comma-separated backoff waits (seconds) for the embedding provider; the number of values = retries (5 attempts / ~225 s total). Tuned for an **external** API — long enough to ride out a rate-limit window or a transient 5xx. |
| `SANITIZE_RETRY_DELAYS` | `15,30,45` | Backoff waits for the phi4-mini/Ollama PII scan (4 attempts / ~90 s). Shorter because Ollama is **self-hosted** — a restart or model reload heals in seconds, so a genuinely-down Ollama still surfaces quickly. |
| `RETRY_AFTER_MAX` | `300` | Ceiling (seconds) on a server-provided `Retry-After`, so a wrong/hostile header can't stall a run indefinitely. |

A malformed value falls back to the default rather than disabling retry. All three
are optional; the defaults above are what the pipeline uses if they're unset.

## Nightly pipeline (cron)

The tools container runs the pipeline on a schedule via `PIPELINE_CRON` in `.env`
(5-field cron, default `0 2 * * *` = 2 AM nightly). Set it empty to disable the
schedule (the container stays up so you can still run it by hand). Each run does
`sanitize → embed → cleanup` and sends a Slack alert on failure if
`SLACK_WEBHOOK` is configured.

**Large / staged backfills.** For a big one-time or staged backfill, set
`PIPELINE_CRON=` (empty) first so cron doesn't fire mid-run, and drive the pipeline by
hand. A couple of practicalities:

- Run long backfills in **tmux** so an SSH drop doesn't kill them: `tmux new -s vault`
  (detach `Ctrl-b d`, reattach `tmux a -t vault`).
- Manual `run_pipeline.sh` output does **not** reach `docker logs` (only cron runs do) —
  `tee` it: `docker exec memory-vault-tools /app/tools-server/run_pipeline.sh 2>&1 | tee ~/pipeline-$(date +%Y%m%d-%H%M%S).log`.

## Slack alerts (optional)

If you configure a Slack **incoming webhook**, each pipeline run reports what it did — otherwise
it runs silently. You get four kinds of message:

- **Redaction summary** — what was masked this run. Only each value's **length and occurrence
  count** is sent, never the content itself, so nothing sensitive reaches Slack.
- **Unknown-PII suggestions** — anything the local LLM scan flagged that isn't in
  `redaction_context.md` yet, so you can decide whether to add it (this is your privacy-review
  loop).
- **Truncation heads-up** — names any note too long to be fully scanned (see PII scan sizing).
- **Failure alerts** — if `sanitize → embed → cleanup` errors out.

**Set it up:**

1. In Slack, create an **Incoming Webhook** — [api.slack.com/apps](https://api.slack.com/apps) →
   **Create New App** → **From scratch** → enable **Incoming Webhooks** → **Add New Webhook to
   Workspace** → pick a channel → copy the URL (`https://hooks.slack.com/services/…`).
2. Give it to memory-vault as a secret: put the URL in `secrets/slack_webhook` (the shipped
   `.env.example` already points `SLACK_WEBHOOK_FILE=/run/secrets/slack_webhook` at it), or set
   `SLACK_WEBHOOK` directly in `.env`. Leave both unset to disable all alerts.

## Tracing the MCP server (optional)

The MCP server can emit **OpenTelemetry** traces for every tool call, annotated with
**OpenInference** attributes — the vocabulary LLM trace viewers understand. Sent to a viewer
like [Arize Phoenix](https://phoenix.arize.com/), a search renders as what it actually is: an
embedding step, a retrieval step, and the documents that came back with their scores. Sent to a
generic backend (Tempo/Jaeger/Grafana) the same spans are ordinary spans, useful for latency work.

**It is off by default.** Setting `OTEL_EXPORTER_OTLP_ENDPOINT` is the only switch; leave it
unset and no spans are produced and no exporter is configured.

```ini
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318   # OTLP/HTTP; the switch
OTEL_SERVICE_NAME=memory-vault-mcp                       # optional
MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS=4000                 # optional, see below
```

The MCP container also has to *reach* that collector — on Docker that usually means adding the
collector's network to the `memory_vault_mcp` service in your compose override.

**What you get.** One trace per tool call:

```
search_notes                    (CHAIN)     query, scope filters, documents + scores
├── embed_query                 (EMBEDDING) model name, query text, vector dimensions
├── retrieve                    (RETRIEVER) expansion rounds, final limit, unique parents
└── fetch_parents               (CHAIN)     parents fetched, characters returned
```

`get_note`, `list_notes_by_metadata`, `update_project_note` and `save_chat_history` each get a
`TOOL` span too. Because `httpx` is auto-instrumented, every CouchDB / Qdrant / embedding-provider
call appears as its own child span — so a slow search shows you *which* dependency was slow.

**What's deliberately NOT traced:**

- **The nightly pipeline.** `sanitize.py` / `embed.py` / `cleanup.py` are not instrumented. They
  already log per-run/per-note timings and counts with a run id, and — more importantly —
  `sanitize.py` is the one place that handles **pre-redaction** note text and the raw output of
  the PII scan. Neither should ever reach a trace store.
- **Embedding vectors.** Only a vector's dimensionality is recorded, never its 1536 floats.
- **Token counts.** This server never generates — it only embeds — so the only measurable token
  count is the handful of tokens per query embed, which tells you nothing actionable. The number
  that *is* worth watching is recorded instead: `memory_vault.returned_chars`, the character
  volume a search injects into your assistant's context.

**Content on spans — know what you're switching on.** Traces carry the query text, the retrieved
note content, and the content written by `update_project_note` / `save_chat_history`. That content
is either already redacted (retrieved parent chunks have been through `sanitize.py`) or is text the
assistant just composed and wrote to your vault verbatim anyway — so tracing adds no new *class* of
data. It does add a **copy**, in whatever store your collector feeds. Keep that store on your own
network, and treat it as being as sensitive as the vault itself. Every content attribute is capped
at `MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS` (default 4000 — one parent chunk) and carries a `.length`
attribute with the true size, so a truncated value is never mistaken for a short one. Set the cap
to `0` to record no content at all while keeping ids, scores and timings.

## On a server

The local setup binds the MCP server to `0.0.0.0:8000` with **no auth** — fine
behind a trusted network, not for the open internet. To expose it:

- Put it behind a reverse proxy (TLS).
- Enable OAuth (Authentik) — see **[OAuth with Authentik](#oauth-with-authentik-optional)**
  below. **Required** in `.env`: `AUTHENTIK_ISSUER`, `AUTHENTIK_AUDIENCE`, `MCP_SERVER_URL`, `AUTHENTIK_JWKS_URI` + `AUTHENTIK_HOST`. The server validates bearer tokens (RS256), checks
  issuer + audience, and handles JWKS rotation.
- Keep CouchDB (`:5984`) and Qdrant (`:6333`) off the public internet.
- **Restrict the OpenAI key to embeddings only** — a Restricted key with `/v1/embeddings`
  allowed and everything else set to None. Limits the blast radius if it ever leaks.

The repo ships a `docker-compose.override.yaml.example` for exactly this: it puts
the stack behind a reverse proxy with network segmentation and removes the
published host ports. If you use it (copy it to `docker-compose.override.yaml`),
note two things:

1. **Pre-create the external networks before `docker compose up`.** The override
   attaches to two networks declared `external: true`, which Compose will *not*
   create — `up` hard-fails with `network proxy not found` if they're missing:
   ```bash
   docker network create --internal proxy   # where the reverse proxy reaches MCP; inbound only, no egress
   docker network create external            # outbound internet for services that need it
   ```
   (The `internal` backplane is created automatically — nothing to pre-create.)
2. **`localhost:8000` no longer works.** The override does `ports: !reset []` on
   MCP (and Qdrant/Ollama), so MCP publishes no host port — it's reachable only
   through the reverse proxy or from inside the Docker network. Point your
   assistant at the proxy's hostname instead, and health-check from within the
   network, e.g.
   `docker exec memory-vault-mcp python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready')"`.

## OAuth with Authentik (optional)

To require authentication on the public MCP endpoint, memory-vault acts as an OAuth
**resource server** and validates bearer tokens issued by **Authentik** (the authorization
server). Set `AUTHENTIK_ISSUER` in `.env` to turn it on; leave it unset for local/no-auth use.

### 1. Create an OAuth2/OpenID Provider

In Authentik → **Applications → Providers → Create → OAuth2/OpenID Provider**:

| Field | Value |
|-------|-------|
| Authorization flow | `default-provider-authorization-explicit-consent` |
| Client type | **Confidential** |
| Redirect URIs | your MCP client's OAuth callback(s) — e.g. Claude's `https://claude.ai/api/mcp/auth_callback`. Each client has its own; add one per client. |
| Signing Key | an **RS256** certificate (e.g. the authentik self-signed cert) — **required**; the verifier only accepts RS256. |
| Access token validity | **`hours=12`** — Authentik's `minutes=5` default causes constant reconnection prompts in MCP clients. |
| Refresh token validity | `days=30` (raise if you like). |
| Scopes | `openid`, `profile`, `email`, `offline_access` (`offline_access` is what issues refresh tokens). |
| Issuer mode | **Each provider has a different issuer, based on the application slug.** |
| Encryption key | leave **empty** — the server validates a *signed* JWT via JWKS; enabling JWE encryption would break it. |

Note the generated **Client ID** — it becomes `AUTHENTIK_AUDIENCE` below.

### 2. Create an Application

**Applications → Applications → Create**: give it a name, a **slug** (this drives the issuer
URL — `https://<authentik>/application/o/<slug>/`), and select the provider from step 1.
Optionally add a **group/policy binding** to restrict who can obtain a token — with no binding,
any user in your Authentik can authenticate.

### 3. User / access

No dedicated user is required — clients authenticate as an existing Authentik user, or you can
use a **service account**. If you added a group binding in step 2, make sure that user (or
service account) is a member of the group. The MCP server does **not** check *which* user a
token belongs to — only the issuer, audience, and signature — so any valid token for this
application is accepted.

### 4. Configure `.env` and restart

| Var | Value |
|-----|-------|
| `AUTHENTIK_ISSUER` | `https://<authentik>/application/o/<slug>/` (the provider's "OpenID Configuration Issuer") |
| `AUTHENTIK_AUDIENCE` | the provider's **Client ID** (must match the token's `aud`) |
| `MCP_SERVER_URL` | the MCP server's public URL |
| `AUTHENTIK_JWKS_URI` / `AUTHENTIK_HOST` | The MCP container fetches Authentik's signing keys (JWKS) to validate tokens. In a typical self-hosted setup the container can't reach the issuer's public URL, so these are **required**: set `AUTHENTIK_JWKS_URI` to a JWKS/issuer URL the container *can* reach (internal Docker / LAN), and `AUTHENTIK_HOST` to the public hostname to send as the `Host:` header (so TLS/vhost routing resolves). Without them the OAuth handshake fails and the assistant can't connect. |

Then recreate the MCP container to load the new env (env-only — no rebuild):

```bash
docker compose up -d memory_vault_mcp
```

A clean start logs `AuthentikTokenVerifier initialized (…)`. If `AUTHENTIK_AUDIENCE` is unset,
the server fails to start with `AUTHENTIK_AUDIENCE is required`.

### Gotchas

- **`AUTHENTIK_AUDIENCE` must equal the Client ID** (or whatever ends up in the token's `aud`),
  or every token is rejected. If auth fails, `docker logs memory-vault-mcp` prints
  `Audience mismatch: <aud>` — set `AUTHENTIK_AUDIENCE` to that value.
- **RS256 only.** If you switch Authentik to an EC signing cert (ES256), token validation breaks
  until the verifier's allowed algorithms are updated to match.
- **`offline_access` scope** is required for refresh tokens — without it, clients re-authenticate
  constantly regardless of the refresh-token validity.
- **Issuer must be per-slug** ("different issuer based on application slug") so the token's `iss`
  matches `AUTHENTIK_ISSUER` exactly.

## Backups & updates

**What to back up.** Your **Obsidian vaults are the source of truth** — everything else is
derived. Qdrant (vectors) and `pipeline-state` (sanitized chunks) can be **rebuilt from scratch**
by re-running the pipeline, so they don't strictly need backing up. What you *must* keep safe:

- **Your notes** — the vaults. LiveSync already replicates them to every device and to CouchDB;
  for a real backup, snapshot the CouchDB data volume (or keep an offline Obsidian copy).
- **The redaction key** (`pipeline/redaction_key.txt`) — **irreplaceable.** Lose it and you can't
  decrypt `redaction_context.md`. Keep a recovery copy in a password manager.
- **`.env` and `secrets/`** — your configuration and credentials.

**Updating.** Pull the latest code and rebuild the images:

```bash
git pull
docker compose up -d --build
```

If you **change the embedding model**, existing vectors are stale — mark notes for re-embedding,
then re-run the pipeline:

```bash
docker exec memory-vault-tools python3 tools/reset_embedding_flag.py my-vault
docker exec memory-vault-tools python3 tools/reset_embedding_flag.py llm-memory
docker exec memory-vault-tools /app/tools-server/run_pipeline.sh
```

(Changing the embedding **dimensions** also means the Qdrant collection has to be recreated —
tear it down with `wipe/`, then re-run bootstrap and the pipeline.)

## Tools

`tools/` — operational helpers (run inside the tools container):

| Tool | Purpose |
|---|---|
| `encrypt_pii.py` / `decrypt_pii.py` | Manage the encrypted `redaction_context.md` in private-vault — the list of known secrets/PII (names, addresses, account numbers) the sanitizer **always** redacts, independent of the LLM scan. `encrypt_pii.py` is interactive: it prompts for a value (and an optional comment) and prints an AES-256-GCM–encrypted bullet line to paste under `## Entries` in `redaction_context.md`. `decrypt_pii.py <base64>` decrypts one stored entry back to plaintext to verify it. Both read the key from `pipeline/redaction_key.txt`. |
| `reset_embedding_flag.py <vault>` | Mark a vault's parents un-embedded so `embed.py` re-embeds them (e.g. after changing the embedding model). |
| `reset_sanitize_seq.py <vault>` | Rewind the sanitize checkpoint to reprocess notes. |

`bootstrap/` sets things up; `wipe/` **tears data down (destructive)** — drops the Qdrant
collection / pipeline-state / CouchDB data so you can re-index from scratch; `diagnostics/`
**probes a live MCP server** — runs auth / search / `get_note` round-trips and writes results
to `diagnostics/results/` (gitignored).

## Testing

Most users only need **Testing the models** (below) to pick the sanitize / embedding models
that suit their hardware. The `automated_tests/` suites are for development and regression —
run them if you're changing the code; each directory has a **README explaining every file and
how to run it**, see `automated_tests/README.md` and `model_tests/README.md`.

**Testing the models** (`model_tests/`) — pick the best sanitize / embedding
model for *your* hardware against fixed synthetic notes:

```bash
docker exec memory-vault-tools python3 model_tests/sanitize_test.py    # PII-detection quality
docker exec memory-vault-tools python3 model_tests/embedding_test.py   # retrieval quality
```

- **`sanitize_test.py`** scores **PII detection**. It runs each model in the script's
  `MODELS` list through the *same* PII prompt and `.env` knobs
  (`OLLAMA_NUM_CTX` / `OLLAMA_NUM_PREDICT` / `OLLAMA_TEMPERATURE`) the pipeline uses, over a
  fixed synthetic note set, and grades each on catching the expected PII without false
  positives. Each model is pulled, tested, then deleted again — **except** the one matching
  `SANITIZE_MODEL` in `.env`, which is kept installed. Edit the `MODELS` list to change the
  line-up (put your production model in it to include it in the comparison).
- **`embedding_test.py`** scores **retrieval quality**. It reads its test notes — the
  `embed_test_*` fixtures — from your `my-vault`, so **first copy
  `model_tests/test_notes/embed_test_*.md` into `my-vault` and let LiveSync sync them**
  (otherwise it exits with "No test notes found"). It then embeds those notes and runs a set of
  queries against each model in the script's `OLLAMA_MODELS` list, checking
  whether the right note comes back as the **top-1** match and recording the similarity scores
  (so you can see how close genuine matches land to the production `0.7` threshold). **OpenAI
  is tested only if `OPENAI_API_KEY` is set** — otherwise it prints *"Skipping OpenAI"* and
  compares the local models alone (no pull/delete needed for OpenAI). Local models are pulled
  and removed after testing, except `EMBEDDING_MODEL` when `EMBEDDING_PROVIDER=ollama`.

Results are written to `model_tests/*_results.json` (already-tested models are
skipped — delete the entry to re-test). The OpenAI embedding test costs a few
cents; the local models are free but pull a few GB each.

## Troubleshooting

- **A note isn't showing up in search.** It's only searchable after a pipeline run has processed
  it — run `run_pipeline.sh` or wait for the nightly cron. The same applies to Briefs /
  conversations the assistant writes back. First confirm LiveSync actually synced the note to
  CouchDB (it must reach `my-vault` / `llm-memory` before the pipeline can see it).
- **A pipeline run failed.** Read the logs — **cron** runs go to `docker logs memory-vault-tools`;
  a **manual** `docker exec … run_pipeline.sh` prints to your terminal only (tee it). A
  `FATAL … failed to decrypt` means the redaction key changed or a `redaction_context.md` entry is
  corrupt (see [Redaction context](#redaction-context-the-known-secrets-list)). Transient provider
  errors retry with backoff and, on exhaustion, alert Slack and stop — reruns are resumable
  (already-done parents are skipped).
- **`sanitize.py` suddenly can't read a vault (permission errors).** LiveSync's **Run Doctor**
  resets CouchDB `_security` and strips the pipeline user. Re-run `bootstrap/bootstrap_couchdb.sh`
  (see the ⚠️ under [Setting up LiveSync](#setting-up-livesync-per-device)); verify with
  `GET /<db>/_security`.
- **The MCP client won't connect.** Local: confirm the container is up and
  `curl http://localhost:8000/ready` succeeds. Remote/OAuth: `docker logs memory-vault-mcp`
  showing `Audience mismatch: <aud>` → set `AUTHENTIK_AUDIENCE` to that value; constant
  re-authentication → missing `offline_access` scope (or too-short token validity); the container
  can't reach the issuer → set `AUTHENTIK_JWKS_URI` / `AUTHENTIK_HOST` (see
  [OAuth with Authentik](#oauth-with-authentik-optional)).
- **Search results feel off.** Search is by *meaning*, not keywords — for exact strings or IDs use
  Obsidian's own search. Matches below the `0.7` score threshold are filtered out; if genuine
  matches are getting dropped, compare embedding models with `model_tests/embedding_test.py`.
- **iOS won't sync.** LiveSync on iOS needs an **HTTPS** CouchDB URL, not plain HTTP (see
  [On a server](#on-a-server)).
- **A Qdrant telemetry `ERROR` on startup.** Harmless (blocked outbound telemetry); already
  silenced by `QDRANT__TELEMETRY_DISABLED=true` in `docker-compose.yaml`.

## Layout

| Dir | What |
|---|---|
| `pipeline/` | sanitize → embed → cleanup |
| `mcp-server/` | the MCP server (search + write tools) |
| `tools-server/` | container entrypoint + `run_pipeline.sh` (cron host) |
| `bootstrap/` · `wipe/` | setup / teardown |
| `couchdb/` | CouchDB config templates |
| `tools/` · `diagnostics/` | operational helpers + live MCP probes |
| `automated_tests/` · `model_tests/` | test suites + model benchmarks |

## Future enhancements

Ideas not yet built:

- **Line numbers in the redaction alert.** The "Redactions Applied" Slack alert reports only a value's length and occurrence count (deliberately — no content or context leaks to Slack). That makes a redaction hard to locate in a large note. A cheap, leak-free improvement: include the **line number(s)** of each redacted value so you can jump straight to it. `apply_context_redactions()` already has the match position; computing the line against the **raw note text** (`content`, frontmatter included) — `content[:m.start()].count("\n") + 1` over `re.finditer(re.escape(value), content)` — matches Obsidian's own line numbering exactly, with no frontmatter math. It's ~3 additive touch points (compute in `apply_context_redactions`, carry through the length-only transform in `sanitize_vault`, render in `send_redaction_summary_alert`). Line *positions* aren't content, so this stays consistent with the "no leak to Slack" policy. Note: Obsidian has no built-in go-to-line (desktop needs a community plugin; mobile has none), so the numbers help most on desktop. The same idea could later extend to the phi4-mini "possible PII" alerts, which today aren't located back into the note at all.

## License

Source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE):
free to use, modify, and share for **noncommercial** purposes. Commercial rights
are reserved by the copyright holder — contact the author for commercial use.
