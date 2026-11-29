# Task 6 Integrated Verification & Operational Sign-Off Evidence Record — Live/Paper Trading Path Hardening

**Date:** 2026-11-29
**Project:** Project TITAN
**Scope:** Task 6 Integrated Verification, Clean-Checkout Parity, Telemetry/Alerting, Rollback Alignment, and Release Gate Status
**Release Gate Status:** **HOLD / PENDING HUMAN SIGN-OFF**

---

## 1. Branch & Commit Chain (`codex/live-paper-path-hardening`)

- **Verified Clean HEAD:** `b49b0914e01b0f59b0937a9583f06ded52939240`
- **Commit Chain:**
  - `efe6b15`: `feat(execution): harden P2a canonical paper rebalance path and order idempotency`
  - `9162a1d`: `feat(telemetry): enforce fail-closed PIT provenance and honest sleeve states (Task 3)`
  - `3aef316`: `feat(scheduler): add clock freshness, holiday/early-close gates, and cycle idempotency (Task 4)`
  - `0edf427`: `feat(dashboard): package curated UI, enforce read-only authority, and harden telemetry/XSS (Task 5)`
  - `f4edebf`: `feat(ops): wire Task 6 telemetry/alerts and align runbooks, rollback, and standards`
  - `b49b091`: `chore(repo): pin LF line endings in .gitattributes for reproducible package digests`

---

## 2. Verification Environment

| Component | Verified Version / Path |
|---|---|
| OS | Windows |
| Python | `3.13.9` (`D:\projects\Project TITAN\.venv\Scripts\python.exe`) |
| Rust | `rustc 1.97.0 (2d8144b78 2026-07-07)`, `cargo 1.97.0 (c980f4866 2026-06-30)` |
| Node.js / npm | `v24.11.0` / `11.19.0` |

---

## 3. Verified Package Digest & SHA-256 Artifact Hashes

- **Verified `daily-rebalance.v1.json` package digest (`resolve_daily_rebalance_package_digest()`):**
  `951c358d9b70028bdcd967f82a6cafd359b979aaf8d6eee8431bf569af669e3e`

| Artifact | SHA-256 |
|---|---|
| `research/strategies/manifests/daily-rebalance.v1.json` | `7E76FCDAC871C1F30E026FDE94F7F555E749CE9B3E2430262E80E08208234558` |
| `research/equities/manifests/us_sp50_earnings_pit_v1.json` | `8FF7E06F8857CFCD7BE317744A0B6499BCD4656D548645D9A1FBC8B875A33F95` |
| `research/equities/data/us_sp50_earnings_events_v1.parquet` | `E1729F293666CBA6B6ED4E4CDF07981B94E0606F5CE15D6FFC7D98B456FFD052` |
| `research/equities/results/EQ-009-evidence-bundle.json` | `692C21E1CC174955695FF9D919395E13FA00F26E5B38CA2F3AA4A4F062A9F4D9` |

---

## 4. Local Verification & CI Parity Results

| Check | Command / Scope | Observed Outcome | Notes |
|---|---|---|---|
| Full Python suite | `.\.venv\Scripts\python.exe -m pytest tests/ -q` (on `f4edebf` working tree, including Task 6 metrics/alerts) | `1584 passed, 16 skipped, 21 warnings in 167.52s` | Working tree also carried uncommitted edits from external session `s-20261128-b127bc` in `src/titan/execution/alpaca_batch.py`, `tests/execution/test_alpaca_batch.py`, and `tests/test_execution_integrity.py`. The 16 skipped tests are gated on live Alpaca/Polygon credentials. |
| Throughput benchmark | `.\.venv\Scripts\python.exe -m pytest tests/replay/test_throughput.py --no-header -q` | `1 passed, 1 warning in 1.86s` | — |
| ADR Gate | `scripts/check_adr_gate.py` | `[ADR GATE PASSED] All 37 ADR files adhere to governance header standards.` | — |
| Rust check | `cargo check` (`core/Cargo.toml`) | Passed | 1 `pyo3` deprecation warning in `core/src/messages.rs:102`. |
| Rust tests | `cargo test --quiet` (`core/Cargo.toml`) | `92 passed; 0 failed; 0 ignored` | — |
| Rust clippy parity | `cargo clippy --manifest-path core/Cargo.toml -- -D warnings` | **Failed (exit code `1`)** | Known CI parity gap on pre-existing `pyo3` `HasAutomaticFromPyObject` deprecation warning at `core/src/messages.rs:102`. |
| Advisory static checks | `mypy`, `ruff` (`.github/workflows/ci.yml` advisory/non-blocking steps) | **Not run locally** | Not installed in `.venv`. |
| Remote GitHub Actions CI | `.github/workflows/ci.yml` | **Not executed in this local session** | Must run and pass on remote CI separately prior to live gate sign-off. |

---

## 5. Clean-Checkout Isolated Worktree Proof (Detached HEAD `b49b091`)

- **Isolation setup:** Verified in a clean detached `git worktree` at `b49b0914e01b0f59b0937a9583f06ded52939240`, copying only the compiled `src/titan/_core.cp313-win_amd64.pyd` extension (equivalent to CI `maturin build` + wheel install), with zero `.env`, zero `dashboard/dist/`, zero `dashboard/stitch_output/`, and zero uncommitted `alpaca_batch` edits.
- **Clean import & digest check:** Imports of `dashboard.server`, `scripts.start_dashboard`, `scripts.schedule_alpaca_rebalance`, `scripts.run_live_paper_session`, and `titan.operations.alerts` all succeeded and resolved `package_digest` to `951c358d9b70028bdcd967f82a6cafd359b979aaf8d6eee8431bf569af669e3e` (after `.gitattributes` enforced LF line endings on Windows checkouts).
- **Clean-worktree verification suite:**
  - Command: `pytest tests/architecture/ tests/data/ tests/operations/ tests/recovery/ tests/failure_matrix/ tests/test_execution_integrity.py tests/strategies/test_dashboard.py -q`
  - Result: `355 passed, 6 skipped, 2 warnings in 24.20s`
  - Skipped tests: `4` in `tests/data/test_alpaca_feed.py` (requiring Alpaca data credentials) and `2` in `tests/data/test_polygon_feed.py` (requiring `POLYGON_API_KEY`).
- **Invariants proven cleanly across committed `HEAD`:**
  1. No strategy path outside the canonical adapter can submit (`tests/architecture/`).
  2. No negative or unqualified strategy reaches the adapter, and data failure produces no intent (`tests/operations/`, `tests/data/`).
  3. Restart recovers or halts fail-closed (`tests/recovery/`).
  4. Duplicate and ambiguous (`Unknown`) submissions reconcile without resend (`tests/failure_matrix/`, `tests/test_execution_integrity.py`).
  5. Scheduler fails closed and dashboard clean-clone packaging, read-only authority, and XSS protections hold (`tests/strategies/test_dashboard.py`).

---

## 6. Deterministic Fake-Broker End-to-End Acceptance & Reconciliation Outcome

Verified using deterministic fake/simulated adapters with zero real broker credentials and zero live orders:

- **Clean-worktree E2E paper runner acceptance:**
  - Command: `pytest tests/operations/test_live_paper_runner.py -k "real_engine_armed_e2e_pipeline or real_engine_unarmed_session" -v`
  - Result: `2 passed, 26 deselected, 1 warning in 3.69s`
- **Engine telemetry & reconciliation hooks (`TestEngineTelemetryHooks` in `tests/operations/test_operational_alerts.py`):**
  - Pre-init fail-closed state confirmed (`risk.kill_switch_state=2.0`); armed state confirmed (`1.0`).
  - Timeout during order submission transitions to `OrderState.Unknown`, increments `orders_unknown`, and latches the kill switch.
  - `reconcile()` with critical drift reports `drift_count_critical >= 1.0`.
  - Clean `SimulatedAdapter` reconciliation reports `InSync` with `drift_count_critical == 0.0`, `drift_count_warning == 0.0`, and `last_reconciliation_age_seconds == 0.0`.
  - Fill slippage records `execution.fill_delta_bps`.
  - Event store durability hooks emit `event_store.health` and `event_store.errors`.

---

## 7. Telemetry, Alerting, Rollback & Release Gate Status

### 7.1 Task 6 Operational Alert Rules (`src/titan/operations/alerts.py`)

`evaluate_operational_alerts(...)` evaluates `ALERT_RULES` against `MetricsRegistry` snapshots and produces structured `OperationalAlert` records with containment actions:

| Rule ID | Severity | Monitored Metrics / Conditions | Threshold | Containment Action |
|---|---|---|---|---|
| `bypass_attempt` | `CRITICAL` | `blocked_orders_total`, `dashboard.blocked_control_attempts`, `execution.certificate_rejections` | `> 0.0` | Halt execution, preserve audit trail, and investigate unauthorized bypass or control attempt. |
| `closed_market_run` | `WARNING` | `scheduler.cycle_skips` tagged with `SCHEDULER_MARKET_CLOSED`, `SCHEDULER_HOLIDAY_CLOSED`, `SCHEDULER_EARLY_CLOSE_CLOSED`, or `SCHEDULER_WINDOW_EXPIRED` | `> 0.0` | Verify scheduler session calendar and confirm no orders were submitted while market was closed. |
| `pit_or_freshness_failure` | `CRITICAL` | `data.pit_provenance_rejections`, `execution.broker_truth_freshness_rejections` (`> 0.0`), or `data.pit_digest_valid == 0.0` when `pit_active=True` | `> 0.0` / `== 0.0` (`pit_active`) | Block order routing until PIT manifest digest and broker-truth snapshots are verified fresh. |
| `persistent_unknown_order` | `CRITICAL` | `orders_unknown` | `> 0.0` | Keep kill switch latched, query broker by `client_order_id`, and never resend ambiguous orders. |
| `reconciliation_drift` | `CRITICAL` / `WARNING` | `drift_count_critical` (`CRITICAL`) or `drift_count_warning` (`WARNING`) | `> 0.0` | Keep execution halted on critical drift and reconcile broker positions and cash before release. |
| `event_store_unhealthy` | `CRITICAL` | `event_store.errors > 0.0` or `event_store.health == 0.0` | `> 0.0` / `== 0.0` | Fail closed immediately, preserve existing event store database, and inspect persistence errors. |
| `kill_switch_latched` | `CRITICAL` | `kill_switch_triggered > 0.0` or `risk.kill_switch_state >= 2.0` | `> 0.0` / `>= 2.0` | Maintain `Triggered`/`Halted` state until two-person release authorization and clean reconciliation pass. |

### 7.2 Task 6 Rollback Procedure (`docs/runbooks/paper-session.md`, `docs/runbooks/incident.md`)

If an operational defect, safety alert, or unexpected execution state occurs:

1. Set reviewed `execution_enabled` / `--live` automation to `false` (default dry-run).
2. Keep the kill switch latched if triggered (`HALTED`).
3. Preserve `.titan_state.db`, `.titan_india_state.json`, and `.titan_scheduler_state.json` intact (**NEVER** delete events or reset state to make the dashboard look clean).
4. Revert code/artifact to a known verified commit and manifest digest.
5. Reconcile against broker truth before any authorized two-person re-enablement.

### 7.3 Release Gate Status: **HOLD / PENDING HUMAN SIGN-OFF**

The release gate remains **HOLD / PENDING HUMAN SIGN-OFF**. No strategy is enabled for live or real-broker paper execution until all of the following conditions are satisfied:

1. **Research qualification (`EQ-009`):** `EQ-009` remains in `negative_result`; no strategy is authorized for live/real-broker paper routing.
2. **Remote CI pass:** `.github/workflows/ci.yml` executes and passes on remote GitHub Actions.
3. **Rust Clippy parity:** `cargo clippy --manifest-path core/Cargo.toml -- -D warnings` failure at `core/src/messages.rs:102` (`pyo3` `HasAutomaticFromPyObject` deprecation warning) is resolved or explicitly waived.
4. **Operational soak requirement:** Risk Owner defines and signs off on the required operational soak duration.
5. **Certificate & revocation infrastructure (`ADR-028`):** An authorized signed execution certificate and a trusted revocation source + verification contract are provisioned and accepted.
6. **Formal human sign-off:** Architecture Council and Risk Owner record explicit sign-off.
