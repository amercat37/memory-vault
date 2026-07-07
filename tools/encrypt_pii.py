#!/usr/bin/env python3
"""
encrypt_pii.py — Generate an encrypted entry for redaction_context.md
------------------------------------------------------------------------
Standalone manual tool. Not part of the nightly pipeline — run by hand
whenever you need to add a new PII value (SSN, phone, address, name,
account number, password, anything) to redaction_context.md.

Reads the encryption key from pipeline/redaction_key.txt (a sibling
folder to this script's tools/ folder). The key is NOT stored in .env —
it lives only in that file until the pipeline image is built (then it's
baked into the image and the host copy is deleted), with a recovery
copy kept in Vaultwarden. The file must be a 64-character hex string
(32 bytes) — generate with:
  python3 -c "import secrets; print(secrets.token_hex(32))"

Uses AES-256-GCM (authenticated encryption — tampering/corruption is
detected, not just possible). A fresh random 12-byte nonce is generated
for every encryption, so encrypting the same value twice produces two
different-looking ciphertexts — this matters because identical ciphertext
would otherwise leak that two stored entries are the same underlying value.

Output format: base64(nonce + ciphertext + auth_tag) as one string,
ready to paste as a bullet line in redaction_context.md.

Input is never taken as a command-line argument and never echoed to the
screen — both would leave the real value sitting in shell history or
terminal scrollback indefinitely. Input is collected via getpass (hidden)
and requested twice to catch typos, since a hidden-input mismatch fails
silently otherwise: the wrong value gets encrypted, and the real value
would never be redacted by the pipeline with no error anywhere to
indicate why.

This script never writes to any file. It only prints the resulting
encrypted line for you to paste into redaction_context.md.
"""

import os
import sys
import getpass
import base64

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    print("ERROR: the 'cryptography' package is not installed.", file=sys.stderr)
    print("Install with: pip install cryptography --break-system-packages", file=sys.stderr)
    sys.exit(1)

NONCE_SIZE = 12  # bytes — standard for AES-GCM


def load_key():
    """
    Load the encryption key from pipeline/redaction_key.txt — a sibling
    folder to this script's own tools/ folder. The key is no longer
    stored in .env; it lives only in this file (deleted from the host
    after the pipeline image is built, baked into the image layer) and
    in Vaultwarden as the recovery copy.

    Exits with a clear error if missing or the wrong size — proceeding
    with a bad key would silently produce ciphertext the pipeline can
    never decrypt, or crash later with a much less clear error.
    """
    key_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "../pipeline/redaction_key.txt"
    )
    if not os.path.exists(key_path):
        print(f"ERROR: redaction_key.txt not found at {key_path}", file=sys.stderr)
        print("This file only exists before the pipeline image is built —", file=sys.stderr)
        print("if it's been removed, pull the key from Vaultwarden and", file=sys.stderr)
        print("temporarily recreate it to run this script.", file=sys.stderr)
        sys.exit(1)

    with open(key_path) as f:
        key_hex = f.read().strip()

    if not key_hex:
        print(f"ERROR: {key_path} is empty.", file=sys.stderr)
        print("Generate a key with:", file=sys.stderr)
        print('  python3 -c "import secrets; print(secrets.token_hex(32))"', file=sys.stderr)
        sys.exit(1)

    try:
        key_bytes = bytes.fromhex(key_hex)
    except ValueError:
        print("ERROR: REDACTION_KEY is not valid hex.", file=sys.stderr)
        sys.exit(1)

    if len(key_bytes) != 32:
        print(f"ERROR: REDACTION_KEY must be 32 bytes (64 hex chars) for AES-256.", file=sys.stderr)
        print(f"Got {len(key_bytes)} bytes instead.", file=sys.stderr)
        sys.exit(1)

    return key_bytes


def prompt_value():
    """
    Prompt for a value twice, hidden, and require an exact match before
    proceeding. Returns the confirmed value.
    """
    while True:
        value = getpass.getpass("Enter value to encrypt (input hidden): ")
        confirm = getpass.getpass("Confirm value (input hidden): ")

        if not value:
            print("Value cannot be empty. Try again.\n")
            continue

        if value != confirm:
            print("Values did not match. Try again.\n")
            continue

        return value


def encrypt_value(value, key_bytes):
    nonce = os.urandom(NONCE_SIZE)
    aesgcm = AESGCM(key_bytes)
    ciphertext = aesgcm.encrypt(nonce, value.encode(), None)
    blob = nonce + ciphertext
    return base64.b64encode(blob).decode()


def main():
    key_bytes = load_key()

    value = prompt_value()
    print()

    comment = input("Optional comment for this entry (e.g. 'SSN', 'home address') — press enter to skip: ").strip()

    encrypted = encrypt_value(value, key_bytes)

    line = f"- {encrypted}"
    if comment:
        line += f"  # {comment}"

    print()
    print("─" * 60)
    print("Paste this line under ## Entries in redaction_context.md:")
    print()
    print(line)
    print("─" * 60)


if __name__ == "__main__":
    main()
