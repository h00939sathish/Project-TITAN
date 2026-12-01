"""Advisory multi-model EOD deliberation runner with strict seat-presence honesty."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from titan.operations.alpaca_eod_facts import EodFactPacket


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

    def review(self, packet_dict: dict[str, Any], prior_opinions: list[SeatOpinion]) -> SeatOpinion:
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
        self.seats = tuple(seats)

    def run(self, packet: EodFactPacket) -> DebateTranscript:
        """Execute sequential seat reviews and record any failed or invalid seats honestly."""
        packet_dict = packet.to_dict()
        opinions: list[SeatOpinion] = []
        missing: list[str] = []

        for seat in self.seats:
            try:
                # Pass a copy of prior opinions so a seat cannot mutate accumulated history.
                opinion = seat.review(packet_dict, list(opinions))
                if not isinstance(opinion, SeatOpinion):
                    raise TypeError(
                        f"Seat {seat.seat_id!r} returned {type(opinion).__name__}, expected SeatOpinion"
                    )
                opinions.append(opinion)
            except Exception:
                missing.append(seat.seat_id)

        status = "COMPLETE" if not missing else "INCOMPLETE"
        if not opinions:
            synthesis = "No model seats responded; advisory debate unavailable."
        else:
            verdict_summary = ", ".join(f"{o.seat_id}={o.verdict}" for o in opinions)
            missing_note = f" | missing={','.join(missing)}" if missing else ""
            synthesis = f"Advisory panel ({status}): {verdict_summary}{missing_note}"

        return DebateTranscript(
            trading_date=packet.trading_date,
            status=status,
            missing_seats=tuple(missing),
            opinions=tuple(opinions),
            synthesis=synthesis,
        )
