"""Project TITAN — Alpaca Paper & Shadow EOD Debate Runner (Read-Only Advisory)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT / "src", _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from titan.operations.alpaca_eod_facts import EodFactPacket, collect_alpaca_eod_facts
from titan.research.eod_debate import DebateTranscript, ModelSeat, MultiModelDebateRunner, SeatOpinion
from titan.research.strategy_grader import StrategyGrade, StrategyMetrics, grade_strategy


class _UnavailableSeat:
    def __init__(self, seat_id: str, reason: str) -> None:
        self.seat_id = seat_id
        self._reason = reason

    def review(self, packet_dict: dict, prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        raise RuntimeError(self._reason)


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
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"{packet.trading_date}.md"
    json_path = out_dir / f"{packet.trading_date}.json"

    lines = [
        f"# TITAN EOD Review — {packet.trading_date}",
        "",
        f"- **Account Equity:** ${packet.account_equity:,.2f} (Day PnL: ${packet.day_pnl_usd:+,.2f})",
        f"- **Fills Today:** {len(packet.fills)}",
        f"- **Debate Status:** `{transcript.status}`",
    ]
    if transcript.missing_seats:
        lines.append(f"- **Missing Seats:** {', '.join(transcript.missing_seats)}")
    lines.extend(["", "## Strategy Grades"])
    for g in grades:
        lines.append(f"- `{g.strategy_id}: {g.grade}` ({'; '.join(g.reasons)})")
    lines.extend(["", "## Model Debate Opinions"])
    for op in transcript.opinions:
        lines.append(f"- **{op.seat_id} ({op.verdict}):** {op.critique} | Next: {op.next_hypothesis_idea}")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "facts": packet.to_dict(),
                "debate": transcript.to_dict(),
                "grades": [
                    {"strategy_id": g.strategy_id, "grade": g.grade, "reasons": list(g.reasons)}
                    for g in grades
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return md_path, json_path


def grade_strategies_from_file(metrics_path: Path) -> list[StrategyGrade]:
    """Load a JSON list of StrategyMetrics dicts and compute deterministic grades."""
    raw = json.loads(metrics_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected JSON list in {metrics_path}, got {type(raw).__name__}")
    grades: list[StrategyGrade] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Expected dict at index {idx} in {metrics_path}, got {type(item).__name__}")
        grades.append(grade_strategy(StrategyMetrics(**item)))
    return grades


def format_telegram_summary(
    packet: EodFactPacket,
    transcript: DebateTranscript,
    grades: list[StrategyGrade],
) -> str:
    """Format a concise single-line Telegram advisory summary for the EOD run."""
    missing_text = ",".join(transcript.missing_seats) if transcript.missing_seats else "none"
    grades_text = ", ".join(f"{g.strategy_id}: {g.grade}" for g in grades) if grades else "none"
    return (
        f"TITAN EOD {packet.trading_date} | eq=${packet.account_equity:,.2f} "
        f"pnl=${packet.day_pnl_usd:+,.2f} | debate={transcript.status} "
        f"missing={missing_text} | grades={grades_text}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for collecting Alpaca EOD facts, running debate, and writing reports."""
    parser = argparse.ArgumentParser(description="Run TITAN Alpaca EOD Debate & Grading")
    parser.add_argument("day", nargs="?", default=datetime.now(ZoneInfo("America/New_York")).date().isoformat())
    parser.add_argument("--out-dir", default=str(_REPO_ROOT / "research" / "eod_reports"))
    parser.add_argument("--metrics-json", type=Path, default=None, help="Optional JSON list of StrategyMetrics")
    parser.add_argument("--send-telegram", action="store_true", help="Send concise summary via Telegram")
    args = parser.parse_args(argv)

    from alpaca.trading.client import TradingClient
    from dotenv import load_dotenv

    load_dotenv()
    client = TradingClient(
        os.environ.get("APCA_API_KEY_ID"),
        os.environ.get("APCA_API_SECRET_KEY"),
        paper=True,
    )
    packet = collect_alpaca_eod_facts(args.day, client=client)
    transcript = MultiModelDebateRunner(build_configured_seats()).run(packet)
    grades = grade_strategies_from_file(args.metrics_json) if args.metrics_json is not None else []
    md_path, _ = write_eod_report(Path(args.out_dir), packet, transcript, grades)
    if args.send_telegram:
        from scripts import daily_telegram_report

        daily_telegram_report._send_telegram(format_telegram_summary(packet, transcript, grades))
    print(f"EOD report written to {md_path} (status={transcript.status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
