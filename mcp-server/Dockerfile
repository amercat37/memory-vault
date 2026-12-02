FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Build context is the repo root (see docker-compose.yaml) so the one auth
# regression test can be baked in below. Paths are therefore repo-relative.
COPY mcp-server/pyproject.toml .
RUN pip install --no-cache-dir .

COPY mcp-server/src ./src

# auth_concurrency_test.py (the #29 JWKS/OIDC stampede-lock regression test)
# lives with the rest of the suites in automated_tests/, NOT in the server
# source tree. It imports auth.py (joserfc + mcp SDK), which only this image
# has — so bake in just this one file so it has a home to run in
# (`docker exec memory-vault-mcp python automated_tests/auth_concurrency_test.py`).
COPY automated_tests/auth_concurrency_test.py ./automated_tests/auth_concurrency_test.py

# telemetry_test_suite.py is baked in for the same reason: it imports
# src/telemetry.py plus opentelemetry + openinference-semantic-conventions,
# which only this image has.
COPY automated_tests/telemetry_test_suite.py ./automated_tests/telemetry_test_suite.py

# mcp_tool_contract_test_suite.py: protocol-level checks (outputSchema +
# structuredContent for every tool) through a real MCP client session — needs
# the mcp SDK, which only this image has.
COPY automated_tests/mcp_tool_contract_test_suite.py ./automated_tests/mcp_tool_contract_test_suite.py

EXPOSE 8000

CMD ["python", "src/server.py"]
