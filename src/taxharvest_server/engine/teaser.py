"""Free-teaser masking. The teaser must not leak the paid plan.

* Totals are rounded to ₹100.
* Exactly one action is returned in full (the sample row).
* Other actions are reduced to counts per venue; lot states to counts per state.
"""

from __future__ import annotations

from collections import Counter

from .rules import Rules


def _round(p: int, step_paise: int) -> int:
    return int(round(p / step_paise)) * step_paise


def mask_teaser(plan: dict, rules: Rules) -> dict:
    step = int(round(rules.teaser_round * 100))
    hh = {k: (_round(v, step) if k.endswith("_paise") else v) for k, v in plan["household"].items()}
    all_actions = [a for p in plan["pans"] for a in p["actions"]]
    paywall = plan["household"]["combined_benefit_paise"] >= int(round(rules.paywall_min_benefit * 100))

    sample = None
    if all_actions:
        # Prefer a stock loss sale: easy to verify, and not the user's single biggest win.
        ranked = sorted(all_actions, key=lambda a: (a["venue"] not in ("ZERODHA_KITE", "OTHER_BROKER"), a["net_benefit_paise"]))
        sample = dict(ranked[len(ranked) // 2] if len(ranked) > 2 else ranked[0])
        sample.pop("lots", None)

    pans = []
    for p in plan["pans"]:
        pans.append(
            {
                "slot": p["slot"],
                "combined_benefit_paise": _round(p["combined_benefit_paise"], step),
                "actions_by_venue": dict(Counter(a["venue"] for a in p["actions"])),
                "lot_state_counts": dict(Counter(s["state"] for s in p["lot_states"])),
            }
        )
    return {
        "rules_version": plan["rules_version"],
        "engine_version": plan["engine_version"],
        "as_of": plan["as_of"],
        "deadlines": plan["deadlines"],
        "household": hh,
        "paywall": paywall,
        "action_count": len(all_actions),
        "sample_action": sample,
        "pans": pans,
        "warnings": plan["warnings"],
    }
