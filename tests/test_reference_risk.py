import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reference_risk as rr
import update_allocation as allocation
import update_risk as risk


class ReferenceRiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.now = datetime(2026, 12, 28, 18, tzinfo=risk.TIMEZONE)
        self.original = pd.DataFrame({"Date": pd.date_range(end="2026-08-05", periods=400),
                                      "Value": 20.0})
        self.yields = pd.DataFrame({"Date": pd.date_range("2025-06-01", "2026-12-28"), "Value": 2.0})
        self.yields = self.yields[~self.yields.Date.eq("2026-12-25")].copy()
        self.yields.loc[self.yields.Date.gt("2026-12-25"), "Value"] = 9.0
        self.write("risk_source_dfii10", self.yields)
        rows = []
        for index, (key, cushion, summary) in rr.INDICES.items():
            self.write(f"risk_source_{key}_forward_pe", self.original)
            rows.extend([risk.summary_row(summary, 3, "", "")] + [
                risk.metric_row(name, "old", "old", "old", 3, "2026-08-05", "original", "", "")
                for name in [index + " Forward P/E", cushion]])
        self.write("risk_dashboard", pd.DataFrame(rows))
        dates = ["2026-09-18", "2026-10-09", "2026-11-13", "2026-11-20", "2026-12-18"]
        self.refs = pd.DataFrame(
            [(rr.FACTSET, "S&P 500", day, 20.) for day in dates] +
            [(rr.NDX_ETF, "Nasdaq-100", "2026-12-25", 20.)],
            columns=["SourceId", "Index", "Date", "ForwardPE"])
        self.save_refs()

    def write(self, name, frame):
        frame.to_csv(self.data / f"{name}.csv", index=False)

    def save_refs(self):
        self.write("valuation_reference_history", self.refs)
        self.write("valuation_latest", self.refs.drop_duplicates("Index", keep="last"))

    def publish(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rr.publish(self.data, self.now)
        return pd.read_csv(self.data / "risk_dashboard.csv").set_index("Indicator")

    def test_backfill_is_separate_and_uses_prior_yield_and_original_risk_rules(self):
        old = self.data / "risk_source_nasdaq_forward_pe.csv"
        before = old.read_bytes()
        dashboard = self.publish()
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(dashboard.loc["Nasdaq Cushion", "CurrentValue"], "3.00%")
        self.assertIn("DFII10 2026-12-24", dashboard.loc["科技/AI估值风险", "DataDate"])
        self.assertEqual(dashboard.loc["科技/AI估值风险", "RatingLevel"], 3)
        self.assertIn("参考估算", dashboard.loc["整体美股估值风险", "Source"])
        self.assertIn("1M --", dashboard.loc["Nasdaq Cushion", "RecentChange"])
        self.assertIn("3M 0.00x", dashboard.loc["S&P 500 Forward P/E", "RecentChange"])
        self.assertEqual(len(pd.read_csv(self.data / "risk_reference_history.csv")), 18)

    def test_original_has_priority_and_stale_alternate_cannot_activate_rating(self):
        original = self.original.copy()
        original.loc[len(original)] = [pd.Timestamp("2026-12-24"), 24.]
        self.write("risk_source_nasdaq_forward_pe", original)
        self.refs = self.refs[self.refs.Date.ne("2026-12-18")]
        self.save_refs()
        dashboard = self.publish()
        self.assertEqual(dashboard.loc["科技/AI估值风险", "Source"], "Composite")
        self.assertEqual(dashboard.loc["整体美股估值风险", "Source"], "Composite")

    def test_no_future_duplicate_or_inconsistent_inputs(self):
        for day in ("2026-12-29", "2026-09-18"):
            with self.subTest(day=day), self.assertRaises(ValueError):
                rr.series(pd.DataFrame({"Date": ["2026-09-18", day], "Value": [17, 18]}), self.now.date())
        self.refs.loc[0, "ForwardPE"] = -12
        self.save_refs()
        with self.assertRaises(ValueError):
            self.publish()

    def test_allocation_uses_only_factset_and_the_preceding_close(self):
        past = pd.DataFrame({"Date": pd.bdate_range("2025-01-01", "2026-12-08"), "Value": 7000.})
        self.write("risk_source_sp500_price", past)
        prices = pd.DataFrame({"Date": pd.bdate_range("2026-08-12", "2026-12-28"), "SP500Close": 7200.})
        prices.loc[prices.Date.eq("2026-12-18"), "SP500Close"] = 7400.
        self.write("benchmark_history", prices)
        _, eps = allocation.factset_inputs(self.data, self.now, "2026-12-28")
        self.assertEqual(eps.ForwardEPS.iloc[-1], 360.)
        self.assertEqual(str(eps.PriceDate.iloc[-1].date()), "2026-12-17")
        with self.assertRaises(ValueError):
            allocation.factset_inputs(self.data, self.now, "2026-12-29")
        for date, source in [("2026-10-01", rr.FACTSET), ("2026-09-18", rr.SPX_ETF)]:
            self.refs.loc[0, "Date"] = date
            self.refs.loc[self.refs.Index.eq("S&P 500"), "SourceId"] = source
            self.save_refs()
            with self.subTest(source=source), self.assertRaises(ValueError):
                allocation.factset_inputs(self.data, self.now, "2026-12-28")
