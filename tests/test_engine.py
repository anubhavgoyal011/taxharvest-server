import time
import unittest

from tests.helpers import lot, mf, pan, payload, run, stock

from taxharvest_server.engine import PlanError


def actions(plan, slot=1):
    return next(p for p in plan["pans"] if p["slot"] == slot)["actions"]


def states(plan, slot=1):
    return next(p for p in plan["pans"] if p["slot"] == slot)["lot_states"]


class LossHarvestTest(unittest.TestCase):
    def test_short_term_loss_offsets_stcg(self):
        plan = run(payload(pan(st=200_000, positions=[stock("p1", 800, lot("2026-09-01", 100, 1000))])))
        (a,) = actions(plan)
        self.assertEqual((a["kind"], a["units"], a["position_id"]), ("BOOK_LOSS", "100", "p1"))
        self.assertEqual(a["realized"]["st_paise"], -2_000_000)
        # 20,000 * 20.8% = 4,160 tax; friction = 0.22% of 80,000 + DP 15.93 = 191.93
        self.assertEqual(a["friction_paise"], 19193)
        hh = plan["household"]
        self.assertEqual(hh["tax_avoided_this_year_paise"], 416000 - 19193)
        self.assertEqual(a["rebuy_on"], "2027-02-11")

    def test_no_loss_harvest_when_gains_already_tax_free(self):
        plan = run(payload(pan(lt=50_000, positions=[stock("p1", 800, lot("2026-09-01", 100, 1000))])))
        self.assertEqual([a for a in actions(plan) if a["kind"] == "BOOK_LOSS"], [])
        self.assertEqual(plan["household"]["tax_avoided_this_year_paise"], 0)

    def test_fifo_sells_oldest_lot_first(self):
        # Old lot in profit (long-term), new lot in loss. Selling the loss means selling the old lot first.
        p = mf("p1", 100, lot("2024-06-01", 100, 60), lot("2026-10-01", 1000, 130), load_bps=0)
        plan = run(payload(pan(st=100_000, positions=[p])))
        (a,) = actions(plan)
        self.assertEqual(a["lots"][0]["lot"], 0)
        self.assertEqual(a["lots"][0]["units"], "100.000")

    def test_small_benefit_is_suppressed(self):
        plan = run(payload(pan(st=100_000, positions=[stock("p1", 99, lot("2026-09-01", 10, 104))])))
        self.assertEqual(actions(plan), [])

    def test_exit_load_trap(self):
        p = mf("p1", 99, lot("2026-11-01", 1000, 100))  # loss 1,000; load 990 > tax 208
        plan = run(payload(pan(st=50_000, positions=[p])))
        self.assertEqual(actions(plan), [])
        self.assertEqual(plan["household"]["traps_avoided_lots"], 1)
        self.assertEqual(plan["household"]["exit_load_avoided_paise"], 99000)

    def test_sell_before_loss_turns_long_term(self):
        plan = run(payload(pan(st=100_000, positions=[stock("p1", 800, lot("2026-03-05", 100, 1000))])))
        (a,) = actions(plan)
        self.assertEqual(a["sell_by"], "2027-03-05")  # LT from Sat 6-Mar; Fri 5-Mar is the last ST day
        self.assertEqual(states(plan)[0]["state"], "SELL_BEFORE")

    def test_elss_locked(self):
        p = mf("p1", 50, lot("2025-06-01", 1000, 80), load_bps=0, kind="ELSS")
        plan = run(payload(pan(st=100_000, positions=[p])))
        self.assertEqual(actions(plan), [])
        self.assertEqual(states(plan)[0]["state"], "LOCKED")
        self.assertEqual(states(plan)[0]["date"], "2028-06-01")


class GainResetTest(unittest.TestCase):
    def test_fills_exemption(self):
        p = mf("p1", 200, lot("2025-01-10", 1000, 50))  # LT, load-free; 1,50,000 gain available
        plan = run(payload(pan(positions=[p])))
        (a,) = actions(plan)
        self.assertEqual(a["kind"], "RESET_GAIN")
        self.assertAlmostEqual(a["realized"]["lt_paise"] / 100, 125_000, delta=1)
        self.assertEqual(plan["pans"][0]["after"]["tax_paise"], 0)
        self.assertAlmostEqual(plan["household"]["future_tax_avoided_paise"] / 100, 16_250, delta=20)

    def test_skips_when_headroom_small(self):
        p = mf("p1", 200, lot("2025-01-10", 1000, 50))
        plan = run(payload(pan(lt=121_000, positions=[p])))
        self.assertEqual(actions(plan), [])

    def test_does_not_consume_brought_forward_losses(self):
        p = mf("p1", 200, lot("2025-01-10", 1000, 50))
        plan = run(payload(pan(lt=110_000, bf_ltcl=25_000, positions=[p])))
        (a,) = actions(plan)
        self.assertAlmostEqual(a["realized"]["lt_paise"] / 100, 40_000, delta=1)

    def test_wait_till_long_term(self):
        p = mf("p1", 150, lot("2026-03-10", 100, 100))  # gain lot, LT and load-free from 11-Mar
        plan = run(payload(pan(positions=[p])))
        s = states(plan)[0]
        self.assertEqual((s["state"], s["date"]), ("WAIT_TILL", "2027-03-11"))

    def test_wait_date_moves_off_weekends(self):
        p = mf("p1", 150, lot("2026-03-05", 100, 100))  # LT from Sat 6-Mar-2027
        plan = run(payload(pan(positions=[p])))
        self.assertEqual(states(plan)[0]["date"], "2027-03-08")  # Monday

    def test_pre_2018_lots_excluded_from_reset(self):
        plan = run(payload(pan(positions=[stock("p1", 500, lot("2017-05-01", 1000, 100))])))
        self.assertEqual(actions(plan), [])


class PlanGuardsTest(unittest.TestCase):
    def test_season_ended(self):
        with self.assertRaises(PlanError) as cm:
            run(payload(pan(), execution_date="2027-04-01", as_of="2027-04-01"))
        self.assertEqual(cm.exception.code, "SEASON_ENDED")

    def test_late_run_warning(self):
        plan = run(payload(pan(), execution_date="2027-03-29", as_of="2027-03-29"))
        self.assertIn("PAST_RECOMMENDED_SELL_BY", plan["warnings"])

    def test_family_pools_are_separate(self):
        loss = stock("p1", 800, lot("2026-09-01", 100, 1000))
        gainless_spouse = pan(slot=2, positions=[stock("p2", 800, lot("2026-09-01", 100, 1000))])
        plan = run(payload(pan(st=200_000, positions=[loss]), gainless_spouse))
        self.assertEqual(len(actions(plan, 1)), 1)
        self.assertEqual(actions(plan, 2), [])  # spouse has no gains to offset


class PerformanceTest(unittest.TestCase):
    def test_5000_lots_under_4s(self):
        import random

        rnd = random.Random(7)
        pans = []
        pid = 0
        for slot in (1, 2, 3):
            positions = []
            for _ in range(100):
                pid += 1
                lots = []
                y, m = 2023, 1
                for _ in range(17):
                    lots.append(lot(f"{y}-{m:02d}-05", f"{rnd.uniform(5, 50):.3f}", f"{rnd.uniform(50, 150):.4f}"))
                    m += 2
                    if m > 12:
                        y, m = y + 1, m - 12
                positions.append(mf(f"p{pid}", f"{rnd.uniform(60, 140):.4f}", *lots))
            pans.append(pan(slot=slot, st=rnd.randint(50_000, 300_000), lt=rnd.randint(0, 200_000), positions=positions))
        t = time.perf_counter()
        plan = run(payload(*pans))
        elapsed = time.perf_counter() - t
        self.assertLess(elapsed, 4.0, f"took {elapsed:.2f}s")
        self.assertGreater(plan["household"]["combined_benefit_paise"], 0)


if __name__ == "__main__":
    unittest.main()
