# Task 4 — Golden paper path certification (fake broker) — 2026-12-04

Remediation Task 4: certify the deterministic execution/runner plumbing of the canonical
paper order path end-to-end, with zero production credentials and zero capital authority.
Owner: Implementation orchestrator (Qoder). Status: evidence for Architecture review.

Pinned commit under certification: `69e4c78099074ecb44010837ae56dc5d81c032b0`
(`refactor(execution): centralize provider construction`, branch
`feat/alpaca-backtest-and-core-fees`). Task 4 ships test and documentation only; the
commit carrying this file is the commit that adds it (a certification cannot embed its own
SHA).

Second Brain session: `s-20261204-831404` (leased
`tests/operations/test_golden_paper_path.py`, `docs/runbooks/paper-session.md`,
`docs/runbooks/incident.md`, `knowledge/certifications/2026-12-04-golden-paper-path-evidence.md`).

## What is certified, and what is explicitly not

`tests/operations/test_golden_paper_path.py` (34 test functions, 37 cases) drives the REAL
`PaperTradingEngine`, the REAL Rust `RiskGate`, the REAL durable `EventStore`, the REAL
`DailyRebalanceOrchestrator`, and the REAL `scripts.run_live_paper_session.run_live_paper_rebalance`
against one deterministic in-memory fake `BrokerAdapter`.

Certified: the canonical chain
`certificate -> AlpacaComplianceGate.validate_entry -> PaperTradingEngine.submit_intent ->
RiskGate -> BrokerAdapter.place_order -> durable events -> portfolio -> reconciliation`
behaves correctly for every broker outcome the path can meet, and fails closed for every
authority, freshness, and state-recovery breach tested.

NOT certified — read before citing anything here:

- `can_qualify = False`. Fills are scripted, signing material is generated per test, and no
  canonical cost model (`FxCostModel` / `CryptoCostModel` / `FactorCostModel`), quote-sided
  fill, or fee-minimum evidence is attached, so under ADR-031 nothing in this suite can
  qualify a strategy for live or broker-paper capital.
- No alpha claim. `EQ-009` (`point_in_time_pead_sue_42d`) remains an absorbing
  `negative_result` with `failure_mode == "mechanism_failure"` (ADR-029/ADR-030), and no
  registered strategy declares a qualified variant. The tests assert that state; they do not
  create it.
- Release gate: `HOLD`. No live or broker-paper automation was enabled, no order reached a
  real broker, and no production credential was read.

## Digests and environment

Verified with `sha256sum` / `.venv/Scripts/python.exe` on the pinned commit; re-confirmed
2026-12-05.

| Artifact | SHA-256 |
|---|---|
| `research/strategies/manifests/daily-rebalance.v1.json` | `58ac2aee3196aff649141fd6d2d1e86350978c5c01371f468a9fe09a33c1db86` |
| `research/equities/manifests/us_sp50_earnings_pit_v1.json` | `8ff7e06f8857cfcd7be317744a0b6499bcd4656d548645d9a1fbc8b875a33f95` |
| `research/equities/data/us_sp50_earnings_events_v1.parquet` | `e1729f293666cba6b6ed4e4cdf07981b94e0606f5ce15d6ffc7d98b456ffd052` |
| `research/equities/results/EQ-009-evidence-bundle.json` | `692c21e1cc174955695ff9d919395e13fa00f26e5b38ca2f3aa4a4f062a9f4d9` |
| Canonical package digest (`runner.resolve_daily_rebalance_package_digest()`) | `c08d018f94d0de2847527bcf7a84c777d0b6b9d362a96ebdcecea96b25d27cfd` |

Synthetic test fixture package (written under `tmp_path`, never in the repository):

| Fixture | SHA-256 |
|---|---|
| `src/rebalance.py` body (fixed bytes: `STRATEGY = 'synthetic golden-path fixture (not a strategy)'`) | `029eaaeeaba2da99297e659804eebe1a2778eacb4a16a5d3ef7bcc10ec247f78` |
| Derived `package_digest` of the ephemeral manifest | `f219f667c14aede85bc81596f9e42436612aa9bd1b3c4a0e99d8be85b6118e80` |

Toolchain: Python 3.13.9 (`.venv`, loading the Dec-1 `src/titan/_core.cp313-win_amd64.pyd`
build that carries the net-fee ledger), pytest 9.1.1, rustc 1.97.0 (`2d8144b78 2026-07-07`).
Note: the interpreter matters — `python` (3.14) resolves a stale Aug-10 `cp314` `_core`
without `total_fees`, so the suite must run under `.venv/Scripts/python.exe`.

Signing material is ephemeral per test: freshly generated Ed25519 execution and revocation
keys, a per-test signed certificate, and a per-test signed revocation bundle written under
`tmp_path` (`TITAN_EXEC_PUBKEY` is monkeypatched to the generated public key). Nothing here
uses, reads, or extends a production key.

## Zero-credential isolation

Every engine is constructed through the canonical seam `build_execution_providers(...)` with
an explicit `adapter_factory`, which bypasses all `APCA_*` credential paths. A session-scoped
autouse fixture:

- patches `scripts.run_live_paper_session.load_dotenv` to a no-op (and asserts it returns
  `False`, i.e. no `.env` was loaded);
- deletes every `TITAN_*` and `APCA_*` variable and asserts no `APCA_*` survives in
  `os.environ`;
- SHA-256-compares `.titan_state.db`, `.titan_state.json`, and `.titan_scheduler_state.json`
  before and after each test and fails if any repository state file changed.

`test_provider_construction_needs_zero_credentials_and_returns_alpaca_policy` proves the
provider seam returns a real `AlpacaComplianceGate` with no `APCA_*` present.
`test_dry_run_builds_zero_adapters_and_zero_engines` proves
`run_live_paper_rebalance(dry_run=True)` constructs zero adapters and zero engines even with
certificates configured.

## Fake-broker transcript summary

Constants: account `acct-golden`, symbol `AAPL`, price `100.00`, quantity `10`, starting cash
`120000`, 12 scored symbols (`>= top_k + bottom_k` so the orchestrator emits a non-empty basket).

| Outcome | Observed transcript |
|---|---|
| 1 accepted + full fill | `accepted=True`, `ambiguous=False`, `broker_order_id=golden-1`, one fill of `10 @ 100.00`; one `place_order()`; `client_order_id` starts `tit-paper-`, ≤ 48 chars, and equals `sha256([cycle_id, strategy_id, account_id, "AAPL", "BUY"])[:24]`; a second engine on the same cycle key derives the identical key; order state `Filled`; ledger `AAPL=10`, cash `120000 - 1000 = 119000`; events `OrderSubmitted` (with the certificate nonce), `OrderAcknowledged` (`golden-1`), `OrderFilled` (`filled_quantity=10`) and transitions `Validated -> Submitted -> Acknowledged -> Filled`; kill switch unblocked, `TradingState.Active`, `orders_unknown` unchanged |
| 2 broker rejection | `accepted=False`, `rejection_reason="market_closed"`, `fills=[]`, one `place_order()`, order state `Rejected`, position `0`, cash unchanged `120000`, no `OrderFilled` / `PositionOpened` events, the submission itself stays durable, kill switch unblocked |
| 3 partial then full | acknowledgement books nothing (`fills=[]`, position `0`, state `Acknowledged`); first `poll_fills()` → `PartiallyFilled`, position `5`, cash `-500`, one `OrderPartiallyFilled(filled_quantity=5)`; second `poll_fills()` → `Filled`, position `10`, cash `-1000`, exactly one further `OrderFilled(filled_quantity=5)` — cumulative broker truth never double-counts; still one `place_order()` |
| 4 disconnect | with `heartbeat().connected == False` routing is rejected ("Adapter unhealthy") before the adapter — `placements == []` and no `OrderSubmitted` event — and the kill switch latches; reconnecting alone does not resume (`release_kill_switch(None)` and an authorization carrying the wrong correlation id both raise "cannot release kill switch" and leave routing blocked); only a `ReleaseAuthorization` bound to the engine's own `ks-…` correlation id with two approvers releases it, after which routing resumes with exactly one `place_order()` |
| 5 duplicate submission | a second `submit_intent` on the same cycle key (fresh certificate nonce, so idempotency is isolated from certificate replay) returns `accepted=True` as a replay of durable state — same `broker_order_id=golden-1`, `fills=[]`, still one `place_order()` and exactly one `OrderSubmitted`, ledger unchanged; a conflicting payload (quantity `+5`) under the same key is durably rejected with "Idempotency conflict", recorded as an `OrderIdempotencyConflict` event, never reaching the broker |
| 6 timeout / `UNKNOWN` | the non-answer returns `accepted=False` with `ambiguous=True` ("UNKNOWN" in the reason) after exactly one `place_order()`; `orders_unknown` increments by 1 and the adapter is queried by the idempotency key. Where broker truth shows the order exists it is adopted and resolved (`Acknowledged`, transitions `broker_error_unknown_outcome…` then `broker_outcome_resolved`) rather than declared rejected; where the broker has no record the order stays parked in `OrderState.Unknown` with position `0` and only resolves once late truth arrives on a later `poll_fills()`. Either way the kill switch latches, routing is blocked ("Kill switch") for any other proposal, and the same key is answered from durable state (`accepted=True`, `broker_order_id=None`) with `place_order()` still called exactly once — never blindly resent |
| 7 external cancel | an out-of-band cancel is discovered through `poll_fills()` — final transition `Cancelled`, no `OrderFilled` / `PositionOpened` events and cash untouched for a zero-filled cancel; a pre-cancel partial of 5 stays booked (position `5`, cash `-500`) because a cancel must not erase a real fill; `Cancelled` is terminal across later polls, so the order is never resurrected by `tick()` or resent (`placements` stays `1`) |

## Recovery, drift, and gate failure modes

- Restart recovery: `Harness.reopen()` rebuilds the session over the same durable store and
  calls `start(sync_from_broker=False)` — the production recovery entry point — restoring
  order states, the portfolio, consumed certificate nonces, and the revocation watermark.
  A replayed single-use nonce is refused after restart.
- Malformed nonce in a persisted `OrderSubmitted` triggers the persistent kill switch on
  startup; the engine never treats malformed nonce state as unused.
- An unreadable event store fails closed with zero routing.
- Critical reconciliation drift halts routing (`KillSwitchTriggered` with
  `release_re_trigger_causal_condition`), preserves the durable state — the state JSON and
  the SQLite event store both stay non-empty, the filled order stays `Filled` in the ledger,
  and the broker's own snapshot is untouched — blocks the next submission before the adapter,
  and the halted condition survives a restart over the same store.
- Certificate gates, each with zero intents and zero adapter calls: missing certificate,
  untrusted signing key, provenance/`content_digest` mismatch, and scope mismatch
  (`CERTIFICATE_INSTRUMENT_MISMATCH`, `CERTIFICATE_ACCOUNT_MISMATCH`,
  `CERTIFICATE_QUANTITY_EXCEEDED`, `CERTIFICATE_STRATEGY_MISMATCH`).
- Revocation gates: revoked nonce rejected; stale bundle (`CERTIFICATE_REVOCATION_STALE`);
  an older bundle rotated onto the same path cannot roll back the durable watermark
  (`CERTIFICATE_REVOCATION_ROLLBACK`, watermark and placements unchanged).
- Broker-truth gates: stale snapshots (`positions_snapshot_stale`, evaluated against the
  stored snapshot timestamps, so the test ages them and reconciles) and a missing snapshot
  both block submission.
- PIT-provenance failure yields zero intents, zero adapter calls, and
  `resolve_daily_rebalance_package_digest()` still succeeds on the real pinned manifest.
- Real-runner cases: an unarmed session fails closed with zero `place_order()` and zero
  `cancel()` under zero credentials; the armed golden path dispatches every planned proposal
  to the fake broker.

## Test run evidence

Command: `.venv/Scripts/python.exe -m pytest tests/operations/test_golden_paper_path.py -q`

    37 passed, 1 warning in 4.75s

Re-run three times earlier in the session: 37 passed each time (4.4–5.1 s). The single
warning is the pre-existing `websockets.legacy` DeprecationWarning raised at import time by
a third-party package, not by TITAN code; no test output is captured, no errors.

## Clean-checkout verification

Detached worktree of the pinned commit, only the built `src/titan/_core.cp313-win_amd64.pyd`
and the new test file copied in, no `.env`:

    git worktree add --detach /tmp/gp-clean-69e4c78 69e4c78099074ecb44010837ae56dc5d81c032b0
    cp src/titan/_core.cp313-win_amd64.pyd <worktree>/src/titan/
    cp tests/operations/test_golden_paper_path.py <worktree>/tests/operations/
    cd <worktree>
    env -u APCA_API_KEY_ID -u APCA_API_SECRET_KEY -u APCA_API_BASE_URL \
      "D:/projects/Project TITAN/.venv/Scripts/python.exe" -m pytest \
      tests/operations/test_golden_paper_path.py -q

Output:

    cwd C:\Users\h0093\AppData\Local\Temp\gp-clean-69e4c78
    python 3.13.9
    APCA vars []
    env file present False
    canonical_digest c08d018f94d0de2847527bcf7a84c777d0b6b9d362a96ebdcecea96b25d27cfd
    37 passed, 1 warning in 4.84s

The worktree was removed afterwards (`git worktree remove --force`); `git worktree list` and
`git status --porcelain` confirm nothing was left behind.

## Non-vacuity (mutation probes)

Three temporary mutations of the fake broker were applied and reverted to prove the
assertions actually depend on broker behavior:

| Probe | Result |
|---|---|
| `heartbeat()` always reports `connected=True` | 2 failures in the outcome-4 disconnect/resume tests |
| `reject` outcome silently becomes `accept_full` | outcome-2 rejection test fails |
| broker stops answering status queries for the `UNKNOWN` order | 2 failures in the outcome-6 tests |

## Full verification

1. `.venv/Scripts/python.exe -m pytest tests/operations/test_golden_paper_path.py -q` →
   `37 passed, 1 warning in 4.75s`.
2. `.venv/Scripts/python.exe -m pytest tests/operations/test_live_paper_runner.py tests/operations/test_schedule_rebalance.py tests/adapters/test_paper_trading_engine.py tests/recovery/ tests/failure_matrix/ tests/adversarial/test_adversarial_execution_security.py tests/architecture/ -q`
   → `194 passed, 1 warning in 10.23s` (no regression in the existing execution, recovery,
   failure-matrix, adversarial, or architecture boundary suites).
3. `.venv/Scripts/python.exe scripts/check_adr_gate.py` →
   `[ADR GATE PASSED] All 41 ADR files adhere to governance header standards.`
4. `git diff --check` → exit 0, no whitespace or conflict-marker findings.
5. `ruff check tests/operations/test_golden_paper_path.py` → `All checks passed!`
   (repo config: line-length 100, rules `E,F,I,N,W`; `ruff format` was deliberately not run —
   the repository is not format-clean).

## Scope compliance

Task 4 touched only the four leased paths: the new `tests/operations/test_golden_paper_path.py`
plus sections added to `docs/runbooks/paper-session.md` and `docs/runbooks/incident.md`, and
this certification file. No production source changed: `core/`, `src/titan/`, `scripts/`,
`research/`, `docs/adr/` are untouched, and
`.titan_state.db`, `.titan_scheduler_state.json`, `tests/conftest.py` are unmodified (the
suite hash-pins them anyway). Tasks 5–8 were not implemented. `docs/superpowers/plans/`
is not staged or committed. No live or broker-paper automation was enabled, and no
promotion certificate was self-issued or repaired — the certificates here are test fixtures
signed by ephemeral keys generated inside the test process.

## Rollback

Revert the Task 4 commit (`test(operations): certify golden paper path`). It contains test
and documentation only: no runtime module, manifest, schema, risk state, event store, or
credential changed, and no adapter call was introduced into production code. Reverting
restores the two runbooks to their prior text and removes the certification file and the new
test module. Because the suite never writes to repository state, rollback requires no data
recovery and no reconciliation.
