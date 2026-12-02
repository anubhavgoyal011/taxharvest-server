"""Tax-year rules loaded from a versioned JSON file, plus date helpers.

All rates come from `rules/<fy>.json`. The browser and the server read the same
file, and every plan request carries `rules_version`, so the two never disagree.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

RULES_DIR = Path(__file__).resolve().parents[3] / "rules"
DEFAULT_RULES_FILE = RULES_DIR / "fy2026-27.json"


def _d(s: str) -> date:
    return date.fromisoformat(s)


@dataclass(frozen=True)
class Rules:
    rules_version: str
    fy_label: str
    fy_start: date
    fy_end: date
    stcg_rate: float
    ltcg_rate: float
    cess: float
    surcharge_options: tuple[float, ...]
    ltcg_exemption: float
    long_term_months: int
    elss_lock_months: int
    grandfather_cutoff: date
    recommended_sell_by: date
    hard_stop_stock: date
    hard_stop_mf: date
    min_action_benefit: float
    max_friction_share: float
    gain_headroom_min: float
    paywall_min_benefit: float
    teaser_round: float
    equity_round_trip: float
    dp_charge: float
    brokerage_per_order: float
    mf_redeem: float
    mf_rebuy_stamp: float
    mf_payout_trading_days: int
    holidays: frozenset[date]

    def stcg_eff(self, surcharge: float) -> float:
        return self.stcg_rate * (1 + surcharge) * (1 + self.cess)

    def ltcg_eff(self, surcharge: float) -> float:
        return self.ltcg_rate * (1 + surcharge) * (1 + self.cess)

    # ---- dates -------------------------------------------------------------

    def long_term_from(self, buy: date) -> date:
        """First sale date on which a lot is long-term (held more than 12 months)."""
        return add_months(buy, self.long_term_months) + timedelta(days=1)

    def is_long_term(self, buy: date, sell: date) -> bool:
        return sell >= self.long_term_from(buy)

    def elss_unlocks_on(self, buy: date) -> date:
        return add_months(buy, self.elss_lock_months)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def next_trading_day(self, d: date) -> date:
        d += timedelta(days=1)
        while not self.is_trading_day(d):
            d += timedelta(days=1)
        return d

    def on_or_before_trading_day(self, d: date) -> date:
        while not self.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    def on_or_after_trading_day(self, d: date) -> date:
        return d if self.is_trading_day(d) else self.next_trading_day(d)

    def add_trading_days(self, d: date, n: int) -> date:
        for _ in range(n):
            d = self.next_trading_day(d)
        return d


def add_months(d: date, months: int) -> date:
    """Adds calendar months, clamping the day (29-Feb + 12 months -> 28-Feb)."""
    m = d.month - 1 + months
    year = d.year + m // 12
    month = m % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def load_rules(path: Path | str = DEFAULT_RULES_FILE) -> Rules:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    fr = raw["friction_defaults"]
    paise = lambda k: raw[k] / 100.0  # noqa: E731
    return Rules(
        rules_version=raw["rules_version"],
        fy_label=raw["fy_label"],
        fy_start=_d(raw["fy_start"]),
        fy_end=_d(raw["fy_end"]),
        stcg_rate=float(raw["stcg_rate"]),
        ltcg_rate=float(raw["ltcg_rate"]),
        cess=float(raw["cess"]),
        surcharge_options=tuple(float(s) for s in raw["surcharge_options"]),
        ltcg_exemption=paise("ltcg_exemption_paise"),
        long_term_months=raw["long_term_months"],
        elss_lock_months=raw["elss_lock_months"],
        grandfather_cutoff=_d(raw["grandfather_cutoff"]),
        recommended_sell_by=_d(raw["recommended_sell_by"]),
        hard_stop_stock=_d(raw["hard_stop"]["STOCK"]),
        hard_stop_mf=_d(raw["hard_stop"]["MF"]),
        min_action_benefit=paise("min_action_benefit_paise"),
        max_friction_share=float(raw["max_friction_share"]),
        gain_headroom_min=paise("gain_headroom_min_paise"),
        paywall_min_benefit=paise("paywall_min_benefit_paise"),
        teaser_round=paise("teaser_round_paise"),
        equity_round_trip=float(fr["equity_round_trip"]),
        dp_charge=fr["dp_charge_paise"] / 100.0,
        brokerage_per_order=fr["brokerage_per_order_paise"] / 100.0,
        mf_redeem=float(fr["mf_redeem"]),
        mf_rebuy_stamp=float(fr["mf_rebuy_stamp"]),
        mf_payout_trading_days=raw["mf_payout_trading_days"],
        holidays=frozenset(_d(s) for s in raw["market_holidays"]["dates"]),
    )


@lru_cache(maxsize=4)
def default_rules() -> Rules:
    return load_rules()
