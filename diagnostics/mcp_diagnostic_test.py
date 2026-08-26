#!/usr/bin/env python3
"""
mcp_diagnostic_test.py — Diagnostic test for memory-vault MCP tools 1-4
--------------------------------------------------------------------------
Tests search_notes, search_notes_more, get_note, list_notes_by_metadata
against a live memory_vault_mcp server using the real streamable-http
protocol (initialize -> session ID -> tools/call), same mechanics as the
curl tests already run by hand.

Does NOT test save_chat_history or update_project_note — those write
data and need separate, more careful tests (cleanup, side-effect checks).

Usage:
    python3 mcp_diagnostic_test.py
    python3 mcp_diagnostic_test.py --url http://memory-vault-mcp:8000/mcp
    python3 mcp_diagnostic_test.py --query "doctors visit" --vault my-vault
"""

import argparse
import json
import os
import sys

import httpx

# Result-count ceilings come from the SAME env vars the server reads
# (SEARCH_RESULTS_INITIAL / SEARCH_RESULTS_MORE), not a hard-coded number.
# These were previously fixed at 3, which failed against the current default of
# 5 — the assertion was testing a stale guess rather than the actual contract
# ("never return more than configured"). Reading the config means the check
# follows the deployment instead of drifting from it.
EXPECTED_INITIAL = int(os.getenv("SEARCH_RESULTS_INITIAL", "5"))
EXPECTED_MORE = int(os.getenv("SEARCH_RESULTS_MORE", "5"))


def init_session(base_url: str) -> str:
    """Initialize an MCP session and return the session ID."""
    resp = httpx.post(
        base_url,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "diagnostic-test", "version": "1.0"},
            },
        },
        timeout=30,
    )
    resp.raise_for_status()
    session_id = resp.headers.get("mcp-session-id")
    if not session_id:
        raise RuntimeError(
            f"No mcp-session-id in response headers. Got: {dict(resp.headers)}"
        )
    return session_id


def call_tool(base_url: str, session_id: str, tool_name: str, arguments: dict, call_id: int) -> dict:
    """
    Call an MCP tool and return the parsed result.
    Handles SSE framing (data: ... lines) same as the curl tests.
    """
    resp = httpx.post(
        base_url,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "mcp-session-id": session_id,
        },
        json={
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        timeout=30,
    )
    resp.raise_for_status()

    # Strip SSE framing — server responds with "data: {...}" lines
    raw = resp.text
    json_lines = [
        line[len("data: "):] for line in raw.splitlines()
        if line.startswith("data: ")
    ]
    if not json_lines:
        raise RuntimeError(f"No SSE data lines in response. Raw: {raw[:500]}")

    return json.loads(json_lines[-1])


def extract_results(mcp_response: dict) -> list[dict]:
    """
    Pull structured tool results out of an MCP tools/call response.
    Prefers structuredContent if present (cleaner), falls back to
    parsing the text content blocks as JSON.
    """
    result = mcp_response.get("result", {})
    if result.get("isError"):
        text = result.get("content", [{}])[0].get("text", "unknown error")
        raise RuntimeError(f"Tool returned isError=true: {text}")

    structured = result.get("structuredContent", {}).get("result")
    if structured is not None:
        return structured if isinstance(structured, list) else [structured]

    # Fallback: parse text content blocks
    parsed = []
    for block in result.get("content", []):
        if block.get("type") == "text":
            try:
                parsed.append(json.loads(block["text"]))
            except json.JSONDecodeError:
                parsed.append({"_raw_text": block["text"]})
    return parsed


class TestReport:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    def check(self, condition: bool, description: str):
        if condition:
            self.passed += 1
            print(f"  ✓ {description}")
        else:
            self.failed += 1
            self.failures.append(description)
            print(f"  ✗ {description}")

    def summary(self):
        print()
        print("=" * 60)
        print(f"Results: {self.passed} passed, {self.failed} failed")
        if self.failures:
            print()
            print("Failures:")
            for f in self.failures:
                print(f"  - {f}")
        print("=" * 60)
        return self.failed == 0


def main():
    parser = argparse.ArgumentParser(description="Diagnostic test for memory-vault MCP tools 1-4")
    parser.add_argument("--url", default="http://memory-vault-mcp:8000/mcp", help="MCP server URL")
    parser.add_argument("--query", default="doctors visit", help="Search query to use")
    parser.add_argument("--vault", default="my-vault", help="Vault to filter to")
    args = parser.parse_args()

    report = TestReport()

    print(f"Connecting to {args.url}...")
    try:
        session_id = init_session(args.url)
    except Exception as e:
        print(f"FATAL: Could not initialize session: {e}")
        sys.exit(1)
    print(f"Session: {session_id}")
    print()

    call_id = 2  # 1 was used by initialize

    # =========================================================================
    # Test 1: search_notes
    # =========================================================================
    print("=" * 60)
    print("TEST 1: search_notes")
    print("=" * 60)
    try:
        results = extract_results(call_tool(
            args.url, session_id, "search_notes",
            {"query": args.query, "vault_filter": args.vault},
            call_id
        ))
        call_id += 1

        report.check(isinstance(results, list), "Response is a list")
        report.check(len(results) > 0, f"Returned at least 1 result (got {len(results)})")
        report.check(len(results) <= EXPECTED_INITIAL,
                     f"Returned at most SEARCH_RESULTS_INITIAL={EXPECTED_INITIAL} "
                     f"results (got {len(results)})")

        if results:
            first = results[0]
            required_fields = ["parent_id", "doc_id", "vault", "ctime", "mtime", "score", "content"]
            for field in required_fields:
                report.check(field in first, f"Result has '{field}' field")
            report.check(isinstance(first.get("score"), (int, float)), "score is numeric")
            report.check(len(first.get("content", "")) > 0, "content is non-empty")
            report.check(first.get("vault") == args.vault, f"vault matches filter ({args.vault})")

            parent_ids = [r.get("parent_id") for r in results]
            report.check(len(parent_ids) == len(set(parent_ids)), "No duplicate parent_ids in results")

        search_notes_parent_ids = {r.get("parent_id") for r in results} if results else set()

    except Exception as e:
        report.check(False, f"search_notes raised exception: {e}")
        search_notes_parent_ids = set()
    print()

    # =========================================================================
    # Test 2: search_notes_more
    # =========================================================================
    print("=" * 60)
    print("TEST 2: search_notes_more (same query)")
    print("=" * 60)
    try:
        more_results = extract_results(call_tool(
            args.url, session_id, "search_notes_more",
            {"query": args.query, "vault_filter": args.vault},
            call_id
        ))
        call_id += 1

        report.check(isinstance(more_results, list), "Response is a list")
        report.check(len(more_results) <= EXPECTED_MORE,
                     f"Returned at most SEARCH_RESULTS_MORE={EXPECTED_MORE} "
                     f"results (got {len(more_results)})")

        if more_results:
            more_parent_ids = {r.get("parent_id") for r in more_results}
            overlap = search_notes_parent_ids & more_parent_ids
            report.check(
                len(overlap) == 0,
                f"No overlap with search_notes results (found {len(overlap)} overlapping)"
            )
            required_fields = ["parent_id", "doc_id", "vault", "ctime", "mtime", "score", "content"]
            for field in required_fields:
                report.check(field in more_results[0], f"Result has '{field}' field")
        else:
            print("  (empty list — vault may not have 6+ unique parents for this query, this is valid)")

    except Exception as e:
        report.check(False, f"search_notes_more raised exception: {e}")
    print()

    # =========================================================================
    # Test 3: get_note
    # =========================================================================
    print("=" * 60)
    print("TEST 3: get_note")
    print("=" * 60)

    test_doc_id = None
    try:
        sn_results = extract_results(call_tool(
            args.url, session_id, "search_notes",
            {"query": args.query, "vault_filter": args.vault},
            call_id
        ))
        call_id += 1
        if sn_results:
            test_doc_id = sn_results[0].get("doc_id")
    except Exception:
        pass

    if test_doc_id:
        print(f"  Using doc_id from search results: {test_doc_id}")
        try:
            note = extract_results(call_tool(
                args.url, session_id, "get_note",
                {"doc_id": test_doc_id},
                call_id
            ))
            call_id += 1
            note = note[0] if isinstance(note, list) else note

            report.check("error" not in note, f"Valid doc_id did not return an error ({note.get('error', '')})")
            report.check(note.get("doc_id") == test_doc_id, "Returned doc_id matches request")
            report.check(len(note.get("content", "")) > 0, "content is non-empty")
            report.check("vault" in note, "Result has 'vault' field")
            report.check("path" in note, "Result has 'path' field")
        except Exception as e:
            report.check(False, f"get_note (valid doc_id) raised exception: {e}")
    else:
        print("  SKIPPED valid-doc_id case — no search results to pull a doc_id from")

    print("  Testing invalid/nonexistent doc_id...")
    try:
        bad_note = extract_results(call_tool(
            args.url, session_id, "get_note",
            {"doc_id": "this/does/not/exist/anywhere.md"},
            call_id
        ))
        call_id += 1
        bad_note = bad_note[0] if isinstance(bad_note, list) else bad_note
        report.check("error" in bad_note, "Invalid doc_id returns an 'error' field (not a crash)")
    except Exception as e:
        report.check(
            "error" in str(e).lower() or "not found" in str(e).lower(),
            f"Invalid doc_id handled gracefully (exception was: {e})"
        )
    print()

    # =========================================================================
    # Test 4: list_notes_by_metadata
    # =========================================================================
    print("=" * 60)
    print("TEST 4: list_notes_by_metadata")
    print("=" * 60)

    print("  Testing missing vault_filter (should fail)...")
    try:
        extract_results(call_tool(
            args.url, session_id, "list_notes_by_metadata",
            {},
            call_id
        ))
        call_id += 1
        report.check(False, "Missing vault_filter was rejected (it was NOT — this is a bug)")
    except Exception as e:
        call_id += 1
        report.check(
            True,
            f"Missing vault_filter correctly rejected ({type(e).__name__}: {e})"
        )

    print(f"  Testing vault_filter='{args.vault}', no path_prefix...")
    try:
        notes = extract_results(call_tool(
            args.url, session_id, "list_notes_by_metadata",
            {"vault_filter": args.vault},
            call_id
        ))
        call_id += 1
        report.check(isinstance(notes, list), "Response is a list")
        report.check(len(notes) > 0, f"Returned at least 1 note (got {len(notes)})")
        if notes:
            required_fields = ["doc_id", "vault", "title", "ctime", "mtime", "total_parents"]
            for field in required_fields:
                report.check(field in notes[0], f"Result has '{field}' field")
            report.check(
                all(n.get("vault") == args.vault for n in notes),
                "All results match vault_filter"
            )
            unfiltered_count = len(notes)
        else:
            unfiltered_count = None
    except Exception as e:
        report.check(False, f"list_notes_by_metadata (no prefix) raised exception: {e}")
        unfiltered_count = None
    print()

    print(f"  Testing vault_filter='{args.vault}' with path_prefix='Personal/Daily'...")
    try:
        filtered_notes = extract_results(call_tool(
            args.url, session_id, "list_notes_by_metadata",
            {"vault_filter": args.vault, "path_prefix": "Personal/Daily"},
            call_id
        ))
        call_id += 1
        report.check(isinstance(filtered_notes, list), "Response is a list")
        if unfiltered_count is not None and filtered_notes:
            report.check(
                len(filtered_notes) <= unfiltered_count,
                f"path_prefix narrows or equals unfiltered count ({len(filtered_notes)} <= {unfiltered_count})"
            )
        if filtered_notes:
            prefix_lower = "personal/daily"
            matches = [
                n for n in filtered_notes
                if n.get("doc_id", "").lower().startswith(prefix_lower)
                or n.get("title", "").lower().startswith(prefix_lower)
            ]
            report.check(
                len(matches) == len(filtered_notes),
                f"All {len(filtered_notes)} filtered results actually match the prefix"
            )
        else:
            print("  (empty result — no notes under Personal/Daily prefix, check if expected)")
    except Exception as e:
        report.check(False, f"list_notes_by_metadata (with prefix) raised exception: {e}")
    print()

    success = report.summary()
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
