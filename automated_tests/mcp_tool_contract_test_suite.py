#!/usr/bin/env python3
"""
mcp_tool_contract_test_suite.py — PROTOCOL-level tests for the MCP tool layer.

The other MCP suites call the vault functions directly as Python. That can never
catch a bug in what actually goes over the wire, and one shipped: get_note,
update_project_note and save_chat_history were annotated `-> dict`. With a bare
`dict` the MCP SDK advertises NO outputSchema and sends NO structuredContent —
only a JSON text block. Claude reads the text block and worked; ChatGPT reads
structuredContent and rendered every one of those results as `{}`, even though
the server had returned the full 44 KB note.

So this suite registers the REAL tool modules (tools/*.py) on a fresh FastMCP
server and talks to it through a real MCP client session (in-memory transport),
then asserts the wire contract every client depends on:

  A  every tool advertises an outputSchema
  B  every tool returns structuredContent that matches what the vault returned,
     AND still returns the text block (what Claude reads)
  C  get_note's returned-error path (`{"error": ...}`) still reaches the client
     as structured data, not as `{}`
  D  a raised exception still surfaces as an MCP error (isError) with the message
  E  a large note (~45 KB) round-trips intact through structuredContent
  F  SDK canary: a bare `-> dict` tool still gets no structuredContent. If this
     ever flips, the SDK changed behaviour — re-check the tool annotations.

No live services: the vault is a fake, so this never touches real data and makes
no network call. Runs in the MCP container (it needs the mcp SDK):

    docker exec -w /app memory-vault-mcp python automated_tests/mcp_tool_contract_test_suite.py
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session as connect

from tools import register_all_tools

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        print(f"  ✓ {name}")
        passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + str(detail)) if detail else ''}")
        failed += 1


def section(n):
    print(f"\n=== {n} ===")


# ---------------------------------------------------------------------------
# Fake vault — stands in for VaultFetcher. Returns canned data shaped like the
# real thing; `note_override` / `raise_on` let a test steer one call.
# ---------------------------------------------------------------------------
BIG_CONTENT = ("Lorem ipsum dolor sit amet, ünïcödé ✓ — " * 1200)[:45_000]

NOTE = {
    "doc_id": "notes/example.md",
    "vault": "my-vault",
    "path": "Notes/Example.md",
    "title": "Example",
    "ctime": "2026-12-02T15:57:46Z",
    "mtime": "2026-12-02T15:57:46Z",
    "sanitized_at": "2026-12-02T16:04:18+00:00",
    "content": "hello from example",
}
SEARCH_ROW = {
    "parent_id": "p:notes/example.md:parent:0",
    "doc_id": "notes/example.md",
    "path": "Notes/Example.md",
    "vault": "my-vault", "root": "notes", "category": "",
    "ctime": "2026-12-02T15:57:46Z", "mtime": "2026-12-02T15:57:46Z",
    "score": 0.61, "content": "chunk text",
}
LIST_ROW = {"doc_id": "notes/example.md", "path": "Notes/Example.md",
            "vault": "my-vault"}
UPDATE_RESULT = {"status": "updated", "doc_id": "briefs/x.md", "chunks_written": 1}
SAVE_RESULT = {"status": "saved", "doc_id": "conversations/2026/12/02/x.md"}


class FakeVault:
    def __init__(self):
        self.note_override = None
        self.raise_on = None

    def _maybe_raise(self, name):
        if self.raise_on == name:
            raise RuntimeError(f"boom in {name}")

    async def get_note(self, doc_id):
        self._maybe_raise("get_note")
        return self.note_override if self.note_override is not None else dict(NOTE)

    async def search_notes(self, query, vault=None, **kw):
        self._maybe_raise("search_notes")
        return [dict(SEARCH_ROW)]

    async def search_notes_more(self, query, vault=None, **kw):
        self._maybe_raise("search_notes_more")
        return [dict(SEARCH_ROW)]

    async def list_notes_by_metadata(self, vault, path_prefix=None, limit=50):
        self._maybe_raise("list_notes_by_metadata")
        return [dict(LIST_ROW)]

    async def update_project_note(self, doc_id, content):
        self._maybe_raise("update_project_note")
        return dict(UPDATE_RESULT)

    async def save_chat_history(self, content, conversation_name=None, title=None,
                                tags=None, date=None):
        self._maybe_raise("save_chat_history")
        return dict(SAVE_RESULT)


# tool name -> (arguments, expected structuredContent)
CALLS = {
    "get_note": ({"doc_id": NOTE["doc_id"]}, NOTE),
    "search_notes": ({"query": "q", "vault_filter": "my-vault"}, {"result": [SEARCH_ROW]}),
    "search_notes_more": ({"query": "q", "vault_filter": "my-vault"}, {"result": [SEARCH_ROW]}),
    "list_notes_by_metadata": ({"vault_filter": "my-vault"}, {"result": [LIST_ROW]}),
    "update_project_note": ({"doc_id": "briefs/x.md", "content": "c"}, UPDATE_RESULT),
    "save_chat_history": ({"content": "c"}, SAVE_RESULT),
}


def _text_json(result):
    """Parse the text block(s) back to JSON — the path Claude reads. A list tool
    emits one text block per item; a dict tool emits one block."""
    texts = [b.text for b in result.content if getattr(b, "type", None) == "text"]
    parsed = [json.loads(t) for t in texts]
    return parsed[0] if len(parsed) == 1 else parsed


async def main():
    fake = FakeVault()
    server = FastMCP("contract-test")
    register_all_tools(server, fake)

    async with connect(server._mcp_server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

        section("A: every tool advertises an outputSchema")
        check("all six tools are registered", set(tools) == set(CALLS),
              f"got {sorted(tools)}")
        for name in CALLS:
            check(f"{name} has an outputSchema",
                  name in tools and tools[name].outputSchema is not None)

        section("B: structuredContent matches the vault result; text block still present")
        for name, (args, expected) in CALLS.items():
            r = await client.call_tool(name, args)
            check(f"{name}: not an error", r.isError is False, r.content)
            check(f"{name}: structuredContent is populated (not None / not empty)",
                  bool(r.structuredContent), r.structuredContent)
            check(f"{name}: structuredContent equals what the vault returned",
                  r.structuredContent == expected, r.structuredContent)
            tj = _text_json(r)
            want_text = expected["result"] if set(expected) == {"result"} else expected
            if isinstance(want_text, list) and len(want_text) == 1:
                want_text = want_text[0]
            check(f"{name}: text block still carries the same data (Claude path)",
                  tj == want_text, tj)

        section("C: get_note returned-error path reaches the client as data, not {}")
        fake.note_override = {"error": "Note 'nope.md' is not available yet — not sanitized."}
        r = await client.call_tool("get_note", {"doc_id": "nope.md"})
        fake.note_override = None
        check("structuredContent carries the error field",
              (r.structuredContent or {}).get("error", "").startswith("Note 'nope.md'"),
              r.structuredContent)
        check("error message is also in the text block",
              "not available yet" in (r.content[0].text if r.content else ""))

        section("D: a raised exception surfaces as an MCP error with its message")
        for name, (args, _) in CALLS.items():
            fake.raise_on = name
            r = await client.call_tool(name, args)
            fake.raise_on = None
            text = " ".join(getattr(b, "text", "") for b in r.content)
            check(f"{name}: isError=True and message preserved",
                  r.isError is True and f"boom in {name}" in text, text[:200])

        section("E: a ~45 KB note round-trips intact through structuredContent")
        fake.note_override = dict(NOTE, content=BIG_CONTENT)
        r = await client.call_tool("get_note", {"doc_id": NOTE["doc_id"]})
        fake.note_override = None
        sc = r.structuredContent or {}
        check("content length preserved", len(sc.get("content", "")) == len(BIG_CONTENT),
              len(sc.get("content", "")))
        check("content is byte-identical", sc.get("content") == BIG_CONTENT)

    section("F: SDK canary — a bare `-> dict` tool still gets no structuredContent")
    canary = FastMCP("canary")

    @canary.tool()
    async def bare() -> dict:
        return {"a": 1}

    async with connect(canary._mcp_server) as client:
        t = (await client.list_tools()).tools[0]
        r = await client.call_tool("bare", {})
        check("bare `-> dict`: no outputSchema, no structuredContent "
              "(if this fails the SDK changed — revisit tool annotations)",
              t.outputSchema is None and r.structuredContent is None,
              (t.outputSchema, r.structuredContent))


asyncio.run(main())
print(f"\n{'=' * 50}\n  {passed} passed, {failed} failed\n{'=' * 50}")
sys.exit(1 if failed else 0)
