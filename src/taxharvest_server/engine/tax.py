"""Capital-gains tax for one PAN with Indian set-off rules.

Order (Income-tax Act, 2025; same as old Sections 70/74/111A/112A):
  1. Current-year losses: STCL already nets inside the short-term pool; leftover
     STCL then offsets LTCG. LTCL offsets only LTCG.
  2. Brought-forward losses are set off compulsorily: B/F STCL against STCG,
     B/F LTCL against LTCG, then remaining B/F STCL against LTCG.
  3. The Rs 1.25L LTCG exemption applies to LTCG left after all set-offs.
"""

from __future__ import annotations

from dataclasses import dataclass

from .rules import Rules


@dataclass(frozen=True)
class TaxResult:
    st_taxable: float
    lt_after_setoff: float
    lt_taxable: float
    tax: float
    stcl_carry_forward: float
    ltcl_carry_forward: float

    @property
    def exemption_headroom(self) -> float:
        return self._exemption - min(self.lt_after_setoff, self._exemption)

    _exemption: float = 125_000.0


def compute_tax(st: float, lt: float, bf_stcl: float, bf_ltcl: float, surcharge: float, rules: Rules) -> TaxResult:
    if st < 0 and lt > 0:
        used = min(-st, lt)
        st += used
        lt -= used
    new_stcl = -st if st < 0 else 0.0
    new_ltcl = -lt if lt < 0 else 0.0
    st, lt = max(st, 0.0), max(lt, 0.0)

    bf_st, bf_lt = max(bf_stcl, 0.0), max(bf_ltcl, 0.0)
    used = min(bf_st, st)
    st -= used
    bf_st -= used
    used = min(bf_lt, lt)
    lt -= used
    bf_lt -= used
    used = min(bf_st, lt)
    lt -= used
    bf_st -= used

    lt_taxable = max(lt - rules.ltcg_exemption, 0.0)
    tax = st * rules.stcg_eff(surcharge) + lt_taxable * rules.ltcg_eff(surcharge)
    return TaxResult(
        st_taxable=st,
        lt_after_setoff=lt,
        lt_taxable=lt_taxable,
        tax=tax,
        stcl_carry_forward=new_stcl + bf_st,
        ltcl_carry_forward=new_ltcl + bf_lt,
        _exemption=rules.ltcg_exemption,
    )
