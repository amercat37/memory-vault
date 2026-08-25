#!/usr/bin/env python3
"""
telemetry_test_suite.py — UNIT tests for mcp-server/src/telemetry.py and the
OpenInference spans emitted by the vault read/write paths.

No live services: spans go to an in-memory exporter and every backend (Qdrant,
CouchDB, the embedding provider) is a fake, so this never touches real data and
makes no network call.

Runs in the MCP container, not the tools container — like
auth_concurrency_test.py, it imports modules (telemetry.py, vault/*) whose
dependencies (opentelemetry, openinference-semantic-conventions, mcp SDK) only
that image has:

    docker exec -w /app memory-vault-mcp python automated_tests/telemetry_test_suite.py

Test order matters in one place: the DISABLED-path checks run FIRST, before any
TracerProvider is installed, because OTel's global provider can only be set
once per process. That ordering is what lets us assert the real production
property — with telemetry unconfigured the instrumented code paths still run
and simply produce nothing.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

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
# Fakes — stand in for Qdrant / CouchDB / the embedding provider.
# ---------------------------------------------------------------------------
class FakeClient:
    """Minimal VaultClient stand-in covering exactly the surface the traced code
    paths touch."""

    def __init__(self, hits=None, parents=None, find_docs=None):
        self.pipeline_db = "pipeline-state"
        self.vault_llm = "llm-memory"
        self.embedding_model = "fake-embed-model"
        self._hits = hits if hits is not None else []
        self._parents = parents or {}
        self._find_docs = find_docs if find_docs is not None else []
        self.embed_calls = 0
        self.search_calls = 0

    async def embed(self, text):
        self.embed_calls += 1
        return [0.0] * 1536

    async def qdrant_search(self, vector, limit, **kwargs):
        self.search_calls += 1
        return self._hits[:limit]

    async def couch_get(self, db, doc_id, vault=False):
        if doc_id in self._parents:
            return self._parents[doc_id]
        raise RuntimeError(f"not found: {doc_id}")

    async def couch_find(self, db, selector, limit=1000, vault=False):
        return list(self._find_docs)

    async def couch_find_all(self, db, selector, fields=None, page_size=2000, vault=False):
        return list(self._find_docs)


def hit(parent_id, doc_id, score, child_index=0):
    return {
        "score": score,
        "payload": {
            "parent_id": parent_id, "doc_id": doc_id, "vault": "my-vault",
            "root": "daily", "category": "2026", "child_index": child_index,
            "ctime": "2026-01-01T00:00:00Z", "mtime": "2026-01-02T00:00:00Z",
        },
    }


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
section("DISABLED path (no provider installed — must run and emit nothing)")
# ---------------------------------------------------------------------------
os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
import telemetry as tel  # noqa: E402
from vault import search as vsearch  # noqa: E402
from vault import notes as vnotes  # noqa: E402

check("is_enabled() False when endpoint unset", tel.is_enabled() is False)
check("init_telemetry() returns False when disabled", tel.init_telemetry() is False)

_client = FakeClient(
    hits=[hit("p:a:parent:0", "daily/a.md", 0.9)],
    parents={"p:a:parent:0": {"content": "alpha content", "path": "Daily/a.md"}},
)
try:
    _out = run(vsearch.search_notes(_client, "query with telemetry off"))
    check("search_notes still works with telemetry disabled", len(_out) == 1, _out)
    check("results are unchanged by instrumentation",
          _out[0]["doc_id"] == "daily/a.md" and _out[0]["content"] == "alpha content", _out)
except Exception as e:  # pragma: no cover
    check("search_notes still works with telemetry disabled", False, e)

check("get_tracer() usable with no provider", tel.get_tracer() is not None)

# ---------------------------------------------------------------------------
section("config helpers")
# ---------------------------------------------------------------------------
os.environ.pop("MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS", None)
check("content_max_chars() default is 4000", tel.content_max_chars() == 4000)

os.environ["MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS"] = "50"
check("content_max_chars() honors env override", tel.content_max_chars() == 50)

os.environ["MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS"] = "not-a-number"
check("malformed cap falls back to default (never unbounded)",
      tel.content_max_chars() == 4000)

os.environ["MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS"] = "-10"
check("negative cap falls back to default", tel.content_max_chars() == 4000)

os.environ["MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS"] = "0"
check("cap of 0 is honored (explicit 'no content')", tel.content_max_chars() == 0)
os.environ.pop("MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS", None)

os.environ.pop("OTEL_SERVICE_NAME", None)
check("service_name() default", tel.service_name() == "memory-vault-mcp")
os.environ["OTEL_SERVICE_NAME"] = "custom-name"
check("service_name() honors env", tel.service_name() == "custom-name")
os.environ.pop("OTEL_SERVICE_NAME", None)

check("service_version() reports the installed package version",
      tel.service_version() not in ("", None), tel.service_version())

os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector:4318"
check("is_enabled() True once endpoint set", tel.is_enabled() is True)

# ---------------------------------------------------------------------------
# Install the in-memory provider. Everything below asserts on real spans.
# ---------------------------------------------------------------------------
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

exporter = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(exporter))
trace.set_tracer_provider(provider)


def spans_by_name():
    return {s.name: s for s in exporter.get_finished_spans()}


def attrs(span):
    return dict(span.attributes or {})


# ---------------------------------------------------------------------------
section("set_text — truncation contract")
# ---------------------------------------------------------------------------
tracer = tel.get_tracer()
os.environ["MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS"] = "10"
exporter.clear()
with tracer.start_as_current_span("t") as sp:
    tel.set_text(sp, "k.short", "abc")
    tel.set_text(sp, "k.long", "0123456789ABCDEF")
    tel.set_text(sp, "k.none", None)
    tel.set_text(sp, "k.int", 12345)
a = attrs(exporter.get_finished_spans()[0])
check("short value stored verbatim", a["k.short"] == "abc")
check("short value gets .length", a["k.short.length"] == 3)
check("short value has no .truncated flag", "k.short.truncated" not in a)
check("long value truncated to the cap", a["k.long"] == "0123456789", a.get("k.long"))
check("long value .length is the TRUE length (not the truncated one)",
      a["k.long.length"] == 16, a.get("k.long.length"))
check("long value flagged .truncated", a["k.long.truncated"] is True)
check("None is skipped entirely", "k.none" not in a and "k.none.length" not in a)
check("non-string is coerced", a["k.int"] == "12345")
os.environ.pop("MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS", None)

# ---------------------------------------------------------------------------
section("set_metadata / record_error / set_kind")
# ---------------------------------------------------------------------------
exporter.clear()
with tracer.start_as_current_span("m") as sp:
    tel.set_kind(sp, tel.RETRIEVER)
    tel.set_metadata(sp, vault="my-vault", root=None, include_archive=False)
a = attrs(exporter.get_finished_spans()[0])
check("span kind attribute set", a[tel.SPAN_KIND] == "RETRIEVER")
md = json.loads(a[tel.METADATA])
check("metadata drops None-valued keys", "root" not in md, md)
check("metadata keeps False (falsy but meaningful)", md["include_archive"] is False, md)
check("metadata keeps real values", md["vault"] == "my-vault")

exporter.clear()
with tracer.start_as_current_span("m2") as sp:
    tel.set_metadata(sp, a=None, b=None)
check("metadata attribute omitted when everything is None",
      tel.METADATA not in attrs(exporter.get_finished_spans()[0]))

exporter.clear()
with tracer.start_as_current_span("e") as sp:
    tel.record_error(sp, "something went wrong")
s = exporter.get_finished_spans()[0]
check("record_error sets the error attribute",
      attrs(s)["memory_vault.error"] == "something went wrong")
check("record_error sets ERROR status", s.status.status_code.name == "ERROR",
      s.status.status_code)

# ---------------------------------------------------------------------------
section("set_documents — OpenInference flattening")
# ---------------------------------------------------------------------------
exporter.clear()
docs = [
    {"doc_id": "daily/a.md", "score": 0.91, "content": "aaa", "parent_id": "p:a",
     "vault": "my-vault", "root": "daily", "category": "2026", "path": "Daily/a.md"},
    {"doc_id": "daily/b.md", "score": 0.42, "content": "bbbbb", "parent_id": "p:b",
     "vault": "my-vault", "root": "daily", "category": None},
]
with tracer.start_as_current_span("d") as sp:
    tel.set_documents(sp, docs)
a = attrs(exporter.get_finished_spans()[0])
check("document id flattened", a["retrieval.documents.0.document.id"] == "daily/a.md")
check("document score flattened as float",
      abs(a["retrieval.documents.0.document.score"] - 0.91) < 1e-9)
check("document content flattened", a["retrieval.documents.1.document.content"] == "bbbbb")
check("document content carries .length",
      a["retrieval.documents.1.document.content.length"] == 5)
check("second document indexed separately",
      a["retrieval.documents.1.document.id"] == "daily/b.md")
m0 = json.loads(a["retrieval.documents.0.document.metadata"])
check("document metadata carries scoping facets",
      m0["root"] == "daily" and m0["category"] == "2026" and m0["parent_id"] == "p:a", m0)
m1 = json.loads(a["retrieval.documents.1.document.metadata"])
check("document metadata omits None facets", "category" not in m1, m1)
check("result_count recorded", a["memory_vault.result_count"] == 2)
check("returned_chars is the aggregate content volume",
      a["memory_vault.returned_chars"] == 8, a.get("memory_vault.returned_chars"))

exporter.clear()
with tracer.start_as_current_span("d0") as sp:
    tel.set_documents(sp, [])
a = attrs(exporter.get_finished_spans()[0])
check("empty result set records zero count", a["memory_vault.result_count"] == 0)
check("empty result set records zero chars", a["memory_vault.returned_chars"] == 0)

# ---------------------------------------------------------------------------
section("NO embedding vector is ever recorded")
# ---------------------------------------------------------------------------
exporter.clear()
client = FakeClient(
    hits=[hit("p:a:parent:0", "daily/a.md", 0.9)],
    parents={"p:a:parent:0": {"content": "alpha", "path": "Daily/a.md"}},
)
run(vsearch.search_notes(client, "vector privacy check"))
emb = spans_by_name()["embed_query"]
ea = attrs(emb)
check("embedding span records dimensionality",
      ea["memory_vault.embedding.dimensions"] == 1536)
check("embedding span records the model name",
      ea[tel.EMBEDDING_MODEL_NAME] == "fake-embed-model")
check("embedding VECTOR is never recorded",
      not any("vector" in k and "dimensions" not in k for k in ea), sorted(ea))

# ---------------------------------------------------------------------------
section("search_notes — span tree and kinds")
# ---------------------------------------------------------------------------
exporter.clear()
client = FakeClient(
    hits=[hit("p:a:parent:0", "daily/a.md", 0.9), hit("p:b:parent:0", "daily/b.md", 0.8)],
    parents={
        "p:a:parent:0": {"content": "alpha content", "path": "Daily/a.md"},
        "p:b:parent:0": {"content": "beta content", "path": "Daily/b.md"},
    },
)
out = run(vsearch.search_notes(client, "what did I decide", vault="my-vault", root="daily"))
names = spans_by_name()
check("search_notes span emitted", "search_notes" in names, sorted(names))
check("embed_query child span emitted", "embed_query" in names)
check("retrieve child span emitted", "retrieve" in names)
check("fetch_parents child span emitted", "fetch_parents" in names)
check("search_notes is a CHAIN", attrs(names["search_notes"])[tel.SPAN_KIND] == "CHAIN")
check("embed_query is an EMBEDDING", attrs(names["embed_query"])[tel.SPAN_KIND] == "EMBEDDING")
check("retrieve is a RETRIEVER", attrs(names["retrieve"])[tel.SPAN_KIND] == "RETRIEVER")
root_span = names["search_notes"]
check("children share the root's trace id",
      names["embed_query"].context.trace_id == root_span.context.trace_id)
check("embed_query's parent is search_notes",
      names["embed_query"].parent.span_id == root_span.context.span_id)
ra = attrs(root_span)
check("query recorded as input.value", ra[tel.INPUT_VALUE] == "what did I decide")
check("scope recorded in metadata",
      json.loads(ra[tel.METADATA])["root"] == "daily")
check("documents recorded on the root span",
      ra["retrieval.documents.0.document.id"] == "daily/a.md")
check("result_count matches returned rows", ra["memory_vault.result_count"] == len(out))
check("returned_chars matches summed content",
      ra["memory_vault.returned_chars"] == sum(len(o["content"]) for o in out))
la = attrs(names["retrieve"])
check("retrieval loop records rounds", la["memory_vault.retrieval.rounds"] >= 1)
check("retrieval loop records unique parent count",
      la["memory_vault.retrieval.unique_parents"] == 2, la)
fa = attrs(names["fetch_parents"])
check("fetch_parents records how many parents were fetched",
      fa["memory_vault.parents_fetched"] == 2)

# ---------------------------------------------------------------------------
section("search_notes_more — exhausted vs. populated")
# ---------------------------------------------------------------------------
exporter.clear()
client = FakeClient(hits=[hit("p:a:parent:0", "daily/a.md", 0.9)],
                    parents={"p:a:parent:0": {"content": "alpha", "path": "Daily/a.md"}})
more = run(vsearch.search_notes_more(client, "same query"))
names = spans_by_name()
check("search_notes_more span emitted", "search_notes_more" in names, sorted(names))
check("empty 'more' returns an empty list", more == [])
check("exhausted flag set when no further results",
      attrs(names["search_notes_more"])["memory_vault.exhausted"] is True)
check("exhausted case still records result_count 0",
      attrs(names["search_notes_more"])["memory_vault.result_count"] == 0)

# ---------------------------------------------------------------------------
section("get_note — success and returned-error paths")
# ---------------------------------------------------------------------------
exporter.clear()
good = [{"parent_index": 0, "total_parents": 2, "content": "part-one ", "vault": "my-vault",
         "path": "Daily/a.md", "title": "A", "ctime": "c", "mtime": "m", "sanitized_at": "s"},
        {"parent_index": 1, "total_parents": 2, "content": "one part-two",
         "overlap_prefix_len": 4, "vault": "my-vault", "path": "Daily/a.md"}]
res = run(vnotes.get_note(FakeClient(find_docs=good), "daily/a.md"))
sp = spans_by_name()["get_note"]
check("get_note span emitted", sp is not None)
check("get_note is a TOOL", attrs(sp)[tel.SPAN_KIND] == "TOOL")
check("get_note content unchanged by instrumentation",
      res["content"] == "part-one part-two", res.get("content"))
check("get_note records parent count", attrs(sp)["memory_vault.parents"] == 2)
check("get_note records overlap stripped count",
      attrs(sp)["memory_vault.overlap_stripped"] == 1, attrs(sp))
check("get_note success span has no error status",
      sp.status.status_code.name != "ERROR")
check("get_note records output.value", tel.OUTPUT_VALUE in attrs(sp))

exporter.clear()
res = run(vnotes.get_note(FakeClient(find_docs=[]), "daily/missing.md"))
sp = spans_by_name()["get_note"]
check("not-yet-sanitized note still returns the error dict", "error" in res)
check("a RETURNED error marks the span ERROR", sp.status.status_code.name == "ERROR")
check("the error message is on the span", "memory_vault.error" in attrs(sp))

exporter.clear()
bad = [{"parent_index": 0, "total_parents": 3, "content": "x"}]
res = run(vnotes.get_note(FakeClient(find_docs=bad), "daily/incomplete.md"))
check("incomplete parent set is still refused", "error" in res)
check("incomplete parent set marks the span ERROR",
      spans_by_name()["get_note"].status.status_code.name == "ERROR")

# ---------------------------------------------------------------------------
section("list_notes_by_metadata")
# ---------------------------------------------------------------------------
exporter.clear()
docs = [{"doc_id": "daily/a.md", "vault": "my-vault", "path": "Daily/a.md", "title": "A",
         "total_parents": 1},
        {"doc_id": "daily/a.md", "vault": "my-vault", "path": "Daily/a.md", "title": "A",
         "total_parents": 1},
        {"doc_id": "daily/b.md", "vault": "my-vault", "path": "Daily/b.md", "title": "B",
         "total_parents": 1}]
res = run(vnotes.list_notes_by_metadata(FakeClient(find_docs=docs), "my-vault"))
sp = spans_by_name()["list_notes_by_metadata"]
check("list span emitted", sp is not None)
check("dedupe by doc_id is unchanged", len(res) == 2, res)
check("list records result_count", attrs(sp)["memory_vault.result_count"] == 2)
check("list records how many parent chunks were scanned",
      attrs(sp)["memory_vault.parents_scanned"] == 3)
check("list records the requested scope",
      json.loads(attrs(sp)[tel.METADATA])["vault"] == "my-vault")

exporter.clear()
res = run(vnotes.list_notes_by_metadata(FakeClient(find_docs=docs), "my-vault", limit=0))
check("limit=0 still returns nothing", res == [])
check("limit=0 records result_count 0",
      attrs(spans_by_name()["list_notes_by_metadata"])["memory_vault.result_count"] == 0)

# ---------------------------------------------------------------------------
section("update_project_note — write path and rejection")
# ---------------------------------------------------------------------------
exporter.clear()
res = run(vnotes.update_project_note(FakeClient(), "Daily/nope.md", "x"))
sp = spans_by_name()["update_project_note"]
check("non-Briefs path still rejected", "error" in res)
check("rejection marks the span ERROR", sp.status.status_code.name == "ERROR")
check("write span records the doc_id",
      json.loads(attrs(sp)[tel.METADATA])["doc_id"] == "Daily/nope.md")
check("write content recorded as input.value", attrs(sp)[tel.INPUT_VALUE] == "x")

# ---------------------------------------------------------------------------
print("\n" + "=" * 60)
if failed == 0:
    print(f"  ✓ ALL {passed} TELEMETRY TESTS PASSED")
else:
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed}")
print("=" * 60)
sys.exit(0 if failed == 0 else 1)
