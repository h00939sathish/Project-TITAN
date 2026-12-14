"""Advisory multi-model EOD deliberation runner with strict seat-presence honesty."""

from __future__ import annotations

import copy
import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from titan.operations._metrics_integration import eod_debate_runs
from titan.operations.alpaca_eod_facts import EodFactPacket

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SeatOpinion:
    """Structured advisory review produced by a single model seat."""

    seat_id: str
    verdict: str
    critique: str
    next_hypothesis_idea: str


class ModelSeat(Protocol):
    """Protocol implemented by each advisory seat participating in EOD debate."""

    seat_id: str

    def review(
        self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]
    ) -> SeatOpinion:
        """Review the EOD fact packet and prior seat opinions."""
        ...


@dataclass(frozen=True)
class DebateTranscript:
    """Immutable record of an EOD advisory debate, including any missing seats."""

    trading_date: str
    status: str  # COMPLETE | INCOMPLETE
    missing_seats: tuple[str, ...]
    opinions: tuple[SeatOpinion, ...]
    synthesis: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the transcript into JSON-compatible primitives."""
        return {
            "trading_date": self.trading_date,
            "status": self.status,
            "missing_seats": list(self.missing_seats),
            "opinions": [asdict(o) for o in self.opinions],
            "synthesis": self.synthesis,
        }


class MultiModelDebateRunner:
    """Runs sequential cross-critique across configured seats; never fabricates missing seats."""

    def __init__(self, seats: Sequence[ModelSeat]) -> None:
        if not seats:
            raise ValueError("MultiModelDebateRunner requires at least one configured seat")
        seen_ids: set[str] = set()
        for seat in seats:
            raw_id = getattr(seat, "seat_id", None)
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError("Every debate seat must have a non-blank seat_id")
            norm_id = raw_id.strip()
            if norm_id in seen_ids:
                raise ValueError(f"Duplicate debate seat_id: {raw_id!r}")
            seen_ids.add(norm_id)
        self.seats = tuple(seats)

    def run(self, packet: EodFactPacket) -> DebateTranscript:
        """Execute sequential seat reviews and record any failed or invalid seats honestly."""
        base_packet_dict = packet.to_dict()
        opinions: list[SeatOpinion] = []
        missing: list[str] = []

        for seat in self.seats:
            try:
                opinion = seat.review(copy.deepcopy(base_packet_dict), list(opinions))
                if not isinstance(opinion, SeatOpinion):
                    raise TypeError(
                        f"Seat {seat.seat_id!r} returned {type(opinion).__name__}, "
                        "expected SeatOpinion"
                    )
                if opinion.seat_id != seat.seat_id:
                    raise ValueError(
                        f"Seat {seat.seat_id!r} returned mismatched seat_id "
                        f"{opinion.seat_id!r}"
                    )
                if not isinstance(opinion.verdict, str) or not opinion.verdict.strip():
                    raise ValueError(f"Seat {seat.seat_id!r} returned blank verdict")
                if not isinstance(opinion.critique, str) or not opinion.critique.strip():
                    raise ValueError(f"Seat {seat.seat_id!r} returned blank critique")
                opinions.append(opinion)
            except Exception as exc:
                logger.warning("Debate seat %s failed: %s", seat.seat_id, exc)
                missing.append(seat.seat_id)

        status = "COMPLETE" if not missing else "INCOMPLETE"
        if not opinions:
            synthesis = "No model seats responded; advisory debate unavailable."
        else:
            verdict_summary = ", ".join(f"{o.seat_id}={o.verdict}" for o in opinions)
            missing_note = f" | missing={','.join(missing)}" if missing else ""
            synthesis = f"Advisory panel ({status}): {verdict_summary}{missing_note}"

        eod_debate_runs.inc(tags={"status": status})
        return DebateTranscript(
            trading_date=packet.trading_date,
            status=status,
            missing_seats=tuple(missing),
            opinions=tuple(opinions),
            synthesis=synthesis,
        )
