"""Refresh recent P/E references without splicing incompatible histories.

Keep FactSet's dated consensus reports, ETF-weighted estimates and the original
historical index series separate, including during publication gaps.
"""

import csv
import math
import re
import time
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
HISTORY_FILE = DATA_DIR / "valuation_reference_history.csv"
LATEST_FILE = DATA_DIR / "valuation_latest.csv"
ET = ZoneInfo("America/New_York")
FACTSET_ROOT = ("https://advantage.factset.com/hubfs/Website/Resources%20Section/"
                "Research%20Desk/Earnings%20Insight/")
NDX_URL = "https://historyofmarket.com/api/ndx/forward-pe.json"
SPX_URL = "https://historyofmarket.com/api/sp500/forward-pe.json"
FACTSET = "factset-sp500-ntm"
NDX_ETF = "hom-ndx-etf-fy1fy2"
SPX_ETF = "hom-sp500-etf-fy1fy2"
SOURCE_IDS = (FACTSET, NDX_ETF)
MAX_AGE_DAYS = 14
COLUMNS = ["SourceId", "Index", "Date", "DateType", "ForwardPE", "Kind",
           "Source", "SourceURL", "Method", "FetchedAt"]
MONTH_DATE = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}"


def parse_factset(text, url, today):
    text = re.sub(r"\s+", " ", text).replace("–", "-").replace("−", "-")
    date_match = re.search(r"EARNINGS INSIGHT\s+(" + MONTH_DATE + r")", text)
    value_match = re.search(
        r"Valuation:\s+The forward\s+12\s*-\s*month P/E ratio for the S&P 500 is\s+(\d+(?:\.\d+)?)",
        text, re.IGNORECASE)
    if not date_match or not value_match:
        raise ValueError("FactSet report date or S&P 500 forward 12-month P/E not found")
    report_date = datetime.strptime(date_match[1], "%B %d, %Y").date()
    value = float(value_match[1])
    if report_date > today or not 1 < value < 100:
        raise ValueError("Invalid or future-dated FactSet observation")
    return {"SourceId": SOURCE_IDS[0], "Index": "S&P 500", "Date": report_date.isoformat(),
            "DateType": "报告日期", "ForwardPE": value, "Kind": "未来12个月一致预期（周报）",
            "Source": "FactSet Earnings Insight", "SourceURL": url,
            "Method": "FactSet 周报原值；日期为报告发布日期，不代表当天收盘后的实时估值。"}


def fetch_factset(today, session):
    friday = today - timedelta(days=(today.weekday() - 4) % 7)
    errors = []
    # Thursday covers holiday publication shifts; dated PDFs also avoid stale
    # redirects from a generic latest-report URL. Do not infer a report date.
    for week in range(4):
        for offset in (0, 1):
            date = friday - timedelta(days=7 * week + offset)
            url = FACTSET_ROOT + f"EarningsInsight_{date:%m%d%y}.pdf"
            for attempt in range(2):
                try:
                    response = session.get(url, timeout=(8, 25))
                    if response.status_code == 404:
                        break
                    response.raise_for_status()
                    if not response.content.startswith(b"%PDF"):
                        raise ValueError("Expected a PDF report")
                    reader = PdfReader(BytesIO(response.content))
                    row = parse_factset(reader.pages[0].extract_text(), url, today)
                    if row["Date"] != date.isoformat():
                        raise ValueError("PDF publication date differs from requested archive date")
                    return [row]
                except Exception as exc:
                    errors.append(str(exc))
                    print(f"FactSet {date} attempt {attempt + 1}: {exc}", flush=True)
                    if attempt == 0:
                        time.sleep(1)
    raise RuntimeError("No valid recent FactSet report: " + "; ".join(errors[-2:]))


def parse_etf(payload, today, source_id):
    label, index, url = {
        NDX_ETF: ("Nasdaq 100", "Nasdaq-100", NDX_URL),
        SPX_ETF: ("S&P 500", "S&P 500", SPX_URL),
    }[source_id]
    if not re.match(re.escape(label) + r"\b", str(payload.get("label", ""))):
        raise ValueError(f"Unexpected index in {index} P/E response")
    # The provider renamed both fields in December 2026. Validate the method
    # and basis as a pair so an unrelated 12-month series cannot slip through.
    method = " ".join(str(payload.get("source", {}).get("forwardOwnMethod", "")).lower().split())
    if "fy1/fy2" in method and "etf" in method:
        basis = "dl-blended-fy1fy2"
    elif ("consensus net income for the current and the next fiscal year" in method
          and "blended to twelve months" in method and "weighted by published etf holdings" in method):
        basis = "blended-forward-12m"
    else:
        raise ValueError(f"{index} estimate methodology changed or is missing")
    points = payload.get("forwardOwn", [])
    if not points:
        raise ValueError(f"No independent {index} forward estimate series")
    rows = []
    seen = set()
    for point in points:
        date = datetime.strptime(point["date"], "%Y-%m-%d").date()
        value = float(point["value"])
        if point.get("basis") != basis:
            raise ValueError(f"Unknown {index} estimate basis")
        if date in seen or date > today or not math.isfinite(value) or not 1 < value < 100:
            raise ValueError(f"Duplicate, invalid or future-dated {index} estimate")
        seen.add(date)
        rows.append({"SourceId": source_id, "Index": index, "Date": date.isoformat(),
                     "DateType": "观测日期", "ForwardPE": value, "Kind": "ETF权重估算",
                     "Source": "History of Market · 美股编年史", "SourceURL": url,
                     "Method": "使用ETF公开权重及FY1/FY2盈利一致预期估算未来12个月P/E；与终端历史序列分开记录。"})
    return rows


def parse_ndx(payload, today):
    return parse_etf(payload, today, NDX_ETF)


def fetch_ndx(today, session):
    response = session.get(NDX_URL, timeout=(8, 20))
    response.raise_for_status()
    return parse_ndx(response.json(), today)


def fetch_spx_estimates(today, session):
    response = session.get(SPX_URL, timeout=(8, 20))
    response.raise_for_status()
    return parse_etf(response.json(), today, SPX_ETF)


def merge_rows(cached, fresh):
    # Source identity is part of the key: a newer proxy never overwrites the
    # other source's observation or the model's risk_source_* files.
    by_key = {(row["SourceId"], row["Date"]): row for row in cached}
    by_key.update({(row["SourceId"], row["Date"]): row for row in fresh})
    return [by_key[key] for key in sorted(by_key)]


def write_rows(path, rows):
    temp = path.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def main():
    now = datetime.now(ET)
    cached = []
    if HISTORY_FILE.exists():
        with HISTORY_FILE.open(newline="", encoding="utf-8") as handle:
            cached = list(csv.DictReader(handle))
    history = cached
    with requests.Session() as session:
        session.headers["User-Agent"] = "Mozilla/5.0 (compatible; my-index/1.0)"
        def refresh(source_id, fetcher):
            nonlocal history
            try:
                rows = fetcher(now.date(), session)
                for row in rows:
                    row["FetchedAt"] = now.isoformat(timespec="seconds")
                history = merge_rows(history, rows)
            except Exception as exc:
                print(f"{source_id}: {exc}", flush=True)
                return False
            return True

        def newest(source_id):
            return max((row for row in history if row["SourceId"] == source_id),
                       key=lambda row: row["Date"], default=None)

        sp_ok = refresh(FACTSET, fetch_factset)
        sp = newest(FACTSET)
        # The weekly report sometimes skips two consecutive holiday weeks.
        # Select one entire alternate series, never re-date an older report.
        if not sp or (now.date() - datetime.fromisoformat(sp["Date"]).date()).days > MAX_AGE_DAYS:
            backup_ok = refresh(SPX_ETF, fetch_spx_estimates)
            backup = newest(SPX_ETF)
            if backup and (not sp or backup["Date"] > sp["Date"]):
                sp, sp_ok = backup, backup_ok
                print("S&P 500: using a separately dated ETF estimate during a reporting gap.")
        ndx_ok = refresh(NDX_ETF, fetch_ndx)
        ndx = newest(NDX_ETF)
        for name, row, ok in [("S&P 500", sp, sp_ok), ("Nasdaq-100", ndx, ndx_ok)]:
            if not row:
                raise RuntimeError(f"{name}: no valid valuation reference")
            if not ok:
                print(f"{name}: using local cache through {row['Date']}", flush=True)
    latest = [sp, ndx]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    write_rows(HISTORY_FILE, history)
    write_rows(LATEST_FILE, latest)
    for row in latest:
        print(f"{row['Index']}: {float(row['ForwardPE']):.2f}x; {row['DateType']} "
              f"{row['Date']}; {row['Source']} ({row['Kind']})")


if __name__ == "__main__":
    main()
