"""CLI tests for scripts/revoke_certificate.py (ADR-042)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from titan.research.promotion_certificate import (
    CertificateRevocationError,
    PromotionCertificateRegistry,
    create_signed_revocation_list,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "revoke_certificate.py"


def _generate_keypair_hex() -> tuple[Ed25519PrivateKey, str, str]:
    priv = Ed25519PrivateKey.generate()
    priv_hex = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return priv, priv_hex, pub_hex


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_initial_creation_verifies_with_registry(tmp_path: Path) -> None:
    _, priv_hex, pub_hex = _generate_keypair_hex()
    out_file = tmp_path / "revocations.json"
    now = datetime.now(timezone.utc)
    issued_at = now.isoformat()
    expires_at = (now + timedelta(hours=2)).isoformat()

    cert_digest = "a" * 64
    content_digest = "b" * 64

    result = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--out-file",
        str(out_file),
        "--issued-at",
        issued_at,
        "--expires-at",
        expires_at,
        "--revoke-cert-digest",
        cert_digest,
        "--revoke-nonce",
        "nonce-1",
        "--revoke-content-digest",
        content_digest,
        "--revoke-strategy-id",
        "strat-1",
        "--reason",
        "initial compromise",
    )
    assert result.returncode == 0, result.stderr
    assert out_file.exists()

    registry = PromotionCertificateRegistry(
        revocation_list_path=out_file,
        revocation_public_key_hex=pub_hex,
        require_revocation_source=True,
    )
    verified = registry.verify_revocation_list(now=now + timedelta(seconds=1))
    assert verified is not None
    assert verified.sequence == 1
    assert verified.revoked_certificate_digests == (cert_digest,)
    assert verified.revoked_nonces == ("nonce-1",)
    assert verified.revoked_content_digests == (content_digest,)
    assert verified.revoked_strategy_ids == ("strat-1",)
    assert verified.reason == "initial compromise"


def test_append_merges_all_selectors_preserves_reason_and_increments_sequence(
    tmp_path: Path,
) -> None:
    _, priv_hex, pub_hex = _generate_keypair_hex()
    out_file = tmp_path / "revocations.json"
    now = datetime.now(timezone.utc)

    cert1 = "1" * 64
    cert2 = "2" * 64
    content1 = "3" * 64
    content2 = "4" * 64

    first = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--out-file",
        str(out_file),
        "--issued-at",
        now.isoformat(),
        "--expires-at",
        (now + timedelta(hours=1)).isoformat(),
        "--revoke-cert-digest",
        cert1,
        "--revoke-nonce",
        "nonce-1",
        "--revoke-content-digest",
        content1,
        "--revoke-strategy-id",
        "strat-1",
        "--reason",
        "batch-1-reason",
    )
    assert first.returncode == 0, first.stderr

    # Append new selectors across all 4 axes + duplicate cert1 in uppercase; omit --reason
    second = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        pub_hex,
        "--out-file",
        str(out_file),
        "--issued-at",
        (now + timedelta(seconds=5)).isoformat(),
        "--expires-at",
        (now + timedelta(hours=3)).isoformat(),
        "--revoke-cert-digest",
        cert1.upper(),
        "--revoke-cert-digest",
        cert2,
        "--revoke-nonce",
        "nonce-2",
        "--revoke-content-digest",
        content2,
        "--revoke-strategy-id",
        "strat-2",
    )
    assert second.returncode == 0, second.stderr

    registry = PromotionCertificateRegistry(
        revocation_list_path=out_file,
        revocation_public_key_hex=pub_hex,
        require_revocation_source=True,
    )
    verified = registry.verify_revocation_list(now=now + timedelta(seconds=10))
    assert verified is not None
    assert verified.sequence == 2
    assert verified.revoked_certificate_digests == (cert1, cert2)
    assert verified.revoked_nonces == ("nonce-1", "nonce-2")
    assert verified.revoked_content_digests == (content1, content2)
    assert verified.revoked_strategy_ids == ("strat-1", "strat-2")
    assert verified.reason == "batch-1-reason"


def test_rotate_expired_bundle_with_public_key_hex_retains_entries(
    tmp_path: Path,
) -> None:
    priv, priv_hex, pub_hex = _generate_keypair_hex()
    out_file = tmp_path / "revocations.json"
    now = datetime.now(timezone.utc)

    expired_bundle = create_signed_revocation_list(
        priv,
        sequence=4,
        issued_at=(now - timedelta(hours=4)).isoformat(),
        expires_at=(now - timedelta(hours=1)).isoformat(),
        revoked_certificate_digests=("a" * 64,),
        revoked_nonces=("expired-nonce",),
        revoked_content_digests=("c" * 64,),
        revoked_strategy_ids=("expired-strat",),
        reason="carry-over",
    )
    out_file.write_text(expired_bundle.to_json(), encoding="utf-8")

    # Confirm bundle is indeed expired relative to `now`
    registry = PromotionCertificateRegistry(
        revocation_list_path=out_file,
        revocation_public_key_hex=pub_hex,
        require_revocation_source=True,
    )
    try:
        registry.verify_revocation_list(now=now)
        raise AssertionError("Expected expired bundle to fail verification at current time")
    except CertificateRevocationError as exc:
        assert exc.reason_code == "CERTIFICATE_REVOCATION_STALE"

    rotated = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        pub_hex,
        "--out-file",
        str(out_file),
        "--issued-at",
        now.isoformat(),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
    )
    assert rotated.returncode == 0, rotated.stderr

    verified = registry.verify_revocation_list(now=now + timedelta(seconds=1))
    assert verified is not None
    assert verified.sequence == 5
    assert verified.revoked_certificate_digests == ("a" * 64,)
    assert verified.revoked_nonces == ("expired-nonce",)
    assert verified.revoked_content_digests == ("c" * 64,)
    assert verified.revoked_strategy_ids == ("expired-strat",)
    assert verified.reason == "carry-over"


def test_replace_drops_prior_entries_and_enforces_higher_sequence(
    tmp_path: Path,
) -> None:
    priv, priv_hex, pub_hex = _generate_keypair_hex()
    out_file = tmp_path / "revocations.json"
    now = datetime.now(timezone.utc)

    initial = create_signed_revocation_list(
        priv,
        sequence=2,
        issued_at=(now - timedelta(minutes=10)).isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
        revoked_certificate_digests=("d" * 64,),
        revoked_nonces=("erroneous-nonce",),
        revoked_content_digests=("e" * 64,),
        revoked_strategy_ids=("erroneous-strat", "keep-strat"),
        reason="old-reason",
    )
    out_file.write_text(initial.to_json(), encoding="utf-8")
    original_bytes = out_file.read_bytes()

    # --replace must still reject sequence <= existing_sequence
    rollback = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        pub_hex,
        "--out-file",
        str(out_file),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
        "--sequence",
        "2",
        "--replace",
        "--revoke-strategy-id",
        "keep-strat",
    )
    assert rollback.returncode != 0
    assert out_file.read_bytes() == original_bytes

    replaced = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        pub_hex,
        "--out-file",
        str(out_file),
        "--issued-at",
        now.isoformat(),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
        "--replace",
        "--revoke-strategy-id",
        "keep-strat",
    )
    assert replaced.returncode == 0, replaced.stderr

    registry = PromotionCertificateRegistry(
        revocation_list_path=out_file,
        revocation_public_key_hex=pub_hex,
        require_revocation_source=True,
    )
    verified = registry.verify_revocation_list(now=now + timedelta(seconds=1))
    assert verified is not None
    assert verified.sequence == 3
    assert verified.revoked_certificate_digests == ()
    assert verified.revoked_nonces == ()
    assert verified.revoked_content_digests == ()
    assert verified.revoked_strategy_ids == ("keep-strat",)
    assert verified.reason is None


def test_errors_reject_and_preserve_existing_file_byte_for_byte(tmp_path: Path) -> None:
    priv, priv_hex, pub_hex = _generate_keypair_hex()
    _, _, other_pub_hex = _generate_keypair_hex()
    out_file = tmp_path / "revocations.json"
    now = datetime.now(timezone.utc)

    initial = create_signed_revocation_list(
        priv,
        sequence=3,
        issued_at=(now - timedelta(minutes=5)).isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
        revoked_nonces=("n-keep",),
    )
    out_file.write_text(initial.to_json(), encoding="utf-8")
    original_bytes = out_file.read_bytes()

    # 1. Rollback sequence (equal and lower)
    for bad_seq in ("3", "2"):
        res = _run_cli(
            "--private-key-hex",
            priv_hex,
            "--public-key-hex",
            pub_hex,
            "--out-file",
            str(out_file),
            "--expires-at",
            (now + timedelta(hours=2)).isoformat(),
            "--sequence",
            bad_seq,
        )
        assert res.returncode != 0
        assert out_file.read_bytes() == original_bytes

    # 2. Wrong --public-key-hex
    res_wrong_pub = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        other_pub_hex,
        "--out-file",
        str(out_file),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
    )
    assert res_wrong_pub.returncode != 0
    assert out_file.read_bytes() == original_bytes

    # 3. Bad private key hex (invalid hex and wrong length)
    for bad_priv in ("not-hex", "ab" * 16):
        res_bad_priv = _run_cli(
            "--private-key-hex",
            bad_priv,
            "--public-key-hex",
            pub_hex,
            "--out-file",
            str(out_file),
            "--expires-at",
            (now + timedelta(hours=2)).isoformat(),
        )
        assert res_bad_priv.returncode != 0
        assert out_file.read_bytes() == original_bytes

    # 4. expires_at <= issued_at
    same_ts = now.isoformat()
    earlier_ts = (now - timedelta(minutes=1)).isoformat()
    for bad_expires in (same_ts, earlier_ts):
        res_bad_exp = _run_cli(
            "--private-key-hex",
            priv_hex,
            "--public-key-hex",
            pub_hex,
            "--out-file",
            str(out_file),
            "--issued-at",
            same_ts,
            "--expires-at",
            bad_expires,
        )
        assert res_bad_exp.returncode != 0
        assert out_file.read_bytes() == original_bytes

    # 5. Tampered existing bundle
    tampered = json.loads(original_bytes.decode("utf-8"))
    tampered["revoked_nonces"] = ["tampered-nonce"]
    tampered_bytes = json.dumps(tampered).encode("utf-8")
    out_file.write_bytes(tampered_bytes)

    res_tampered = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--public-key-hex",
        pub_hex,
        "--out-file",
        str(out_file),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
    )
    assert res_tampered.returncode != 0
    assert out_file.read_bytes() == tampered_bytes

    # 6. Boolean sequence in existing bundle must be rejected (even without --public-key-hex)
    bool_seq = json.loads(original_bytes.decode("utf-8"))
    bool_seq["sequence"] = True
    bool_bytes = json.dumps(bool_seq).encode("utf-8")
    out_file.write_bytes(bool_bytes)

    res_bool = _run_cli(
        "--private-key-hex",
        priv_hex,
        "--out-file",
        str(out_file),
        "--expires-at",
        (now + timedelta(hours=2)).isoformat(),
    )
    assert res_bool.returncode != 0
    assert out_file.read_bytes() == bool_bytes
