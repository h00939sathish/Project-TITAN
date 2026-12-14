"""Tests for the Second Brain EOD debate bridge (strict fail-honest TDD)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from titan.operations._metrics_integration import eod_debate_runs, get_registry
from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary
from titan.research.eod_debate import DebateTranscript, SeatOpinion
from titan.research.second_brain_debate import (
    DEFAULT_SECOND_BRAIN_VAULT,
    format_eod_debate_question,
    resolve_second_brain_vault,
    run_second_brain_eod_debate,
)
from titan.research.strategy_grader import StrategyGrade


def _sample_packet() -> EodFactPacket:
    return EodFactPacket(
        trading_date="2026-12-01",
        account_equity=100500.0,
        cash=65000.0,
        buying_power=130000.0,
        day_pnl_usd=500.0,
        fills=(
            FillSummary("SPY", "buy", 10.0, 500.0, 0.75),
            FillSummary("TLT", "sell", 5.0, 95.5, 0.25),
        ),
        open_positions=(
            {"symbol": "SPY", "side": "long", "qty": 10.0, "unrealized_pl": 120.0},
        ),
        shadow_by_strategy={
            "CM-001": [
                {
                    "strategy_id": "CM-001",
                    "symbol": "TLT",
                    "side": "BUY",
                    "qty": "15",
                    "fill_price": 95.0,
                    "timestamp": "2026-12-01T15:10:00Z",
                    "would_have_pnl": 85.0,
                }
            ]
        },
    )


def _sample_grades() -> list[StrategyGrade]:
    return [
        StrategyGrade("CM-001", "PROMOTE_CANDIDATE", ("20d soak & Sharpe >= 1.20 met",)),
        StrategyGrade("CM-002", "WATCH", ("accumulating soak evidence",)),
    ]


def test_resolve_second_brain_vault_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_vault = tmp_path / "env_vault"
    explicit_vault = tmp_path / "explicit_vault"

    monkeypatch.delenv("SECOND_BRAIN_VAULT", raising=False)
    assert resolve_second_brain_vault() == DEFAULT_SECOND_BRAIN_VAULT
    assert resolve_second_brain_vault("   ") == DEFAULT_SECOND_BRAIN_VAULT

    monkeypatch.setenv("SECOND_BRAIN_VAULT", str(env_vault))
    assert resolve_second_brain_vault() == env_vault
    assert resolve_second_brain_vault("") == env_vault
    assert resolve_second_brain_vault(explicit_vault) == explicit_vault
    assert resolve_second_brain_vault(str(explicit_vault)) == explicit_vault


def test_format_eod_debate_question_includes_facts_grades_authority_and_exclusions() -> None:
    question = format_eod_debate_question(_sample_packet(), _sample_grades())

    assert "2026-12-01" in question
    assert "100,500.00" in question
    assert "+500.00" in question
    assert "65,000.00" in question
    assert "130,000.00" in question
    assert "SPY" in question
    assert "buy" in question
    assert "500.00" in question
    assert "0.75" in question
    assert "TLT" in question
    assert "CM-001" in question
    assert "PROMOTE_CANDIDATE" in question
    assert "WATCH" in question
    assert "VERDICT:" in question
    assert "CRITIQUE:" in question
    assert "NEXT_HYPOTHESIS:" in question
    assert "advisory-only" in question.lower()
    assert "EXP-00033" in question
    assert "CRYPTO-001" in question
    assert "EQ-009" in question

    empty_pkt = EodFactPacket(
        trading_date="2026-12-01",
        account_equity=100000.0,
        cash=100000.0,
        buying_power=200000.0,
        day_pnl_usd=0.0,
        fills=(),
        open_positions=(),
        shadow_by_strategy={},
    )
    empty_q = format_eod_debate_question(empty_pkt, ())
    assert "2026-12-01" in empty_q
    assert "(none)" in empty_q


def test_validation_errors_on_invalid_rounds_or_seat_names() -> None:
    pkt = _sample_packet()
    with pytest.raises(ValueError, match="rounds"):
        run_second_brain_eod_debate(pkt, rounds=0, post_note=False)
    with pytest.raises(ValueError, match="rounds"):
        run_second_brain_eod_debate(pkt, rounds=-2, post_note=False)
    with pytest.raises(ValueError, match="rounds"):
        run_second_brain_eod_debate(pkt, rounds=True, post_note=False)
    with pytest.raises(ValueError, match="empty"):
        run_second_brain_eod_debate(pkt, seat_names=[], post_note=False)
    with pytest.raises(ValueError, match="non-blank"):
        run_second_brain_eod_debate(pkt, seat_names=["claude", "   "], post_note=False)
    with pytest.raises(ValueError, match="Duplicate"):
        run_second_brain_eod_debate(pkt, seat_names=["claude", "claude"], post_note=False)


def test_all_seats_healthy_returns_complete_and_parses_verdict_and_next_hypothesis() -> None:
    captured_calls: list[dict[str, Any]] = []

    def fake_loop(
        question: str,
        *,
        rounds: int = 2,
        workspace: str = "",
        roles: dict[str, str] | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        captured_calls.append(
            {
                "question": question,
                "rounds": rounds,
                "workspace": workspace,
                "roles": roles,
                "verbose": verbose,
            }
        )
        return {
            "question": question,
            "seats": [
                {"agent": "claude", "healthy": True, "busy": False, "probe_note": ""},
                {"agent": "codex", "healthy": True, "busy": False, "probe_note": ""},
                {"agent": "custom_seat", "healthy": True, "busy": False, "probe_note": ""},
            ],
            "rounds": [
                {
                    "round": 1,
                    "agent": "claude",
                    "role": "builder",
                    "output": (
                        "verdict: keep\n"
                        "critique: SPY buy friction was tiny.\n"
                        "next_hypothesis: CM-003 cross-asset rates carry"
                    ),
                },
                {
                    "round": 1,
                    "agent": "codex",
                    "role": "planner",
                    "output": (
                        "VERDICT: PROMOTE_CANDIDATE\n"
                        "CRITIQUE: CM-001 cleared 20d soak.\n"
                        "NEXT_HYPOTHESIS: CM-004 macro vol regime filter"
                    ),
                },
                {
                    "round": 1,
                    "agent": "custom_seat",
                    "role": "reviewer",
                    "output": "Execution looks orderly with zero unhedged drift.",
                },
            ],
        }

    before_runs = eod_debate_runs.value
    transcript = run_second_brain_eod_debate(
        _sample_packet(),
        _sample_grades(),
        seat_names=["claude", "codex", "custom_seat"],
        rounds=1,
        workspace="titan",
        post_note=False,
        loop_fn=fake_loop,
    )

    assert len(captured_calls) == 1
    assert captured_calls[0]["rounds"] == 1
    assert captured_calls[0]["workspace"] == "titan"
    assert captured_calls[0]["verbose"] is False
    assert captured_calls[0]["roles"] == {
        "claude": "builder",
        "codex": "planner",
        "custom_seat": "reviewer",
    }

    assert isinstance(transcript, DebateTranscript)
    assert transcript.trading_date == "2026-12-01"
    assert transcript.status == "COMPLETE"
    assert transcript.missing_seats == ()
    assert len(transcript.opinions) == 3

    op_claude, op_codex, op_custom = transcript.opinions
    assert op_claude.seat_id == "claude"
    assert op_claude.verdict == "KEEP"
    assert "SPY buy friction was tiny." in op_claude.critique
    assert op_claude.next_hypothesis_idea == "CM-003 cross-asset rates carry"

    assert op_codex.seat_id == "codex"
    assert op_codex.verdict == "PROMOTE_CANDIDATE"
    assert op_codex.next_hypothesis_idea == "CM-004 macro vol regime filter"

    assert op_custom.seat_id == "custom_seat"
    assert op_custom.verdict == "ADVISORY"
    assert op_custom.critique == "Execution looks orderly with zero unhedged drift."
    assert op_custom.next_hypothesis_idea == "(none stated)"

    assert "COMPLETE" in transcript.synthesis
    assert eod_debate_runs.value == before_runs + 1.0
    assert any(
        mv.name == "eod_debate.runs" and mv.tags == {"status": "COMPLETE"}
        for mv in get_registry().snapshot_metrics()
    )


def test_dead_busy_absent_and_silent_seats_mark_incomplete_and_log_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fake_loop(
        question: str,
        *,
        rounds: int = 2,
        workspace: str = "",
        roles: dict[str, str] | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        return {
            "question": question,
            "seats": [
                {"agent": "claude", "healthy": True, "busy": False, "probe_note": ""},
                {
                    "agent": "codex",
                    "healthy": False,
                    "busy": False,
                    "probe_note": "quota exhausted",
                },
                {
                    "agent": "gemini",
                    "healthy": True,
                    "busy": True,
                    "probe_note": "active session",
                },
                {"agent": "hermes", "healthy": True, "busy": False, "probe_note": "ok"},
                # agy intentionally absent from seats
            ],
            "rounds": [
                {
                    "round": 1,
                    "agent": "claude",
                    "role": "builder",
                    "output": "VERDICT: WATCH\nCRITIQUE: Need more fills.\nNEXT_HYPOTHESIS: (none)",
                },
                {"round": 1, "agent": "hermes", "role": "orchestrator", "output": "   "},
            ],
        }

    with caplog.at_level(logging.WARNING, logger="titan.research.second_brain_debate"):
        transcript = run_second_brain_eod_debate(
            _sample_packet(),
            _sample_grades(),
            seat_names=["claude", "codex", "gemini", "hermes", "agy"],
            post_note=False,
            loop_fn=fake_loop,
        )

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex", "gemini", "hermes", "agy")
    assert [op.seat_id for op in transcript.opinions] == ["claude"]
    assert "INCOMPLETE" in transcript.synthesis
    assert "missing=codex,gemini,hermes,agy" in transcript.synthesis

    warning_text = "\n".join(rec.message for rec in caplog.records)
    assert "codex" in warning_text
    assert "quota exhausted" in warning_text
    assert "gemini" in warning_text
    assert "hermes" in warning_text
    assert "agy" in warning_text


def test_missing_vault_path_degrades_honestly_without_exception_leak(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    missing_vault = tmp_path / "nonexistent_vault"
    before_runs = eod_debate_runs.value

    with caplog.at_level(logging.WARNING, logger="titan.research.second_brain_debate"):
        transcript = run_second_brain_eod_debate(
            _sample_packet(),
            _sample_grades(),
            vault_path=missing_vault,
            seat_names=["claude", "codex"],
            post_note=True,
        )

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("claude", "codex")
    assert transcript.opinions == ()
    assert eod_debate_runs.value == before_runs + 1.0
    assert any("unavailable" in rec.message.lower() for rec in caplog.records)

    # Also test fallback seat list when seat_names is None
    transcript_default = run_second_brain_eod_debate(
        _sample_packet(),
        vault_path=missing_vault,
        seat_names=None,
        post_note=False,
    )
    assert transcript_default.status == "INCOMPLETE"
    assert len(transcript_default.missing_seats) > 0
    assert "claude" in transcript_default.missing_seats
    assert transcript_default.opinions == ()


def test_multi_round_aggregation_combines_outputs_with_round_and_role_tags() -> None:
    def fake_loop(
        question: str,
        *,
        rounds: int = 2,
        workspace: str = "",
        roles: dict[str, str] | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        return {
            "question": question,
            "seats": [
                {"agent": "claude", "healthy": True, "busy": False, "probe_note": ""},
            ],
            "rounds": [
                {
                    "round": 1,
                    "agent": "claude",
                    "role": "planner",
                    "output": (
                        "VERDICT: WATCH\n"
                        "CRITIQUE: Round 1 initial skepticism.\n"
                        "NEXT_HYPOTHESIS: Idea A"
                    ),
                },
                {
                    "round": 2,
                    "agent": "claude",
                    "role": "reviewer",
                    "output": (
                        "VERDICT: KEEP\n"
                        "CRITIQUE: Round 2 reconciled with fills.\n"
                        "NEXT_HYPOTHESIS: Idea B"
                    ),
                },
            ],
        }

    transcript = run_second_brain_eod_debate(
        _sample_packet(),
        _sample_grades(),
        seat_names=["claude"],
        rounds=2,
        post_note=False,
        loop_fn=fake_loop,
    )

    assert transcript.status == "COMPLETE"
    assert len(transcript.opinions) == 1
    op = transcript.opinions[0]
    assert op.verdict == "KEEP"
    assert op.next_hypothesis_idea == "Idea B"
    assert "[rnd 1 / planner]" in op.critique
    assert "[rnd 2 / reviewer]" in op.critique
    assert "Round 1 initial skepticism." in op.critique
    assert "Round 2 reconciled with fills." in op.critique


def test_room_recorder_invoked_with_packet_grades_transcript_and_result() -> None:
    recorded: list[
        tuple[EodFactPacket, tuple[StrategyGrade, ...], DebateTranscript, dict[str, Any]]
    ] = []
    pkt = _sample_packet()
    grades = _sample_grades()

    def fake_loop(
        question: str,
        *,
        rounds: int = 2,
        workspace: str = "",
        roles: dict[str, str] | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        return {
            "question": question,
            "seats": [{"agent": "claude", "healthy": True, "busy": False, "probe_note": ""}],
            "rounds": [
                {
                    "round": 1,
                    "agent": "claude",
                    "role": "builder",
                    "output": "VERDICT: KEEP\nCRITIQUE: Solid.\nNEXT_HYPOTHESIS: CM-005",
                }
            ],
        }

    def recorder(
        rec_pkt: EodFactPacket,
        rec_grades: Any,
        rec_transcript: DebateTranscript,
        rec_result: dict[str, Any],
    ) -> None:
        recorded.append((rec_pkt, tuple(rec_grades), rec_transcript, rec_result))

    transcript = run_second_brain_eod_debate(
        pkt,
        grades,
        seat_names=["claude"],
        post_note=True,
        task_id="t-should-not-hit-disk",
        loop_fn=fake_loop,
        room_recorder=recorder,
    )

    assert len(recorded) == 1
    assert recorded[0][0] is pkt
    assert recorded[0][1] == tuple(grades)
    assert recorded[0][2] == transcript
    assert recorded[0][3]["seats"][0]["agent"] == "claude"


def test_temp_vault_loads_brain_modules_and_records_best_effort(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vault = tmp_path / "vault"
    brain_dir = vault / "brain"
    brain_dir.mkdir(parents=True)
    (brain_dir / "__init__.py").write_text("", encoding="utf-8")
    (brain_dir / "debate_loop.py").write_text(
        """
REAL_SEATS = {
    "alpha": "reviewer",
    "beta": "planner",
}
CALLS = []

def run_loop(question, rounds=2, workspace="", roles=None, verbose=True):
    CALLS.append((question, rounds, workspace, roles, verbose))
    return {
        "question": question,
        "seats": [
            {"agent": name, "healthy": True, "busy": False, "probe_note": ""}
            for name in (roles or REAL_SEATS)
        ],
        "rounds": [
            {
                "round": 1,
                "agent": name,
                "role": (roles or REAL_SEATS)[name],
                "output": f"VERDICT: KEEP\\nCRITIQUE: {name} ok\\nNEXT_HYPOTHESIS: H-{name}",
            }
            for name in (roles or REAL_SEATS)
        ],
    }
""",
        encoding="utf-8",
    )
    (brain_dir / "deliberation.py").write_text(
        """
ROOMS = {}
MESSAGES = []

def has_room(task_id, workspace=""):
    return (workspace, task_id) in ROOMS

def open_room(task_id, workspace="", mode="council", participants=None):
    ROOMS[(workspace, task_id)] = {"mode": mode, "participants": list(participants or [])}

def post_message(task_id, sender, msg_type, body, severity="medium", workspace=""):
    MESSAGES.append({
        "task_id": task_id,
        "sender": sender,
        "msg_type": msg_type,
        "body": body,
        "severity": severity,
        "workspace": workspace,
    })
""",
        encoding="utf-8",
    )
    (brain_dir / "coordination.py").write_text(
        """
POSTS = []

def post(text, workspace="", project="", tags="", agent="", topic=""):
    POSTS.append({
        "text": text,
        "workspace": workspace,
        "project": project,
        "tags": tags,
        "agent": agent,
        "topic": topic,
    })
    return {"id": "ctx-1"}
""",
        encoding="utf-8",
    )

    transcript = run_second_brain_eod_debate(
        _sample_packet(),
        _sample_grades(),
        vault_path=vault,
        seat_names=None,
        rounds=1,
        workspace="titan",
        task_id="t-eod-1",
        post_note=True,
    )

    assert transcript.status == "COMPLETE"
    assert [op.seat_id for op in transcript.opinions] == ["alpha", "beta"]

    import brain.coordination as coord_mod
    import brain.debate_loop as dl_mod
    import brain.deliberation as delib_mod

    assert len(dl_mod.CALLS) == 1
    assert dl_mod.CALLS[0][3] == {"alpha": "reviewer", "beta": "planner"}
    assert ("titan", "t-eod-1") in delib_mod.ROOMS
    assert len(delib_mod.MESSAGES) == 2
    assert delib_mod.MESSAGES[0]["msg_type"] == "OBJECTION"
    assert delib_mod.MESSAGES[1]["msg_type"] == "PROPOSAL"
    assert len(coord_mod.POSTS) == 1
    assert coord_mod.POSTS[0]["topic"] == "titan-eod-debate"
    assert coord_mod.POSTS[0]["workspace"] == "titan"

    # Best-effort recording failure must warn without crashing transcript return.
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("disk full")

    coord_mod.post = _boom
    delib_mod.post_message = _boom
    with caplog.at_level(logging.WARNING, logger="titan.research.second_brain_debate"):
        resilient = run_second_brain_eod_debate(
            _sample_packet(),
            _sample_grades(),
            vault_path=vault,
            rounds=1,
            workspace="titan",
            task_id="t-eod-1",
            post_note=True,
        )
    assert resilient.status == "COMPLETE"
    assert any("disk full" in rec.message for rec in caplog.records)
