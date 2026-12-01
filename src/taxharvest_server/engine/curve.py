"""FIFO sale curve: the effect of selling the first `u` units of a position.

Because sales are FIFO by law, every recommendation is "sell the first N units".
Reaching a loss lot may mean first realising gains on older lots. The curve gives
(short-term gain, long-term gain, friction) for any N in O(log lots).
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date

from .model import UNIT_EPS, Friction, Kind, Lot, Position
from .rules import Rules


@dataclass(frozen=True)
class Segment:
    index: int
    lot: Lot
    long_term: bool
    locked: bool  # ELSS lock-in: this and all newer units can't be sold
    grandfathered: bool  # bought on/before 31-Jan-2018: kept out of gain harvesting
    load_per_unit: float
    st_per_unit: float
    lt_per_unit: float
    var_friction_per_unit: float

    @property
    def gain_per_unit(self) -> float:
        return self.st_per_unit + self.lt_per_unit


@dataclass(frozen=True)
class Slice:
    segment: Segment
    units: float


class SaleCurve:
    def __init__(self, pos: Position, sell_date: date, rules: Rules, friction: Friction) -> None:
        self.pos = pos
        self.price = pos.price
        if pos.kind.is_mf:
            var_rate = friction.mf_redeem + friction.mf_rebuy_stamp
            self.flat_friction = 0.0
        else:
            var_rate = friction.equity_round_trip
            self.flat_friction = friction.dp_charge + 2 * friction.brokerage_per_order
        txn_per_unit = pos.price * var_rate

        self.segments: list[Segment] = []
        self.bounds = [0.0]
        self._st = [0.0]
        self._lt = [0.0]
        self._fr = [0.0]
        for i, lot in enumerate(pos.lots):
            if lot.units <= UNIT_EPS:
                continue
            locked = pos.kind is Kind.ELSS and sell_date < rules.elss_unlocks_on(lot.buy_date)
            lt = rules.is_long_term(lot.buy_date, sell_date)
            load = pos.price * pos.exit_load_rate if pos.exit_load_applies(lot.buy_date, sell_date) else 0.0
            g = pos.price - lot.unit_cost
            seg = Segment(
                index=i,
                lot=lot,
                long_term=lt,
                locked=locked,
                grandfathered=lot.buy_date <= rules.grandfather_cutoff,
                load_per_unit=load,
                st_per_unit=0.0 if lt else g,
                lt_per_unit=g if lt else 0.0,
                var_friction_per_unit=load + txn_per_unit,
            )
            self.segments.append(seg)
            self.bounds.append(self.bounds[-1] + lot.units)
            self._st.append(self._st[-1] + lot.units * seg.st_per_unit)
            self._lt.append(self._lt[-1] + lot.units * seg.lt_per_unit)
            self._fr.append(self._fr[-1] + lot.units * seg.var_friction_per_unit)

        # FIFO: units after the first locked lot can never be reached.
        self.sellable_units = self.bounds[-1]
        for i, seg in enumerate(self.segments):
            if seg.locked:
                self.sellable_units = self.bounds[i]
                break

    @property
    def total_units(self) -> float:
        return self.bounds[-1]

    def effect(self, u: float) -> tuple[float, float, float]:
        """(st_gain, lt_gain, friction) of selling the first `u` units."""
        if u <= UNIT_EPS or not self.segments:
            return 0.0, 0.0, 0.0
        u = min(u, self.total_units)
        i = min(bisect_right(self.bounds, u) - 1, len(self.segments) - 1)
        part = u - self.bounds[i]
        s = self.segments[i]
        return (
            self._st[i] + part * s.st_per_unit,
            self._lt[i] + part * s.lt_per_unit,
            self._fr[i] + part * s.var_friction_per_unit + self.flat_friction,
        )

    def intervals_from(self, start: float) -> list[tuple[float, float]]:
        """Lot-aligned [a, b] intervals covering (start, sellable_units]."""
        out = []
        for i in range(len(self.segments)):
            a, b = self.bounds[i], min(self.bounds[i + 1], self.sellable_units)
            if b <= start + UNIT_EPS:
                continue
            if a >= self.sellable_units - UNIT_EPS:
                break
            out.append((max(a, start), b))
        return out

    def loss_intervals_from(self, start: float) -> list[tuple[float, float]]:
        """Like intervals_from, but only lots in loss. Selling through a gain lot never
        lowers this year's tax, so the loss pass only needs to stop inside loss lots."""
        out = []
        for i, seg in enumerate(self.segments):
            a, b = self.bounds[i], min(self.bounds[i + 1], self.sellable_units)
            if b <= start + UNIT_EPS:
                continue
            if a >= self.sellable_units - UNIT_EPS:
                break
            if seg.gain_per_unit < 0:
                out.append((max(a, start), b))
        return out

    @property
    def quantum(self) -> float:
        return 0.001 if self.pos.kind.is_mf else 1.0

    def clean_lt_gain_limit(self, start: float) -> float:
        """Furthest position reachable from `start` through long-term, load-free,
        non-grandfathered gain lots only (the ₹1.25L reset never books short-term gain)."""
        pos = start
        for i, seg in enumerate(self.segments):
            if self.bounds[i + 1] <= start + UNIT_EPS:
                continue
            if seg.locked or not seg.long_term or seg.load_per_unit > 0 or seg.lt_per_unit <= 0 or seg.grandfathered:
                break
            pos = self.bounds[i + 1]
        return pos

    def lt_gain_per_unit_at(self, u: float) -> float:
        if u >= self.total_units - UNIT_EPS:
            return 0.0
        return self.segments[bisect_right(self.bounds, u + UNIT_EPS) - 1].lt_per_unit

    def quantize(self, u: float) -> float:
        """Rounds down to tradable units (whole shares, 3-decimal MF units); keeps lot bounds exact."""
        for b in self.bounds:
            if abs(u - b) <= UNIT_EPS:
                return b
        if self.pos.kind.is_mf:
            return math.floor(u * 1000 + 1e-6) / 1000
        return float(math.floor(u + 1e-6))

    def slices(self, u0: float, u1: float) -> list[Slice]:
        out = []
        for i, seg in enumerate(self.segments):
            lo, hi = max(self.bounds[i], u0), min(self.bounds[i + 1], u1)
            if hi - lo > UNIT_EPS:
                out.append(Slice(seg, hi - lo))
        return out
