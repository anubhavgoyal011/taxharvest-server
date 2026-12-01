"""Shared test helpers: build anonymous payloads quickly."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

RULES_VERSION = "fy2026-27.r1"
PAN_HASH = "A" * 43


def lot(buy: str, units, cost) -> dict:
    return {"buy_date": buy, "units": str(units), "unit_cost": f"{cost}"}


def stock(pid: str, price, *lots, venue: str = "ZERODHA_KITE") -> dict:
    return {"id": pid, "kind": "STOCK", "venue": venue, "price": f"{price}", "exit_load": {"bps": 0, "days": 0}, "lots": list(lots)}


def mf(pid: str, price, *lots, load_bps: int = 100, load_days: int = 365, kind: str = "EQUITY_MF") -> dict:
    return {
        "id": pid,
        "kind": kind,
        "venue": "MF_FOLIO",
        "price": f"{price}",
        "exit_load": {"bps": load_bps, "days": load_days},
        "lots": list(lots),
    }


def pan(slot: int = 1, positions=(), st: int = 0, lt: int = 0, bf_stcl: int = 0, bf_ltcl: int = 0, pan_hash=None) -> dict:
    """Amounts in rupees for readability; converted to paise."""
    d = {
        "slot": slot,
        "realized": {"st_paise": st * 100, "lt_paise": lt * 100},
        "brought_forward": {"stcl_paise": bf_stcl * 100, "ltcl_paise": bf_ltcl * 100},
        "positions": list(positions),
    }
    if pan_hash:
        d["pan_hash"] = pan_hash
    return d


def payload(*pans, execution_date: str = "2027-02-10", as_of: str = "2027-02-09") -> dict:
    return {"rules_version": RULES_VERSION, "as_of": as_of, "execution_date": execution_date, "pans": list(pans)}


def run(p: dict) -> dict:
    from taxharvest_server.api.schemas import PlanRequest
    from taxharvest_server.engine import build_plan, default_rules

    rules = default_rules()
    req = PlanRequest.model_validate_json(__import__("json").dumps(p))
    return build_plan(req.to_engine(rules.mf_redeem, rules.mf_rebuy_stamp), rules)


os.environ.setdefault("TH_ENV", "dev")
