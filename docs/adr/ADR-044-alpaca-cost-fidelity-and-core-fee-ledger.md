# ADR-044: Alpaca Cost Schedule Fidelity, Backtest Parity, and Core Fee/Fractional Ledger

- **Status:** Accepted (2026-12-01) — User / Architecture Owner directive
- **Date:** 2026-12-01
- **Owners:** Architecture Council, Core Platform, Research Platform
- **Decision scope:** `src/titan/backtest/alpaca_equity_costs.py`, `src/titan/backtest/crypto_costs.py`, `src/titan/backtest/fills.py`, `src/titan/backtest/results.py`, `src/titan/backtest/factor_simulator.py`, `src/titan/research/equities_event_screen_009.py`, `src/titan/research/harness.py`, `src/titan/research/promotion.py`, `scripts/qualification_pipeline.py`, `core/src/portfolio.rs`, `core/src/reconciliation.rs`, `src/titan/execution/engine.py`
- **Supersedes / superseded by:** Complements ADR-028, ADR-031, ADR-034, ADR-042, and ADR-043

## Context

An audit of Project TITAN's Alpaca fee schedule, backtest simulators, and Rust execution ledger uncovered four parity gaps:
1. `AlpacaEquityCostModel` used stale 2024/2025 SEC Section 31 (`0.0000278`) and FINRA TAF (`$0.000166/sh`, cap `$8.30`) defaults and omitted FINRA CAT fees (`$0.000003/sh` on buys and sells); `CryptoCostModel` lacked an Alpaca Crypto Tier 1 preset.
2. `equities_event_screen_009.py` applied spread and slippage against one-way turnover (`sum(|delta_w|) / 2.0`) instead of two-sided traded notional; `StrategyRunner` wrote realized `pnl` onto both entry and exit trades; `results.py` hardcoded `sqrt(252)` for all bar frequencies; `qualification_pipeline.py` swept parameter grids on OOS `test_bars`; and `promotion.py` hardcoded `1.5 bps`.
3. `core/src/portfolio.rs` `PortfolioEngine::apply_fill` lacked a `fees` parameter, causing `PaperTradingEngine` and `ReplayEngine` cash/PnL to remain gross rather than net.
4. `PortfolioEngine` and `ReconciliationEngine` stored integer `u64`/`i64` quantities only, blocking fractional crypto fills inside the Rust kernel.

## Decision

1. **Current Alpaca Fee Fidelity:** Update `AlpacaEquityCostModel` defaults to SEC Section 31 `$20.60/M` (`0.0000206`, sales only), FINRA TAF `$0.000195/sh` capped at `$9.79` (sales only), and FINRA CAT `$0.000003/sh` (buys and sells), plus add `CryptoCostModel.alpaca_crypto_tier1()` (`15 bps` maker / `25 bps` taker) wired into `CryptoSleeveEngine`.
2. **Backtest Accounting Parity:** Fix two-sided traded notional in `equities_event_screen_009.py`, eliminate double-counted entry+exit `pnl` in `StrategyRunner`, parameterize `periods_per_year` in `BacktestResult`, support `AlpacaEquityCostModel` in `BarConservativeFillModel` and `factor_simulator.py`, select grid parameters on IS only in `qualification_pipeline.py`, and remove flat `1.5 bps` in `promotion.py`.
3. **Net-of-Fee & Fractional Core Ledger:** Extend `PortfolioEngine::apply_fill` with optional `fees: Option<&Money>` (default `None` for snapshot/broker sync compatibility) and add `apply_decimal_fill` + `exact_quantity` (`Decimal` backed) plus decimal-aware reconciliation while preserving existing `u64`/`i64` integer getters for equities compatibility. Wire `PaperTradingEngine._absorb_broker_fill` and event replay to deduct persisted fill fees from cash.

## Validation and Operations

- **Tests:** `cargo test --manifest-path core/Cargo.toml`, `cargo clippy --manifest-path core/Cargo.toml -- -D warnings`, `.venv/Scripts/python.exe scripts/check_adr_gate.py`, and targeted `pytest` suites across `tests/backtest/`, `tests/research/`, `tests/adapters/`, `tests/replay/`, and `tests/recovery/`.
- **Monitoring:** Track `portfolio.total_fees` (cumulative fee debit), `execution.fill_delta_bps`, and `reconciliation.position_drifts` (including decimal drift strings).
- **Rollback:** Revert `core/` + Python changes on `feat/alpaca-backtest-and-core-fees` and rebuild the `titan._core` wheel from the prior commit via `maturin build --release --manifest-path core/Cargo.toml`. Event logs remain forward/backward readable because `fees` in `PositionOpened`/`PositionChanged`/`PositionClosed` payloads defaults to `0` when absent.
