"""Bridge Project TITAN's EOD debate pipeline to Second Brain's debate room."""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from titan.operations._metrics_integration import eod_debate_runs
from titan.operations.alpaca_eod_facts import EodFactPacket, FillSummary
from titan.research.eod_debate import DebateTranscript, SeatOpinion
from titan.research.strategy_grader import StrategyGrade
from titan.research.trial_ledger import EXCLUDED_FAMILIES, EXCLUDED_HYPOTHESIS_IDS

logger = logging.getLogger(__name__)

DEFAULT_SECOND_BRAIN_VAULT = Path(r"D:\projects\second-brain")

_DEFAULT_SEAT_ROLES: dict[str, str] = {
    "agy": "reviewer",
    "gemini": "reviewer",
    "codex": "planner",
    "opencode": "builder",
    "claude": "builder",
    "crush": "builder",
    "freebuff": "builder",
    "hermes": "orchestrator",
}

_KNOWN_VERDICTS = ("PROMOTE_CANDIDATE", "KEEP", "WATCH", "RETIRE", "ADVISORY")
_VERDICT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?verdict(?:\*\*)?\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_NEXT_HYPOTHESIS_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?next_hypothesis(?:\*\*)?\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def resolve_second_brain_vault(vault_path: Path | str | None = None) -> Path:
    """Resolve the Second Brain vault path from arg, SECOND_BRAIN_VAULT env, or default."""
    if vault_path is not None and str(vault_path).strip():
        return Path(vault_path).expanduser()
    env_vault = os.environ.get("SECOND_BRAIN_VAULT", "").strip()
    if env_vault:
        return Path(env_vault).expanduser()
    return DEFAULT_SECOND_BRAIN_VAULT


def _format_fill_line(fill: FillSummary) -> str:
    return (
        f"- {fill.symbol}: side={fill.side}, qty={fill.qty:g}, "
        f"avg_price=${fill.avg_price:,.4f}, "
        f"modeled_friction_usd=${fill.modeled_friction_usd:.4f}"
    )


def _format_position_line(pos: dict[str, Any]) -> str:
    if "symbol" not in pos:
        return f"- {json.dumps(pos, sort_keys=True)}"
    upl = pos.get("unrealized_pl")
    if isinstance(upl, (int, float)) and not isinstance(upl, bool) and math.isfinite(upl):
        upl_str = f"${float(upl):+,.2f}"
    else:
        upl_str = str(upl)
    return (
        f"- {pos.get('symbol', '?')}: side={pos.get('side', '?')}, "
        f"qty={pos.get('qty', '?')}, unrealized_pl={upl_str}"
    )


def _format_shadow_lines(shadow_by_strategy: dict[str, list[dict[str, Any]]]) -> list[str]:
    if not shadow_by_strategy:
        return ["- (none)"]
    lines: list[str] = []
    for strategy_id, trades in sorted(shadow_by_strategy.items()):
        if not trades:
            lines.append(f"- {strategy_id}: (none)")
            continue
        pnls = [
            float(t["would_have_pnl"])
            for t in trades
            if isinstance(t.get("would_have_pnl"), (int, float))
            and not isinstance(t.get("would_have_pnl"), bool)
            and math.isfinite(float(t["would_have_pnl"]))
        ]
        net_pnl = sum(pnls)
        preview = [
            f"{t.get('side', '?')} {t.get('qty', '?')} "
            f"{t.get('symbol', '?')}@{t.get('fill_price', '?')}"
            for t in trades[:6]
        ]
        if len(trades) > 6:
            preview.append(f"+{len(trades) - 6} more")
        lines.append(
            f"- {strategy_id}: {len(trades)} trade(s), "
            f"would_have_pnl=${net_pnl:+,.2f} [{'; '.join(preview)}]"
        )
    return lines


def format_eod_debate_question(
    packet: EodFactPacket,
    grades: Sequence[StrategyGrade] = (),
) -> str:
    """Build a concise read-only EOD briefing prompt for Second Brain debate seats."""
    excluded_ids = ", ".join(sorted(EXCLUDED_HYPOTHESIS_IDS))
    excluded_fams = ", ".join(sorted(EXCLUDED_FAMILIES))
    lines = [
        f"Project TITAN EOD Advisory Review - {packet.trading_date}",
        (
            "Authority: READ-ONLY ADVISORY-ONLY (zero broker order-submission, "
            "capital-routing, risk-override, or promotion-certificate authority)."
        ),
        (
            f"Closed OHLCV exclusions (do NOT revisit or sweep): {excluded_ids}; "
            f"families: {excluded_fams}."
        ),
        "",
        (
            f"Account: equity=${packet.account_equity:,.2f}, "
            f"day_pnl=${packet.day_pnl_usd:+,.2f}, "
            f"cash=${packet.cash:,.2f}, buying_power=${packet.buying_power:,.2f}"
        ),
        "",
        "Fills:",
        *(
            [_format_fill_line(fill) for fill in packet.fills]
            if packet.fills
            else ["- (none)"]
        ),
        "",
        "Open Positions:",
        *(
            [_format_position_line(pos) for pos in packet.open_positions]
            if packet.open_positions
            else ["- (none)"]
        ),
        "",
        "Shadow Trades:",
        *_format_shadow_lines(packet.shadow_by_strategy),
        "",
        "Deterministic Strategy Grades:",
        *(
            [
                f"- {g.strategy_id}: {g.grade} ({'; '.join(g.reasons)})"
                for g in grades
            ]
            if grades
            else ["- (none)"]
        ),
        "",
        (
            "Task: Evaluate the day's buys, sells, open exposure, friction, and "
            "strategy performance. Respond using these exact labels:"
        ),
        "VERDICT: <KEEP|WATCH|RETIRE|PROMOTE_CANDIDATE|ADVISORY>",
        "CRITIQUE: <concise evidence-based critique>",
        "NEXT_HYPOTHESIS: <new preregistered hypothesis idea respecting exclusions, or (none)>",
    ]
    return "\n".join(lines)


def _validate_rounds(rounds: int) -> None:
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise ValueError(f"rounds must be an integer >= 1, got {rounds!r}")


def _validate_seat_names(seat_names: Sequence[str] | None) -> list[str] | None:
    if seat_names is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_name in seat_names:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("seat_names must contain only non-blank strings")
        name = raw_name.strip()
        if name in seen:
            raise ValueError(f"Duplicate seat name in seat_names: {name!r}")
        seen.add(name)
        normalized.append(name)
    if not normalized:
        raise ValueError("seat_names must not be empty when provided")
    return normalized


@contextlib.contextmanager
def _scoped_vault_env(vault: Path) -> Iterator[None]:
    prev = os.environ.get("SECOND_BRAIN_VAULT")
    os.environ["SECOND_BRAIN_VAULT"] = str(vault.resolve())
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("SECOND_BRAIN_VAULT", None)
        else:
            os.environ["SECOND_BRAIN_VAULT"] = prev


def _load_brain_module(vault: Path, submodule: str) -> Any:
    resolved = vault.resolve()
    init_file = resolved / "brain" / "__init__.py"
    target_file = resolved / "brain" / f"{submodule}.py"
    if not init_file.is_file() or not target_file.is_file():
        raise FileNotFoundError(
            f"Second Brain module brain.{submodule} not found at {resolved}"
        )

    loaded_brain = sys.modules.get("brain")
    if loaded_brain is not None:
        brain_file = getattr(loaded_brain, "__file__", None)
        if brain_file is not None and Path(brain_file).resolve().parent.parent != resolved:
            for key in [
                k for k in sys.modules if k == "brain" or k.startswith("brain.")
            ]:
                del sys.modules[key]

    vault_str = str(resolved)
    inserted = False
    if not sys.path or sys.path[0] != vault_str:
        sys.path.insert(0, vault_str)
        inserted = True
    try:
        return importlib.import_module(f"brain.{submodule}")
    finally:
        if inserted and sys.path and sys.path[0] == vault_str:
            sys.path.pop(0)


def _clean_field(raw: str) -> str:
    return raw.strip().strip("*`").strip()


def _parse_verdict(outputs: Sequence[str]) -> str:
    parsed = ""
    for text in outputs:
        for match in _VERDICT_RE.finditer(text):
            candidate = _clean_field(match.group(1))
            if not candidate:
                continue
            upper = candidate.upper()
            matched_known = next(
                (
                    token
                    for token in _KNOWN_VERDICTS
                    if re.match(rf"^{token}(?:\b|[^A-Z0-9_])", upper)
                ),
                None,
            )
            if matched_known is not None:
                parsed = matched_known
            elif re.fullmatch(r"[A-Za-z_]+", candidate):
                parsed = upper
            else:
                parsed = candidate
    return parsed or "ADVISORY"


def _parse_next_hypothesis(outputs: Sequence[str]) -> str:
    parsed = ""
    for text in outputs:
        for match in _NEXT_HYPOTHESIS_RE.finditer(text):
            candidate = _clean_field(match.group(1))
            if candidate:
                parsed = candidate
    return parsed or "(none stated)"


def _deliberation_message_meta(role: str) -> tuple[str, str]:
    if role == "reviewer":
        return "OBJECTION", "medium"
    if role in ("planner", "builder"):
        return "PROPOSAL", "medium"
    return "ACKNOWLEDGEMENT", "low"


def _format_coordination_summary(
    packet: EodFactPacket,
    grades: Sequence[StrategyGrade],
    transcript: DebateTranscript,
) -> str:
    lines = [
        f"TITAN EOD Debate ({packet.trading_date}) - status={transcript.status}",
        (
            f"Account: eq=${packet.account_equity:,.2f}, "
            f"day_pnl=${packet.day_pnl_usd:+,.2f}, fills={len(packet.fills)}"
        ),
        f"Synthesis: {transcript.synthesis}",
    ]
    if grades:
        grade_text = ", ".join(f"{g.strategy_id}={g.grade}" for g in grades)
        lines.append(f"Grades: {grade_text}")
    for opinion in transcript.opinions:
        lines.append(
            f"- {opinion.seat_id} ({opinion.verdict}): "
            f"next={opinion.next_hypothesis_idea}"
        )
    return "\n".join(lines)


def _record_to_second_brain(
    vault: Path,
    packet: EodFactPacket,
    grades: Sequence[StrategyGrade],
    transcript: DebateTranscript,
    result: dict[str, Any],
    roles: dict[str, str],
    workspace: str,
    task_id: str,
    post_note: bool,
) -> None:
    clean_task_id = task_id.strip()
    with _scoped_vault_env(vault):
        if clean_task_id:
            try:
                deliberation = _load_brain_module(vault, "deliberation")
                participants = [op.seat_id for op in transcript.opinions] or list(
                    roles.keys()
                )
                if not deliberation.has_room(clean_task_id, workspace=workspace):
                    deliberation.open_room(
                        clean_task_id,
                        workspace=workspace,
                        mode="council",
                        participants=participants,
                    )
                for entry in result.get("rounds") or []:
                    agent = str(entry.get("agent") or "").strip()
                    output = str(entry.get("output") or "").strip()
                    if not agent or not output:
                        continue
                    role = str(entry.get("role") or roles.get(agent, "")).strip()
                    msg_type, severity = _deliberation_message_meta(role)
                    rnd = entry.get("round", 1)
                    body = (
                        f"[EOD {packet.trading_date} rnd {rnd} / {role or 'seat'}]\n"
                        f"{output}"
                    )
                    deliberation.post_message(
                        clean_task_id,
                        sender=agent,
                        msg_type=msg_type,
                        body=body,
                        severity=severity,
                        workspace=workspace,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to record EOD debate turns to Second Brain room %s: %s",
                    clean_task_id,
                    exc,
                )

        if post_note:
            try:
                coordination = _load_brain_module(vault, "coordination")
                summary_text = _format_coordination_summary(packet, grades, transcript)
                coordination.post(
                    summary_text,
                    workspace=workspace,
                    project=workspace,
                    tags=f"eod-debate,{packet.trading_date},{transcript.status.lower()}",
                    agent="titan-eod",
                    topic="titan-eod-debate",
                )
            except Exception as exc:
                logger.warning(
                    "Failed to post EOD debate summary note to Second Brain: %s",
                    exc,
                )


def _map_result_to_transcript(
    trading_date: str,
    roles: dict[str, str],
    result: dict[str, Any],
) -> DebateTranscript:
    seat_by_agent: dict[str, dict[str, Any]] = {}
    for entry in result.get("seats") or []:
        if isinstance(entry, dict):
            seat_dict = entry
        elif hasattr(entry, "agent"):
            seat_dict = vars(entry)
        else:
            continue
        agent = str(seat_dict.get("agent") or "").strip()
        if agent:
            seat_by_agent[agent] = seat_dict

    turns_by_agent: dict[str, list[tuple[Any, str, str]]] = {}
    for turn in result.get("rounds") or []:
        if not isinstance(turn, dict):
            continue
        agent = str(turn.get("agent") or "").strip()
        output = str(turn.get("output") or "").strip()
        if not agent or not output:
            continue
        role = str(turn.get("role") or roles.get(agent, "seat")).strip() or "seat"
        turns_by_agent.setdefault(agent, []).append((turn.get("round", 1), role, output))

    opinions: list[SeatOpinion] = []
    missing_seats: list[str] = []

    for agent in roles:
        seat_info = seat_by_agent.get(agent)
        if seat_info is None:
            logger.warning(
                "Second Brain debate seat %s absent from result (probe_note=%s)",
                agent,
                "absent from seats",
            )
            missing_seats.append(agent)
            continue

        probe_note = str(seat_info.get("probe_note") or "").strip()
        if not bool(seat_info.get("healthy", False)):
            logger.warning(
                "Second Brain debate seat %s unhealthy (probe_note=%s)",
                agent,
                probe_note or "unhealthy",
            )
            missing_seats.append(agent)
            continue

        if bool(seat_info.get("busy", False)):
            logger.warning(
                "Second Brain debate seat %s busy (probe_note=%s)",
                agent,
                probe_note or "busy",
            )
            missing_seats.append(agent)
            continue

        turns = turns_by_agent.get(agent)
        if not turns:
            logger.warning(
                "Second Brain debate seat %s produced no output (probe_note=%s)",
                agent,
                probe_note or "empty output",
            )
            missing_seats.append(agent)
            continue

        outputs = [out for _, _, out in turns]
        critique = (
            outputs[0]
            if len(turns) == 1
            else "\n".join(f"[rnd {rnd} / {role}] {out}" for rnd, role, out in turns)
        )
        opinions.append(
            SeatOpinion(
                seat_id=agent,
                verdict=_parse_verdict(outputs),
                critique=critique,
                next_hypothesis_idea=_parse_next_hypothesis(outputs),
            )
        )

    status = "COMPLETE" if (not missing_seats and opinions) else "INCOMPLETE"
    if not opinions:
        synthesis = "No Second Brain seats responded; advisory debate unavailable."
    else:
        verdict_summary = ", ".join(f"{op.seat_id}={op.verdict}" for op in opinions)
        missing_note = f" | missing={','.join(missing_seats)}" if missing_seats else ""
        synthesis = f"Advisory panel ({status}): {verdict_summary}{missing_note}"

    return DebateTranscript(
        trading_date=trading_date,
        status=status,
        missing_seats=tuple(missing_seats),
        opinions=tuple(opinions),
        synthesis=synthesis,
    )


def _build_unavailable_transcript(
    trading_date: str,
    missing_seats: Sequence[str],
    reason: str,
) -> DebateTranscript:
    return DebateTranscript(
        trading_date=trading_date,
        status="INCOMPLETE",
        missing_seats=tuple(missing_seats),
        opinions=(),
        synthesis=f"Second Brain debate unavailable ({reason}); advisory debate incomplete.",
    )


def run_second_brain_eod_debate(
    packet: EodFactPacket,
    grades: Sequence[StrategyGrade] = (),
    *,
    vault_path: Path | str | None = None,
    seat_names: Sequence[str] | None = None,
    rounds: int = 1,
    workspace: str = "titan",
    task_id: str = "",
    post_note: bool = True,
    loop_fn: Callable[..., dict[str, Any]] | None = None,
    room_recorder: Callable[..., None] | None = None,
) -> DebateTranscript:
    """Run an EOD advisory debate via Second Brain's debate_loop with fail-honest mapping."""
    _validate_rounds(rounds)
    normalized_names = _validate_seat_names(seat_names)

    resolved_vault = resolve_second_brain_vault(vault_path)
    question = format_eod_debate_question(packet, grades)

    default_roles = dict(_DEFAULT_SEAT_ROLES)
    active_loop_fn = loop_fn

    if active_loop_fn is None:
        try:
            debate_loop_mod = _load_brain_module(resolved_vault, "debate_loop")
            real_seats = getattr(debate_loop_mod, "REAL_SEATS", None)
            if not isinstance(real_seats, dict) or not real_seats:
                raise ValueError("brain.debate_loop.REAL_SEATS is missing or empty")
            default_roles = {str(k): str(v) for k, v in real_seats.items()}
            active_loop_fn = debate_loop_mod.run_loop
        except Exception as exc:
            logger.warning(
                "Second Brain debate_loop unavailable at %s: %s",
                resolved_vault,
                exc,
            )
            missing = (
                tuple(normalized_names)
                if normalized_names is not None
                else tuple(default_roles.keys())
            )
            transcript = _build_unavailable_transcript(
                packet.trading_date, missing, str(exc)
            )
            if room_recorder is not None:
                room_recorder(
                    packet,
                    grades,
                    transcript,
                    {"question": question, "rounds": [], "seats": []},
                )
            elif (post_note or task_id.strip()) and (resolved_vault / "brain").is_dir():
                _record_to_second_brain(
                    resolved_vault,
                    packet,
                    grades,
                    transcript,
                    {"question": question, "rounds": [], "seats": []},
                    {name: default_roles.get(name, "reviewer") for name in missing},
                    workspace,
                    task_id,
                    post_note,
                )
            eod_debate_runs.inc(tags={"status": transcript.status})
            return transcript
    elif (resolved_vault / "brain" / "debate_loop.py").is_file():
        try:
            debate_loop_mod = _load_brain_module(resolved_vault, "debate_loop")
            real_seats = getattr(debate_loop_mod, "REAL_SEATS", None)
            if isinstance(real_seats, dict) and real_seats:
                default_roles = {str(k): str(v) for k, v in real_seats.items()}
        except Exception as exc:
            logger.warning(
                "Failed to read REAL_SEATS from %s; using defaults: %s",
                resolved_vault,
                exc,
            )

    roles = (
        {name: default_roles.get(name, "reviewer") for name in normalized_names}
        if normalized_names is not None
        else dict(default_roles)
    )

    try:
        with _scoped_vault_env(resolved_vault):
            result = active_loop_fn(
                question,
                rounds=rounds,
                workspace=workspace,
                roles=roles,
                verbose=False,
            )
        transcript = _map_result_to_transcript(packet.trading_date, roles, result)
    except Exception as exc:
        logger.warning("Second Brain debate loop execution failed: %s", exc)
        result = {"question": question, "rounds": [], "seats": []}
        transcript = _build_unavailable_transcript(
            packet.trading_date, tuple(roles.keys()), str(exc)
        )

    if room_recorder is not None:
        room_recorder(packet, grades, transcript, result)
    elif post_note or task_id.strip():
        _record_to_second_brain(
            resolved_vault,
            packet,
            grades,
            transcript,
            result,
            roles,
            workspace,
            task_id,
            post_note,
        )

    eod_debate_runs.inc(tags={"status": transcript.status})
    return transcript
