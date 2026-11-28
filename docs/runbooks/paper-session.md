# Paper Session Runbook

> **Purpose:** Operate a paper trading session with multi-timeframe evaluation.
> No real capital is at risk.

## Prerequisites

- Python 3.14+ with titan package installed
- For SimulatedAdapter: no broker credentials required
- For IBKR paper: TWS or IB Gateway running with paper account configured (port 7497 or 8874)

## Starting a session

### Simulated (no broker)

```bash
python scripts/paper_session.py
```

### IBKR paper

```bash
python scripts/paper_session.py --tws
```

## Multi-timeframe monitoring

Each strategy declares its trigger timeframe. When a bar closes on timeframe T,
only strategies triggered by T evaluate. Monitor per-timeframe metrics:

- `evaluations.<timeframe>` — bars evaluated per timeframe
- `proposals.<timeframe>` — proposals created per timeframe
- `accepted.<timeframe>` — intents accepted per timeframe
- `lag.<timeframe>` — event lag per timeframe

Expected: every subscribed timeframe receives evaluations during regular
session hours. Zero evaluations in an expected session triggers an alert.

## Kill switch drill

1. Trigger kill switch:
```python
from titan._core import RiskConfig, RiskGate
gate = RiskGate(RiskConfig(...))
gate.trigger_kill_switch()
```
2. Verify routing blocked: `gate.evaluate(intent)` returns rejected.
3. Release: `gate.release_initiated()` → `gate.release_completed()`
4. Verify routing resumes.

## Reconciliation drill

1. Apply fills to PortfolioEngine.
2. Create BrokerPosition with intentional drift.
3. Run ReconciliationEngine.compare() — verify drift detected.

## Reconciliation readiness gate

Before enabling a paper strategy, record a successful reconciliation whose position and cash snapshots come from the configured adapter. A missing or failed snapshot is a HALTED condition; do not replace it with portfolio state.

## Canonical Alpaca equity rebalance runner

The `scripts/run_live_paper_session.py` command is dry-run by default. Paper
submission is selected only with `--live`; it still requires a valid, existing
signed execution certificate and never issues or repairs one.

Before paper mode constructs an adapter, it verifies the checked-in
`daily-rebalance.v1.json` package manifest against the runner, rebalance
orchestrator, factor, data-universe, PIT-event, and compliance source files. A
missing or changed file blocks the run. The certificate's content digest must
match the verified package digest.

For a multi-order rebalance, configure `TITAN_EXEC_CERT_REFS` as a JSON object
keyed by `SYMBOL|SIDE` (for example, `AAPL|BUY`) with one already-signed
certificate object per proposal. Each certificate must bind the exact strategy,
package digest, instrument, side, account, and quantity bound. The older
`TITAN_EXEC_CERT_REF` variable is for a one-intent cycle. The engine preflights
all proposal certificates before dispatch, does not consume their nonces during
preflight, and verifies each one again during `submit_intent`. A nonce is
atomically reserved and durably consumed at the `OrderSubmitted` boundary
before adapter contact. A rejected preflight sends no orders. After submissions
begin, risk or broker failures can still leave a partial batch; the runner halts
and requires reconciliation.

Certificate nonces must be non-empty strings when present. Startup recovery
triggers the persistent kill switch if an `OrderSubmitted` event contains a
malformed nonce; it never treats malformed nonce state as unused.

The current promotion-certificate registry has no trusted revocation source.
Do not arm or operate certificate-backed execution until a revocation source
and its verification contract are accepted and implemented.

Set `TITAN_BROKER_TRUTH_MAX_AGE_SECONDS` to an explicit positive finite number.
The runner synchronizes and reconciles positions and cash, then blocks strategy
evaluation if either snapshot is missing, malformed, future-dated, stale, or
unverified. Current adapter timestamps record retrieval time, so this is an
observation-age bound and does not establish vendor-native source-data age.

Risk state remains HALTED unless it has already been initialized through the
existing authorized two-person process. The runner never initializes or
releases it automatically. Review
`execution.certificate_rejections`,
`execution.broker_truth_freshness_rejections`, and
`execution.paper_runner_preflight_rejections`; the current registry is
process-local, so an operator deployment must export/scrape these metrics for
alerting. Any such rejection blocks routing.

## Restarting a session

```bash
python scripts/paper_session.py
```

Expected output after warmup:
```
System state: ACTIVE
```

If drift is detected, the system starts in HALTED. Investigate drift before releasing.

## Session end

- Close all Python processes.
- Verify no state files remain (or archive them for audit).

## Incident response

If unexpected behavior occurs:
1. Halt: trigger kill switch.
2. Collect logs and state.
3. Document in knowledge/incidents/.
