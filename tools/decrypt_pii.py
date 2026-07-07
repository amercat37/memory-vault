#!/usr/bin/env python3
"""
decrypt_pii.py — Decrypt an entry from redaction_context.md
------------------------------------------------------------------------
Standalone manual tool, companion to encrypt_pii.py. Not part of the
nightly pipeline — run by hand to verify or inspect an existing
encrypted entry.

Reads the encryption key from pipeline/redaction_key.txt (a sibling
folder to this script's tools/ folder), matching exactly where
encrypt_pii.py reads it from.

Usage:
    python3 decrypt_pii.py
    (then paste the encrypted string when prompted)

    or:

    python3 decrypt_pii.py "BASE64_ENCRYPTED_STRING_HERE"

The decrypted value is printed to stdout. Since this reveals real PII,
only run this in a terminal you trust, and avoid leaving the output
sitting in scrollback longer than needed.
"""

import os
import sys
import base64

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
except ImportError:
    print("ERROR: the 'cryptography' package is not installed.", file=sys.stderr)
    print("Install with: pip install cryptography --break-system-packages", file=sys.stderr)
    sys.exit(1)

NONCE_SIZE = 12  # bytes — must match encrypt_pii.py


def load_key():
    """
    Load the encryption key from pipeline/redaction_key.txt — a sibling
    folder to this script's own tools/ folder. Mirrors encrypt_pii.py's
    load_key() exactly so both scripts agree on what a valid key looks
    like and where it lives.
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
        sys.exit(1)

    try:
        key_bytes = bytes.fromhex(key_hex)
    except ValueError:
        print("ERROR: redaction_key.txt does not contain valid hex.", file=sys.stderr)
        sys.exit(1)

    if len(key_bytes) != 32:
        print(f"ERROR: REDACTION_KEY must be 32 bytes (64 hex chars) for AES-256.", file=sys.stderr)
        print(f"Got {len(key_bytes)} bytes instead.", file=sys.stderr)
        sys.exit(1)

    return key_bytes


def decrypt_value(encrypted_b64, key_bytes):
    """
    Reverses encrypt_pii.py's encrypt_value() exactly: base64-decode,
    split nonce from ciphertext, AES-256-GCM decrypt.
    Raises InvalidTag if the key is wrong or the ciphertext was tampered
    with/corrupted — AES-GCM's authentication check catches this rather
    than silently returning garbage.
    """
    blob = base64.b64decode(encrypted_b64)
    nonce = blob[:NONCE_SIZE]
    ciphertext = blob[NONCE_SIZE:]
    aesgcm = AESGCM(key_bytes)
    plaintext = aesgcm.decrypt(nonce, ciphertext, None)
    return plaintext.decode()


def main():
    key_bytes = load_key()

    if len(sys.argv) > 1:
        encrypted_b64 = sys.argv[1].strip()
    else:
        try:
            encrypted_b64 = input("Paste the encrypted string: ").strip()
        except (EOFError, KeyboardInterrupt):
            # No stdin (e.g. run with no args in a non-interactive shell, or
            # the user hit Ctrl-D/Ctrl-C) — raw input() would dump an EOFError
            # traceback. Print a clean usage message instead.
            print(file=sys.stderr)  # break the line after the prompt / ^C
            print("No input provided.", file=sys.stderr)
            print("Usage: decrypt_pii.py [ENCRYPTED_STRING]", file=sys.stderr)
            print("Or run with no arguments and paste the string when prompted.",
                  file=sys.stderr)
            sys.exit(1)

    # Strip a leading "- " bullet prefix and any trailing comment if
    # the whole line was pasted directly from redaction_context.md.
    # Applied to both argv and prompt modes for consistent behaviour.
    if encrypted_b64.startswith("- "):
        encrypted_b64 = encrypted_b64[2:]
    if "#" in encrypted_b64:
        encrypted_b64 = encrypted_b64.split("#")[0].strip()

    if not encrypted_b64:
        print("ERROR: no encrypted string provided.", file=sys.stderr)
        sys.exit(1)

    try:
        plaintext = decrypt_value(encrypted_b64, key_bytes)
    except InvalidTag:
        print("ERROR: decryption failed — wrong key, or the ciphertext", file=sys.stderr)
        print("is corrupted/tampered with. AES-GCM's authentication check", file=sys.stderr)
        print("caught this rather than returning garbage.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"ERROR: could not decode/decrypt input: {e}", file=sys.stderr)
        sys.exit(1)

    print()
    print("Decrypted value:")
    print(f"  {plaintext}")


if __name__ == "__main__":
    main()
