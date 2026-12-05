# Task 6 — Observability export and alerting evidence — 2026-12-05

Remediation Task 6: make the execution safety signals leave the process. Centralize the
metric definitions, expose them over loopback Prometheus plus atomic file snapshots, evaluate
and spool alerts with named owners, and wire all three paper runners to flush on the way out.
Owner: Implementation orchestrator (Qoder). Status: evidence for Architecture review.

Branch `feat/alpaca-backtest-and-core-fees`, task base commit
`c897ba623085b35317d45dce3af0900ba84da53a`. This file is committed by the commit that adds it
(a certification cannot embed its own SHA).

Second Brain session: `s-20261205-4411a9`.

## What is certified, and what is explicitly not

Certified: deterministic **telemetry plumbing**. Metric identity is centralized, the exporter
serves the shared registry on loopback, snapshots and alert records survive process exit, and
the documented failure injections produce a metric row, an `OperationalAlert`, and a durable
spool record carrying `timestamp_utc` and `correlation_id`.

NOT certified — read before citing anything here:

- `can_qualify = False`. Nothing in this change produces strategy evidence: no canonical cost
  model (`FxCostModel` / `CryptoCostModel` / `FactorCostModel`), no quote-sided fill, no fee
  minimum, no data manifest (ADR-031). Observability of a path is not qualification of a
  strategy.
- No alpha claim. `EQ-009` (`point_in_time_pead_sue_42d`) remains an absorbing
  `negative_result` (`failure_mode == "mechanism_failure"`, ADR-029/ADR-030) and is untouched
  by this change.
- Release gate: `HOLD`. No live or broker-paper automation was enabled; every run used
  `SimulatedAdapter` or a fake adapter with zero broker credentials, and `dry_run=True` stays
  non-executable. No `PromotionCertificate` was constructed, read, or self-issued.
- Risk semantics unchanged: `src/titan/execution/engine.py` was touched only to set the
  `execution.adapter_health` gauge; certificate validation, risk gating, order routing, and
  kill-switch logic are byte-for-byte unchanged.

## Change inventory

| File | Change |
|---|---|
| `src/titan/operations/_metrics_integration.py` | Central definitions for `execution.feed_recovery_attempts`, `execution.compliance_policy_rejections`, `operations.alerts_dispatched`, `operations.alert_delivery_failures` |
| `src/titan/operations/export.py` | `resolve_prometheus_host()` loopback default with `PROMETHEUS_HOST` override, backward-compatible port resolution, `export_prometheus_file`, `export_metrics_snapshot` (temp file + `os.fsync` + `os.replace`) |
| `src/titan/operations/alerts.py` | Four new rules (`adapter_unhealthy`, `compliance_policy_rejection`, `feed_recovery_churn`, `runner_preflight_blocked`), owner/runbook/timestamp/correlation fields on `OperationalAlert`, `dispatch_operational_alerts` (JSONL spool + loopback-only webhook + sink), non-loopback refusal counted as a delivery failure |
| `src/titan/operations/observability.py` | New `flush_runner_observability(...)`: snapshot then dispatch, every failure contained and counted |
| `src/titan/execution/engine.py` | `execution.adapter_health{broker=...}` on start/auth, heartbeat, disconnect, stop (telemetry only) |
| `scripts/paper_session.py` | Uses centralized counters, keeps `paper_session.feed_recovery_attempts` / `paper_session.compliance_policy_rejections` module attributes, `--metrics-port`, event-driven + periodic + shutdown flushes |
| `scripts/run_live_paper_session.py` | Wraps the rebalance body and flushes on completion **and** failure (rehashed into the strategy package manifest) |
| `scripts/schedule_alpaca_rebalance.py` | Wraps one scheduler tick and flushes skip/execute/fail outcomes |
| `research/strategies/manifests/daily-rebalance.v1.json` | Digest rotation for the new runner bytes (below) |
| `docs/runbooks/monitoring.md` | New: export/scrape config, delivery semantics, 11-rule ownership matrix, live non-production evidence, operator procedures |
| `docs/reference/OBSERVABILITY.md` | v1.2: new rules, out-of-process delivery section, documented coverage gaps |
| `docs/runbooks/paper-session.md` | `--metrics-port` usage, artifact paths, link to monitoring.md |
| `tests/operations/{conftest.py,test_observability_wiring.py}` and the two existing observability test modules | Wiring suite plus regression guards |

## Manifest digest rotation

`scripts/run_live_paper_session.py` is hashed inside
`research/strategies/manifests/daily-rebalance.v1.json`, so the change forced a rotation:

| Field | Old | New |
|---|---|---|
| `scripts/run_live_paper_session.py` sha256 | `4550e638b400793b3dc0fa945643847ac6af6deb2515dd212992a24fb752c930` | `03bdc33b4b2f40b361aed95c59c0814fd04cf8de3e05d404e857afb92a3ff155` |
| `package_digest` | `c08d018f94d0de2847527bcf7a84c777d0b6b9d362a96ebdcecea96b25d27cfd` | `6be00de9b88a862c09b373f45ee78858eaaf306329d29326edcac88f9e284a36` |

`.gitattributes` pins `* text=auto eol=lf`; all seven hashed files are LF in the worktree, so
the committed blob equals the hashed bytes and a clean checkout re-verifies
(`resolve_daily_rebalance_package_digest()` → `6be00de9b88a862c...`, and all seven per-file
sha256 values match the manifest).

Two historical documents still quote the **old** digest `c08d018f...`
(`knowledge/certifications/2026-12-04-golden-paper-path-evidence.md`,
`knowledge/certifications/2026-12-04-execution-boundary-inventory.md`). They were left as
written: they record what was verified on 2026-12-04, and rewriting a past certification would
destroy the audit trail. This file is the authoritative digest statement from 2026-12-05 on.

## Verification results

Run with `.venv/Scripts/python.exe` (3.13.9, required by `src/titan/_core.cp313-win_amd64.pyd`):

| Command | Result |
|---|---|
| `pytest tests/operations/ tests/execution/ tests/architecture/ tests/risk/test_alpaca_compliance.py tests/test_execution_integrity.py -q` | **407 passed**, 1 warning (pre-existing `websockets.legacy` deprecation) |
| `pytest tests/operations/ -q` | 293 passed |
| `python -c "import scripts.run_live_paper_session as r; print(r.resolve_daily_rebalance_package_digest())"` | `6be00de9b88a862c09b373f45ee78858eaaf306329d29326edcac88f9e284a36` |
| `python scripts/check_adr_gate.py` | All 41 ADR files adhere to governance header standards |
| `git diff --check` | clean (only `CRLF will be replaced by LF` normalization warnings) |
| `ruff check` on the touched observability modules and new tests | No new findings; the two `I001` import-block findings exist identically at HEAD |

TDD order was respected: `tests/operations/test_observability_wiring.py` was written first and
failed (missing `resolve_prometheus_host`, `export_metrics_snapshot`, `dispatch_operational_alerts`,
`flush_runner_observability`, `--metrics-port`, adapter-health gauge) before the implementation
edits turned it green.

## Live non-production evidence

`SimulatedAdapter`, zero credentials, artifacts redirected outside the repository.

Session `paper-session-20261205T100307Z` (`paper_session.py --mode simulation --broker simulated
--metrics-port 9422`):

| Timestamp (UTC) | Context | Fired rule | Signal |
|---|---|---|---|
| 2026-12-05T10:03:07.129595 | `session_started:simulated/replay` | `kill_switch_latched` | `risk.kill_switch_state = 2.0` |
| 2026-12-05T10:03:12.160103 | `safety_signal_change` | `kill_switch_latched` | same, event-driven flush |
| 2026-12-05T10:03:21.196281 | `session_stopped` | `kill_switch_latched`, `adapter_unhealthy` | `execution.adapter_health{broker="SimulatedAdapter"}` 1.0 → 0.0 on stop |

`GET /metrics` before shutdown returned `risk.kill_switch_state 2.0`,
`execution.adapter_health{broker="SimulatedAdapter"} 1.0`,
`operations.alerts_dispatched{channel="spool"} 2.0`; `GET /health` returned `OK`. Three atomic
snapshot pairs (`metrics-20261205T100307Z`/`T100312Z`/`T100321Z`, `.prom` + `.json`) were left
behind after the process exited.

Webhook session `paper-session-20261205T100343Z` (`TITAN_ALERT_WEBHOOK_URL=http://127.0.0.1:9433/alerts`):
three `POST` envelopes delivered at 10:03:43.497015, 10:03:48.532770, and 10:03:55.557615 UTC
with 1, 1, and 2 alerts, each alert record carrying `owner`, `runbook`, `severity`,
`timestamp_utc`, and `correlation_id`.

A second unattended session (`paper-session-20261205T095549Z`) produced the same three
contexts at 09:55:52.625926, 09:55:56.578633, and 10:00:53.330716 UTC, confirming the periodic
path independently.

## Defect found in self-review, fixed, and guarded

The E501 re-wrapping of `containment_action` in this change initially produced two silent
regressions against HEAD: the values became one-element **tuples** instead of strings (so the
JSONL payload and webhook would carry a list where an operator expects a sentence), and the
wrap points dropped word-boundary spaces (`bypass orcontrol attempt`). Both were caught by
comparing the rebuilt dict against `HEAD:src/titan/operations/alerts.py` field by field, not by
the test suite — the existing tests only asserted truthiness.

Fixed by re-emitting each action as a parenthesized implicit-concatenation string; verification
shows all seven pre-existing rules byte-identical to HEAD (severity, threshold, metrics, and
containment text) and all eleven rules typed `str` / `float` / `tuple[str, ...]`. Two regression
guards now cover the class of bug: `test_alert_rules_carry_owner_and_runbook_metadata` asserts
the field types and sentence shape, and
`test_alert_records_spool_operator_text_as_json_scalars` asserts every spooled value is a JSON
scalar and that no concatenated-word artifact reaches disk.

## Test isolation

`tests/operations/conftest.py` (new, autouse) redirects `TITAN_METRICS_DIR` / `TITAN_ALERT_DIR`
into `tmp_path` and clears the exporter/webhook environment for every test in the directory.
Before it, running the operations suite appended hundreds of records into the repository's own
`logs/alerts` spool, which would mislead an operator reading a real spool. `logs/` is
git-ignored; the polluted files created during this task were removed and the directories are
empty again after the final suite run.

## Known gaps handed to review

1. `closed_market_run` matches four scheduler reason codes. `SCHEDULER_CLOCK_UNAVAILABLE`,
   `SCHEDULER_CLOCK_STALE`, and `SCHEDULER_LEDGER_CORRUPT` are emitted by
   `scripts/schedule_alpaca_rebalance.py` but alert through the metric only. Recorded in
   `docs/runbooks/monitoring.md#known-coverage-gaps`.
2. `docs/reference/OBSERVABILITY.md` has long described closed-market/invalid-scheduler paging
   as Critical while `ALERT_RULES["closed_market_run"]["severity"]` is WARNING. Severity policy
   is the Risk Owner's call; no change was made here.
3. Snapshots accumulate one pair per flush with no built-in retention. The runbook documents
   pruning; a retention knob belongs with whatever task owns artifact storage.

## Rollback

Revert this commit. The manifest must be reverted in the same change: `run_live_paper_session.py`
is hashed, so rolling back the runner without rolling back `daily-rebalance.v1.json` leaves
`load_verified` failing on a digest mismatch and blocks the rebalance package. No data migration
is involved; `logs/metrics/` and `logs/alerts/` are append-only artifacts and may be left in
place.
