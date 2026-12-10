import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import refresh_dashboard as refresh
import update_top100 as top

FIELDS = {"Symbol", "Company Name", "Market Cap"}


def page(start, size, total=500, combined=True):
    headings = ("<th># Rank</th><th>Company</th>" if combined else
                "<th>No.</th><th>Symbol</th><th>Company Name</th>")
    rows = []
    for rank in range(start, start + size):
        sym = "BRK.B" if rank == 1 else f"T{rank}"
        name = f"Company {rank} &amp; Co."
        company = (f'<td><a href="/stocks/{sym.lower()}/"><span>{name}</span>'
                   f'<span>{sym}</span></a></td>' if combined else
                   f'<td>{sym}</td><td>{name}</td>')
        rows.append(f'<tr><td>{rank}</td>{company}<td>{2000 - rank}B</td></tr>')
    return (f'<h2>{total:,} Stocks</h2><table><thead><tr>{headings}<th>Market Cap</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table>')


class StockTables(unittest.TestCase):
    def test_delayed_daily_capture_uses_last_closed_session_only(self):
        from datetime import datetime, date
        cases = [
            ("2026-12-09T03:00:00-05:00", date(2026, 12, 8)),
            ("2026-12-09T04:00:00-05:00", date(2026, 12, 8)),
            ("2026-12-09T06:25:00-05:00", date(2026, 12, 8)),
            ("2026-12-09T09:14:00-05:00", date(2026, 12, 8)),
            ("2026-12-09T09:15:00-05:00", None),
            ("2026-12-09T09:30:00-05:00", None),
            ("2026-12-09T15:00:00-05:00", None),
            ("2026-12-09T16:31:00-05:00", date(2026, 12, 9)),
            ("2026-12-06T12:00:00-05:00", date(2026, 12, 4)),
            ("2026-11-27T13:31:00-05:00", date(2026, 11, 27)),
        ]
        for instant, expected in cases:
            with self.subTest(instant=instant):
                self.assertEqual(top.daily_capture_date(datetime.fromisoformat(instant)), expected)


    def test_delayed_capture_requires_matching_regular_close_prices(self):
        from datetime import date
        import pandas as pd
        day = date(2026, 12, 9)
        table = pd.DataFrame({"Symbol": ["AAPL", "NVDA"], "Stock Price": ["352.27", "132.82"]})
        with patch.object(top, "fetch_snapshot_close_prices", return_value={"AAPL": 352.27, "NVDA": 132.82}):
            top.verify_regular_close(table, "NASDAQ", day)
            with self.assertRaises(ValueError):
                top.verify_regular_close(table.assign(**{"Stock Price": ["348.46", "134.00"]}), "NASDAQ", day)
            with self.assertRaises(ValueError):
                top.verify_regular_close(table.iloc[:1], "NASDAQ", day)
        with patch.object(top, "fetch_snapshot_close_prices", return_value={"AAPL": 352.27}):
            with self.assertRaises(ValueError):
                top.verify_regular_close(table, "NASDAQ", day)

    def test_both_formats_preserve_company_and_share_class(self):
        for combined in (True, False):
            table = top.parse_stock_table(page(1, 1, combined=combined), FIELDS)
            self.assertEqual(table.iloc[0]["Symbol"], "BRK.B")
            self.assertEqual(table.iloc[0]["Company Name"], "Company 1 & Co.")
            self.assertEqual(table.iloc[0]["Market Cap"], "1999B")

    def test_wrong_company_link_or_missing_cap_column_is_rejected(self):
        for bad in [page(1, 1).replace("/brk.b/", "/abc/"),
                    page(1, 1).replace("Market Cap", "Price")]:
            with self.assertRaises(ValueError):
                top.parse_stock_table(bad, FIELDS)

    def test_compact_pagination(self):
        responses = [Mock(text=page(i, 100)) for i in (1, 101)]
        with patch.object(top.SESSION, "get", side_effect=responses) as get:
            result = top.fetch_exchange("NASDAQ", top.SOURCES["NASDAQ"])
        self.assertEqual(len(result), 200)
        self.assertEqual(result.iloc[124]["MarketCap"], 1875e9)
        self.assertTrue(get.call_args.args[0].endswith("?page=2"))

    @patch.object(top.time, "sleep")
    def test_mixed_page_sizes_restart_instead_of_skipping_ranks(self, sleep):
        responses = [Mock(text=page(1, 100))]
        responses.append(Mock(text=page(501, 10, combined=False)))
        responses.append(Mock(text=page(1, 500, combined=False)))
        with patch.object(top.SESSION, "get", side_effect=responses):
            result = top.fetch_exchange("NYSE", top.SOURCES["NYSE"])
        self.assertEqual(len(result), 500)
        self.assertEqual(result.iloc[100]["Symbol"], "T101")

    @patch.object(top.time, "sleep")
    def test_repeated_page_fails_closed(self, sleep):
        with patch.object(top.SESSION, "get", return_value=Mock(text=page(1, 100))):
            with self.assertRaisesRegex(RuntimeError, "分页排名不连续"):
                top.fetch_exchange("NASDAQ", top.SOURCES["NASDAQ"])

    def test_financials_finish_on_exact_or_short_last_page(self):
        for size in (100, 25):
            total = 100 + size
            responses = [Mock(text=page(1, 100, total)), Mock(text=page(101, size, total))]
            with patch.object(top.SESSION, "get", side_effect=responses):
                symbols, names = top.fetch_financial_identifiers()
            self.assertEqual(len(symbols), total)
            self.assertEqual(len(names), total)

    def test_early_short_financials_page_is_not_complete(self):
        responses = [Mock(text=page(1, 100)), Mock(text=page(101, 15))] * 2
        with patch.object(top.SESSION, "get", side_effect=responses):
            with self.assertRaisesRegex(ValueError, "金融板块行数不符"):
                top.fetch_financial_identifiers()

    def test_sector_overlap_restarts_all_pages(self):
        first = page(1, 100, 200, combined=False)
        second = page(101, 100, 200, combined=False)
        pages = [first, second.replace("T101", "T100"), first, second]
        with patch.object(top.SESSION, "get", side_effect=[Mock(text=p) for p in pages]) as get:
            symbols, _ = top.fetch_financial_identifiers()
        self.assertEqual(len(symbols), 200)
        self.assertIn("page=1&v=", get.call_args_list[2].args[0])
        self.assertIn("page=2&v=", get.call_args_list[3].args[0])

    def test_failure_preserves_previous_list_and_reports_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "top100_history.csv"
            dest.write_text("original")
            def fail(args, **kwargs):
                dest.write_text("partial")
                return subprocess.CompletedProcess(args, 1, "Traceback\nValueError: 行情表缺少必要列\n")
            with patch.object(refresh, "DATA_DIR", Path(tmp)), patch("builtins.print"):
                report = refresh.run_module("top125", runner=fail)
            self.assertEqual(report["state"], "failed")
            self.assertEqual(report["error"], "行情表缺少必要列")
            self.assertEqual(dest.read_text(), "original")
