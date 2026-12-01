import unittest
from datetime import date

from tests.helpers import ROOT  # noqa: F401  (sets sys.path)

from taxharvest_server.engine.rules import default_rules
from taxharvest_server.engine.tax import compute_tax

R = default_rules()


class RulesTest(unittest.TestCase):
    def test_rates(self):
        self.assertAlmostEqual(R.stcg_eff(0), 0.208)
        self.assertAlmostEqual(R.ltcg_eff(0), 0.13)
        self.assertAlmostEqual(R.ltcg_eff(0.15), 0.1495)

    def test_twelve_calendar_months(self):
        self.assertEqual(R.long_term_from(date(2026, 3, 10)), date(2027, 3, 11))
        self.assertFalse(R.is_long_term(date(2026, 3, 10), date(2027, 3, 10)))
        self.assertTrue(R.is_long_term(date(2026, 3, 10), date(2027, 3, 11)))
        # Leap day clamps to 28-Feb, so long-term from 1-Mar.
        self.assertEqual(R.long_term_from(date(2024, 2, 29)), date(2025, 3, 1))

    def test_march_2027_calendar(self):
        self.assertEqual(R.recommended_sell_by, date(2027, 3, 26))
        self.assertEqual(R.recommended_sell_by.strftime("%a"), "Fri")
        self.assertFalse(R.is_trading_day(date(2027, 3, 28)))  # Sunday
        self.assertEqual(R.next_trading_day(date(2027, 3, 26)), date(2027, 3, 29))
        self.assertFalse(R.is_trading_day(date(2027, 1, 26)))  # Republic Day


class TaxTest(unittest.TestCase):
    def tax(self, st, lt, bfs=0, bfl=0):
        return compute_tax(st, lt, bfs, bfl, 0.0, R)

    def test_exemption_after_setoff(self):
        r = self.tax(0, 200_000)
        self.assertAlmostEqual(r.lt_taxable, 75_000)
        self.assertAlmostEqual(r.tax, 75_000 * 0.13)

    def test_stcl_offsets_ltcg(self):
        r = self.tax(-50_000, 200_000)
        self.assertAlmostEqual(r.lt_after_setoff, 150_000)
        self.assertAlmostEqual(r.tax, 25_000 * 0.13)

    def test_ltcl_never_offsets_stcg(self):
        r = self.tax(100_000, -40_000)
        self.assertAlmostEqual(r.st_taxable, 100_000)
        self.assertAlmostEqual(r.ltcl_carry_forward, 40_000)

    def test_brought_forward_is_compulsory_even_within_exemption(self):
        r = self.tax(0, 100_000, bfl=30_000)
        self.assertAlmostEqual(r.lt_after_setoff, 70_000)
        self.assertAlmostEqual(r.tax, 0)
        self.assertAlmostEqual(r.ltcl_carry_forward, 0)

    def test_bf_stcl_hits_stcg_first(self):
        r = self.tax(50_000, 200_000, bfs=80_000)
        self.assertAlmostEqual(r.st_taxable, 0)
        self.assertAlmostEqual(r.lt_after_setoff, 170_000)


if __name__ == "__main__":
    unittest.main()
