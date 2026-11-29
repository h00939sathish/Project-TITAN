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
        [--replace] \\
        [--public-key-hex <hex>]  # used only to verify existing file on disk

Writes the signed RevocationList JSON atomically via a temp file + flush/fsync + os.replace.
If --out-file already exists, the existing list is validated and its revoked entries
are merged (unless --replace is specified), and the new sequence must be strictly
greater than the current sequence (anti-rollback enforcement).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def _parse_utc_iso8601(value: Any, field_name: str) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp string into UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 string")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {exc}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _merge_unique(
    existing_items: list[str],
    new_items: list[str],
    *,
    normalize_hex: bool = False,
) -> tuple[str, ...]:
    """Union existing and new selector entries, deduplicating while preserving order."""
    seen: dict[str, None] = {}
    for item in (*existing_items, *new_items):
        key = item.strip().lower() if (normalize_hex and isinstance(item, str)) else item
        seen.setdefault(key, None)
    return tuple(seen.keys())


def _load_existing(path: Path, public_key_hex: Optional[str]) -> Optional[dict[str, Any]]:
    """
    Read existing revocation list JSON and return its parsed metadata and selectors.
    Optionally verifies schema and Ed25519 signature when public_key_hex is provided,
    using the bundle's own issued_at so expired bundles can still be rotated.
    Returns None if file is absent.
    Raises ValueError on parse, schema, or signature errors.
    """
    if not path.exists():
        return None

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Cannot read existing revocation file: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Existing revocation file is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Existing revocation file must be a JSON object")

    seq = data.get("sequence")
    if type(seq) is not int or seq < 1:
        raise ValueError(f"Existing revocation list has invalid sequence: {seq!r}")

    issued_dt = _parse_utc_iso8601(data.get("issued_at"), "Existing revocation list issued_at")

    if public_key_hex is not None:
        try:
            from titan.research.promotion_certificate import PromotionCertificateRegistry
        except ImportError as exc:
            raise SystemExit(
                f"Cannot import titan to verify existing file: {exc}"
            )
        try:
            registry = PromotionCertificateRegistry(
                revocation_list_path=path,
                revocation_public_key_hex=public_key_hex,
                require_revocation_source=True,
            )
            rev_list = registry.verify_revocation_list(now=issued_dt)
        except Exception as exc:
            raise ValueError(
                f"Verification of existing revocation list failed: {exc}"
            ) from exc
        if rev_list is None:
            raise ValueError("Verification of existing revocation list returned no bundle")
        return {
            "sequence": rev_list.sequence,
            "revoked_certificate_digests": list(rev_list.revoked_certificate_digests),
            "revoked_nonces": list(rev_list.revoked_nonces),
            "revoked_content_digests": list(rev_list.revoked_content_digests),
            "revoked_strategy_ids": list(rev_list.revoked_strategy_ids),
            "reason": rev_list.reason,
        }

    for field in (
        "revoked_certificate_digests",
        "revoked_nonces",
        "revoked_content_digests",
        "revoked_strategy_ids",
    ):
        value = data.get(field, [])
        if not isinstance(value, list):
            raise ValueError(f"Existing revocation list field {field!r} must be a list")

    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("Existing revocation list field 'reason' must be a string")

    return {
        "sequence": seq,
        "revoked_certificate_digests": list(data.get("revoked_certificate_digests", [])),
        "revoked_nonces": list(data.get("revoked_nonces", [])),
        "revoked_content_digests": list(data.get("revoked_content_digests", [])),
        "revoked_strategy_ids": list(data.get("revoked_strategy_ids", [])),
        "reason": reason,
    }


def main(argv: Optional[list[str]] = None) -> None:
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
        "--replace",
        action="store_true",
        help=(
            "Replace existing revoked entries instead of merging them when "
            "--out-file already exists (still requires strictly higher sequence)."
        ),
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

    args = parser.parse_args(argv)

    # Import after arg parse so --help works without titan installed
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from titan.research.promotion_certificate import create_signed_revocation_list
    except ImportError as exc:
        sys.exit(f"ERROR: Cannot import required modules: {exc}")

    # --- Load and validate existing file ---
    out_path = Path(args.out_file)
    try:
        existing = _load_existing(out_path, args.public_key_hex)
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")

    existing_seq = existing["sequence"] if existing is not None else None

    # --- Determine new sequence ---
    if args.sequence is not None:
        new_seq = args.sequence
    else:
        new_seq = (existing_seq + 1) if existing_seq is not None else 1

    if type(new_seq) is not int or new_seq < 1:
        sys.exit(f"ERROR: Sequence must be an integer >= 1, got {new_seq!r}.")

    if existing_seq is not None and new_seq <= existing_seq:
        sys.exit(
            f"ERROR: New sequence {new_seq} must be strictly greater than existing "
            f"sequence {existing_seq} (anti-rollback enforcement)."
        )

    # --- Determine and validate timestamps ---
    issued_at = args.issued_at or datetime.now(timezone.utc).isoformat()
    try:
        issued_dt = _parse_utc_iso8601(issued_at, "issued_at")
        expires_dt = _parse_utc_iso8601(args.expires_at, "expires_at")
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")

    if expires_dt <= issued_dt:
        sys.exit(
            f"ERROR: --expires-at ({args.expires_at}) must be strictly after "
            f"issued_at ({issued_at})."
        )

    # --- Parse private key ---
    try:
        priv_bytes = bytes.fromhex(args.private_key_hex)
        if len(priv_bytes) != 32:
            raise ValueError(f"Expected 32 bytes, got {len(priv_bytes)}")
        priv_key = Ed25519PrivateKey.from_private_bytes(priv_bytes)
    except Exception as exc:
        sys.exit(f"ERROR: Invalid --private-key-hex: {exc}")

    # --- Merge or replace selectors and reason ---
    if existing is not None and not args.replace:
        cert_digests = _merge_unique(
            existing["revoked_certificate_digests"],
            args.revoke_cert_digests,
            normalize_hex=True,
        )
        nonces = _merge_unique(existing["revoked_nonces"], args.revoke_nonces)
        content_digests = _merge_unique(
            existing["revoked_content_digests"],
            args.revoke_content_digests,
            normalize_hex=True,
        )
        strategy_ids = _merge_unique(
            existing["revoked_strategy_ids"], args.revoke_strategy_ids
        )
        reason = args.reason if args.reason is not None else existing.get("reason")
    else:
        cert_digests = _merge_unique([], args.revoke_cert_digests, normalize_hex=True)
        nonces = _merge_unique([], args.revoke_nonces)
        content_digests = _merge_unique(
            [], args.revoke_content_digests, normalize_hex=True
        )
        strategy_ids = _merge_unique([], args.revoke_strategy_ids)
        reason = args.reason

    # --- Create revocation list ---
    try:
        rev_list = create_signed_revocation_list(
            priv_key,
            sequence=new_seq,
            issued_at=issued_at,
            expires_at=args.expires_at,
            revoked_certificate_digests=cert_digests,
            revoked_nonces=nonces,
            revoked_content_digests=content_digests,
            revoked_strategy_ids=strategy_ids,
            reason=reason,
        )
    except Exception as exc:
        sys.exit(f"ERROR: Failed to create signed revocation list: {exc}")

    # --- Atomic write via temp file + flush + fsync + os.replace ---
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=out_path.parent, prefix=".revoke_tmp_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(rev_list.to_json())
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        os.replace(tmp_path, str(out_path))
    except Exception as exc:
        sys.exit(f"ERROR: Failed to write revocation list to {out_path}: {exc}")

    # --- Report ---
    total_revoked = (
        len(rev_list.revoked_certificate_digests)
        + len(rev_list.revoked_nonces)
        + len(rev_list.revoked_content_digests)
        + len(rev_list.revoked_strategy_ids)
    )
    print(
        f"OK: Signed revocation list written to {out_path}\n"
        f"    sequence={new_seq}, issued_at={issued_at}, expires_at={args.expires_at}\n"
        f"    revoked entries: {total_revoked}"
        + (f"\n    reason: {rev_list.reason}" if rev_list.reason else "")
    )


if __name__ == "__main__":
    main()
