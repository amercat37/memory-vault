# secrets/

Each file here holds **one secret value and nothing else** (no quotes, no
trailing comment — the whole file content is the secret, trailing whitespace is
stripped). They're mounted read-only at `/run/secrets/` in the containers and
referenced by the `*_FILE` variables in `.env`.

By default this folder (`./secrets`) is the mount source. To keep your secrets
somewhere else — a path outside the repo, or a real secret store — set
`SECRETS_DIR` in `.env` (see `.env.example`); it defaults to `./secrets`.

## Setup

Copy each `*.example` to the real filename and replace the placeholder:

```bash
cd secrets
for f in *.example; do cp "$f" "${f%.example}"; done
# then edit each real file with a strong, unique value
```

| File | What it is |
|---|---|
| `couchdb_password`  | CouchDB admin password (user `COUCHDB_USER`). |
| `livesync_password` | Password for the Obsidian LiveSync replication user. |
| `pipeline_password` | Password for the pipeline DB user (sanitize/embed/cleanup). |
| `mcp_password`      | Password for the MCP server's CouchDB user. |
| `openai_api_key`    | OpenAI API key — only if `EMBEDDING_PROVIDER=openai`. |
| `slack_webhook`     | Slack incoming-webhook URL for pipeline failure alerts (optional). |

## The redaction key (the one secret that lives outside this folder)

`pipeline/redaction_key.txt` is a 32-byte **AES-256 key** (64 hex chars on a
single line). It encrypts/decrypts `redaction_context.md` — the list of known
secrets the sanitizer redacts — and is read by `pipeline/sanitize.py` and by the
host-side `tools/encrypt_pii.py` / `tools/decrypt_pii.py`.

It is deliberately **not** in `secrets/` and **not** in `.env`, because it's
handled at a different lifecycle stage than the runtime secrets above:

- The runtime secrets here are bind-mounted read-only into the containers at
  `/run/secrets/` and resolved via the `*_FILE` vars in `.env`.
- The redaction key is read from a fixed path relative to the pipeline source
  (`pipeline/redaction_key.txt`) so the **same** file works both inside the
  pipeline image and for the host tools, which run outside any container (where a
  `/run/secrets/...` path would not exist). It is baked into the pipeline image at
  build time; keep a recovery copy in a password manager.

Setup / regeneration:

```bash
openssl rand -hex 32 > pipeline/redaction_key.txt   # 64 hex chars, no newline issues
```

- ⚠️ **Regenerating the key invalidates `redaction_context.md`.** Re-encrypt the
  context with `tools/encrypt_pii.py` after rotating the key, or you lose the
  ability to decrypt it.
- ⚠️ **Fail-open:** if the key file is missing or invalid, `sanitize.py` disables
  context redaction (it does not abort) — so a botched key means known secrets
  stop being redacted. Verify the key is present and valid after any change.
- This is the **one** secret with its own `.gitignore` rule (`pipeline/redaction_key.txt`)
  rather than the `secrets/*` rule; without it, nothing would keep the key out of git.
- *(Trade-off worth knowing: because it's baked into the image layer, it's
  recoverable from the image — unlike the runtime secrets, which never enter the
  image. Fine for a local image; a leak risk if that image is ever pushed.)*
- *Optional hardening:* after `docker compose build`, you may delete the host copy
  `pipeline/redaction_key.txt` so a plaintext key isn't left in your working tree (it's
  already baked into the image). If you do: **keep your recovery copy**, run
  `tools/encrypt_pii.py` / `tools/decrypt_pii.py` via `docker exec` in the tools container
  (they use the baked-in key), and **restore the key file before any image rebuild** —
  rebuilding without it silently disables context redaction (fail-open, above).

## Important

- The real secret files are **git-ignored** (see `.gitignore`). Only the
  `*.example` placeholders and this README are committed. **Never commit real
  secrets.**
- Generate strong values, e.g.: `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`
- If a secret was ever committed, treat it as compromised: rotate it and scrub
  history before sharing the repo.
