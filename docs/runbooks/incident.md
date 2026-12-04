# Incident Response Runbook

> **Purpose:** Standard procedure for detecting, containing, recovering from, and learning about incidents.
> **Scope:** All TITAN paper operation incidents.

## Severity levels

| Severity | Definition | Response time |
|---|---|---|
| Critical | System halted, unable to recover automatically | Immediate |
| Warning | Drift detected, system degraded but operational | <1 hour |
| Informational | Unusual event, no operational impact | Next business day |

## Detection

Incidents are detected through:
1. **Health endpoint & telemetry** (`SystemHealth` report and Task 6 safety alerts) showing `DEGRADED` or `HALTED` state (`risk.kill_switch_state`, `event_store.health == 0`, `event_store.errors > 0`)
2. **Reconciliation drift** — Critical drift (`drift_count_critical > 0`) auto-halts and pages immediately; Warning drift (`drift_count_warning > 0`) or stale `last_reconciliation_age_seconds` alerts
3. **Kill switch trigger** — Operator action or automated circuit breaker (`kill_switch_triggered`)
4. **Bypass & authority attempts** — `dashboard.blocked_control_attempts > 0` (HTTP `403` on `/api/control/*`), `execution.certificate_rejections > 0`, or `blocked_orders_total` increases
5. **Closed-market / scheduler gate faults** — `scheduler.cycle_skips` for `SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, `SCHEDULER_CLOCK_UNAVAILABLE`, `SCHEDULER_CLOCK_STALE`, or `SCHEDULER_LEDGER_CORRUPT`
6. **Missing/stale PIT or broker-truth data** — `data.pit_digest_valid == 0`, `data.pit_provenance_rejections > 0`, or `execution.broker_truth_freshness_rejections > 0`
7. **Persistent `Unknown` orders** — `orders_unknown > 0` unresolved across reconciliation checks (or `execution.fill_delta_bps` / `fill_price_basis_fallbacks` anomalies)
8. **Test failures** — CI/CD or scheduled integration tests

## Containment

1. **Halt trading & disable live automation:** If not already halted, trigger the kill switch via the canonical `PaperTradingEngine` / CLI path and set reviewed `execution_enabled` / `--live` automation to `false` (default dry-run). Note that the local dashboard (`scripts/start_dashboard.py`) is strictly read-only (`403` on `/api/control/*`) and cannot cancel orders or release/trigger the kill switch.
2. **Preserve all evidence intact:** Preserve and copy logs along with `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json`. **NEVER** delete events, overwrite corrupted ledgers, or reset state files to make the dashboard look clean.
3. **Assess scope:** Classify whether the trigger is a bypass attempt, closed-market run, missing/stale PIT data, persistent `Unknown` order, critical reconciliation drift, event-store/ledger corruption, code bug, or external dependency failure.

## Investigation

1. Check `knowledge/incidents/` for similar past incidents
2. Review event store replay for illegal state transitions or malformed certificate nonces
3. Run reconciliation against broker truth to identify drift sources and resolve any `Unknown` orders without blind resend
4. Inspect `.titan_india_state.json` and `.titan_scheduler_state.json` (read-only) if `HALTED` or `SCHEDULER_LEDGER_CORRUPT` occurred
5. Check adapter health, broker clock freshness, and PIT manifest SHA-256 digests (`data.pit_digest_valid`)
6. Re-run the certified golden paper path (`tests/operations/test_golden_paper_path.py`,
   see `docs/runbooks/paper-session.md`) at the pinned commit to separate an
   execution-plumbing regression from a vendor, credential, or market-data fault. The
   suite runs against a deterministic fake broker with zero credentials and synthetic
   fixtures, so it is safe to run during an incident and leaves no state behind.

## Recovery

1. Fix root cause (or execute **Rollback** below).
2. **Fail-closed rollback rule:** Set reviewed `execution_enabled` / `--live` automation to `false`, keep the kill switch latched if triggered (`HALTED`), preserve `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json`, revert code/artifact to a known verified commit and manifest digest, and reconcile against broker truth before any authorized two-person re-enablement.
3. Authorize the release — two distinct approvers, the kill trigger's
   correlation id, an assessment reference and a remediation/rollback reference:
   ```
   python scripts/release_kill_switch.py \
       --approver alice --approver bob \
       --correlation ks-<id-from-trigger> \
       --assessment "INC-9 root cause & scope" \
       --remediation "rollback to v2.0.3 per INC-9"
   ```
4. Let the **running** session perform the release. It polls
   `release_kill_switch.signal`, reconciles against broker truth, verifies
   adapter and data-feed health, re-checks at commit time, and refuses (leaving
   the switch held) if any predicate fails — ADR-019, RISK_POLICY.md.
5. Confirm: `python -m titan.cli risk status` shows `Armed`/`Active`, and the
   session log printed `kill switch RELEASED (authorized)`.
6. `python -m titan.cli risk release` is a read-only diagnostic. It reports the
   held state and the correlation id you need for step 3, and exits non-zero. It
   authorizes nothing: a detached process cannot reconcile, and an unverified
   risk snapshot written here would let the next session boot ready to route.

### Revocation bundle expired, stale, tampered, or rollback detected (ADR-042)

**Symptoms:** `CERTIFICATE_REVOC*` reason codes in `execution.certificate_rejections`
or `execution.paper_runner_preflight_rejections`; engine refuses to route intents.

| Reason code | Cause | Immediate action |
|---|---|---|
| `CERTIFICATE_REVOCATION_STALE` | `expires_at` in the past, or list age exceeds `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` | Issue a fresh signed list with a future `expires_at` using `scripts/revoke_certificate.py`; ensure `TITAN_EXEC_REVOCATION_MAX_AGE_SECONDS` is long enough for your rotation cadence |
| `CERTIFICATE_REVOCATION_INVALID` | JSON parse failure, bad signature, wrong version, non-UTC timestamp, or non-hex digest in bundle — OR revocation watermark replay failed on start | Inspect file at `TITAN_EXEC_REVOCATION_PATH`; re-issue a correctly signed bundle; **do NOT delete `.titan_state.db`** to clear the watermark |
| `CERTIFICATE_REVOCATION_UNAVAILABLE` | File missing/unreadable, public key absent or malformed, or event-store failure when persisting the watermark | Confirm file path, permissions, and `TITAN_EXEC_REVOCATION_PUBKEY`; check `event_store.health`; re-issue the bundle if necessary |
| `CERTIFICATE_REVOCATION_ROLLBACK` | On-disk sequence ≤ durable high-water mark (rollback or replay attack detected) | Issue a new signed list with `--sequence` strictly greater than the current watermark; **never** restore an older bundle |
| `CERTIFICATE_REVOKED` | Certificate's digest, nonce, content digest, or strategy ID appears in the active revocation list | Revocation is intentional; if erroneous, run `scripts/revoke_certificate.py` with `--replace` (passing any remaining entries to keep; a strictly higher sequence is required) so the erroneous entry is not merged back from the existing bundle |

**Recovery steps:**

1. Identify the reason code from logs or metrics.
2. Issue a corrected revocation bundle:
   ```bash
   python scripts/revoke_certificate.py \
       --private-key-hex <32-byte-priv-hex> \
       --out-file $TITAN_EXEC_REVOCATION_PATH \
       --expires-at <future-UTC-ISO8601> \
       --public-key-hex $TITAN_EXEC_REVOCATION_PUBKEY
   ```
3. Confirm `execution.paper_runner_preflight_rejections` stops incrementing.
4. If the kill switch was latched (`CERTIFICATE_REVOCATION_INVALID` / watermark
   replay failed), re-initialize the session via the two-person authorization process
   before resuming routing.
5. Preserve corrupted/tampered bundles and `.titan_state.db` for forensic audit.

### Ledger & scheduler state corruption (`ADR-039`, `ADR-040`)

- **India ledger (`.titan_india_state.json`):** Missing, invalid JSON, negative quantity/price, or over-cap state (`allocated_capital_inr`) halts sleeve evaluation (`status="HALTED"`). Do not overwrite or reseed the file; archive the corrupt snapshot, diagnose cause, and restore from verified backup or explicit authorized state.
- **Scheduler cycle ledger (`.titan_scheduler_state.json`):** Corrupt JSON fails closed with `SCHEDULER_LEDGER_CORRUPT` and zero rebalance calls. Preserve the file for audit before restoring a verified ledger snapshot.

### Event store loss recovery

1. Identify the last known good backup of the event store file.
2. Restore the backup to the expected event store path.
3. Read the boot state (diagnostic only, never modifies the store):
   ```
   python -m titan.cli recovery restart
   ```
4. A restored store reports `ACTIVE` only if its persisted risk snapshot says
   so and reconciliation is clean.
5. If no backup exists, the store is empty and boot recovery reports `HALTED`.
   That is the correct fail-closed outcome (ADR-020): an empty store is
   indistinguishable from a deleted one. Do not attempt to resume trading. Start
   a fresh session and arm it explicitly, once, with two approvers:
   ```
   python scripts/init_session.py --state-path .titan_state.json \
       --approver alice --approver bob --rationale "state loss on INC-<n>"
   ```

### Certified golden-path re-verification (fake broker, zero credentials)

`tests/operations/test_golden_paper_path.py` certifies the canonical order path against a
deterministic fake broker, a synthetic strategy package, and ephemeral test certificates
under `tmp_path`. Use it during recovery as a plumbing gate, never as promotion evidence:
`can_qualify=False`, the release gate stays `HOLD`, and `EQ-009` stays `negative_result`.

```bash
.\.venv\Scripts\python.exe -m pytest tests/operations/test_golden_paper_path.py -q
```

| Failure points at | Likely investigation target |
|---|---|
| Outcome 1/2 (routing, ledger, cash) | `PaperTradingEngine.submit_intent`, `RiskGate`, cost/fee ledger, event-store persistence |
| Outcome 3/7 (`poll_fills()` / `reconcile()` discovery) | fill-poll loop, `tick()` state mapping, external-action reconciliation |
| Outcome 4 (disconnect) | adapter heartbeat and fail-closed session posture; verify routing stays blocked until reconnect plus authorized release |
| Outcome 5 (duplicate key) | `client_order_id` derivation and dedupe; a second `place_order()` is a defect, not a retry |
| Outcome 6 (`UNKNOWN`) | idempotency-key recovery from broker truth; the kill switch must stay latched and the order must never be blindly resent |
| Restart / malformed nonce / unreadable store | durable recovery in `start()`; the correct outcome is `HALTED` with zero routing |
| Drift / broker-truth freshness / revocation / PIT | the corresponding gate, not the adapter |

**Rollback and state-preservation rules for this suite.** The suite must not touch the
live ledgers: it clears `APCA_*` / `TITAN_*` environment variables, no-ops
`scripts.run_live_paper_session.load_dotenv`, and SHA-256 compares `.titan_state.db`,
`.titan_state.json`, and `.titan_scheduler_state.json` before and after each test. If a
run modifies one of those files, treat it as a test-isolation defect and preserve the
changed file for inspection — do not delete or reset it to make the suite pass, and never
edit a production state file to clear a halted condition. A suite failure alone does not
authorize re-enablement; recovery still requires root-cause fix, reconciliation against
broker truth, and the two-person release in steps 3–5 above.

## Learning

1. Document in `knowledge/incidents/<date>-<description>.md`
2. Update ADR if architecture decision needs revision
3. Add test covering the failure mode if missing
4. Update this runbook if procedure needs improvement

## Drill schedule

- Monthly: broker disconnect drill (outcome 4 of the certified golden path automates this)
- Monthly: state store loss drill (covered by the restart, malformed-nonce, and
  unreadable-store cases of `tests/operations/test_golden_paper_path.py`)
- Monthly: certified golden paper path re-run at the pinned SHA with zero credentials
- Quarterly: full recovery drill
