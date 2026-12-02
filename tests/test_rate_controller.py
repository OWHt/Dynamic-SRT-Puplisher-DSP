import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from rate_controller import PROBE, RECOVER, STARTUP, Params, ProfileSelector, RateController, Sample  # noqa: E402

LO, HI, LAT = 1_000_000, 10_000_000, 800


class Link:
    """Erzeugt kumulative Samples aus Sekunden-Deltas."""

    def __init__(self, ctl):
        self.ctl, self.t = ctl, 0.0
        self.sent = self.retr = self.drop = self.bytes = 0.0

    def tick(self, rtt=60.0, loss=0.0, drop=0, util=1.0, connected=True, reset=False):
        self.t += 1.0
        if reset:
            self.sent = self.retr = self.drop = self.bytes = 0.0
        pkts = self.ctl.rate / 8 / 1360 * 1.15 * util
        self.sent += pkts
        self.retr += pkts * loss
        self.drop += drop
        self.bytes += self.ctl.rate / 8 * 1.15 * util
        s = Sample(connected, self.sent, self.retr, 0.0, self.drop, self.bytes, rtt)
        return self.ctl.update(s, self.t)

    def run(self, n, **kw):
        d = None
        for _ in range(n):
            d = self.tick(**kw)
        return d


def make(**kw):
    return RateController(LO, HI, LAT, **kw)


class StartTests(unittest.TestCase):
    def test_starts_at_minimum_not_maximum(self):
        self.assertEqual(make().rate, LO)

    def test_starts_from_proven_rate(self):
        self.assertEqual(make(proven_bps=8_000_000).rate, 5_600_000)

    def test_explicit_start_wins(self):
        self.assertEqual(make(start_bps=2_000_000, proven_bps=8_000_000).rate, 2_000_000)

    def test_explicit_start_wins_when_connection_starts(self):
        c = make(start_bps=2_000_000, proven_bps=8_000_000)
        d = c.update(Sample(True, packets_sent=1), 0.0)
        self.assertEqual((d.state, d.rate_bps, d.changed), ("NEW", 2_000_000, False))

    def test_explicit_start_wins_after_reconnect(self):
        c = make(start_bps=2_000_000, proven_bps=8_000_000)
        c.update(Sample(True, packets_sent=1), 0.0)
        for i in range(1, 4):
            c.update(Sample(True, packets_sent=100 * i), float(i))
        self.assertGreater(c.rate, 2_000_000)
        c.update(Sample(False), 4.0)
        d = c.update(Sample(True, packets_sent=1), 5.0)
        self.assertEqual((d.state, d.rate_bps, d.changed), ("NEW", 2_000_000, True))

    def test_start_is_clamped(self):
        self.assertEqual(make(proven_bps=100_000_000).rate, HI)


class ControlTests(unittest.TestCase):
    def test_idle_without_client_keeps_rate(self):
        c = make(); link = Link(c)
        d = link.tick(connected=False)
        self.assertEqual((d.state, d.rate_bps, d.changed), ("IDLE", LO, False))

    def test_slow_start_is_exponential_until_ceiling(self):
        c = make(); link = Link(c)
        link.tick()  # NEW
        rates = [link.tick().rate_bps for _ in range(25)]
        self.assertEqual(c.rate, HI)
        self.assertEqual(c.phase, PROBE)
        grown = [r for r in rates if LO < r < HI]
        self.assertGreater(len(grown), 3)
        for a, b in zip(grown, grown[1:]):
            self.assertAlmostEqual(b / a, 1.25, places=1)

    def test_soft_congestion_cuts_to_80_percent(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4)
        before = c.rate
        d = link.tick(loss=0.10)
        self.assertEqual(d.state, "SOFT")
        self.assertEqual(d.rate_bps, int(before * 0.8))
        self.assertEqual(c.phase, RECOVER)

    def test_drops_cut_hard_to_60_percent(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4, util=1.0)
        before = c.rate
        d = link.tick(drop=5)
        self.assertEqual(d.state, "HARD")
        self.assertEqual(d.rate_bps, int(before * 0.6))

    def test_high_rtt_is_hard_signal(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4)
        self.assertEqual(link.tick(rtt=0.5 * LAT + 1).state, "HARD")

    def test_rtt_rise_over_baseline_is_soft(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(6, rtt=60)
        self.assertEqual(link.tick(rtt=2 * 60 + 81).state, "SOFT")

    def test_no_cascade_within_settle_time(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4)
        first = link.tick(drop=3)
        again = link.tick(drop=3)  # Signal klingt nur verzögert ab
        self.assertEqual(first.state, "HARD")
        self.assertEqual(again.state, "SETL")
        self.assertEqual(again.rate_bps, first.rate_bps)

    def test_second_cut_after_settle_if_overload_persists(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4)
        first = link.tick(drop=3)
        link.tick(drop=3)
        third = link.tick(drop=3)
        self.assertEqual(third.state, "HARD")
        self.assertLess(third.rate_bps, first.rate_bps)

    def test_recovery_is_fast_and_never_stuck(self):
        """Regression: Rundung auf ganze bit/s ließ RECOVER das Ziel nie erreichen."""
        c = make(start_bps=8_000_000); link = Link(c)
        link.run(4)
        link.tick(drop=5)
        cut_rate = c.rate
        link.run(40)
        self.assertEqual(c.phase, PROBE)
        self.assertGreater(c.rate, 0.9 * 8_000_000 * 0.99)
        self.assertGreater(c.rate, cut_rate)

    def test_no_growth_during_cooldown(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(4)
        link.tick(drop=5)
        rate = c.rate
        for _ in range(5):
            link.tick()
        self.assertEqual(c.rate, rate)

    def test_app_limited_does_not_raise_target(self):
        c = make(start_bps=3_000_000); link = Link(c)
        link.run(5, util=1.0)
        rate = c.rate
        states = {link.tick(util=0.3).state for _ in range(30)}
        self.assertEqual(c.rate, rate)
        self.assertIn("APPL", states)

    def test_cut_is_relative_to_actual_send_rate_when_app_limited(self):
        c = make(start_bps=8_000_000); link = Link(c)
        link.run(5, util=0.5)
        d = link.tick(util=0.5, drop=3)
        self.assertLess(d.rate_bps, int(8_000_000 * 0.6))

    def test_counter_reset_is_new_connection_not_congestion(self):
        c = make(start_bps=5_000_000); link = Link(c)
        link.run(6)
        d = link.tick(reset=True)
        self.assertEqual(d.state, "NEW")
        self.assertEqual(c.phase, STARTUP)

    def test_rate_stays_within_bounds(self):
        c = make(start_bps=LO); link = Link(c)
        for _ in range(60):
            link.tick(drop=1)
            self.assertGreaterEqual(c.rate, LO)
        c2 = make(start_bps=HI); l2 = Link(c2)
        for _ in range(200):
            l2.tick()
            self.assertLessEqual(c2.rate, HI)

    def test_rtt_baseline_forgets_old_minimum(self):
        c = make(start_bps=5_000_000, params=Params(rtt_window_s=10.0)); link = Link(c)
        link.run(5, rtt=40)
        # neue "normale" RTT von 300 ms (z. B. Zellwechsel): zunächst SOFT-Signal ...
        states = [link.tick(rtt=300).state for _ in range(25)]
        self.assertIn("SOFT", states[:3])
        # ... nach Ablauf des Fensters ist 300 ms die neue Basis, kein SOFT mehr
        self.assertNotIn("SOFT", states[15:])

    def test_proven_rate_after_stable_period(self):
        c = make(start_bps=4_000_000, params=Params(stable_s=10.0)); link = Link(c)
        link.run(40)
        self.assertIsNotNone(c.proven_bps)
        self.assertGreaterEqual(c.proven_bps, 4_000_000)
        self.assertLessEqual(c.proven_bps, c.rate)

    def test_proven_rate_drops_after_congestion(self):
        c = make(start_bps=6_000_000, proven_bps=9_000_000); link = Link(c)
        link.run(4)
        link.tick(drop=3)
        self.assertLess(c.proven_bps, 9_000_000)

    def test_reconnect_uses_memory(self):
        c = make(proven_bps=9_000_000); link = Link(c)
        link.run(3)
        link.tick(connected=False)
        d = link.tick()
        self.assertEqual(d.state, "NEW")
        self.assertEqual(c.rate, int(9_000_000 * 0.7))
        self.assertEqual(c.phase, STARTUP)


class ProfileSelectorTests(unittest.TestCase):
    def test_disabled_when_zero(self):
        ps = ProfileSelector(0)
        self.assertIsNone(ps.update(1, 0))
        self.assertIsNone(ps.update(1, 999))

    def test_switches_down_after_delay_and_back_with_hysteresis(self):
        ps = ProfileSelector(2_000_000, down_after_s=10, up_after_s=30)
        self.assertIsNone(ps.update(1_500_000, 0))
        self.assertIsNone(ps.update(1_500_000, 9))
        self.assertTrue(ps.update(1_500_000, 10))
        # knapp über Schwelle reicht nicht (Hysterese 1,5x)
        self.assertIsNone(ps.update(2_500_000, 11))
        self.assertIsNone(ps.update(2_500_000, 100))
        self.assertIsNone(ps.update(3_100_000, 101))
        self.assertFalse(ps.update(3_100_000, 131))

    def test_short_dip_does_not_switch(self):
        ps = ProfileSelector(2_000_000, down_after_s=10)
        ps.update(1_500_000, 0)
        ps.update(5_000_000, 5)   # erholt sich -> Timer startet neu
        self.assertIsNone(ps.update(1_500_000, 6))
        self.assertIsNone(ps.update(1_500_000, 12))


if __name__ == "__main__":
    unittest.main()
