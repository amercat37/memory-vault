"""
secret_reader.py
----------------
Shared helper for reading secrets from either a file (Docker _FILE
convention) or a plain environment variable.
Priority: _FILE variant wins if set, falls back to plain env var.
Usage:
    from secret_reader import read_secret
    PIPELINE_PASSWORD = read_secret("PIPELINE_PASSWORD")
    OPENAI_API_KEY    = read_secret("OPENAI_API_KEY", default="")
Docker _FILE convention:
    Set PIPELINE_PASSWORD_FILE=/run/secrets/pipeline_password in the
    container environment. The file contains only the secret value,
    no quotes, no trailing newline required (strip() handles it).
    If PIPELINE_PASSWORD_FILE is not set, falls back to the plain
    PIPELINE_PASSWORD environment variable.
This allows the same code to work in three contexts:
    1. Container with _FILE secrets mounted  — reads from file
    2. Container with plain env vars         — reads from env
    3. Host with .env loaded                 — reads from env
"""
import os
def read_secret(name: str, default: str | None = None) -> str:
    """
    Read a secret value, preferring the _FILE variant over plain env var.
    Args:
        name:    Environment variable name (e.g. "PIPELINE_PASSWORD")
        default: Value to return if neither _FILE nor plain var is set.
                 If None and neither is set, raises KeyError — same
                 behaviour as env["MISSING_VAR"].
    Returns:
        The secret value as a string.
    Raises:
        KeyError:  If neither _FILE nor plain var is set and no default.
        FileNotFoundError: If _FILE is set but the file doesn't exist.
        ValueError: If _FILE is set but the file is empty.
    """
    file_var = name + "_FILE"
    file_path = os.environ.get(file_var)
    if file_path:
        with open(file_path) as f:
            value = f.read().strip()
        if not value:
            raise ValueError(
                f"Secret file for '{name}' is empty: {file_path}. "
                f"The file must contain the secret value."
            )
        return value
    if name in os.environ:
        return os.environ[name].strip()
    if default is not None:
        return default
    raise KeyError(
        f"Secret '{name}' not found. Set {name} or {file_var} in the "
        f"environment, or mount the secret file at the path specified "
        f"by {file_var}."
    )
