FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# curl is required by bootstrap/ and wipe/ shell scripts (and to fetch
# supercronic just below).
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
# supercronic — container-native cron: runs jobs with the container's own
# environment and logs to stdout, so no env-snapshot file and no PID-1 redirect
# hacks are needed. Pinned to a release + SHA-256 verified for reproducible,
# supply-chain-safe builds.
ENV SUPERCRONIC_VERSION=v0.2.33 \
    SUPERCRONIC_SHA256=feefa310da569c81b99e1027b86b27b51e6ee9ab647747b49099645120cfc671
RUN curl -fsSL -o /usr/local/bin/supercronic \
      "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-amd64" \
 && echo "${SUPERCRONIC_SHA256}  /usr/local/bin/supercronic" | sha256sum -c - \
 && chmod +x /usr/local/bin/supercronic
WORKDIR /app
# Install dependencies from all folders that have third-party requirements.
# pipeline: cryptography (sanitize.py, encrypt_pii.py, decrypt_pii.py)
# diagnostics: httpx (search_benchmark.py, mcp_diagnostic_test.py)
# automated_tests: httpx, xxhash (mcp_server_test_suite.py)
COPY pipeline/requirements.txt         ./pipeline/requirements.txt
COPY diagnostics/requirements.txt      ./diagnostics/requirements.txt
COPY automated_tests/requirements.txt  ./automated_tests/requirements.txt
RUN pip install --no-cache-dir \
    -r pipeline/requirements.txt \
    -r diagnostics/requirements.txt \
    -r automated_tests/requirements.txt
# Script folders. .env is NOT copied — it's provided via env_file in
# docker-compose.yaml at runtime, same as every other service.
COPY pipeline/         ./pipeline/
COPY wipe/              ./wipe/
COPY diagnostics/        ./diagnostics/
COPY model_tests/        ./model_tests/
COPY automated_tests/    ./automated_tests/
COPY bootstrap/          ./bootstrap/
COPY tools/              ./tools/
# vault/ source — mcp_server_test_suite.py imports client.py and notes.py from here
COPY mcp-server/src/vault/  ./mcp-server/src/vault/
# telemetry.py — vault/notes.py and vault/conversations.py import it, so the
# suite above cannot import them without it. Copied to the same directory the
# MCP server has it in, so the plain `import telemetry` resolves identically.
COPY mcp-server/src/telemetry.py  ./mcp-server/src/telemetry.py
# entrypoint.sh generates a crontab from PIPELINE_CRON and runs supercronic in
# the foreground (PID 1); the container stays available for `docker exec`.
# run_pipeline.sh is the scheduled job (and is runnable by hand).
COPY tools-server/entrypoint.sh   /entrypoint.sh
COPY tools-server/run_pipeline.sh ./tools-server/run_pipeline.sh
RUN chmod +x /entrypoint.sh ./tools-server/run_pipeline.sh
ENTRYPOINT ["/entrypoint.sh"]
