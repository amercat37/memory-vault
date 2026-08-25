import asyncio
import logging
import os
import traceback
import urllib.parse

import httpx
from dotenv import load_dotenv
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from auth import build_token_verifier
from prompts import register_prompts
from telemetry import init_telemetry
from tools import register_all_tools
from vault import VaultFetcher

# .env lives one level up from src/ — same layout as the rest of the pipeline
load_dotenv(os.path.join(os.path.dirname(__file__), "../../.env"))

log_level_name = os.getenv("LOG_LEVEL", "INFO")
log_level = getattr(logging, log_level_name.upper(), logging.INFO)

logging.basicConfig(
    level=log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("memory_vault_mcp.log")],
)
logger = logging.getLogger("memory-vault-mcp")

# ── Telemetry (optional) ─────────────────────────────────────────────────────
# No-op unless OTEL_EXPORTER_OTLP_ENDPOINT is set. Initialised before the vault
# client is constructed so httpx instrumentation is in place for every outbound
# CouchDB / Qdrant / embedding-provider call.
init_telemetry()

# ── Authentik OAuth (optional — same pattern as Mealie) ──────────────────────
_authentik_issuer  = os.getenv("AUTHENTIK_ISSUER")
_authentik_jwks_uri = os.getenv("AUTHENTIK_JWKS_URI")
_authentik_host    = os.getenv("AUTHENTIK_HOST")
_auth_settings     = None
_token_verifier    = None

if _authentik_issuer:
    _auth_settings = AuthSettings(
        issuer_url=_authentik_issuer,
        resource_server_url=os.environ["MCP_SERVER_URL"],
    )
    _token_verifier = build_token_verifier()

mcp = FastMCP(
    "memory-vault",
    host="0.0.0.0",
    port=8000,
    auth=_auth_settings,
    token_verifier=_token_verifier,
)

_oidc_metadata_cache: dict | None = None
# L4(b): single-flight the cold-cache discovery fetch. Without a lock, N
# concurrent first-hits to this route each fetch Authentik's metadata (thundering
# herd). Mirrors the JWKS hardening from #29. Warm-cache reads return before
# taking the lock; the lock holder fetches once and everyone else re-checks the
# now-populated cache.
_oidc_metadata_lock = asyncio.Lock()


def _internal_discovery_url() -> tuple[str, dict]:
    """Mirror Mealie's internal-Docker discovery URL helper."""
    if _authentik_jwks_uri:
        parsed  = urllib.parse.urlparse(_authentik_jwks_uri)
        path    = parsed.path.rstrip("/")
        if path.endswith("/jwks"):
            path = path[: -len("/jwks")]
        discovery_path = path.rstrip("/") + "/.well-known/openid-configuration"
        url     = urllib.parse.urlunparse(parsed._replace(path=discovery_path))
        headers = {"X-Forwarded-Proto": "https"}
        if _authentik_host:
            headers["Host"] = _authentik_host
        return url, headers
    issuer = (_authentik_issuer or "").rstrip("/")
    return f"{issuer}/.well-known/openid-configuration", {}


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
async def oauth_authorization_server_metadata(request: Request) -> Response:
    global _oidc_metadata_cache
    if _oidc_metadata_cache is None:
        async with _oidc_metadata_lock:
            # Re-check under the lock: a concurrent caller may have just cached it.
            if _oidc_metadata_cache is None:
                discovery_url, headers = _internal_discovery_url()
                async with httpx.AsyncClient() as client:
                    resp = await client.get(discovery_url, timeout=10, headers=headers)
                    resp.raise_for_status()
                    _oidc_metadata_cache = resp.json()
                logger.info("Cached OAuth metadata from %s", discovery_url)
    return JSONResponse(_oidc_metadata_cache)


@mcp.custom_route("/.well-known/openid-configuration", methods=["GET"])
async def openid_configuration(request: Request) -> Response:
    return await oauth_authorization_server_metadata(request)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    """Liveness probe: 200 whenever the server is up and serving.

    Used by the Docker healthcheck (and usable by a reverse proxy). Like the
    OAuth metadata routes above, custom routes are not behind bearer-token auth,
    so probes need no token. No dependency checks here — see /ready.
    """
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/ready", methods=["GET"])
async def ready(request: Request) -> Response:
    """Readiness probe: 200 only if CouchDB and Qdrant are both reachable.

    Returns 503 with per-dependency detail otherwise. Not wired into the Docker
    healthcheck (that uses /health) — handy for diagnostics and proxy readiness.
    """
    couch_base = os.getenv("COUCHDB_BASE", "").rstrip("/")
    qdrant_url = os.getenv("QDRANT_URL", "").rstrip("/")
    checks: dict[str, str] = {}
    healthy = True
    async with httpx.AsyncClient(timeout=3) as client:
        for name, url in (("couchdb", f"{couch_base}/_up"),
                          ("qdrant", f"{qdrant_url}/healthz")):
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                checks[name] = "ok"
            except Exception as exc:
                checks[name] = f"error: {exc.__class__.__name__}"
                healthy = False
    return JSONResponse(
        {"status": "ready" if healthy else "not ready", "checks": checks},
        status_code=200 if healthy else 503,
    )


# ── Vault client ─────────────────────────────────────────────────────────────
# Check required env vars — support _FILE convention for secrets.
# A variable is considered present if either the plain var or its _FILE
# variant is set. This allows secrets to be mounted as files (Docker
# secrets pattern) rather than injected as plain environment variables.
def _is_set(key: str) -> bool:
    """Return True if key or key_FILE is set in the environment."""
    return bool(os.getenv(key)) or bool(os.getenv(f"{key}_FILE"))

required_plain = ["QDRANT_URL", "QDRANT_COLLECTION", "COUCHDB_BASE",
                  "PIPELINE_USER", "VAULT_MY", "VAULT_LLM", "PIPELINE_DB",
                  "MCP_USER"]
required_secret = ["PIPELINE_PASSWORD", "MCP_PASSWORD"]

# When embedding via OpenAI, the API key is mandatory — require it at startup
# so a misconfigured deployment fails fast at boot with a clear message,
# instead of booting fine and throwing "OPENAI_API_KEY not set" on the first
# search. The provider check mirrors client.py exactly (os.getenv default
# "ollama", exact "openai" match) so validation and routing never disagree.
if os.getenv("EMBEDDING_PROVIDER", "ollama") == "openai":
    required_secret.append("OPENAI_API_KEY")

missing = [k for k in required_plain if not os.getenv(k)]
missing += [k for k in required_secret if not _is_set(k)]

if missing:
    raise ValueError(
        f"Missing required environment variables: {', '.join(missing)}"
    )

try:
    vault = VaultFetcher()
except Exception as e:
    logger.error({"message": "Failed to initialize VaultFetcher", "error": str(e)})
    logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
    raise

register_prompts(mcp)
register_all_tools(mcp, vault)

if __name__ == "__main__":
    try:
        logger.info("Starting Memory Vault MCP Server (provider=%s model=%s)",
                    vault.embedding_provider, vault.embedding_model)
        mcp.run(transport="streamable-http")
    except Exception as e:
        logger.critical({"message": "Fatal error in Memory Vault MCP Server", "error": str(e)})
        logger.debug({"message": "Traceback", "traceback": traceback.format_exc()})
        raise
