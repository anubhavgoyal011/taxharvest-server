"""Engine input model: the anonymous payload, already validated by the API layer.

Positions carry no names, ISINs, folios or PANs. Only an opaque id, a coarse
kind / venue, a price, an exit-load rule and FIFO-ordered lots.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum

UNIT_EPS = 1e-6


class Kind(str, Enum):
    STOCK = "STOCK"
    EQUITY_MF = "EQUITY_MF"
    ELSS = "ELSS"

    @property
    def is_mf(self) -> bool:
        return self is not Kind.STOCK


class Venue(str, Enum):
    ZERODHA_KITE = "ZERODHA_KITE"
    ZERODHA_COIN = "ZERODHA_COIN"
    MF_FOLIO = "MF_FOLIO"
    OTHER_BROKER = "OTHER_BROKER"


@dataclass(frozen=True)
class Lot:
    buy_date: date
    units: float
    unit_cost: float


@dataclass(frozen=True)
class Position:
    id: str
    kind: Kind
    venue: Venue
    price: float
    exit_load_rate: float  # e.g. 0.01
    exit_load_days: int  # load applies while days held <= this
    lots: tuple[Lot, ...]  # oldest first (FIFO)

    def exit_load_applies(self, buy: date, sell: date) -> bool:
        return self.exit_load_rate > 0 and (sell - buy).days <= self.exit_load_days

    def exit_load_free_on(self, buy: date) -> date | None:
        if self.exit_load_rate <= 0:
            return None
        return date.fromordinal(buy.toordinal() + self.exit_load_days + 1)


@dataclass(frozen=True)
class Friction:
    equity_round_trip: float
    dp_charge: float
    brokerage_per_order: float
    mf_redeem: float
    mf_rebuy_stamp: float


@dataclass(frozen=True)
class PanInput:
    slot: int
    surcharge: float
    realized_st: float  # net short-term gain already booked this FY (negative = net loss)
    realized_lt: float
    bf_stcl: float  # brought-forward losses (positive numbers)
    bf_ltcl: float
    positions: tuple[Position, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PlanInput:
    rules_version: str
    as_of: date  # date of the prices
    execution_date: date  # day the user plans to sell
    pans: tuple[PanInput, ...]
    friction: Friction
