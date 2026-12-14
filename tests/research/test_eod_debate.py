"""Tests for the fail-honest multi-model EOD debate runner and CLI."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.run_eod_debate import (
    build_configured_seats,
    grade_strategies_from_file,
    main,
    write_eod_report,
)
from titan.operations._metrics_integration import eod_debate_runs, get_registry
from titan.operations.alpaca_eod_facts import (
    EodFactPacket,
    FillSummary,
    collect_alpaca_eod_facts,
)
from titan.research.eod_debate import (
    DebateTranscript,
    MultiModelDebateRunner,
    SeatOpinion,
)
from titan.research.strategy_grader import StrategyGrade
from titan.strategies.shadow import ShadowDeployer, ShadowTrade


class _WorkingSeat:
    def __init__(self, seat_id: str, verdict: str) -> None:
        self.seat_id = seat_id
        self._verdict = verdict
        self.saw_prior_count = 0
        self.saw_prior_seat_ids: list[str] = []

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        self.saw_prior_count = len(prior_opinions)
        self.saw_prior_seat_ids = [op.seat_id for op in prior_opinions]
        return SeatOpinion(
            seat_id=self.seat_id,
            verdict=self._verdict,
            critique=f"{self.seat_id} reviewed {len(packet_dict['fills'])} fills",
            next_hypothesis_idea="CM-002 CPI surprise spread",
        )


class _MutatingSeat:
    def __init__(self, seat_id: str) -> None:
        self.seat_id = seat_id

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        packet_dict["account_equity"] = -999999.0
        packet_dict["fills"].append({"symbol": "FAKE"})
        prior_opinions.clear()
        return SeatOpinion(
            seat_id=self.seat_id,
            verdict="KEEP",
            critique="mutated local inputs",
            next_hypothesis_idea="none",
        )


class _InspectingSeat:
    def __init__(self, seat_id: str) -> None:
        self.seat_id = seat_id
        self.seen_packet: dict[str, Any] | None = None
        self.seen_prior: list[SeatOpinion] = []

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        self.seen_packet = packet_dict
        self.seen_prior = prior_opinions
        return SeatOpinion(
            seat_id=self.seat_id,
            verdict="WATCH",
            critique="verified clean inputs",
            next_hypothesis_idea="none",
        )


class _OfflineSeat:
    def __init__(self, seat_id: str) -> None:
        self.seat_id = seat_id

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        raise RuntimeError("API key unavailable")


class _InvalidReturnSeat:
    def __init__(self, seat_id: str, bad_value: Any) -> None:
        self.seat_id = seat_id
        self._bad_value = bad_value

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> Any:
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

    before_runs = eod_debate_runs.value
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
    assert eod_debate_runs.value == before_runs + 1.0
    assert any(
        mv.name == "eod_debate.runs" and mv.tags == {"status": "COMPLETE"}
        for mv in get_registry().snapshot_metrics()
    )


def test_missing_seat_marks_transcript_incomplete_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = MultiModelDebateRunner(
        [
            _WorkingSeat("claude", "KEEP"),
            _OfflineSeat("codex"),
            _WorkingSeat("gemini", "WATCH"),
        ]
    )

    before_runs = eod_debate_runs.value
    with caplog.at_level(logging.WARNING, logger="titan.research.eod_debate"):
        transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex",)
    assert [o.seat_id for o in transcript.opinions] == ["claude", "gemini"]
    assert "missing=codex" in transcript.synthesis
    assert eod_debate_runs.value == before_runs + 1.0
    assert any("Debate seat codex failed" in rec.message for rec in caplog.records)
    assert any(
        mv.name == "eod_debate.runs" and mv.tags == {"status": "INCOMPLETE"}
        for mv in get_registry().snapshot_metrics()
    )


def test_empty_duplicate_or_blank_seats_raise_value_error() -> None:
    with pytest.raises(ValueError, match="at least one configured seat"):
        MultiModelDebateRunner([])

    with pytest.raises(ValueError, match="non-blank"):
        MultiModelDebateRunner([_WorkingSeat("   ", "KEEP")])

    with pytest.raises(ValueError, match="Duplicate"):
        MultiModelDebateRunner(
            [_WorkingSeat("claude", "KEEP"), _WorkingSeat("claude", "WATCH")]
        )


def test_all_seats_failing_marks_incomplete_with_no_opinions() -> None:
    runner = MultiModelDebateRunner([_OfflineSeat("claude"), _OfflineSeat("codex")])

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("claude", "codex")
    assert transcript.opinions == ()
    assert transcript.synthesis == "No model seats responded; advisory debate unavailable."


def test_invalid_return_mismatched_seat_id_or_blank_fields_treated_as_missing() -> None:
    trailing = _WorkingSeat("gemini", "KEEP")
    runner = MultiModelDebateRunner(
        [
            _WorkingSeat("claude", "KEEP"),
            _InvalidReturnSeat("codex", {"seat_id": "codex", "verdict": "KEEP"}),
            _InvalidReturnSeat("grok", None),
            _InvalidReturnSeat(
                "hermes",
                SeatOpinion("claude", "KEEP", "spoofed seat", "idea"),
            ),
            _InvalidReturnSeat(
                "llama",
                SeatOpinion("llama", "   ", "non-empty critique", "idea"),
            ),
            _InvalidReturnSeat(
                "qwen",
                SeatOpinion("qwen", "KEEP", "   ", "idea"),
            ),
            trailing,
        ]
    )

    transcript = runner.run(_sample_packet())

    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("codex", "grok", "hermes", "llama", "qwen")
    assert [o.seat_id for o in transcript.opinions] == ["claude", "gemini"]
    assert trailing.saw_prior_seat_ids == ["claude"]


def test_seat_mutation_is_isolated_across_seats() -> None:
    s1 = _MutatingSeat("claude")
    s2 = _InspectingSeat("codex")
    pkt = _sample_packet()

    transcript = MultiModelDebateRunner([s1, s2]).run(pkt)

    assert transcript.status == "COMPLETE"
    assert s2.seen_packet is not None
    assert s2.seen_packet["account_equity"] == 100500.0
    assert len(s2.seen_packet["fills"]) == 1
    assert [op.seat_id for op in s2.seen_prior] == ["claude"]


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


def test_write_eod_report_writes_markdown_json_empty_markers_and_validates(
    tmp_path: Path,
) -> None:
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

    # Empty grades and empty opinions render explicit "- (none)" placeholders.
    empty_transcript = MultiModelDebateRunner([_OfflineSeat("claude")]).run(pkt)
    empty_dir = tmp_path / "empty"
    empty_md, _ = write_eod_report(empty_dir, pkt, empty_transcript, [])
    empty_text = empty_md.read_text(encoding="utf-8")
    assert empty_text.count("- (none)") == 2

    # Path traversal / invalid date raises ValueError.
    bad_date_pkt = EodFactPacket(
        trading_date="../escape",
        account_equity=100.0,
        cash=100.0,
        buying_power=100.0,
        day_pnl_usd=0.0,
        fills=(),
        open_positions=(),
        shadow_by_strategy={},
    )
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        write_eod_report(tmp_path, bad_date_pkt, transcript, [])

    # allow_nan=False rejects NaN values in report JSON.
    nan_pkt = EodFactPacket(
        trading_date="2026-12-01",
        account_equity=float("nan"),
        cash=100.0,
        buying_power=100.0,
        day_pnl_usd=0.0,
        fills=(),
        open_positions=(),
        shadow_by_strategy={},
    )
    with pytest.raises(ValueError):
        write_eod_report(tmp_path, nan_pkt, transcript, [])


def test_grade_strategies_from_file_grades_and_validates_schema(tmp_path: Path) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(
            [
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
            ]
        ),
        encoding="utf-8",
    )

    grades = grade_strategies_from_file(metrics_path)

    assert [g.strategy_id for g in grades] == ["CM-001", "CM-002"]
    assert [g.grade for g in grades] == ["PROMOTE_CANDIDATE", "WATCH"]

    not_list = tmp_path / "not_list.json"
    not_list.write_text(json.dumps({"strategy_id": "CM-001"}), encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON list"):
        grade_strategies_from_file(not_list)

    not_dict = tmp_path / "not_dict.json"
    not_dict.write_text(json.dumps(["bad"]), encoding="utf-8")
    with pytest.raises(ValueError, match="Expected dict"):
        grade_strategies_from_file(not_dict)

    missing_key = tmp_path / "missing_key.json"
    missing_key.write_text(json.dumps([{"strategy_id": "CM-001"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="missing keys"):
        grade_strategies_from_file(missing_key)

    extra_key = tmp_path / "extra_key.json"
    extra_key.write_text(
        json.dumps(
            [
                {
                    "strategy_id": "CM-001",
                    "days_observed": 10,
                    "trade_count": 10,
                    "net_sharpe": 1.0,
                    "max_drawdown": 0.02,
                    "avg_slippage_bps": 1.0,
                    "unexpected": 123,
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unexpected keys"):
        grade_strategies_from_file(extra_key)


def test_build_configured_seats_reads_env_and_runs_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TITAN_DEBATE_SEATS", raising=False)
    default_seats = build_configured_seats()
    assert [s.seat_id for s in default_seats] == ["claude", "codex", "gemini", "hermes"]

    monkeypatch.setenv("TITAN_DEBATE_SEATS", " alpha , , beta ")
    custom_seats = build_configured_seats()
    assert [s.seat_id for s in custom_seats] == ["alpha", "beta"]

    transcript = MultiModelDebateRunner(custom_seats).run(_sample_packet())
    assert transcript.status == "INCOMPLETE"
    assert transcript.missing_seats == ("alpha", "beta")


def test_main_grades_metrics_json_and_sends_telegram_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(
            [
                {
                    "strategy_id": "CM-001",
                    "days_observed": 25,
                    "trade_count": 25,
                    "net_sharpe": 1.5,
                    "max_drawdown": 0.04,
                    "avg_slippage_bps": 1.2,
                }
            ]
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "reports"
    sent_messages: list[str] = []

    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP"), _OfflineSeat("codex")],
    )
    monkeypatch.setattr(
        "scripts.daily_telegram_report._send_telegram",
        lambda text: sent_messages.append(text) or True,
    )

    rc = main(
        [
            "2026-12-01",
            "--out-dir",
            str(out_dir),
            "--backend",
            "unavailable",
            "--metrics-json",
            str(metrics_path),
            "--send-telegram",
        ]
    )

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

    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP")],
    )
    monkeypatch.setattr(
        "scripts.daily_telegram_report._send_telegram",
        lambda text: sent_messages.append(text) or True,
    )

    rc = main(
        ["2026-12-01", "--out-dir", str(out_dir), "--backend", "unavailable"]
    )

    assert rc == 0
    assert sent_messages == []
    payload = json.loads((out_dir / "2026-12-01.json").read_text(encoding="utf-8"))
    assert payload["grades"] == []


def test_main_fails_fast_when_alpaca_credentials_missing_or_blank(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client_calls = 0

    def _fail_if_called(*a: Any, **kw: Any) -> object:
        nonlocal client_calls
        client_calls += 1
        return object()

    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    monkeypatch.setattr("alpaca.trading.client.TradingClient", _fail_if_called)
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)

    rc_missing = main(["2026-12-01", "--out-dir", str(tmp_path)])
    assert rc_missing == 1
    assert client_calls == 0
    assert "APCA_API_KEY_ID" in capsys.readouterr().err

    monkeypatch.setenv("APCA_API_KEY_ID", "   ")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")
    rc_blank = main(["2026-12-01", "--out-dir", str(tmp_path)])
    assert rc_blank == 1
    assert client_calls == 0
    assert "APCA_API_KEY_ID" in capsys.readouterr().err


def test_main_returns_nonzero_when_telegram_send_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP")],
    )
    monkeypatch.setattr("scripts.daily_telegram_report._send_telegram", lambda text: False)

    rc = main(
        [
            "2026-12-01",
            "--out-dir",
            str(tmp_path),
            "--backend",
            "unavailable",
            "--send-telegram",
        ]
    )

    assert rc == 1
    assert "Telegram" in capsys.readouterr().err


def test_end_to_end_pipeline_integration(tmp_path: Path) -> None:
    fake_client = SimpleNamespace(
        get_account=lambda: SimpleNamespace(
            equity="101250.00",
            last_equity="100000.00",
            cash="50000.00",
            buying_power="100000.00",
        ),
        get_all_positions=lambda: [
            SimpleNamespace(
                symbol="SPY",
                side=SimpleNamespace(value="long"),
                qty="10",
                unrealized_pl="1250.00",
            )
        ],
        get_orders=lambda filter=None: [
            SimpleNamespace(
                id="ord-e2e-1",
                symbol="SPY",
                asset_class="us_equity",
                side=SimpleNamespace(value="buy"),
                filled_qty="10",
                filled_avg_price="500.00",
                filled_at="2026-12-01T15:00:00Z",
            )
        ],
    )
    shadow = ShadowDeployer()
    shadow.record(
        ShadowTrade(
            "CM-001",
            "TLT",
            "BUY",
            "15",
            95.0,
            "2026-12-01T15:10:00Z",
            would_have_pnl=85.0,
        )
    )
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(
            [
                {
                    "strategy_id": "CM-001",
                    "days_observed": 22,
                    "trade_count": 24,
                    "net_sharpe": 1.35,
                    "max_drawdown": 0.04,
                    "avg_slippage_bps": 1.4,
                },
                {
                    "strategy_id": "CM-002",
                    "days_observed": 22,
                    "trade_count": 24,
                    "net_sharpe": 1.35,
                    "max_drawdown": 0.04,
                    "avg_slippage_bps": 3.5,
                },
            ]
        ),
        encoding="utf-8",
    )

    packet = collect_alpaca_eod_facts(
        "2026-12-01", client=fake_client, shadow_deployer=shadow
    )
    transcript = MultiModelDebateRunner(
        [_WorkingSeat("claude", "KEEP"), _OfflineSeat("codex")]
    ).run(packet)
    grades = grade_strategies_from_file(metrics_path)
    md_path, json_path = write_eod_report(tmp_path / "out", packet, transcript, grades)

    assert md_path.exists()
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["facts"]["day_pnl_usd"] == 1250.0
    assert len(data["facts"]["fills"]) == 1
    assert "CM-001" in data["facts"]["shadow_by_strategy"]
    assert data["debate"]["status"] == "INCOMPLETE"
    assert [g["grade"] for g in data["grades"]] == ["PROMOTE_CANDIDATE", "WATCH"]



def test_main_defaults_to_second_brain_backend_with_real_seats_when_env_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(
        json.dumps(
            [
                {
                    "strategy_id": "CM-001",
                    "days_observed": 22,
                    "trade_count": 24,
                    "net_sharpe": 1.4,
                    "max_drawdown": 0.04,
                    "avg_slippage_bps": 1.2,
                }
            ]
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "reports"
    calls: list[dict[str, Any]] = []

    def _fake_sb_debate(
        packet: EodFactPacket,
        grades: list[StrategyGrade],
        **kwargs: Any,
    ) -> DebateTranscript:
        calls.append({"packet": packet, "grades": list(grades), **kwargs})
        return DebateTranscript(
            trading_date=packet.trading_date,
            status="COMPLETE",
            missing_seats=(),
            opinions=(
                SeatOpinion("claude", "KEEP", "solid fills", "CM-002"),
            ),
            synthesis="Advisory panel (COMPLETE): claude=KEEP",
        )

    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.delenv("TITAN_DEBATE_SEATS", raising=False)
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.run_second_brain_eod_debate",
        _fake_sb_debate,
    )

    rc = main(
        [
            "2026-12-01",
            "--out-dir",
            str(out_dir),
            "--metrics-json",
            str(metrics_path),
        ]
    )

    assert rc == 0
    assert len(calls) == 1
    assert calls[0]["seat_names"] is None
    assert calls[0]["vault_path"] is None
    assert calls[0]["rounds"] == 1
    assert calls[0]["workspace"] == "titan"
    assert calls[0]["task_id"] == ""
    assert calls[0]["post_note"] is True
    assert [g.strategy_id for g in calls[0]["grades"]] == ["CM-001"]

    # Whitespace-only TITAN_DEBATE_SEATS also falls back to None (all REAL_SEATS).
    monkeypatch.setenv("TITAN_DEBATE_SEATS", " ,  ")
    rc_blank = main(["2026-12-01", "--out-dir", str(out_dir)])
    assert rc_blank == 0
    assert calls[1]["seat_names"] is None


def test_main_second_brain_backend_forwards_cli_flags_and_env_seats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "reports"
    vault_dir = tmp_path / "custom_vault"
    calls: list[dict[str, Any]] = []

    def _fake_sb_debate(
        packet: EodFactPacket,
        grades: list[StrategyGrade],
        **kwargs: Any,
    ) -> DebateTranscript:
        calls.append({"packet": packet, "grades": list(grades), **kwargs})
        return DebateTranscript(
            trading_date=packet.trading_date,
            status="COMPLETE",
            missing_seats=(),
            opinions=(
                SeatOpinion("claude", "WATCH", "check slippage", "(none stated)"),
                SeatOpinion("codex", "KEEP", "within bounds", "CM-003"),
            ),
            synthesis="Advisory panel (COMPLETE): claude=WATCH, codex=KEEP",
        )

    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setenv("TITAN_DEBATE_SEATS", "claude, codex")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.run_second_brain_eod_debate",
        _fake_sb_debate,
    )

    rc = main(
        [
            "2026-12-01",
            "--out-dir",
            str(out_dir),
            "--backend",
            "second-brain",
            "--vault",
            str(vault_dir),
            "--rounds",
            "2",
            "--workspace",
            "custom-ws",
            "--brain-task-id",
            "t-20261201-abc123",
            "--no-brain-post",
        ]
    )

    assert rc == 0
    assert len(calls) == 1
    assert list(calls[0]["seat_names"]) == ["claude", "codex"]
    assert str(calls[0]["vault_path"]) == str(vault_dir)
    assert calls[0]["rounds"] == 2
    assert calls[0]["workspace"] == "custom-ws"
    assert calls[0]["task_id"] == "t-20261201-abc123"
    assert calls[0]["post_note"] is False


def test_main_unavailable_backend_does_not_call_second_brain_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sb_calls = 0

    def _fail_sb(*args: Any, **kwargs: Any) -> DebateTranscript:
        nonlocal sb_calls
        sb_calls += 1
        raise AssertionError("second-brain runner should not be called")

    monkeypatch.setenv("APCA_API_KEY_ID", "paper-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "paper-secret")
    monkeypatch.setattr("alpaca.trading.client.TradingClient", lambda *a, **kw: object())
    monkeypatch.setattr(
        "scripts.run_eod_debate.collect_alpaca_eod_facts",
        lambda day, client: _sample_packet(),
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.run_second_brain_eod_debate",
        _fail_sb,
    )
    monkeypatch.setattr(
        "scripts.run_eod_debate.build_configured_seats",
        lambda: [_WorkingSeat("claude", "KEEP")],
    )

    rc = main(
        ["2026-12-01", "--out-dir", str(tmp_path), "--backend", "unavailable"]
    )

    assert rc == 0
    assert sb_calls == 0
