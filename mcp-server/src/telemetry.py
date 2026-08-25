"""
telemetry.py — optional OpenTelemetry tracing for the memory-vault MCP server
-----------------------------------------------------------------------------
Emits OTel spans annotated with OpenInference semantic conventions, so an LLM
trace viewer (Arize Phoenix) renders a search as what it actually is — an
EMBEDDING step, a RETRIEVER step, and the documents that came back with their
scores — while a generic trace backend (Tempo/Grafana) still gets ordinary
spans for latency work.

OFF BY DEFAULT. Everything here is a no-op unless OTEL_EXPORTER_OTLP_ENDPOINT
is set in the environment:

  * init_telemetry() returns False immediately and configures no provider.
  * get_tracer() then hands back OTel's default no-op tracer, so every
    `with tracer.start_as_current_span(...)` in the call paths is a cheap
    no-op rather than a branch each caller has to remember.

That means the instrumentation in vault/*.py is written unconditionally and
there is exactly ONE switch, which is also what makes "does it stay silent
when unconfigured?" a single testable property.

CONTENT POLICY (deliberate, see also the repo README):
  * This server only ever touches content that has ALREADY been through
    sanitize.py's redaction (pipeline-state parent chunks), or content the
    assistant itself just composed (Briefs / Conversations). Neither is
    pre-redaction vault text — the raw note never reaches this process.
  * Content IS recorded on spans, because retrieval quality is the whole point
    of tracing a RAG system, but every content attribute is TRUNCATED to
    MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS (default 4000 — one parent chunk) and
    accompanied by a `<attr>.length` attribute carrying the true size, so a
    truncated value is never mistaken for a short one.
  * Embedding VECTORS are never recorded (1536 floats per child is pure noise
    in a trace); only the vector's dimensionality.

Env vars:
  OTEL_EXPORTER_OTLP_ENDPOINT           collector base URL, e.g.
                                        http://otel-collector:4318  (the switch)
  OTEL_SERVICE_NAME                     default "memory-vault-mcp"
  MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS   default 4000
"""

import json
import logging
import os

logger = logging.getLogger("memory-vault-mcp.telemetry")

DEFAULT_SERVICE_NAME = "memory-vault-mcp"
DEFAULT_CONTENT_MAX_CHARS = 4000

# OpenInference attribute names, imported once at module load. These are plain
# string constants; importing them here keeps every call site free of literals.
from openinference.semconv.trace import (  # noqa: E402
    DocumentAttributes,
    EmbeddingAttributes,
    OpenInferenceSpanKindValues,
    SpanAttributes,
)
from opentelemetry import trace  # noqa: E402
from opentelemetry.trace import Status, StatusCode  # noqa: E402

SPAN_KIND = SpanAttributes.OPENINFERENCE_SPAN_KIND
INPUT_VALUE = SpanAttributes.INPUT_VALUE
OUTPUT_VALUE = SpanAttributes.OUTPUT_VALUE
METADATA = SpanAttributes.METADATA
RETRIEVAL_DOCUMENTS = SpanAttributes.RETRIEVAL_DOCUMENTS
EMBEDDING_EMBEDDINGS = SpanAttributes.EMBEDDING_EMBEDDINGS
EMBEDDING_MODEL_NAME = SpanAttributes.EMBEDDING_MODEL_NAME
EMBEDDING_TEXT = EmbeddingAttributes.EMBEDDING_TEXT
DOCUMENT_ID = DocumentAttributes.DOCUMENT_ID
DOCUMENT_SCORE = DocumentAttributes.DOCUMENT_SCORE
DOCUMENT_CONTENT = DocumentAttributes.DOCUMENT_CONTENT
DOCUMENT_METADATA = DocumentAttributes.DOCUMENT_METADATA

CHAIN = OpenInferenceSpanKindValues.CHAIN.value
RETRIEVER = OpenInferenceSpanKindValues.RETRIEVER.value
EMBEDDING = OpenInferenceSpanKindValues.EMBEDDING.value
TOOL = OpenInferenceSpanKindValues.TOOL.value

_initialized = False


# ── configuration ────────────────────────────────────────────────────────────

def is_enabled() -> bool:
    """True only when an OTLP endpoint is configured. Read live (not cached) so
    tests can toggle it without reimporting the module."""
    return bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))


def service_name() -> str:
    return os.getenv("OTEL_SERVICE_NAME") or DEFAULT_SERVICE_NAME


def service_version() -> str:
    """Version reported as `service.version`. Taken from the installed package
    metadata so it tracks pyproject.toml automatically and can never drift from
    the released version."""
    try:
        from importlib.metadata import version

        return version("memory-vault-mcp")
    except Exception:
        return "unknown"


def content_max_chars() -> int:
    """Per-attribute content cap. Malformed value falls back to the default
    rather than disabling the cap — an unbounded attribute is the failure mode
    this exists to prevent."""
    raw = os.getenv("MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS")
    if not raw:
        return DEFAULT_CONTENT_MAX_CHARS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS=%r is not an integer — using %d",
            raw, DEFAULT_CONTENT_MAX_CHARS,
        )
        return DEFAULT_CONTENT_MAX_CHARS
    if value < 0:
        logger.warning(
            "MEMORY_VAULT_OTEL_CONTENT_MAX_CHARS=%d is negative — using %d",
            value, DEFAULT_CONTENT_MAX_CHARS,
        )
        return DEFAULT_CONTENT_MAX_CHARS
    return value


# ── init ─────────────────────────────────────────────────────────────────────

def init_telemetry() -> bool:
    """Configure the tracer provider + OTLP/HTTP exporter and instrument httpx.

    Returns True if telemetry was switched on, False if it stayed off. Safe to
    call more than once (subsequent calls are no-ops). Any failure to configure
    is logged and swallowed: telemetry must never prevent the server from
    serving.
    """
    global _initialized
    if _initialized:
        return True
    if not is_enabled():
        logger.info(
            "Telemetry disabled (OTEL_EXPORTER_OTLP_ENDPOINT not set) — no spans emitted."
        )
        return False

    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({
            "service.name": service_name(),
            "service.version": service_version(),
        })
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)

        # Gives every CouchDB / Qdrant / OpenAI call its own child span for free.
        HTTPXClientInstrumentor().instrument()

        _initialized = True
        logger.info(
            "Telemetry enabled (service=%s version=%s endpoint=%s content_max_chars=%d)",
            service_name(), service_version(),
            os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"), content_max_chars(),
        )
        return True
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Telemetry init failed (%s) — continuing without tracing.", exc)
        return False


def get_tracer():
    """Tracer for this service. When init_telemetry() has not run, this is
    OTel's default no-op tracer, so call sites need no guard."""
    return trace.get_tracer("memory-vault-mcp")


# ── attribute helpers ────────────────────────────────────────────────────────

def set_kind(span, kind: str) -> None:
    span.set_attribute(SPAN_KIND, kind)


def set_text(span, key: str, value) -> None:
    """Record a possibly-large text value under `key`, truncated to the content
    cap, plus `<key>.length` with the TRUE character count and, when it was cut,
    `<key>.truncated=True`. None is skipped entirely (an absent attribute is
    honest; an empty string is not)."""
    if span is None or value is None:
        return
    text = value if isinstance(value, str) else str(value)
    limit = content_max_chars()
    span.set_attribute(key, text[:limit])
    span.set_attribute(f"{key}.length", len(text))
    if len(text) > limit:
        span.set_attribute(f"{key}.truncated", True)


def set_metadata(span, **fields) -> None:
    """Attach non-content scalars as a single JSON metadata attribute. Keys whose
    value is None are dropped so a filter never matches on a null."""
    clean = {k: v for k, v in fields.items() if v is not None}
    if clean:
        span.set_attribute(METADATA, json.dumps(clean, default=str, sort_keys=True))


def set_documents(span, documents) -> None:
    """Record retrieved documents using OpenInference's flattened list form:
        retrieval.documents.{i}.document.{id,score,content,metadata}
    Content goes through set_text, so each document body is capped and carries
    its true length. Also records the aggregate character volume returned, which
    is the number that actually matters for assistant context weight (tokens are
    not measurable here — see the README's observability section)."""
    total_chars = 0
    for i, doc in enumerate(documents or []):
        span.set_attribute(f"{RETRIEVAL_DOCUMENTS}.{i}.{DOCUMENT_ID}",
                           str(doc.get("doc_id", "")))
        score = doc.get("score")
        if score is not None:
            span.set_attribute(f"{RETRIEVAL_DOCUMENTS}.{i}.{DOCUMENT_SCORE}",
                               float(score))
        content = doc.get("content") or ""
        total_chars += len(content)
        set_text(span, f"{RETRIEVAL_DOCUMENTS}.{i}.{DOCUMENT_CONTENT}", content)
        meta = {k: doc.get(k) for k in
                ("parent_id", "vault", "root", "category", "path", "ctime", "mtime")
                if doc.get(k) not in (None, "")}
        if meta:
            span.set_attribute(f"{RETRIEVAL_DOCUMENTS}.{i}.{DOCUMENT_METADATA}",
                               json.dumps(meta, default=str, sort_keys=True))
    span.set_attribute("memory_vault.result_count", len(documents or []))
    span.set_attribute("memory_vault.returned_chars", total_chars)


def record_error(span, message: str) -> None:
    """Mark a span failed for an error RETURNED as a value rather than raised.
    get_note and update_project_note both hand back an {"error": ...} dict on
    the expected failure paths; without this they would look like clean spans."""
    if span is None:
        return
    span.set_attribute("memory_vault.error", str(message)[:content_max_chars()])
    span.set_status(Status(StatusCode.ERROR, str(message)[:200]))
