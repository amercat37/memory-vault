#!/usr/bin/env python3
"""
auth_concurrency_test.py — verify the JWKS/OIDC caches don't stampede (#29).

Runs in the MCP container (needs joserfc + mcp deps that auth.py imports):
    docker exec -w /app memory-vault-mcp python -c \
        "import sys; sys.path.insert(0,'src'); ..." -> use the runner below

Or copy into the container and:
    python automated_tests/auth_concurrency_test.py

Uses a fake httpx client that counts upstream calls and sleeps, so concurrent
cold-cache requests genuinely overlap. Without the lock, N concurrent
verifications issue N fetches; with double-checked locking, exactly one.
"""

import asyncio
import os
import sys
import time

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_here, "..", "mcp-server", "src"))
sys.path.insert(0, "/app/src")  # in-container layout
import auth  # noqa: E402

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        print(f"  ✓ {name}")
        passed += 1
    else:
        print(f"  ✗ FAIL: {name}{(' — ' + detail) if detail else ''}")
        failed += 1


class _FakeResp:
    def __init__(self, data):
        self._d = data
    def raise_for_status(self):
        pass
    def json(self):
        return self._d


class _FakeClient:
    fetches = 0
    jwks = {"keys": [{"kid": "k1"}]}   # mutable so tests can simulate key rotation
    def __init__(self, *a, **k):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self, *a):
        return False
    async def get(self, url, timeout=None, headers=None):
        _FakeClient.fetches += 1
        await asyncio.sleep(0.1)  # latency so the 20 coroutines truly overlap
        if "openid-configuration" in url:
            return _FakeResp({"jwks_uri": "https://issuer.example/jwks"})
        return _FakeResp(_FakeClient.jwks)


async def main():
    auth.httpx.AsyncClient = _FakeClient

    def reset():
        auth._jwks_cache = {}
        auth._jwks_cached_at = 0.0
        auth._discovery_cache.clear()
        _FakeClient.fetches = 0

    # JWKS: 20 concurrent cold-cache fetches -> exactly 1 upstream call
    reset()
    results = await asyncio.gather(*[auth._get_jwks("https://issuer.example/jwks") for _ in range(20)])
    check("JWKS cold-cache: 20 concurrent callers -> exactly 1 upstream fetch",
          _FakeClient.fetches == 1, f"got {_FakeClient.fetches}")
    check("JWKS: all callers got the same correct data",
          all(r == {"keys": [{"kid": "k1"}]} for r in results))

    # Warm cache: no further fetches
    before = _FakeClient.fetches
    await asyncio.gather(*[auth._get_jwks("https://issuer.example/jwks") for _ in range(10)])
    check("JWKS warm-cache: 10 more callers -> 0 additional fetches",
          _FakeClient.fetches - before == 0, f"got {_FakeClient.fetches - before}")

    # TTL expiry: exactly one refetch even under concurrency
    auth._jwks_cached_at = time.monotonic() - (auth._JWKS_TTL + 1)
    before = _FakeClient.fetches
    await asyncio.gather(*[auth._get_jwks("https://issuer.example/jwks") for _ in range(15)])
    check("JWKS TTL expiry: 15 concurrent callers -> exactly 1 refetch",
          _FakeClient.fetches - before == 1, f"got {_FakeClient.fetches - before}")

    # Discovery cache: same stampede protection
    reset()
    uris = await asyncio.gather(*[auth._get_jwks_uri("https://issuer.example") for _ in range(20)])
    check("Discovery cold-cache: 20 concurrent callers -> exactly 1 upstream fetch",
          _FakeClient.fetches == 1, f"got {_FakeClient.fetches}")
    check("Discovery: all callers resolved the same JWKS URI",
          all(u == "https://issuer.example/jwks" for u in uris))

    # ====================================================================
    # L4(a): audience required when auth is enabled
    # ====================================================================
    _saved_aud = os.environ.get("AUTHENTIK_AUDIENCE")
    _saved_iss = os.environ.get("AUTHENTIK_ISSUER")
    os.environ["AUTHENTIK_ISSUER"] = "https://issuer.example"
    os.environ.pop("AUTHENTIK_AUDIENCE", None)
    raised = False
    try:
        auth.build_token_verifier()
    except RuntimeError:
        raised = True
    check("L4(a): build_token_verifier RAISES when AUTHENTIK_AUDIENCE unset", raised)
    os.environ["AUTHENTIK_AUDIENCE"] = "memory-vault"
    built = None
    try:
        built = auth.build_token_verifier()
    except Exception as e:
        built = e
    check("L4(a): build_token_verifier OK once audience is set",
          getattr(built, "_audience", None) == "memory-vault", f"got {built!r}")
    # restore env
    if _saved_aud is None: os.environ.pop("AUTHENTIK_AUDIENCE", None)
    else: os.environ["AUTHENTIK_AUDIENCE"] = _saved_aud
    if _saved_iss is None: os.environ.pop("AUTHENTIK_ISSUER", None)
    else: os.environ["AUTHENTIK_ISSUER"] = _saved_iss

    # ====================================================================
    # L4(c): unknown-kid forced JWKS refetch (rate-limited)
    # ====================================================================
    import base64 as _b64, json as _json
    def _mk_token(kid):
        hdr = _b64.urlsafe_b64encode(_json.dumps({"alg": "RS256", "kid": kid}).encode()).rstrip(b"=").decode()
        return f"{hdr}.payloadpart.sigpart"

    check("L4(c): _token_kid parses kid from JWT header", auth._token_kid(_mk_token("k2")) == "k2")
    check("L4(c): _token_kid returns None on garbage", auth._token_kid("not-a-jwt") is None)
    check("L4(c): _jwks_kids extracts the kid set",
          auth._jwks_kids({"keys": [{"kid": "k1"}, {"kid": "k2"}]}) == {"k1", "k2"})

    # rate-limit: a forced refetch right after a fetch must NOT hit upstream
    reset()
    _FakeClient.jwks = {"keys": [{"kid": "k1"}]}
    await auth._get_jwks("https://issuer.example/jwks")          # fetch #1
    before = _FakeClient.fetches
    await auth._get_jwks("https://issuer.example/jwks", force=True)
    check("L4(c): forced refetch suppressed while cache is fresh -> 0 fetches",
          _FakeClient.fetches - before == 0, f"got {_FakeClient.fetches - before}")

    # after the min interval, a forced refetch DOES refetch and picks up new keys
    auth._jwks_cached_at = time.monotonic() - (auth._JWKS_MIN_REFETCH + 1)
    _FakeClient.jwks = {"keys": [{"kid": "k1"}, {"kid": "k2"}]}   # rotation
    before = _FakeClient.fetches
    d2 = await auth._get_jwks("https://issuer.example/jwks", force=True)
    check("L4(c): forced refetch after min-interval -> exactly 1 fetch",
          _FakeClient.fetches - before == 1, f"got {_FakeClient.fetches - before}")
    check("L4(c): forced refetch picks up the rotated key (k2)", "k2" in auth._jwks_kids(d2))

    # integration: verify_token must force a refetch when the token's kid is not
    # in the cached JWKS (rotation), then succeed. Crypto is monkeypatched.
    reset()
    _FakeClient.jwks = {"keys": [{"kid": "k1"}]}                  # cached set lacks k2
    await auth._get_jwks("https://issuer.example/jwks")
    auth._jwks_cached_at = time.monotonic() - (auth._JWKS_MIN_REFETCH + 1)
    _FakeClient.jwks = {"keys": [{"kid": "k1"}, {"kid": "k2"}]}   # k2 now available upstream
    _saved_import = auth.KeySet.import_key_set
    _saved_decode = auth.jwt.decode
    class _Tok:
        claims = {"exp": int(time.time()) + 3600, "iss": "https://issuer.example",
                  "aud": "memory-vault", "scope": "read", "sub": "u1"}
    try:
        auth.KeySet.import_key_set = staticmethod(lambda data: ("keyset", data))
        auth.jwt.decode = lambda token, key_set, algorithms=None: _Tok()
        v = auth.AuthentikTokenVerifier(issuer="https://issuer.example",
                                        audience="memory-vault",
                                        jwks_uri="https://issuer.example/jwks")
        before = _FakeClient.fetches
        result = await v.verify_token(_mk_token("k2"))
        check("L4(c): verify_token forced a refetch for the unknown kid",
              _FakeClient.fetches - before == 1, f"got {_FakeClient.fetches - before}")
        check("L4(c): verify_token succeeds after the rotation refetch",
              result is not None and result.client_id == "u1", f"got {result!r}")
    finally:
        auth.KeySet.import_key_set = _saved_import
        auth.jwt.decode = _saved_decode

    print("\n" + "=" * 60)
    if failed == 0:
        print(f"  ✓ ALL {passed} AUTH CONCURRENCY CHECKS PASSED — caches don't stampede")
        return 0
    print(f"  ✗ {failed} FAILURE(S) out of {passed + failed}")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
