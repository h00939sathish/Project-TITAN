"""Tests for the fail-honest multi-model EOD debate runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.run_eod_debate import grade_strategies_from_file, main, write_eod_report
from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary
from titan.research.eod_debate import (
    DebateTranscript,
    MultiModelDebateRunner,
    SeatOpinion,
)
from titan.research.strategy_grader import StrategyGrade


class _WorkingSeat:
    def __init__(self, seat_id: str, verdict: str) -> None:
        self.seat_id = seat_id
        self._verdict = verdict
        self.saw_prior_count = 0
        self.saw_prior_seat_ids: list[str] = []

    def review(self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        self.saw_prior_count = len(prior_opinions)
        self.saw_prior_seat_ids = [op.seat_id for op in prior_opinions]
        return SeatOpinion(
            seat_id=self.seat_id,
            verdict=self._verdict,
            critique=f"{self.seat_id} reviewed {len(packet_dict['fills'])} fills",
            next_hypothesis_idea="CM-002 CPI surprise spread",
        )


class _OfflineSeat:
    def __init__(self, seat_id: str) -> None:
        self.seat_id = seat_id

    def review(self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]) -> SeatOpinion:
        raise RuntimeError("API key unavailable")


class _InvalidReturnSeat:
    def __init__(self, seat_id: str, bad_value: Any) -> None:
        self.seat_id = seat_id
        self._bad_value = bad_value

    def review(self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]) -> Any:
        return self._bad_value


def _sample_packet() -> EodFactPacket:
    return EodFactPacket(
        trading_date="2026-12-01",
        account_equity=100500.0,
        cash=65000.0,
        buying_power=130000.0,
        day_pnl_usd=500.0,
        fills=(FillSummary("SPY", "buy", 10.0, 500.0, 0.75),),
        open_positions=(),
        shadow_by_strategy={},
    )


def test_complete_debate_passes_prior_opinions_across_all_seats() -> None:
    s1 = _WorkingSeat("claude", "KEEP")
    s2 = _WorkingSeat("codex", "WATCH")
    s3 = _WorkingSeat("gemini", "KEEP")
    runner = MultiModelDebateRunner([s1, s2, s3])

    transcript = runner.run(_sample_packet())

    assert isinstance(transcript, DebateTranscript)
    assert transcript.trading_date == "2026-12-01"
    assert transcript.status == "COMPLETE"
    assert transcript.missing_seats == ()
    assert len(transcript.opinions) == 3
    assert s1.saw_prior_count == 0
    assert s2.saw_prior_count == 1
    assert s3.saw_prior_count == 2
    assert "COMPLETE" in transcript.synthesis


def test_missing_seat_marks_transcript_incomplete_without_fabricating_opinion() -> None:
    runner = MultiModelDebateRunner([
        _WorkingSeat("claude", "KEEP"),
        _OfflineSeat("codex"),
        _WorkingSeat("gemini", "WATCH"),
    ])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex",)
    assert [o.seat_id for o in transcript.opinions] == ["claude", "gemini"]
    assert "missing=codex" in transcript.synthesis


def test_empty_seats_raises_value_error() -> None:
    with pytest.raises(ValueError, match="at least one configured seat"):
        MultiModelDebateRunner([])


def test_all_seats_failing_marks_incomplete_with_no_opinions() -> None:
    runner = MultiModelDebateRunner([
        _OfflineSeat("claude"),
        _OfflineSeat("codex"),
    ])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("claude", "codex")
    assert transcript.opinions == ()
    assert transcript.synthesis == "No model seats responded; advisory debate unavailable."


def test_invalid_return_type_from_seat_is_treated_as_missing() -> None:
    trailing = _WorkingSeat("gemini", "KEEP")
    runner = MultiModelDebateRunner([
        _WorkingSeat("claude", "KEEP"),
        _InvalidReturnSeat("codex", {"seat_id": "codex", "verdict": "KEEP"}),
        _InvalidReturnSeat("grok", None),
        trailing,
    ])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex", "grok")
    assert [o.seat_id for o in transcript.opinions] == ["claude", "gemini"]
    assert trailing.saw_prior_seat_ids == ["claude"]


def test_transcript_to_dict_serializes_fields() -> None:
    runner = MultiModelDebateRunner([_WorkingSeat("claude", "KEEP")])
    transcript = runner.run(_sample_packet())

    payload = transcript.to_dict()

    assert payload == {
        "trading_date": "2026-12-01",
        "status": "COMPLETE",
        "missing_seats": [],
        "opinions": [
            {
                "seat_id": "claude",
                "verdict": "KEEP",
                "critique": "claude reviewed 1 fills",
                "next_hypothesis_idea": "CM-002 CPI surprise spread",
            }
        ],
        "synthesis": "Advisory panel (COMPLETE): claude=KEEP",
    }


def test_write_eod_report_writes_markdown_and_json(tmp_path: Path) -> None:
    pkt = _sample_packet()
    transcript = MultiModelDebateRunner([_WorkingSeat("claude", "KEEP")]).run(pkt)
    grades = [StrategyGrade("CM-001", "WATCH", ("accumulating soak evidence",))]

    md_path, json_path = write_eod_report(tmp_path, pkt, transcript, grades)

    assert md_path.exists()
    assert json_path.exists()
    text = md_path.read_text(encoding="utf-8")
    assert "2026-12-01" in text
    assert "COMPLETE" in text
    assert "CM-001: WATCH" in text


def test_grade_strategies_from_file_grades_metrics_list(tmp_path: Path) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps([
            {
                "strategy_id": "CM-001",
                "days_observed": 25,
                "trade_count": 25,
                "net_sharpe": 1.5,
                "max_drawdown": 0.04,
                "avg_slippage_bps": 1.2,
            },
            {
                "strategy_id": "CM-002",
                "days_observed": 3,
                "trade_count": 2,
                "net_sharpe": 0.8,
                "max_drawdown": 0.02,
                "avg_slippage_bps": 1.0,
            },
        ]),
        encoding="utf-8",
    )

    grades = grade_strategies_from_file(metrics_path)

    assert [g.strategy_id for g in grades] == ["CM-001", "CM-002"]
    assert [g.grade for g in grades] == ["PROMOTE_CANDIDATE", "WATCH"]


def test_main_grades_metrics_json_and_sends_telegram_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps([
            {
                "strategy_id": "CM-001",
                "days_observed": 25,
                "trade_count": 25,
                "net_sharpe": 1.5,
                "max_drawdown": 0.04,
                "avg_slippage_bps": 1.2,
            }
        ]),
        encoding="utf-8",
    )
    out_dir = tmp_path / "reports"
    sent_messages: list[str] = []

    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr("scripts.run_eod_debate.collect_alpaca_eod_facts", lambda day, client: _sample_packet())
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP"), _OfflineSeat("codex")],
    )
    monkeypatch.setattr(
        "scripts.daily_telegram_report._send_telegram",
        lambda text: sent_messages.append(text) or True,
    )

    rc = main([
        "2026-12-01",
        "--out-dir",
        str(out_dir),
        "--metrics-json",
        str(metrics_path),
        "--send-telegram",
    ])

    assert rc == 0
    payload = json.loads((out_dir / "2026-12-01.json").read_text(encoding="utf-8"))
    assert payload["grades"] == [
        {
            "strategy_id": "CM-001",
            "grade": "PROMOTE_CANDIDATE",
            "reasons": ["20d soak & Sharpe >= 1.20 met"],
        }
    ]
    assert len(sent_messages) == 1
    summary = sent_messages[0]
    assert "2026-12-01" in summary
    assert "100,500.00" in summary
    assert "+500.00" in summary
    assert "INCOMPLETE" in summary
    assert "codex" in summary
    assert "CM-001: PROMOTE_CANDIDATE" in summary


def test_main_omits_telegram_and_grades_when_flags_not_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "reports"
    sent_messages: list[str] = []

    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr("scripts.run_eod_debate.collect_alpaca_eod_facts", lambda day, client: _sample_packet())
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP")],
    )
    monkeypatch.setattr(
        "scripts.daily_telegram_report._send_telegram",
        lambda text: sent_messages.append(text) or True,
    )

    rc = main(["2026-12-01", "--out-dir", str(out_dir)])

    assert rc == 0
    assert sent_messages == []
    payload = json.loads((out_dir / "2026-12-01.json").read_text(encoding="utf-8"))
    assert payload["grades"] == []
