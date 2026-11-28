"""Project TITAN — Multi-Asset Paper Tournament Dashboard.

Evaluates all 3 parallel sleeves against Alpaca live paper telemetry:
1. Sleeve A: US Equities PEAD + Quality L/S ($60k budget)
2. Sleeve B: 24/7 Crypto Trend Following ($25k budget)
3. Sleeve C: Defined-Risk SPY Options Spreads ($15k budget)
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "src"))
sys.path.insert(0, str(_REPO_ROOT))

from dotenv import load_dotenv
import pandas as pd
from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest

from titan.tournament.tournament_manager import TournamentManager


def fetch_crypto_bars(
    crypto_client: CryptoHistoricalDataClient,
    symbols: list[str],
) -> Tuple[Dict[str, pd.Series], str, Optional[str]]:
    """Fetches recent 4-hour bars for crypto symbols without fabricating synthetic bars."""
    series_map: Dict[str, pd.Series] = {}
    try:
        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=20)
        req = CryptoBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame(4, TimeFrameUnit.Hour),
            start=start_dt,
            end=end_dt,
        )
        bar_set = crypto_client.get_crypto_bars(req)
        for sym in symbols:
            if sym in bar_set.data and len(bar_set.data[sym]) > 0:
                closes = [b.close for b in bar_set.data[sym]]
                series_map[sym] = pd.Series(closes)
        return series_map, "4h", None
    except Exception as exc:
        return {}, "4h", f"{type(exc).__name__}: {exc}"


def _format_optional_count(value: Optional[int]) -> str:
    return str(value) if value is not None else "N/A"


def main():
    load_dotenv()
    api_key = os.environ.get("APCA_API_KEY_ID")
    secret_key = os.environ.get("APCA_API_SECRET_KEY")

    if not api_key or not secret_key:
        print("Error: Missing Alpaca API credentials in .env")
        sys.exit(1)

    trading_client = TradingClient(api_key, secret_key, paper=True)
    crypto_client = CryptoHistoricalDataClient(api_key, secret_key)

    account = trading_client.get_account()
    positions = trading_client.get_all_positions()
    clock = trading_client.get_clock()

    try:
        open_orders = trading_client.get_orders(
            GetOrdersRequest(status=QueryOrderStatus.OPEN)
        )
        equity_orders_count: Optional[int] = sum(
            1
            for order in open_orders
            if "/" not in str(order.symbol)
            and not (len(str(order.symbol)) > 6 and any(c.isdigit() for c in str(order.symbol)))
        )
    except Exception:
        equity_orders_count = None

    total_equity = float(account.equity)

    crypto_pos: Dict[str, float] = {}
    equity_pos: Dict[str, float] = {}
    options_pos: Dict[str, float] = {}

    for p in positions:
        if "/" in p.symbol:
            crypto_pos[p.symbol] = float(p.qty)
        elif len(p.symbol) > 6 and any(c.isdigit() for c in p.symbol):
            options_pos[p.symbol] = float(p.qty)
        else:
            equity_pos[p.symbol] = float(p.qty)

    crypto_symbols = ["BTC/USD", "ETH/USD", "SOL/USD"]
    crypto_prices, crypto_tf, crypto_error = fetch_crypto_bars(crypto_client, crypto_symbols)

    manager = TournamentManager(
        total_account_capital=total_equity,
        equity_budget=60000.0,
        crypto_budget=25000.0,
        options_budget=15000.0,
    )

    results = manager.evaluate_tournament(
        account_equity=total_equity,
        equity_summary={
            "positions_count": len(equity_pos),
            "orders_count": equity_orders_count,
            "status": "SHADOW_ONLY",
        },
        crypto_prices=crypto_prices,
        crypto_positions=crypto_pos,
        options_positions=options_pos,
        current_market_prices={},
        crypto_timeframe=crypto_tf,
        crypto_provider_error=crypto_error,
    )

    sleeves = results["sleeves"]

    print("=" * 98)
    print("PROJECT TITAN — MULTI-ASSET PAPER TOURNAMENT SCOREBOARD")
    print("=" * 98)
    print(f"Master Account:  {account.account_number} | Status: {account.status}")
    print(f"Total Equity:    ${total_equity:,.2f} | Buying Power: ${float(account.buying_power):,.2f}")
    print(f"Alpaca Time:     {clock.timestamp} | Market Open: {clock.is_open}")
    print("-" * 98)
    print(
        f"{'Sleeve':<42} | {'Status':<11} | {'Target Budget':<13} | {'Live Pos':<8} | {'Open Orders':<11}"
    )
    print("-" * 98)

    for s in sleeves.values():
        print(
            f"{s.name:<42} | {s.status:<11} | ${s.target_capital_usd:<12,.2f} | "
            f"{_format_optional_count(s.open_positions_count):<8} | {_format_optional_count(s.active_orders_count):<11}"
        )

    print("=" * 98)
    print("\nSLEEVE SPECIFIC STATUS:")
    for key, s in sleeves.items():
        reason = f" ({s.failure_reason})" if s.failure_reason else ""
        print(f"  - {key}: {s.status}{reason}")
    print("=" * 98)


if __name__ == "__main__":
    main()
