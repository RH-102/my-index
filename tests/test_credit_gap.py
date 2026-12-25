import contextlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update_risk_v2 as source
import update_risk_v3 as risk


def bulk_response(rows):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("WS_CREDIT_GAP_csv_col.csv",
                         "Series,2025-Q4,2026-Q1,2026-Q2\n" + rows)
    return Mock(content=payload.getvalue())


class CreditGapTests(unittest.TestCase):
    def test_outage_uses_only_us_gap_and_converts_to_quarter_ends(self):
        response = bulk_response("Q:US:P:A:A,150,151,152\n"
                                 "Q:CA:P:A:C,3,4,5\n"
                                 "Q:US:P:A:C,,-9.5505,-9.4095\n")
        with patch.object(source.requests, "get", side_effect=[
                requests.HTTPError("503"), requests.HTTPError("503"), response]) as get, \
                patch.object(source.time, "sleep"), contextlib.redirect_stdout(io.StringIO()) as log:
            frame = source.fetch_bis_credit_gap()
        self.assertEqual(get.call_args.args[0], source.BIS_GAP_BULK_URL)
        self.assertEqual(frame.Date.dt.strftime("%Y-%m-%d").tolist(), ["2026-03-31", "2026-06-30"])
        self.assertEqual(frame.Value.tolist(), [-9.5505, -9.4095])
        self.assertNotIn("using local cache", log.getvalue())

    def test_invalid_bulk_never_becomes_a_successful_update(self):
        for data in ("Q:US:P:A:B,1,2,3\n", "Q:US:P:A:C,1,2,3\n" * 2,
                     "Q:US:P:A:C,,,\n", "Q:US:P:A:C,1,2,inf\n"):
            with self.subTest(data=data), patch.object(source.requests, "get",
                                                       return_value=bulk_response(data)):
                with self.assertRaises(ValueError):
                    source.fetch_bis_credit_gap_bulk()

    def test_revisions_win_and_double_outage_still_reports_cache(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.multiple(risk, DATA_DIR=Path(folder), CACHE_CREDIT_GAP=Path(folder) / "gap.csv"), \
                contextlib.redirect_stdout(io.StringIO()) as log:
            original = pd.DataFrame({"Date": pd.date_range("1990-03-31", periods=120, freq="QE"),
                                     "Value": range(120)})
            original.to_csv(risk.CACHE_CREDIT_GAP, index=False)
            revised = original.assign(Value=-original.Value)
            with patch.object(source, "fetch_bis_credit_gap", return_value=revised):
                result = risk.fetch_credit_gap_cached()
            self.assertEqual(result.Value.tolist(), revised.Value.tolist())
            before = risk.CACHE_CREDIT_GAP.read_bytes()
            with patch.object(source.requests, "get", side_effect=requests.HTTPError("503")), \
                    patch.object(source.time, "sleep"):
                cached = risk.fetch_credit_gap_cached()
            self.assertIn("using local cache", log.getvalue())
            self.assertEqual(cached.Value.tolist(), revised.Value.tolist())
            self.assertEqual(risk.CACHE_CREDIT_GAP.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
