import json
import hashlib
import math
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Dict, Any, Union, Callable

try:
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.exceptions import InvalidSignature
    CRYPTO_AVAILABLE = True
except ImportError:
    CRYPTO_AVAILABLE = False
    class InvalidSignature(Exception):
        pass


class CertificateRevocationError(ValueError):
    """Raised when certificate revocation verification fails or a certificate is revoked."""

    def __init__(self, reason_code: str, message: str):
        self.reason_code = reason_code
        super().__init__(message)


_REVOCATION_REQUIRED_KEYS = frozenset({
    "version",
    "sequence",
    "issued_at",
    "expires_at",
    "signature",
    "revoked_certificate_digests",
    "revoked_nonces",
    "revoked_content_digests",
    "revoked_strategy_ids",
})
_REVOCATION_ALLOWED_KEYS = _REVOCATION_REQUIRED_KEYS | frozenset({"reason"})


def _validate_positive_finite(value: Optional[float], field_name: str) -> Optional[float]:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError(f"{field_name} must be finite and positive")
    return float(value)


def _parse_private_key(private_key: Any) -> Any:
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography library is required for signing")
    if isinstance(private_key, str):
        return ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key.strip()))
    if isinstance(private_key, bytes):
        return ed25519.Ed25519PrivateKey.from_private_bytes(private_key)
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        return private_key
    raise TypeError("private_key must be Ed25519PrivateKey, bytes, or hex string")


def _parse_aware_utc_datetime(
    value: Any,
    field_name: str,
    *,
    error_factory: Callable[[str], Exception],
) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise error_factory(f"{field_name} must be a non-empty ISO-8601 string")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise error_factory(f"{field_name} is not a valid ISO-8601 timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise error_factory(f"{field_name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _normalize_sha256_list(
    values: Any,
    field_name: str,
    *,
    require_list: bool,
    error_factory: Callable[[str], Exception],
) -> tuple[str, ...]:
    if require_list:
        if not isinstance(values, list):
            raise error_factory(f"{field_name} must be a list")
    elif isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise error_factory(f"{field_name} must be an iterable of SHA-256 hex digests")
    normalized: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise error_factory(f"{field_name} entries must be strings")
        digest = item.strip().lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise error_factory(f"{field_name} entries must be 64-char SHA-256 hex strings")
        normalized.append(digest)
    return tuple(normalized)


def _normalize_non_empty_str_list(
    values: Any,
    field_name: str,
    *,
    require_list: bool,
    error_factory: Callable[[str], Exception],
) -> tuple[str, ...]:
    if require_list:
        if not isinstance(values, list):
            raise error_factory(f"{field_name} must be a list")
    elif isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise error_factory(f"{field_name} must be an iterable of non-empty strings")
    normalized: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise error_factory(f"{field_name} entries must be non-empty strings")
        normalized.append(item)
    return tuple(normalized)


@dataclass
class Certificate:
    strategy_id: str
    expires_at: str
    signature: str
    content_digest: Optional[str] = None
    parameters: Optional[Dict[str, Any]] = None
    # Optional single-use token bound into the signature. When present the
    # execution engine rejects replay of the same nonce (P0 A1).
    nonce: Optional[str] = None


@dataclass(frozen=True)
class RevocationList:
    version: int
    sequence: int
    issued_at: str
    expires_at: str
    signature: str
    revoked_certificate_digests: tuple[str, ...] = ()
    revoked_nonces: tuple[str, ...] = ()
    revoked_content_digests: tuple[str, ...] = ()
    revoked_strategy_ids: tuple[str, ...] = ()
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "version": self.version,
            "sequence": self.sequence,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "signature": self.signature,
            "revoked_certificate_digests": list(self.revoked_certificate_digests),
            "revoked_nonces": list(self.revoked_nonces),
            "revoked_content_digests": list(self.revoked_content_digests),
            "revoked_strategy_ids": list(self.revoked_strategy_ids),
        }
        if self.reason is not None:
            data["reason"] = self.reason
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)


def certificate_digest(cert: Certificate) -> str:
    sig = cert.signature.strip().lower() if isinstance(cert.signature, str) else ""
    payload: Dict[str, Any] = {
        "strategy_id": cert.strategy_id,
        "expires_at": cert.expires_at,
        "content_digest": cert.content_digest,
        "parameters": cert.parameters,
        "signature": sig,
    }
    nonce = getattr(cert, "nonce", None)
    if nonce is not None:
        payload["nonce"] = nonce
    return hashlib.sha256(PromotionCertificateRegistry._canonical_json(payload)).hexdigest()


class PromotionCertificateRegistry:
    def __init__(
        self,
        public_key_hex: Optional[Union[str, bytes, Any]] = None,
        *,
        revocation_list_path: Optional[Union[str, Path]] = None,
        revocation_public_key_hex: Optional[Union[str, bytes, Any]] = None,
        revocation_max_age_seconds: Optional[float] = None,
        min_revocation_sequence: Optional[int] = None,
        require_revocation_source: bool = False,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        self._public_key = None
        if public_key_hex is not None:
            self._public_key = self._parse_public_key(public_key_hex)
        self._revocation_max_age_seconds = _validate_positive_finite(
            revocation_max_age_seconds, "revocation_max_age_seconds"
        )
        if min_revocation_sequence is not None and (
            type(min_revocation_sequence) is not int or min_revocation_sequence < 1
        ):
            raise ValueError("min_revocation_sequence must be an integer >= 1")
        self._min_revocation_sequence = min_revocation_sequence
        self._revocation_required = bool(
            require_revocation_source
            or revocation_list_path is not None
            or revocation_public_key_hex is not None
            or revocation_max_age_seconds is not None
        )
        if revocation_list_path is not None and str(revocation_list_path).strip():
            self._revocation_list_path: Optional[Path] = Path(revocation_list_path)
        else:
            self._revocation_list_path = None
        self._revocation_public_key = (
            self._parse_public_key(revocation_public_key_hex)
            if revocation_public_key_hex is not None
            else None
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _parse_public_key(key_input: Any) -> Optional[Any]:
        if not CRYPTO_AVAILABLE or key_input is None:
            return None
        if isinstance(key_input, ed25519.Ed25519PublicKey):
            return key_input
        if isinstance(key_input, bytes):
            if len(key_input) == 32:
                return ed25519.Ed25519PublicKey.from_public_bytes(key_input)
            elif len(key_input) == 64:
                try:
                    return ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_input.decode("ascii")))
                except Exception:
                    pass
        if isinstance(key_input, str):
            key_str = key_input.strip()
            try:
                key_bytes = bytes.fromhex(key_str)
                if len(key_bytes) == 32:
                    return ed25519.Ed25519PublicKey.from_public_bytes(key_bytes)
            except Exception:
                pass
        return None

    def verify_revocation_list(
        self,
        *,
        min_sequence: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Optional[RevocationList]:
        if not self._revocation_required and min_sequence is None:
            return None
        if self._revocation_list_path is None:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_UNAVAILABLE",
                "Revocation list path is not configured",
            )
        if self._revocation_public_key is None:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_UNAVAILABLE",
                "Revocation verification public key is not configured or invalid",
            )
        try:
            raw = self._revocation_list_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_UNAVAILABLE",
                f"Failed to read revocation list: {exc}",
            ) from exc

        def _invalid(msg: str) -> CertificateRevocationError:
            return CertificateRevocationError("CERTIFICATE_REVOCATION_INVALID", msg)

        try:
            data = json.loads(raw)
        except Exception as exc:
            raise _invalid(f"Revocation list is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise _invalid("Revocation list must be a JSON object")

        missing_keys = _REVOCATION_REQUIRED_KEYS - data.keys()
        if missing_keys:
            raise _invalid(f"Revocation list missing required keys: {sorted(missing_keys)}")
        unknown_keys = set(data.keys()) - _REVOCATION_ALLOWED_KEYS
        if unknown_keys:
            raise _invalid(f"Revocation list contains unknown keys: {sorted(unknown_keys)}")

        signature = data.get("signature")
        if not isinstance(signature, str) or not signature.strip():
            raise _invalid("Revocation list signature is missing or invalid")
        try:
            sig_bytes = bytes.fromhex(signature.strip())
        except ValueError as exc:
            raise _invalid("Revocation list signature has invalid hex encoding") from exc
        if len(sig_bytes) != 64:
            raise _invalid("Revocation list signature must be 64 bytes")

        unsigned_body = {k: v for k, v in data.items() if k != "signature"}
        try:
            self._revocation_public_key.verify(sig_bytes, self._canonical_json(unsigned_body))
        except InvalidSignature as exc:
            raise _invalid("Revocation list Ed25519 signature verification failed") from exc
        except Exception as exc:
            raise _invalid(f"Revocation list signature verification error: {exc}") from exc

        version = data["version"]
        if type(version) is not int or version != 1:
            raise _invalid("Revocation list version must equal 1")
        sequence = data["sequence"]
        if type(sequence) is not int or sequence < 1:
            raise _invalid("Revocation list sequence must be an integer >= 1")
        reason = data.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise _invalid("Revocation list reason must be a string when present")

        revoked_certificate_digests = _normalize_sha256_list(
            data["revoked_certificate_digests"],
            "revoked_certificate_digests",
            require_list=True,
            error_factory=_invalid,
        )
        revoked_content_digests = _normalize_sha256_list(
            data["revoked_content_digests"],
            "revoked_content_digests",
            require_list=True,
            error_factory=_invalid,
        )
        revoked_nonces = _normalize_non_empty_str_list(
            data["revoked_nonces"],
            "revoked_nonces",
            require_list=True,
            error_factory=_invalid,
        )
        revoked_strategy_ids = _normalize_non_empty_str_list(
            data["revoked_strategy_ids"],
            "revoked_strategy_ids",
            require_list=True,
            error_factory=_invalid,
        )
        issued_dt = _parse_aware_utc_datetime(
            data["issued_at"], "issued_at", error_factory=_invalid
        )
        expires_dt = _parse_aware_utc_datetime(
            data["expires_at"], "expires_at", error_factory=_invalid
        )
        if issued_dt > expires_dt:
            raise _invalid("Revocation list issued_at must be <= expires_at")

        current_time = now if now is not None else self._clock()
        if current_time.tzinfo is None or current_time.utcoffset() is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        else:
            current_time = current_time.astimezone(timezone.utc)

        if issued_dt > current_time + timedelta(seconds=5):
            raise _invalid("Revocation list issued_at is in the future")
        if expires_dt < current_time:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_STALE",
                "Revocation list is expired",
            )
        if (
            self._revocation_max_age_seconds is not None
            and (current_time - issued_dt).total_seconds() > self._revocation_max_age_seconds
        ):
            raise CertificateRevocationError(
                "CERTIFICATE_REVOCATION_STALE",
                "Revocation list exceeded maximum allowed age",
            )

        min_candidates = [
            x for x in (self._min_revocation_sequence, min_sequence) if x is not None
        ]
        if min_candidates:
            effective_min_seq = max(min_candidates)
            if sequence < effective_min_seq:
                raise CertificateRevocationError(
                    "CERTIFICATE_REVOCATION_ROLLBACK",
                    f"Revocation list sequence {sequence} is behind minimum {effective_min_seq}",
                )

        return RevocationList(
            version=version,
            sequence=sequence,
            issued_at=data["issued_at"],
            expires_at=data["expires_at"],
            signature=signature.strip().lower(),
            revoked_certificate_digests=revoked_certificate_digests,
            revoked_nonces=revoked_nonces,
            revoked_content_digests=revoked_content_digests,
            revoked_strategy_ids=revoked_strategy_ids,
            reason=reason,
        )

    def check_certificate_revocation(
        self,
        cert: Certificate,
        *,
        min_sequence: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Optional[RevocationList]:
        rev_list = self.verify_revocation_list(min_sequence=min_sequence, now=now)
        if rev_list is None:
            return None

        cert_hash = certificate_digest(cert)
        if cert_hash in rev_list.revoked_certificate_digests:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOKED",
                f"Certificate digest {cert_hash} has been revoked",
            )

        cert_nonce = getattr(cert, "nonce", None)
        if cert_nonce is not None and str(cert_nonce) in rev_list.revoked_nonces:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOKED",
                f"Certificate nonce {cert_nonce!r} has been revoked",
            )

        cert_content_digest = getattr(cert, "content_digest", None)
        if (
            isinstance(cert_content_digest, str)
            and cert_content_digest.strip().lower() in rev_list.revoked_content_digests
        ):
            raise CertificateRevocationError(
                "CERTIFICATE_REVOKED",
                f"Certificate content_digest {cert_content_digest} has been revoked",
            )

        if str(cert.strategy_id) in rev_list.revoked_strategy_ids:
            raise CertificateRevocationError(
                "CERTIFICATE_REVOKED",
                f"Strategy {cert.strategy_id!r} certificates have been revoked",
            )

        return rev_list

    def verify(self, cert: Certificate, public_key: Optional[Union[str, bytes, Any]] = None) -> bool:
        if cert is None:
            raise ValueError("Missing certificate")

        nonce = getattr(cert, "nonce", None)
        if nonce is not None and (not isinstance(nonce, str) or not nonce):
            raise ValueError("Invalid certificate nonce")
        
        # Check expiry
        if not cert.expires_at or not isinstance(cert.expires_at, str):
            raise ValueError("Invalid expiry format")
        try:
            expires = datetime.fromisoformat(cert.expires_at.replace("Z", "+00:00"))
            if expires < datetime.now(timezone.utc):
                raise ValueError("Certificate is expired")
        except ValueError as e:
            if "expired" in str(e):
                raise
            raise ValueError("Invalid expiry format")

        pub = self._parse_public_key(public_key) if public_key is not None else self._public_key
        if pub is None:
            raise ValueError("Forged signature: no public key configured for verification")

        if not cert.signature or not isinstance(cert.signature, str):
            raise ValueError("Forged signature: missing or invalid signature")

        try:
            sig_bytes = bytes.fromhex(cert.signature.strip())
            if len(sig_bytes) != 64:
                raise ValueError("Forged signature: invalid signature length")
        except Exception as e:
            raise ValueError("Forged signature: invalid hex encoding") from e

        payload = {
            "strategy_id": cert.strategy_id,
            "expires_at": cert.expires_at,
            "content_digest": cert.content_digest,
            "parameters": cert.parameters,
        }
        # Nonce participates in the signature ONLY when present, so
        # certificates issued before the field existed still verify.
        if nonce is not None:
            payload["nonce"] = nonce
        payload_bytes = self._canonical_json(payload)

        try:
            pub.verify(sig_bytes, payload_bytes)
        except InvalidSignature as e:
            raise ValueError("Forged signature: Ed25519 verification failed") from e
        except Exception as e:
            raise ValueError("Forged signature") from e

        if self._revocation_required:
            self.check_certificate_revocation(cert)

        return True

    @staticmethod
    def _canonical_json(data: dict) -> bytes:
        return json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")


def create_signed_certificate(
    private_key: Any,
    strategy_id: str,
    expires_at: str,
    content_digest: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    nonce: Optional[str] = None,
) -> Certificate:
    if nonce is not None and (not isinstance(nonce, str) or not nonce):
        raise ValueError("nonce must be a non-empty string when provided")

    signing_key = _parse_private_key(private_key)

    payload = {
        "strategy_id": strategy_id,
        "expires_at": expires_at,
        "content_digest": content_digest,
        "parameters": parameters,
    }
    # Mirror verify(): the nonce is bound into the signature only when present.
    if nonce:
        payload["nonce"] = nonce
    payload_bytes = PromotionCertificateRegistry._canonical_json(payload)
    sig_bytes = signing_key.sign(payload_bytes)
    return Certificate(
        strategy_id=strategy_id,
        expires_at=expires_at,
        signature=sig_bytes.hex(),
        content_digest=content_digest,
        parameters=parameters,
        nonce=nonce or None,
    )


def create_signed_revocation_list(
    private_key: Any,
    *,
    sequence: int,
    issued_at: str,
    expires_at: str,
    revoked_certificate_digests: Iterable[str] = (),
    revoked_nonces: Iterable[str] = (),
    revoked_content_digests: Iterable[str] = (),
    revoked_strategy_ids: Iterable[str] = (),
    reason: Optional[str] = None,
) -> RevocationList:
    if type(sequence) is not int or sequence < 1:
        raise ValueError("sequence must be an integer >= 1")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("reason must be a string when provided")

    issued_dt = _parse_aware_utc_datetime(issued_at, "issued_at", error_factory=ValueError)
    expires_dt = _parse_aware_utc_datetime(expires_at, "expires_at", error_factory=ValueError)
    if issued_dt > expires_dt:
        raise ValueError("issued_at must be <= expires_at")

    norm_cert_digests = _normalize_sha256_list(
        revoked_certificate_digests,
        "revoked_certificate_digests",
        require_list=False,
        error_factory=ValueError,
    )
    norm_content_digests = _normalize_sha256_list(
        revoked_content_digests,
        "revoked_content_digests",
        require_list=False,
        error_factory=ValueError,
    )
    norm_nonces = _normalize_non_empty_str_list(
        revoked_nonces,
        "revoked_nonces",
        require_list=False,
        error_factory=ValueError,
    )
    norm_strategy_ids = _normalize_non_empty_str_list(
        revoked_strategy_ids,
        "revoked_strategy_ids",
        require_list=False,
        error_factory=ValueError,
    )

    signing_key = _parse_private_key(private_key)
    unsigned_body: Dict[str, Any] = {
        "version": 1,
        "sequence": sequence,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "revoked_certificate_digests": list(norm_cert_digests),
        "revoked_nonces": list(norm_nonces),
        "revoked_content_digests": list(norm_content_digests),
        "revoked_strategy_ids": list(norm_strategy_ids),
    }
    if reason is not None:
        unsigned_body["reason"] = reason

    sig_bytes = signing_key.sign(PromotionCertificateRegistry._canonical_json(unsigned_body))
    return RevocationList(
        version=1,
        sequence=sequence,
        issued_at=issued_at,
        expires_at=expires_at,
        signature=sig_bytes.hex(),
        revoked_certificate_digests=norm_cert_digests,
        revoked_nonces=norm_nonces,
        revoked_content_digests=norm_content_digests,
        revoked_strategy_ids=norm_strategy_ids,
        reason=reason,
    )


def execution_scope_parameters(
    instrument: str,
    side: str,
    max_quantity: int,
    account: str,
    order_types: Optional[list] = None,
) -> Dict[str, Any]:
    """Execution-scope parameter block required by the engine's submit gate.

    The engine hard-rejects intents whose certificate lacks these bindings
    (P0 A1): a certificate authorizes a bounded execution scope, not merely a
    strategy identity."""
    scope: Dict[str, Any] = {
        "instrument": str(instrument),
        "side": str(side).upper(),
        "max_quantity": int(max_quantity),
        "account": str(account),
    }
    if order_types is not None:
        scope["order_types"] = [str(t).upper() for t in order_types]
    return scope
