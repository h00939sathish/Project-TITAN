# ADR-042: Trusted Execution-Certificate Revocation Source and Fail-Closed Verification Contract

- **Status:** Accepted (2026-12-01) — Architecture Council and Risk Owner ("approve as both")
- **Date:** 2026-11-29
- **Owners:** Architecture Council, Risk Owner, Execution Platform, Security Engineering
- **Decision scope:** `src/titan/research/promotion_certificate.py`, `src/titan/execution/engine.py`, `scripts/run_live_paper_session.py`, `scripts/revoke_certificate.py`, `docs/runbooks/paper-session.md`, `docs/runbooks/incident.md`, `specifications/Execution.spec.md`, `specifications/FAILURE_MATRIX.md`
- **Supersedes / superseded by:** Closes the ADR-028 trusted revocation gap; complements ADR-019, ADR-020, ADR-028, ADR-035, ADR-039, ADR-040, and ADR-041

---

## Context

`ADR-028` §2 mandates that no proposal may reach an order adapter unless the execution engine verifies a loaded, **non-revoked**, unexpired promotion certificate, with revocation status bound to external signed release authority rather than mutable strategy or research state. However, the P2a approval record in `specifications/Execution.spec.md` explicitly records a release blocker: `PromotionCertificateRegistry` currently verifies Ed25519 signature and expiry only and has no trusted revocation source. Until a signed, freshness-bounded, anti-rollback revocation contract is accepted and wired end-to-end, certificate-backed paper execution must remain disabled.

---

## Evidence

- `docs/adr/ADR-028-execution-integrity-and-sizing.md` (§2 Decision: requires non-revoked promotion certificates and durable, reasoned rejections)
- `src/titan/research/promotion_certificate.py:27-115` (`PromotionCertificateRegistry.verify()` checks expiry, nonce format, and Ed25519 signature, with no revocation list loading or verification)
- `src/titan/execution/engine.py:1065-1080,1514-1545` (`validate_intent_certificate()` and `_record_certificate_rejection()` classify all registry verification failures under `CERTIFICATE_INVALID` without revocation reason-code differentiation or anti-rollback watermark persistence)
- `scripts/run_live_paper_session.py:379-455` (live paper runner preflight validates state path, broker truth freshness, and risk state before adapter construction, but has no revocation source preflight)
- `docs/runbooks/paper-session.md:89-91,102-106,197` (explicitly prohibits arming certificate-backed execution until a trusted revocation source and verification contract are accepted and implemented)
- `specifications/Execution.spec.md:181,196` (records `CertificateRejected` contract and the `PromotionCertificateRegistry` revocation release blocker)

---

## Decision

1. **Signed Revocation Bundle (`RevocationList`):**
   - Represent the authoritative revocation source as canonical JSON conforming to schema `version: 1`, containing:
     - `version`: integer `1` (strictly typed; booleans rejected).
     - `sequence`: strictly monotonic integer `>= 1` (booleans rejected).
     - `issued_at` and `expires_at`: timezone-aware UTC ISO-8601 timestamps (naive timestamps rejected).
     - Four revocation selector arrays: `revoked_certificate_digests` (64-char lowercase SHA-256 hex digests of canonical certificate payloads), `revoked_nonces` (non-empty strings), `revoked_content_digests` (64-char lowercase SHA-256 hex package digests), and `revoked_strategy_ids` (non-empty strategy identifiers).
     - Optional `reason` string.
     - `signature`: 64-byte hex Ed25519 signature over canonical JSON (`separators=(",", ":")`, `sort_keys=True`) excluding `signature`, verified against `TITAN_EXEC_REVOCATION_PUBKEY`.
   - Enforce strict schema and type validation: reject booleans in integer fields, unknown top-level keys, malformed hex digests or non-string/empty nonces/strategy IDs, or `expires_at <= issued_at`.

2. **Dynamic Freshness & Fail-Closed Enforcement:**
   - Dynamically reload and cryptographically re-verify the revocation file (`TITAN_EXEC_REVOCATION_PATH`) on every `PromotionCertificateRegistry.verify()` and `PaperTradingEngine.validate_intent_certificate()` call—never trusting stale in-memory caches across checks.
   - Enforce strict time bounds relative to current UTC time (`now`):
     - Reject future-dated bundles (`issued_at > now + 5s`).
     - Reject expired bundles (`expires_at < now`).
     - Reject stale bundles (`now - issued_at > max_age_seconds`), where `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` is required as an explicit positive finite float in `scripts/run_live_paper_session.py --live`.
   - Missing, unreadable, unsigned, malformed, expired, stale, or mismatched-key revocation bundles fail closed with zero adapter calls.

3. **Durable Anti-Rollback Watermark:**
   - `PaperTradingEngine` restores the highest verified revocation `sequence` from `.titan_state.db` `EventStore` (`RevocationWatermarkUpdated` events) during both `__init__` and `start()`.
   - If any stored `RevocationWatermarkUpdated` event is corrupt or malformed during startup/state replay, immediately trigger the persistent kill switch with reason `revocation_watermark_replay_failed` and block all routing.
   - Reject any revocation bundle with `sequence < persisted_watermark`.
   - Persist `RevocationWatermarkUpdated` for any newly observed strictly higher verified `sequence` before admitting orders.

4. **Reason-Coded Telemetry & Runner Preflight:**
   - Emit durable `CertificateRejected` events (never copying untrusted certificate material into event payloads) and increment `execution.certificate_rejections{reason_code}` for:
     - `CERTIFICATE_REVOKED`
     - `CERTIFICATE_REVOCATION_UNAVAILABLE`
     - `CERTIFICATE_REVOCATION_INVALID`
     - `CERTIFICATE_REVOCATION_STALE`
     - `CERTIFICATE_REVOCATION_ROLLBACK`
   - In `scripts/run_live_paper_session.py --live`, run revocation configuration and bundle preflight checks **before** constructing any broker adapter, recording failures via `execution.paper_runner_preflight_rejections{reason_code}` and aborting immediately.

5. **Operator Revocation Tooling (`scripts/revoke_certificate.py`):**
   - Provide `scripts/revoke_certificate.py` to issue or append signed `RevocationList` bundles atomically (write temporary file + flush + `os.replace`) while validating existing bundle integrity and ensuring `sequence` strictly increases and never downgrades.

---

## Alternatives and Trade-offs

- **Unsigned JSON revocation list:** Rejected because an unauthenticated file can be silently truncated, emptied, or spoofed on disk without cryptographic detection.
- **Mutable database-only blocklist without Ed25519 signature:** Rejected because mutable operational DB rows are not signed release authority (`ADR-028` §2) and cannot be independently verified against an out-of-band governance public key.
- **TTL-only freshness check without durable anti-rollback watermark:** Rejected because an attacker or stale deployment sync could replay an older, still-unexpired signed bundle (`sequence N-1`) that omits a newly revoked certificate.

---

## Consequences

- **Positive:** Closes the ADR-028 revocation gap with cryptographic authenticity, dynamic per-check reload, bounded freshness, durable anti-rollback protection, and explicit reason-coded observability before broker contact.
- **Negative / Migration:** Operators must provision `TITAN_EXEC_REVOCATION_PATH`, `TITAN_EXEC_REVOCATION_PUBKEY`, and `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS`, and periodically refresh/re-sign the revocation bundle within the configured max-age and expiry window using `scripts/revoke_certificate.py` (otherwise execution halts fail-closed).

---

## Validation and Operations

- **Tests:**
  - Unit tests covering `RevocationList` schema/type strictness, Ed25519 verification, all four selector types (`revoked_certificate_digests`, `revoked_nonces`, `revoked_content_digests`, `revoked_strategy_ids`), dynamic reload, future-dated/expired/stale rejection, and rollback protection.
  - Engine & recovery tests verifying `RevocationWatermarkUpdated` persistence/replay, `revocation_watermark_replay_failed` persistent kill switch on corrupt watermark events, durable `CertificateRejected` events, and zero adapter calls on rejection.
  - Runner preflight tests verifying `scripts/run_live_paper_session.py --live` fails closed prior to broker adapter construction and increments `execution.paper_runner_preflight_rejections`.
  - Tooling tests verifying atomic issuance/append and monotonic sequence enforcement in `scripts/revoke_certificate.py`.
  - Governance check: `.venv/Scripts/python.exe scripts/check_adr_gate.py`.
- **Monitoring:** Alert immediately on any `bypass_attempt` signal (`execution.certificate_rejections > 0` across `CERTIFICATE_REVOC*` reason codes, `execution.paper_runner_preflight_rejections > 0`, or `KillSwitchTriggered` with `revocation_watermark_replay_failed`).
- **Rollback:** Disarm `--live` / automated execution, preserve `.titan_state.db` (including `RevocationWatermarkUpdated` and `CertificateRejected` events) and signed revocation bundle artifacts, and never reset or lower persisted watermarks.

---

## Approval

Accepted on 2026-12-01 by the user acting as both **Architecture Council** and **Risk Owner** ("approve as both"). Provisioning production `TITAN_EXEC_REVOCATION_PATH`, `TITAN_EXEC_REVOCATION_PUBKEY`, `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS`, signed revocation bundle rotation, metric scraping/alerting, and valid human-signed strategy certificates remains required before arming `scripts/run_live_paper_session.py --live`.
