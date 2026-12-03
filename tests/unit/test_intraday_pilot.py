from datetime import date, timedelta
import unittest

from scripts import backtest_intraday_pilot as pilot


class IntradayPilotTests(unittest.TestCase):
    def test_orb_requires_close_above_range_and_enters_next_bar(self):
        bars = {540: pilot.Bar(100, 101, 99, 100, 1),
                550: pilot.Bar(100, 103, 99, 101, 1),
                555: pilot.Bar(101, 104, 100, 102, 1)}
        self.assertEqual(pilot.orb_entry(bars), 560)

    def test_round_trip_charges_both_sides_and_stock_sell_tax(self):
        self.assertAlmostEqual(pilot.day_return(100, 100, pilot.cost("005930", "base")),
                               0.9975 / 1.0005 - 1)
        self.assertAlmostEqual(pilot.day_return(100, 100, pilot.cost("069500", "base")),
                               0.9995 / 1.0005 - 1)

    def test_first_eligible_midmonth_session_is_invested(self):
        calendar = [(date(2026, 6, 12) + timedelta(days=i)).isoformat() for i in range(23)]
        daily = {s: dict.fromkeys(calendar, (100, 100, 100)) for s in pilot.SYMBOLS}
        rows = [r for r in pilot.daily_run(daily, calendar)
                if r["strategy"] == "portfolio_market" and r["cost"] == "base"]
        self.assertEqual(rows[0]["date"], "2026-07-02")
        self.assertEqual(rows[0]["trades"], 1)
        self.assertAlmostEqual(rows[0]["exposure"], 1)
        self.assertLess(rows[0]["return"], 0)
        self.assertEqual(rows[1]["trades"], 0)

    def test_drawdown_includes_initial_equity_and_nontrading_day(self):
        rows = [pilot.series_row(f"2026-10-{d}", "orb", "base", 0, r, 0, 0, 0, "")
                for d, r in [(26, -0.03), (27, 0), (28, 0.01)]]
        metrics = pilot.performance(rows)
        self.assertEqual(metrics["days"], 3)
        self.assertAlmostEqual(metrics["max_drawdown"], -0.03)

    def test_buy_and_hold_trades_only_at_endpoints_and_pays_both_fees(self):
        calendar = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(63)]
        daily = {s: dict.fromkeys(calendar, (100, 100, 100)) for s in pilot.SYMBOLS}
        rows = [r for r in pilot.daily_run(daily, calendar, initial_date=pilot.TEST_START, liquidate=True)
                if r["strategy"] == "stock_buy_hold" and r["cost"] == "base"]
        self.assertEqual((rows[0]["date"], rows[-1]["date"]), (pilot.TEST_START, pilot.END))
        self.assertEqual([row["trades"] for row in rows if row["trades"]], [10, 10])
        net = pilot.cumulative([row["return"] for row in rows])
        self.assertAlmostEqual(net, pilot.day_return(100, 100, pilot.cost("005930", "base")))
