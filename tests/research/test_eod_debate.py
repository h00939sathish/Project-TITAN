"""Tests for the fail-honest multi-model EOD debate runner."""

from __future__ import annotations

from typing import Any

import pytest

from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary
from titan.research.eod_debate import (
    DebateTranscript,
    MultiModelDebateRunner,
    SeatOpinion,
)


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
