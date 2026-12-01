"""Per-PAN optimizer: loss harvesting, then the ₹1.25L long-term gain reset.

Target: short-term gains taxed = 0 and long-term gains after set-off = ₹1.25L,
at the lowest friction. Sales are FIFO prefixes of each position.

Loss pass
    Greedy. Each round takes the single move (position, units) with the largest
    rupee improvement (tax saved minus friction). Within one lot the value is
    concave in units (tax is convex piecewise-linear in each pool, friction is
    linear), so a ternary search finds the best stop inside a lot. Because the
    objective is this-year tax, losses that would only be carried forward or
    absorbed by exempt LTCG add no value and are not harvested.

Gain pass
    If exemption headroom > ₹5,000, sell long-term, exit-load-free gain units up to
    the point where this year's tax would start to rise, never consuming
    brought-forward or carried-forward losses.

Suppression
    Each action must clear ₹250 net benefit and friction <= 30% of its tax
    benefit. Failing actions are excluded and the passes re-run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .curve import SaleCurve
from .model import UNIT_EPS, PanInput
from .rules import Rules
from .tax import TaxResult, compute_tax

LOSS = "LOSS"
GAIN = "GAIN"
_MIN_STEP = 1.0  # rupees
_MAX_SUPPRESSION_ROUNDS = 6


_INV_PHI = (5**0.5 - 1) / 2


def _golden_max(f: Callable[[float], float], a: float, b: float, tol: float) -> float:
    """Maximum of a concave function on [a, b] to within `tol` (one evaluation per step)."""
    tol = max(tol, 1e-4)
    c, d = b - _INV_PHI * (b - a), a + _INV_PHI * (b - a)
    fc, fd = f(c), f(d)
    while b - a > tol:
        if fc < fd:
            a, c, fc = c, d, fd
            d = a + _INV_PHI * (b - a)
            fd = f(d)
        else:
            b, d, fd = d, c, fc
            c = b - _INV_PHI * (b - a)
            fc = f(c)
    return (a + b) / 2


@dataclass
class PanState:
    pan: PanInput
    curves: dict[str, SaleCurve]
    rules: Rules
    sold: dict[str, float] = field(default_factory=dict)
    loss_sold: dict[str, float] = field(default_factory=dict)
    excluded: set[tuple[str, str]] = field(default_factory=set)  # (position_id, LOSS|GAIN)

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.sold = {k: 0.0 for k in self.curves}
        self.loss_sold = dict(self.sold)

    def tax(self, st: float, lt: float) -> TaxResult:
        p = self.pan
        return compute_tax(
            p.realized_st + st, p.realized_lt + lt, p.bf_stcl, p.bf_ltcl, p.surcharge, self.rules
        )

    def totals(self, sold: dict[str, float], exclude: str | None = None) -> tuple[float, float, float]:
        st = lt = fr = 0.0
        for k, c in self.curves.items():
            if k == exclude:
                continue
            s, l, f = c.effect(sold[k])
            st, lt, fr = st + s, lt + l, fr + f
        return st, lt, fr

    def result(self, sold: dict[str, float] | None = None) -> TaxResult:
        st, lt, _ = self.totals(self.sold if sold is None else sold)
        return self.tax(st, lt)

    @property
    def baseline(self) -> TaxResult:
        return self.tax(0.0, 0.0)


def _optimize_losses(s: PanState) -> None:
    base_tax = s.baseline.tax
    current = 0.0
    eff = {k: c.effect(s.sold[k]) for k, c in s.curves.items()}
    tot = [sum(e[i] for e in eff.values()) for i in range(3)]
    active = {k for k, c in s.curves.items() if (k, LOSS) not in s.excluded and c.loss_intervals_from(0.0)}
    for _ in range(20 * len(s.curves) + 20):
        best: tuple[float, str | None, float, float] = (_MIN_STEP, None, 0.0, 0.0)
        for key in list(active):
            curve = s.curves[key]
            start = s.sold[key]
            intervals = curve.loss_intervals_from(start)
            if not intervals:
                active.discard(key)
                continue
            ek = eff[key]
            ost, olt, ofr = tot[0] - ek[0], tot[1] - ek[1], tot[2] - ek[2]

            def value(u: float, curve: SaleCurve = curve) -> float:
                st, lt, fr = curve.effect(u)
                return base_tax - s.tax(ost + st, olt + lt).tax - (ofr + fr)

            for a, b in intervals:
                # Ascending with a strict comparison: on ties sell fewer units.
                for cand in sorted({curve.quantize(_golden_max(value, a, b, curve.quantum)), b}):
                    if cand <= start + UNIT_EPS:
                        continue
                    v = value(cand)
                    if v - current > best[0] + 1e-6:
                        best = (v - current, key, cand, v)
        _, key, units, v = best
        if key is None:
            return
        s.sold[key] = units
        new = s.curves[key].effect(units)
        tot = [tot[i] - eff[key][i] + new[i] for i in range(3)]
        eff[key] = new
        current = v


def _optimize_gains(s: PanState) -> None:
    headroom = s.rules.ltcg_exemption - min(s.result().lt_after_setoff, s.rules.ltcg_exemption)
    if headroom <= s.rules.gain_headroom_min:
        return
    eff_lt = s.rules.ltcg_eff(s.pan.surcharge)
    candidates = []
    for key, curve in s.curves.items():
        if (key, GAIN) in s.excluded:
            continue
        start = s.sold[key]
        limit = curve.clean_lt_gain_limit(start)
        if limit > start + UNIT_EPS:
            candidates.append((curve.lt_gain_per_unit_at(start) / curve.price, key, limit))
    # Most gain per rupee sold first: most step-up per rupee of friction.
    candidates.sort(reverse=True)
    for _, key, limit in candidates:
        curve = s.curves[key]
        start = s.sold[key]
        current = s.result()
        ost, olt, _ = s.totals(s.sold, exclude=key)

        def ok(u: float) -> bool:
            st, lt, _ = curve.effect(u)
            r = s.tax(ost + st, olt + lt)
            return (
                r.tax <= current.tax + 0.01
                and r.stcl_carry_forward >= current.stcl_carry_forward - 0.01
                and r.ltcl_carry_forward >= current.ltcl_carry_forward - 0.01
            )

        if ok(limit):
            target = limit
        else:
            lo, hi = start, limit
            for _ in range(60):
                mid = (lo + hi) / 2
                if ok(mid):
                    lo = mid
                else:
                    hi = mid
            target = curve.quantize(lo)
        if target <= start + UNIT_EPS:
            continue
        _, lt0, fr0 = curve.effect(start)
        _, lt1, fr1 = curve.effect(target)
        if (lt1 - lt0) * eff_lt <= (fr1 - fr0) - (curve.flat_friction if start > UNIT_EPS else 0.0):
            continue
        s.sold[key] = target


@dataclass(frozen=True)
class ActionEval:
    key: str
    kind: str
    u0: float
    u1: float
    tax_benefit: float  # this-year tax saved (LOSS) or future tax avoided (GAIN)
    friction: float

    @property
    def net(self) -> float:
        return self.tax_benefit - self.friction


def evaluate_actions(s: PanState) -> list[ActionEval]:
    """Marginal value of each action, holding all other actions fixed."""
    out = []
    final_tax = s.result().tax
    eff_lt = s.rules.ltcg_eff(s.pan.surcharge)
    for key, curve in s.curves.items():
        u_loss, u_all = s.loss_sold[key], s.sold[key]
        if u_loss > UNIT_EPS:
            without = dict(s.sold)
            without[key] = 0.0
            # Removing the loss leg keeps the gain leg's units out too (they sit after it in FIFO).
            benefit = s.result(without).tax - final_tax
            _, _, fr = curve.effect(u_loss)
            out.append(ActionEval(key, LOSS, 0.0, u_loss, benefit, fr))
        if u_all - u_loss > UNIT_EPS:
            _, lt0, fr0 = curve.effect(u_loss)
            _, lt1, fr1 = curve.effect(u_all)
            fr = fr1 - fr0
            if u_loss <= UNIT_EPS:
                fr = fr1  # includes the flat per-order charges
            out.append(ActionEval(key, GAIN, u_loss, u_all, (lt1 - lt0) * eff_lt, fr))
    return out


def failing(a: ActionEval, rules: Rules) -> bool:
    return a.net <= rules.min_action_benefit or a.friction > rules.max_friction_share * max(a.tax_benefit, 0.0)


def _run_passes(s: PanState) -> list[ActionEval]:
    s.reset()
    _optimize_losses(s)
    s.loss_sold = dict(s.sold)
    _optimize_gains(s)
    return evaluate_actions(s)


def optimize_pan(s: PanState) -> list[ActionEval]:
    actions = _run_passes(s)
    for _ in range(_MAX_SUPPRESSION_ROUNDS):
        bad = [a for a in actions if failing(a, s.rules)]
        if not bad:
            return actions
        s.excluded.update((a.key, a.kind) for a in bad)
        actions = _run_passes(s)
    # Still failing after the round limit: drop them in place rather than loop forever.
    for a in actions:
        if failing(a, s.rules):
            if a.kind == LOSS:
                s.sold[a.key] = 0.0
                s.loss_sold[a.key] = 0.0
            else:
                s.sold[a.key] = s.loss_sold[a.key]
    return evaluate_actions(s)
