"""Project TITAN — Alpaca Paper & Shadow EOD Debate Runner (Read-Only Advisory)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT / "src", _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from titan.operations.alpaca_eod_facts import EodFactPacket, collect_alpaca_eod_facts
from titan.research.eod_debate import (
    DebateTranscript,
    ModelSeat,
    MultiModelDebateRunner,
    SeatOpinion,
)
from titan.research.second_brain_debate import run_second_brain_eod_debate
from titan.research.strategy_grader import StrategyGrade, StrategyMetrics, grade_strategy

_EXPECTED_METRICS_KEYS = frozenset(
    {
        "strategy_id",
        "days_observed",
        "trade_count",
        "net_sharpe",
        "max_drawdown",
        "avg_slippage_bps",
    }
)


class _UnavailableSeat:
    def __init__(self, seat_id: str, reason: str) -> None:
        self.seat_id = seat_id
        self._reason = reason

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        raise RuntimeError(self._reason)


def _validate_trading_date(trading_date: str) -> str:
    if not isinstance(trading_date, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}", trading_date
    ):
        raise ValueError(f"trading_date must be YYYY-MM-DD, got {trading_date!r}")
    try:
        date.fromisoformat(trading_date)
    except ValueError as exc:
        raise ValueError(
            f"trading_date must be a valid YYYY-MM-DD date, got {trading_date!r}"
        ) from exc
    return trading_date


def build_configured_seats() -> list[ModelSeat]:
    """Build configured seats; seats without live endpoints fail honestly as unavailable."""
    raw = os.environ.get("TITAN_DEBATE_SEATS", "claude,codex,gemini,hermes")
    seats: list[ModelSeat] = []
    for name in [s.strip() for s in raw.split(",") if s.strip()]:
        seats.append(_UnavailableSeat(name, f"seat {name} adapter not yet configured"))
    return seats


def write_eod_report(
    out_dir: Path,
    packet: EodFactPacket,
    transcript: DebateTranscript,
    grades: list[StrategyGrade],
) -> tuple[Path, Path]:
    """Write human-readable Markdown and machine-readable JSON EOD advisory reports."""
    trading_date = _validate_trading_date(packet.trading_date)
    json_payload = json.dumps(
        {
            "facts": packet.to_dict(),
            "debate": transcript.to_dict(),
            "grades": [
                {
                    "strategy_id": g.strategy_id,
                    "grade": g.grade,
                    "reasons": list(g.reasons),
                }
                for g in grades
            ],
        },
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"{trading_date}.md"
    json_path = out_dir / f"{trading_date}.json"

    lines = [
        f"# TITAN EOD Review — {trading_date}",
        "",
        (
            f"- **Account Equity:** ${packet.account_equity:,.2f} "
            f"(Day PnL: ${packet.day_pnl_usd:+,.2f})"
        ),
        f"- **Fills Today:** {len(packet.fills)}",
        f"- **Debate Status:** `{transcript.status}`",
    ]
    if transcript.missing_seats:
        lines.append(f"- **Missing Seats:** {', '.join(transcript.missing_seats)}")

    lines.extend(["", "## Strategy Grades"])
    if grades:
        for g in grades:
            lines.append(f"- `{g.strategy_id}: {g.grade}` ({'; '.join(g.reasons)})")
    else:
        lines.append("- (none)")

    lines.extend(["", "## Model Debate Opinions"])
    if transcript.opinions:
        for op in transcript.opinions:
            lines.append(
                f"- **{op.seat_id} ({op.verdict}):** {op.critique} "
                f"| Next: {op.next_hypothesis_idea}"
            )
    else:
        lines.append("- (none)")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    json_path.write_text(json_payload + "\n", encoding="utf-8")
    return md_path, json_path


def grade_strategies_from_file(metrics_path: Path) -> list[StrategyGrade]:
    """Load a JSON list of StrategyMetrics dicts and compute deterministic grades."""
    raw = json.loads(metrics_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(
            f"Expected JSON list in {metrics_path}, got {type(raw).__name__}"
        )
    grades: list[StrategyGrade] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(
                f"Expected dict at index {idx} in {metrics_path}, "
                f"got {type(item).__name__}"
            )
        missing = sorted(_EXPECTED_METRICS_KEYS - item.keys())
        unexpected = sorted(item.keys() - _EXPECTED_METRICS_KEYS)
        if missing or unexpected:
            parts: list[str] = []
            if missing:
                parts.append(f"missing keys: {', '.join(missing)}")
            if unexpected:
                parts.append(f"unexpected keys: {', '.join(unexpected)}")
            raise ValueError(
                f"Invalid StrategyMetrics at index {idx} in {metrics_path} "
                f"({'; '.join(parts)})"
            )
        try:
            metrics = StrategyMetrics(**item)
        except TypeError as exc:
            raise ValueError(
                f"Invalid StrategyMetrics at index {idx} in {metrics_path}: {exc}"
            ) from exc
        grades.append(grade_strategy(metrics))
    return grades


def format_telegram_summary(
    packet: EodFactPacket,
    transcript: DebateTranscript,
    grades: list[StrategyGrade],
) -> str:
    """Format a concise single-line Telegram advisory summary for the EOD run."""
    missing_text = (
        ",".join(transcript.missing_seats) if transcript.missing_seats else "none"
    )
    grades_text = (
        ", ".join(f"{g.strategy_id}: {g.grade}" for g in grades) if grades else "none"
    )
    return (
        f"TITAN EOD {packet.trading_date} | eq=${packet.account_equity:,.2f} "
        f"pnl=${packet.day_pnl_usd:+,.2f} | debate={transcript.status} "
        f"missing={missing_text} | grades={grades_text}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for collecting Alpaca EOD facts, running debate, and writing reports."""
    default_day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    parser = argparse.ArgumentParser(
        description="Run TITAN Alpaca EOD Debate & Grading"
    )
    parser.add_argument("day", nargs="?", default=default_day)
    parser.add_argument(
        "--out-dir", default=str(_REPO_ROOT / "research" / "eod_reports")
    )
    parser.add_argument(
        "--metrics-json",
        type=Path,
        default=None,
        help="Optional JSON list of StrategyMetrics",
    )
    parser.add_argument(
        "--send-telegram",
        action="store_true",
        help="Send concise summary via Telegram",
    )
    parser.add_argument(
        "--backend",
        choices=("second-brain", "unavailable"),
        default="second-brain",
        help="Debate backend to run (default: second-brain)",
    )
    parser.add_argument(
        "--vault",
        default=None,
        help="Override Second Brain vault directory path",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="Number of Second Brain debate rounds (default: 1)",
    )
    parser.add_argument(
        "--workspace",
        default="titan",
        help="Second Brain workspace slug (default: titan)",
    )
    parser.add_argument(
        "--brain-task-id",
        default="",
        help="Optional Second Brain task ID for deliberation room recording",
    )
    parser.add_argument(
        "--no-brain-post",
        action="store_true",
        help="Skip posting summary note to Second Brain coordination log",
    )
    args = parser.parse_args(argv)

    from alpaca.trading.client import TradingClient
    from dotenv import load_dotenv

    load_dotenv()
    api_key = os.environ.get("APCA_API_KEY_ID", "").strip()
    api_secret = os.environ.get("APCA_API_SECRET_KEY", "").strip()
    if not api_key or not api_secret:
        print(
            "ERROR: APCA_API_KEY_ID and APCA_API_SECRET_KEY must be set and non-blank.",
            file=sys.stderr,
        )
        return 1

    client = TradingClient(api_key, api_secret, paper=True)
    packet = collect_alpaca_eod_facts(args.day, client=client)
    grades = (
        grade_strategies_from_file(args.metrics_json)
        if args.metrics_json is not None
        else []
    )
    if args.backend == "second-brain":
        raw_seats = os.environ.get("TITAN_DEBATE_SEATS", "")
        parsed_seats = [s.strip() for s in raw_seats.split(",") if s.strip()]
        seat_names = parsed_seats if parsed_seats else None
        transcript = run_second_brain_eod_debate(
            packet,
            grades,
            vault_path=args.vault,
            seat_names=seat_names,
            rounds=args.rounds,
            workspace=args.workspace,
            task_id=args.brain_task_id,
            post_note=not args.no_brain_post,
        )
    else:
        transcript = MultiModelDebateRunner(build_configured_seats()).run(packet)
    md_path, _ = write_eod_report(Path(args.out_dir), packet, transcript, grades)
    if args.send_telegram:
        from scripts import daily_telegram_report

        sent = daily_telegram_report._send_telegram(
            format_telegram_summary(packet, transcript, grades)
        )
        if not sent:
            print("ERROR: Failed to send EOD Telegram summary.", file=sys.stderr)
            return 1
    print(f"EOD report written to {md_path} (status={transcript.status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
