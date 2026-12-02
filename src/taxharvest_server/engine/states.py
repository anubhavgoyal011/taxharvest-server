"""Lot states shown in the UI. They explain the plan; actions are still per position.

SELL_NOW     lot is part of a recommended sale
SELL_BEFORE  lot is part of a recommended loss sale and turns long-term before the
             recommended sell-by date (a short-term loss is worth more)
WAIT_TILL    gain lot that turns long-term and exit-load-free on or before the
             sell-by date, while ₹1.25L headroom is still unused; or a loss lot whose
             exit load ends before the sell-by date
TRAP         loss lot inside its exit-load window where the exit load exceeds the tax
             it could save (only counted when the PAN has taxable gains to offset)
LOCKED       ELSS units inside the 3-year lock-in
NO_ACTION    anything else
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .curve import SaleCurve
from .model import UNIT_EPS
from .rules import Rules

SELL_NOW = "SELL_NOW"
SELL_BEFORE = "SELL_BEFORE"
WAIT_TILL = "WAIT_TILL"
TRAP = "TRAP"
LOCKED = "LOCKED"
NO_ACTION = "NO_ACTION"


@dataclass(frozen=True)
class LotState:
    position_id: str
    lot: int
    state: str
    date: date | None
    gain: float  # unrealised gain (negative = loss) at today's price
    exit_load: float  # exit load if sold on the execution date
    benefit: float  # rupee value tied to the state (saving from waiting, load avoided, ...)


def classify(
    curve: SaleCurve,
    sold_units: float,
    sell_date: date,
    rules: Rules,
    surcharge: float,
    has_taxable_gains: bool,
    headroom_after: float,
) -> list[LotState]:
    pos = curve.pos
    eff_st, eff_lt = rules.stcg_eff(surcharge), rules.ltcg_eff(surcharge)
    cutoff = rules.recommended_sell_by
    out: list[LotState] = []
    for i, seg in enumerate(curve.segments):
        lot = seg.lot
        a = curve.bounds[i]
        gain = lot.units * seg.gain_per_unit
        load = lot.units * seg.load_per_unit
        lt_on = rules.long_term_from(lot.buy_date)
        load_free_on = pos.exit_load_free_on(lot.buy_date)
        state, when, benefit = NO_ACTION, None, 0.0

        if seg.locked:
            state, when = LOCKED, rules.elss_unlocks_on(lot.buy_date)
        elif a < sold_units - UNIT_EPS:
            state = SELL_NOW
            if gain < 0 and not seg.long_term and lt_on <= cutoff:
                state = SELL_BEFORE
                when = rules.on_or_before_trading_day(lt_on - timedelta(days=1))
        elif gain > 0 and not seg.long_term:
            ready = max(lt_on, load_free_on or lt_on)
            ready = rules.on_or_after_trading_day(ready)  # first day you can actually sell
            if ready <= cutoff and headroom_after > rules.gain_headroom_min:
                state, when = WAIT_TILL, ready
                benefit = min(gain, headroom_after) * eff_lt
        elif gain < 0 and load > 0 and has_taxable_gains:
            tax_value = -gain * (eff_lt if seg.long_term else eff_st)
            if load >= tax_value:
                if load_free_on is not None and load_free_on <= cutoff:
                    state, when, benefit = WAIT_TILL, rules.on_or_after_trading_day(load_free_on), load
                else:
                    state, benefit = TRAP, load
        out.append(LotState(pos.id, seg.index, state, when, gain, load, benefit))
    return out
