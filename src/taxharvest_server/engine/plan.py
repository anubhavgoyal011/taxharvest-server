"""Builds the household plan from the anonymous payload.

Output is a plain dict with integer paise and decimal-string units, ready to be
serialised by the API. The engine computes in binary floats; values are rounded
to paise only here, at the boundary (golden tests guard ±₹1).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .curve import SaleCurve
from .model import UNIT_EPS, Kind, PlanInput
from .optimizer import GAIN, LOSS, ActionEval, PanState, optimize_pan
from .rules import Rules
from .states import NO_ACTION, SELL_BEFORE, TRAP, WAIT_TILL, classify

ENGINE_VERSION = "1.0.0"


class PlanError(ValueError):
    """Input is valid JSON but can't be planned (e.g. the tax year has ended)."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def paise(rupees: float) -> int:
    return int(round(rupees * 100))


def units_str(u: float, kind: Kind) -> str:
    return f"{u:.3f}" if kind.is_mf else str(int(round(u)))


@dataclass
class _PanPlan:
    slot: int
    before: dict
    after: dict
    actions: list[dict]
    lot_states: list[dict]
    traps: list[dict]
    tax_avoided_this_year: float
    future_tax_avoided: float
    exit_load_avoided: float
    traps_avoided_lots: int


def _tax_view(r) -> dict:
    return {
        "taxable_stcg_paise": paise(r.st_taxable),
        "taxable_ltcg_paise": paise(r.lt_taxable),
        "ltcg_after_setoff_paise": paise(r.lt_after_setoff),
        "tax_paise": paise(r.tax),
    }


def _action_dict(a: ActionEval, curve: SaleCurve, s: PanState, plan: PlanInput, rules: Rules) -> dict:
    pos = curve.pos
    slices = curve.slices(a.u0, a.u1)
    units = sum(sl.units for sl in slices)
    st = sum(sl.units * sl.segment.st_per_unit for sl in slices)
    lt = sum(sl.units * sl.segment.lt_per_unit for sl in slices)
    load = sum(sl.units * sl.segment.load_per_unit for sl in slices)

    sell_by = rules.recommended_sell_by
    for sl in slices:  # short-term losses lose value once they turn long-term
        seg = sl.segment
        if not seg.long_term and seg.gain_per_unit < 0:
            lt_on = rules.long_term_from(seg.lot.buy_date)
            if lt_on <= sell_by:
                sell_by = min(sell_by, rules.on_or_before_trading_day(date.fromordinal(lt_on.toordinal() - 1)))
    notes: list[str] = []
    if pos.kind.is_mf:
        rebuy_on = rules.add_trading_days(plan.execution_date, rules.mf_payout_trading_days)
        notes += ["MF_CLOCK_RESET", "OUT_OF_MARKET_T2"]
        if pos.kind is Kind.ELSS:
            notes.append("ELSS_REBUY_LOCKS_3Y")
    else:
        rebuy_on = rules.next_trading_day(plan.execution_date)
        notes.append("STOCK_REBUY_NEXT_DAY")
    if any(sl.segment.grandfathered for sl in slices):
        notes.append("PRE_2018_ACTUAL_COST_USED")
    return {
        "position_id": pos.id,
        "kind": "BOOK_LOSS" if a.kind == LOSS else "RESET_GAIN",
        "action": "SELL",
        "venue": pos.venue.value,
        "units": units_str(units, pos.kind),
        "sell_by": sell_by.isoformat(),
        "rebuy_on": rebuy_on.isoformat(),
        "est_proceeds_paise": paise(units * pos.price - load),
        "realized": {"st_paise": paise(st), "lt_paise": paise(lt)},
        "exit_load_paise": paise(load),
        "friction_paise": paise(a.friction),
        "tax_benefit_paise": paise(a.tax_benefit),
        "net_benefit_paise": paise(a.net),
        "lots": [{"lot": sl.segment.index, "units": units_str(sl.units, pos.kind)} for sl in slices],
        "notes": notes,
    }


def _plan_pan(pan, plan: PlanInput, rules: Rules) -> _PanPlan:
    curves = {p.id: SaleCurve(p, plan.execution_date, rules, plan.friction) for p in pan.positions}
    s = PanState(pan, curves, rules)
    baseline = s.baseline
    evals = optimize_pan(s)
    final = s.result()

    loss_friction = sum(a.friction for a in evals if a.kind == LOSS)
    gain_evals = [a for a in evals if a.kind == GAIN]
    future = sum(a.tax_benefit - a.friction for a in gain_evals)
    tax_avoided = baseline.tax - final.tax - loss_friction

    actions = [_action_dict(a, curves[a.key], s, plan, rules) for a in evals]
    actions.sort(key=lambda d: (d["sell_by"], -d["net_benefit_paise"]))

    headroom_after = rules.ltcg_exemption - min(final.lt_after_setoff, rules.ltcg_exemption)
    has_taxable = baseline.tax > 0.5
    lot_states, traps = [], []
    exit_load_avoided, trap_lots = 0.0, 0
    for key, curve in curves.items():
        states = classify(curve, s.sold[key], plan.execution_date, rules, pan.surcharge, has_taxable, headroom_after)
        pos_traps = [x for x in states if x.state == TRAP]
        if pos_traps:
            load = sum(x.benefit for x in pos_traps)
            traps.append({"position_id": key, "lots": len(pos_traps), "exit_load_paise": paise(load)})
            exit_load_avoided += load
            trap_lots += len(pos_traps)
        for x in states:
            if x.state == NO_ACTION:
                continue
            lot_states.append(
                {
                    "position_id": x.position_id,
                    "lot": x.lot,
                    "state": x.state,
                    "date": x.date.isoformat() if x.date else None,
                    "gain_paise": paise(x.gain),
                    "exit_load_paise": paise(x.exit_load),
                    "benefit_paise": paise(x.benefit),
                }
            )
    return _PanPlan(
        slot=pan.slot,
        before=_tax_view(baseline),
        after=_tax_view(final),
        actions=actions,
        lot_states=lot_states,
        traps=traps,
        tax_avoided_this_year=max(tax_avoided, 0.0),
        future_tax_avoided=max(future, 0.0),
        exit_load_avoided=exit_load_avoided,
        traps_avoided_lots=trap_lots,
    )


def build_plan(plan: PlanInput, rules: Rules) -> dict:
    if plan.rules_version != rules.rules_version:
        raise PlanError("RULES_VERSION_MISMATCH", f"Server uses {rules.rules_version}.")
    if plan.execution_date > rules.fy_end:
        raise PlanError("SEASON_ENDED", f"{rules.fy_label} has ended.")
    if plan.execution_date < plan.as_of:
        raise PlanError("BAD_DATES", "execution_date is before as_of.")

    pans = [_plan_pan(p, plan, rules) for p in plan.pans]
    this_year = sum(p.tax_avoided_this_year for p in pans)
    future = sum(p.future_tax_avoided for p in pans)
    warnings = []
    if plan.execution_date > rules.recommended_sell_by:
        warnings.append("PAST_RECOMMENDED_SELL_BY")
    return {
        "rules_version": rules.rules_version,
        "engine_version": ENGINE_VERSION,
        "as_of": plan.as_of.isoformat(),
        "execution_date": plan.execution_date.isoformat(),
        "deadlines": {
            "recommended_sell_by": rules.recommended_sell_by.isoformat(),
            "hard_stop_stock": rules.hard_stop_stock.isoformat(),
            "hard_stop_mf": rules.hard_stop_mf.isoformat(),
        },
        "household": {
            "combined_benefit_paise": paise(this_year + future),
            "tax_avoided_this_year_paise": paise(this_year),
            "future_tax_avoided_paise": paise(future),
            "exit_load_avoided_paise": paise(sum(p.exit_load_avoided for p in pans)),
            "traps_avoided_lots": sum(p.traps_avoided_lots for p in pans),
        },
        "pans": [
            {
                "slot": p.slot,
                "combined_benefit_paise": paise(p.tax_avoided_this_year + p.future_tax_avoided),
                "tax_avoided_this_year_paise": paise(p.tax_avoided_this_year),
                "future_tax_avoided_paise": paise(p.future_tax_avoided),
                "before": p.before,
                "after": p.after,
                "actions": p.actions,
                "lot_states": p.lot_states,
                "traps": p.traps,
            }
            for p in pans
        ],
        "warnings": warnings,
    }


__all__ = ["build_plan", "PlanError", "ENGINE_VERSION", "SELL_BEFORE", "WAIT_TILL"]
