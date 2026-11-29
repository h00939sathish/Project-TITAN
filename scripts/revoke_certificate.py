#!/usr/bin/env python3
"""
scripts/revoke_certificate.py — Atomic signed RevocationList issuance tool (ADR-042).

Usage:
    python scripts/revoke_certificate.py \\
        --private-key-hex <hex> \\
        --out-file <path> \\
        --expires-at <ISO8601_UTC> \\
        [--sequence <int>] \\
        [--issued-at <ISO8601_UTC>] \\
        [--revoke-cert-digest <hex>] ... \\
        [--revoke-nonce <str>] ... \\
        [--revoke-content-digest <hex>] ... \\
        [--revoke-strategy-id <str>] ... \\
        [--reason <str>] \\
        [--public-key-hex <hex>]  # used only to verify existing file on disk

Writes the signed RevocationList JSON atomically via a temp file + os.replace.
If --out-file already exists, the existing list is verified and the new sequence
must be strictly greater than the current sequence (anti-rollback enforcement).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _load_existing(path: Path, public_key_hex: Optional[str]) -> Optional[int]:
    """
    Read existing revocation list JSON and return its sequence number.
    Optionally verifies the signature when public_key_hex is provided.
    Returns None if file is absent.
    Raises ValueError on parse or signature errors.
    """
    if not path.exists():
        return None

    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Existing revocation file is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Existing revocation file must be a JSON object")

    seq = data.get("sequence")
    if not isinstance(seq, int) or seq < 1:
        raise ValueError(f"Existing revocation list has invalid sequence: {seq!r}")

    if public_key_hex:
        # Verify signature against stored list via PromotionCertificateRegistry
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )
            from titan.research.promotion_certificate import verify_revocation_list
        except ImportError as exc:
            raise SystemExit(
                f"Cannot import titan or cryptography to verify existing file: {exc}"
            )
        pub_bytes = bytes.fromhex(public_key_hex)
        pub_key = Ed25519PublicKey.from_public_bytes(pub_bytes)
        try:
            verify_revocation_list(raw, pub_key)
        except Exception as exc:
            raise ValueError(
                f"Signature verification of existing revocation list failed: {exc}"
            ) from exc

    return seq


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Issue or extend a signed certificate revocation list (ADR-042).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--private-key-hex",
        required=True,
        metavar="HEX",
        help="Ed25519 private key (32-byte raw hex) used to sign the list.",
    )
    parser.add_argument(
        "--out-file",
        required=True,
        metavar="PATH",
        help="Destination file for the signed RevocationList JSON (written atomically).",
    )
    parser.add_argument(
        "--expires-at",
        required=True,
        metavar="ISO8601",
        help="UTC expiry timestamp, e.g. 2026-12-01T00:00:00Z.",
    )
    parser.add_argument(
        "--sequence",
        type=int,
        default=None,
        metavar="INT",
        help=(
            "Sequence number for this list (must be > current if file exists). "
            "Defaults to current_sequence + 1, or 1 for a new file."
        ),
    )
    parser.add_argument(
        "--issued-at",
        default=None,
        metavar="ISO8601",
        help="UTC issuance timestamp (defaults to now).",
    )
    parser.add_argument(
        "--revoke-cert-digest",
        action="append",
        dest="revoke_cert_digests",
        default=[],
        metavar="HEX",
        help="Certificate digest to revoke (repeatable).",
    )
    parser.add_argument(
        "--revoke-nonce",
        action="append",
        dest="revoke_nonces",
        default=[],
        metavar="STR",
        help="Certificate nonce to revoke (repeatable).",
    )
    parser.add_argument(
        "--revoke-content-digest",
        action="append",
        dest="revoke_content_digests",
        default=[],
        metavar="HEX",
        help="Content digest to revoke (repeatable).",
    )
    parser.add_argument(
        "--revoke-strategy-id",
        action="append",
        dest="revoke_strategy_ids",
        default=[],
        metavar="STR",
        help="Strategy ID to revoke (repeatable).",
    )
    parser.add_argument(
        "--reason",
        default=None,
        metavar="STR",
        help="Human-readable reason for this revocation batch.",
    )
    parser.add_argument(
        "--public-key-hex",
        default=None,
        metavar="HEX",
        help=(
            "Ed25519 public key (32-byte raw hex) to verify the existing file's "
            "signature before issuing a new list. Recommended for safety."
        ),
    )

    args = parser.parse_args()

    # Import after arg parse so --help works without titan installed
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from titan.research.promotion_certificate import create_signed_revocation_list
    except ImportError as exc:
        sys.exit(f"ERROR: Cannot import required modules: {exc}")

    # --- Load and validate existing file ---
    out_path = Path(args.out_file)
    try:
        existing_seq = _load_existing(out_path, args.public_key_hex)
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")

    # --- Determine new sequence ---
    if args.sequence is not None:
        new_seq = args.sequence
    else:
        new_seq = (existing_seq + 1) if existing_seq is not None else 1

    if existing_seq is not None and new_seq <= existing_seq:
        sys.exit(
            f"ERROR: New sequence {new_seq} must be strictly greater than existing "
            f"sequence {existing_seq} (anti-rollback enforcement)."
        )

    # --- Determine issued_at ---
    issued_at = args.issued_at or datetime.now(timezone.utc).isoformat()

    # --- Parse private key ---
    try:
        priv_bytes = bytes.fromhex(args.private_key_hex)
        if len(priv_bytes) != 32:
            raise ValueError(f"Expected 32 bytes, got {len(priv_bytes)}")
        priv_key = Ed25519PrivateKey.from_private_bytes(priv_bytes)
    except Exception as exc:
        sys.exit(f"ERROR: Invalid --private-key-hex: {exc}")

    # --- Create revocation list ---
    try:
        rev_list = create_signed_revocation_list(
            priv_key,
            sequence=new_seq,
            issued_at=issued_at,
            expires_at=args.expires_at,
            revoked_certificate_digests=tuple(args.revoke_cert_digests),
            revoked_nonces=tuple(args.revoke_nonces),
            revoked_content_digests=tuple(args.revoke_content_digests),
            revoked_strategy_ids=tuple(args.revoke_strategy_ids),
            reason=args.reason,
        )
    except Exception as exc:
        sys.exit(f"ERROR: Failed to create signed revocation list: {exc}")

    # --- Atomic write via temp file + os.replace ---
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=out_path.parent, prefix=".revoke_tmp_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(rev_list.to_json())
        except Exception:
            os.unlink(tmp_path)
            raise
        os.replace(tmp_path, str(out_path))
    except Exception as exc:
        sys.exit(f"ERROR: Failed to write revocation list to {out_path}: {exc}")

    # --- Report ---
    total_revoked = (
        len(args.revoke_cert_digests)
        + len(args.revoke_nonces)
        + len(args.revoke_content_digests)
        + len(args.revoke_strategy_ids)
    )
    print(
        f"OK: Signed revocation list written to {out_path}\n"
        f"    sequence={new_seq}, issued_at={issued_at}, expires_at={args.expires_at}\n"
        f"    revoked entries: {total_revoked}"
        + (f"\n    reason: {args.reason}" if args.reason else "")
    )


if __name__ == "__main__":
    main()
