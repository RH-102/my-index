from datetime import date, datetime, timedelta
import math
from pathlib import Path
from zoneinfo import ZoneInfo
import re
import time

from lxml import html
import pandas as pd
import pandas_market_calendars as mcal
import requests
import yfinance as yf


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUTPUT_FILE = DATA_DIR / "top100_history.csv"
OFFICIAL_CHECK_FILE = DATA_DIR / "official_share_checks.csv"

START_YEAR = 2026
QUARTER_MONTHS = [2, 5, 8, 11]
SNAPSHOT_DATE_OVERRIDES = {date(2026, 11, 30): date(2026, 12, 2)}
LATEST_KEY = "Latest"
TIMEZONE = ZoneInfo("America/New_York")
LIST_SIZE = 125
RULE_VERSION = "3-official-shares-on-snapshot-day"

SOURCES = {
    "NASDAQ": "https://stockanalysis.com/list/nasdaq-stocks/",
    "NYSE": "https://stockanalysis.com/list/nyse-stocks/",
}

FINANCIALS_URL = "https://stockanalysis.com/stocks/sector/financials/"

COLUMNS = [
    "SnapshotDate",
    "DataDate",
    "Status",
    "ListType",
    "RuleVersion",
    "Rank",
    "Company",
    "Symbol",
    "Exchange",
    "MarketCap",
    "MarketCapDisplay",
    "Source",
]

LIST_TYPES = [
    "All",
    "ExFinancials",
]

OFFICIAL_CHECK_COLUMNS = [
    "SnapshotDate",
    "Symbol",
    "OfficialSharesOutstanding",
    "ADRRatio",
    "ListedShareEquivalent",
    "SharesSourceURL",
    "SharesSourceDate",
    "VerifiedAt",
    "Notes",
]


def headers():
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/151.0 Safari/537.36"
        )
    }


def parse_market_cap(value):
    if pd.isna(value):
        return None

    text = str(value).strip().replace("$", "").replace(",", "")
    if not text or text in {"-", "N/A", "nan"}:
        return None

    multiplier = 1.0
    suffix = text[-1].upper()

    if suffix in {"T", "B", "M", "K"}:
        text = text[:-1]
        multiplier = {
            "T": 1e12,
            "B": 1e9,
            "M": 1e6,
            "K": 1e3,
        }[suffix]

    try:
        return float(text) * multiplier
    except ValueError:
        return None


def format_market_cap(value):
    value = float(value)

    if value >= 1e12:
        return f"${value / 1e12:.2f}T"
    if value >= 1e9:
        return f"${value / 1e9:.2f}B"
    if value >= 1e6:
        return f"${value / 1e6:.2f}M"
    return f"${value:,.0f}"


def normalize_company_name(name):
    return re.sub(r"[^a-z0-9]+", "", str(name).lower())


# Keep the provider's layout consistent across pages where it uses cookies.
SESSION = requests.Session()
TABLE_ALIASES = {
    "symbol": "Symbol", "ticker": "Symbol",
    "companyname": "Company Name", "company": "Company Name", "name": "Company Name",
    "marketcap": "Market Cap", "marketcapitalization": "Market Cap",
    "stockprice": "Stock Price", "price": "Stock Price",
    "no": "Rank", "rank": "Rank", "#": "Rank",
}


def cell_text(cell):
    # The compact layout uses adjacent spans with no whitespace between them.
    return " ".join(" ".join(cell.itertext()).split())


def split_company(cell):
    # Do not guess tickers from company names. Check the visible symbol
    # against the linked stock, retaining the displayed share-class notation.
    links = cell.xpath(".//a[@href]")
    if len(links) != 1:
        raise ValueError("公司列缺少唯一的股票链接")
    match = re.fullmatch(
        r"(?:https://stockanalysis\.com)?/stocks/([a-z0-9.-]+)/?", links[0].get("href"), re.I
    )
    if not match:
        raise ValueError("无法识别公司列的股票链接")
    ticker = match[1].upper().replace("-", ".")
    parts = cell_text(cell).split()
    if len(parts) >= 2:
        for pos in (-1, 0):
            if parts[pos].upper().replace("-", ".") == ticker:
                symbol = parts.pop(pos).upper()
                return " ".join(parts), symbol
    raise ValueError(f"公司列与股票链接的代码不一致 ({ticker})")


def parse_stock_table(markup, required_columns):
    document = html.fromstring(markup)
    seen = []
    for table in document.xpath("//table"):
        rows = table.xpath("./thead/tr | ./tbody/tr | ./tr")
        if len(rows) < 2:
            continue
        names = [cell_text(c) for c in rows[0].xpath("./th | ./td")]
        seen.append(names)
        columns = [TABLE_ALIASES.get(re.sub(r"[^a-z]", "", n.lower()) or n, n)
                   for n in names]
        merged = "Company Name" in columns and "Symbol" not in columns
        if not required_columns <= (set(columns) | ({"Symbol"} if merged else set())):
            continue
        fields = [(i, key) for i, key in enumerate(columns) if key in required_columns or key == "Rank"]
        if len({key for _, key in fields}) != len(fields):
            raise ValueError("行情表包含重复的列")
        records = []
        for row in rows[1:]:
            cells = row.xpath("./td | ./th")
            if len(cells) != len(columns):
                raise ValueError("股票表行列数不匹配")
            record = {key: cell_text(cells[i]) for i, key in fields}
            if merged:
                record["Company Name"], record["Symbol"] = split_company(cells[columns.index("Company Name")])
            record["Symbol"] = record["Symbol"].upper()
            if not record["Symbol"] or not normalize_company_name(record["Company Name"]):
                raise ValueError("股票代码或公司名称缺失")
            records.append(record)
        result = pd.DataFrame(records)
        # The sector list must cover all pages, even when its last page is full.
        for heading in document.xpath("//h2"):
            total = re.fullmatch(r"([\d,]+) (?:Stocks|Companies)", cell_text(heading), re.I)
            if total:
                result.attrs["total"] = int(total[1].replace(",", ""))
                break
        print(f"StockAnalysis: {len(result)} rows, {'combined' if merged else 'separate'} company/symbol")
        return result
    raise ValueError(f"行情表缺少必要列，收到 {str(seen)[:160]}")


def read_stock_table(url, required_columns, start=1):
    last_error = None
    for attempt in range(3):
        try:
            response = SESSION.get(
                url, headers={**headers(), "Accept": "text/html",
                              "Cache-Control": "no-cache"}, timeout=(8, 20),
            )
            response.raise_for_status()
            table = parse_stock_table(response.text, required_columns)
            # Reject repeated pages and gaps if the server switches layouts.
            if "Rank" in table:
                ranks = [int(v.replace(",", "")) for v in table["Rank"]]
                if ranks != list(range(start, start + len(table))):
                    last_error = ValueError(f"分页排名不连续，应从第 {start} 名开始，实际从第 {ranks[0]} 名开始")
                    break  # Restart the list instead of repeatedly reading a mismatched page.
            elif start != 1:
                raise ValueError("缺少排名，无法核验分页")
            return table
        except Exception as exc:
            last_error = exc
            print(f"Stock table attempt {attempt + 1}/3 failed at {url}: {exc}", flush=True)
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"StockAnalysis 表格读取失败 ({url})，{last_error}") from last_error


def verify_regular_close(table, exchange, snapshot_date):
    """Check source list prices against independent dated regular-session closes."""
    anchors = {"NASDAQ": {"AAPL", "NVDA"}, "NYSE": {"JPM", "TSM"}}[exchange]
    rows = table[table["Symbol"].isin(anchors)]
    if set(rows["Symbol"]) != anchors or len(rows) != len(anchors):
        raise ValueError(f"{exchange}: missing close-verification anchors")
    prices = fetch_snapshot_close_prices(anchors, snapshot_date)
    for _, row in rows.iterrows():
        ticker = row["Symbol"]
        quoted = parse_market_cap(row["Stock Price"])
        close = prices.get(ticker)
        if (quoted is None or close is None or not math.isfinite(quoted)
                or not math.isfinite(close) or close <= 0
                or not math.isclose(quoted, close, rel_tol=0, abs_tol=0.011)):
            raise ValueError(f"{exchange}: {ticker} list price {quoted} does not match {snapshot_date} regular close {close}")
    print(f"{exchange}: verified {snapshot_date} regular closes for {', '.join(sorted(anchors))}.")


def fetch_exchange(exchange, url, verify_date=None):
    # The classic list has 500 rows. The compact view serves only 100 per
    # page, so collect consecutive pages before applying the original rules.
    columns = {"Symbol", "Company Name", "Market Cap"}
    if verify_date is not None:
        columns.add("Stock Price")
    first = read_stock_table(url, columns)
    if verify_date is not None:
        verify_regular_close(first, exchange, verify_date)
    pages = [first]
    count = len(first)
    for page in range(2, 11):
        if count >= LIST_SIZE:
            break
        try:
            more = read_stock_table(f"{url}?page={page}", columns, start=count + 1)
        except RuntimeError as exc:
            # Some servers serve the compact list only at the base URL.
            # Restart with a full first page instead of joining ranks 1-100
            # to 501-1000, which would silently omit eligible companies.
            print(f"{exchange}: {exc}. Restarting with an explicit first page.")
            full = read_stock_table(f"{url}?page=1", columns)
            if len(full) < LIST_SIZE:
                raise
            if verify_date is not None:
                verify_regular_close(full, exchange, verify_date)
            pages = [full]
            break
        pages.append(more)
        count += len(more)
    table = pd.concat(pages, ignore_index=True)
    if table["Symbol"].duplicated().any():
        raise ValueError(f"{exchange} 行情表含有重复股票代码")
    table = table.rename(columns={"Company Name": "Company"})
    table["Exchange"] = exchange
    table["MarketCap"] = table["Market Cap"].map(parse_market_cap)
    if len(table) < LIST_SIZE or not table["MarketCap"].map(
            lambda v: pd.notna(v) and math.isfinite(v) and v > 0).all():
        raise ValueError(f"{exchange} 行情表不足 {LIST_SIZE} 行或包含无效市值")
    print(f"{exchange}: {len(table)} valid symbols")
    return table[["Symbol", "Company", "Exchange", "MarketCap"]]


def fetch_financial_identifiers():
    # Cached pages can reflect different trading sessions. Never union a
    # partial attempt with a retry: request the entire sector list again.
    try:
        return read_financial_pages()
    except (ValueError, RuntimeError) as exc:
        print(f"Restarting financial-sector pagination: {exc}", flush=True)
        return read_financial_pages(f"&v={int(time.time())}")


def read_financial_pages(refresh_query=""):
    financial_symbols = set()
    financial_company_keys = set()
    first_page_size = None
    total = None
    count = 0

    for page in range(1, 21):
        url = f"{FINANCIALS_URL}?page={page}{refresh_query}"

        table = read_stock_table(url, {"Symbol", "Company Name"}, start=count + 1)
        if first_page_size is None:
            first_page_size = len(table)
            total = table.attrs.get("total")
        elif total is not None and table.attrs.get("total", total) != total:
            raise ValueError(f"金融板块第 {page} 页与首页的总行数不一致")
        count += len(table)
        symbols = set(table["Symbol"])
        repeats = (symbols & financial_symbols) | set(table.loc[table.Symbol.duplicated(), "Symbol"])
        if repeats:
            raise ValueError(f"金融板块第 {page} 页包含重复股票代码 {', '.join(sorted(repeats)[:5])}")
        financial_symbols.update(symbols)
        financial_company_keys.update(table["Company Name"].map(normalize_company_name))

        if total is not None:
            if count == total:
                break
            if count > total or len(table) < first_page_size:
                raise ValueError(f"金融板块行数不符，应有 {total} 行，收到 {count} 行")
        elif len(table) < first_page_size:
            break
    else:
        raise RuntimeError("Financial-sector pagination exceeded the safety limit")

    if len(financial_symbols) < 100 or len(financial_company_keys) < 100:
        raise RuntimeError(
            "Financial-sector company list looks incomplete."
        )

    print(
        f"Financial-sector symbols loaded: "
        f"{len(financial_symbols)}"
    )
    print(
        f"Financial-sector companies loaded: "
        f"{len(financial_company_keys)}"
    )

    return financial_symbols, financial_company_keys


def rank_list(frame):
    ranked = (
        frame
        .sort_values("MarketCap", ascending=False)
        .head(LIST_SIZE)
        .copy()
        .reset_index(drop=True)
    )

    if len(ranked) < LIST_SIZE:
        raise RuntimeError(
            f"Only {len(ranked)} companies were available; "
            f"{LIST_SIZE} are required."
        )

    ranked["Rank"] = range(1, LIST_SIZE + 1)
    ranked["MarketCapDisplay"] = ranked["MarketCap"].map(
        format_market_cap
    )

    return ranked[
        [
            "Rank",
            "Company",
            "Symbol",
            "Exchange",
            "MarketCap",
            "MarketCapDisplay",
        ]
    ]


def fetch_current_lists(verify_date=None):
    frames = []

    for exchange, url in SOURCES.items():
        print(f"Downloading {exchange} market-cap list...")
        frames.append(fetch_exchange(exchange, url, verify_date=verify_date))

    combined = pd.concat(frames, ignore_index=True)

    combined["Symbol"] = (
        combined["Symbol"]
        .astype(str)
        .str.strip()
        .str.upper()
    )

    combined["CompanyKey"] = combined["Company"].map(
        normalize_company_name
    )

    combined = combined.sort_values("MarketCap", ascending=False)
    combined = combined.drop_duplicates(
        subset=["CompanyKey"],
        keep="first",
    )

    financial_symbols, financial_company_keys = (
        fetch_financial_identifiers()
    )

    all_top125 = rank_list(combined)

    nonfinancial = combined[
        ~combined["Symbol"].isin(financial_symbols)
        & ~combined["CompanyKey"].isin(financial_company_keys)
    ].copy()

    ex_financials_top125 = rank_list(nonfinancial)

    # A smaller page size must not truncate either ranking after deduplication
    # and sector exclusions. The source is ranked by descending market cap.
    cutoff = ex_financials_top125.iloc[-1]["MarketCap"]
    for frame in frames:
        if frame.iloc[-1]["MarketCap"] >= cutoff:
            raise ValueError(f"{frame.iloc[0]['Exchange']} 行情范围不足以核验非金融榜第 125 名")

    return {
        "All": all_top125,
        "ExFinancials": ex_financials_top125,
    }


def quarter_end_dates(year):
    nyse = mcal.get_calendar("NYSE")
    dates = []

    for month in QUARTER_MONTHS:
        start = pd.Timestamp(year=year, month=month, day=1)
        end = start + pd.offsets.MonthEnd(1)

        schedule = nyse.schedule(
            start_date=start.date().isoformat(),
            end_date=end.date().isoformat(),
        )

        if schedule.empty:
            raise RuntimeError(
                f"No NYSE trading dates found for {year}-{month:02d}."
            )

        dates.append(schedule.index[-1].date())

    return [SNAPSHOT_DATE_OVERRIDES.get(day, day) for day in dates]


def market_closed_today(now):
    schedule = mcal.get_calendar("NYSE").schedule(
        start_date=now.date(), end_date=now.date()
    )
    return not schedule.empty and now >= schedule.iloc[-1]["market_close"] + timedelta(minutes=30)


def daily_capture_date(now):
    """Last completed NYSE session, only while a live list can represent its close.

    Overnight and premarket retries may recover yesterday's regular close.
    Premarket recovery additionally requires independent close-price checks.
    Never relabel a live intraday list as a past close.
    """
    now = now.astimezone(TIMEZONE)
    schedule = mcal.get_calendar("NYSE").schedule(
        start_date=now.date() - timedelta(days=14),
        end_date=now.date() + timedelta(days=14),
    )
    completed = schedule[schedule["market_close"] + timedelta(minutes=30) <= now]
    if completed.empty:
        return None
    day = completed.index[-1].date()
    following = schedule[schedule.index > completed.index[-1]]
    if following.empty:
        return None
    # Leave a buffer before the next regular session starts. The source
    # publishes extended-hours quotes separately from its regular list.
    cutoff = following.iloc[0]["market_open"] - timedelta(minutes=15)
    if now >= cutoff:
        return None
    return day


def make_snapshot(
    ranked,
    list_type,
    snapshot_date,
    data_date,
    status,
    source,
):
    snapshot = ranked.copy()
    snapshot.insert(0, "SnapshotDate", snapshot_date.isoformat())
    snapshot.insert(1, "DataDate", data_date.isoformat())
    snapshot.insert(2, "Status", status)
    snapshot.insert(3, "ListType", list_type)
    snapshot.insert(4, "RuleVersion", RULE_VERSION)
    snapshot["Source"] = source

    return snapshot[COLUMNS]


def empty_history():
    return pd.DataFrame(columns=COLUMNS)


def load_history():
    if not OUTPUT_FILE.exists():
        return empty_history()

    history = pd.read_csv(OUTPUT_FILE)

    if "ListType" not in history.columns:
        print(
            "Legacy Top-100 file detected. "
            "Rebuilding it as Top-125 with two list types."
        )
        return empty_history()

    for column in COLUMNS:
        if column not in history.columns:
            history[column] = None

    return history[COLUMNS]


def snapshot_rows(history, target_text, status=None):
    subset = history[
        history["SnapshotDate"].astype(str) == target_text
    ].copy()

    if status is not None:
        subset = subset[subset["Status"].astype(str) == status]

    return subset


def snapshot_is_complete(history, target_text):
    subset = snapshot_rows(history, target_text)

    if subset.empty:
        return False

    for list_type in LIST_TYPES:
        list_rows = subset[subset["ListType"] == list_type]

        if len(list_rows) != LIST_SIZE:
            return False

        if (list_rows["Status"] == "Temporary").any():
            versions = set(
                list_rows["RuleVersion"]
                .dropna()
                .astype(str)
            )
            if versions != {RULE_VERSION}:
                return False

    return True


def snapshot_is_official(history, target_text):
    subset = snapshot_rows(history, target_text, "Official")
    if subset.empty:
        return False

    return all(
        len(subset[subset["ListType"] == list_type]) == LIST_SIZE
        for list_type in LIST_TYPES
    )


def lists_from_snapshot_rows(rows):
    result = {}

    for list_type in LIST_TYPES:
        frame = rows[rows["ListType"].astype(str) == list_type].copy()
        if len(frame) != LIST_SIZE:
            return None

        frame["Rank"] = pd.to_numeric(frame["Rank"], errors="coerce")
        frame["MarketCap"] = pd.to_numeric(
            frame["MarketCap"], errors="coerce"
        )
        frame = frame.sort_values("Rank")

        result[list_type] = frame[
            [
                "Rank",
                "Company",
                "Symbol",
                "Exchange",
                "MarketCap",
                "MarketCapDisplay",
            ]
        ].copy()

    return result


def load_official_share_equivalents(snapshot_date, required_symbols):
    target_text = snapshot_date.isoformat()

    if not OFFICIAL_CHECK_FILE.exists():
        return {}, sorted(required_symbols), [
            f"{OFFICIAL_CHECK_FILE.name} does not exist."
        ]

    checks = pd.read_csv(OFFICIAL_CHECK_FILE)

    for column in OFFICIAL_CHECK_COLUMNS:
        if column not in checks.columns:
            checks[column] = None

    checks = checks[
        checks["SnapshotDate"].astype(str) == target_text
    ].copy()

    if checks.empty:
        return {}, sorted(required_symbols), []

    checks["Symbol"] = (
        checks["Symbol"]
        .astype(str)
        .str.strip()
        .str.upper()
    )

    checks = checks.drop_duplicates(
        subset=["Symbol"],
        keep="last",
    )

    equivalents = {}
    errors = []

    for symbol in sorted(required_symbols):
        row = checks[checks["Symbol"] == symbol]
        if row.empty:
            continue

        row = row.iloc[-1]
        source_url = str(row.get("SharesSourceURL", "") or "").strip()
        source_date = str(row.get("SharesSourceDate", "") or "").strip()

        if not source_url or source_url.lower() == "nan":
            errors.append(f"{symbol}: SharesSourceURL is missing.")
            continue

        if not source_date or source_date.lower() == "nan":
            errors.append(f"{symbol}: SharesSourceDate is missing.")
            continue

        listed_equivalent = pd.to_numeric(
            pd.Series([row.get("ListedShareEquivalent")]),
            errors="coerce",
        ).iloc[0]

        if pd.notna(listed_equivalent) and float(listed_equivalent) > 0:
            equivalents[symbol] = float(listed_equivalent)
            continue

        shares = pd.to_numeric(
            pd.Series([row.get("OfficialSharesOutstanding")]),
            errors="coerce",
        ).iloc[0]
        adr_ratio = pd.to_numeric(
            pd.Series([row.get("ADRRatio")]),
            errors="coerce",
        ).iloc[0]

        if pd.isna(shares) or float(shares) <= 0:
            errors.append(
                f"{symbol}: OfficialSharesOutstanding is missing/invalid."
            )
            continue

        if pd.isna(adr_ratio):
            adr_ratio = 1.0

        if float(adr_ratio) <= 0:
            errors.append(f"{symbol}: ADRRatio must be positive.")
            continue

        equivalents[symbol] = float(shares) / float(adr_ratio)

    missing = sorted(set(required_symbols) - set(equivalents))
    return equivalents, missing, errors


def yf_symbol(symbol):
    return str(symbol).strip().upper().replace(".", "-")


def fetch_snapshot_close_prices(symbols, snapshot_date):
    start = snapshot_date.isoformat()
    end = (snapshot_date + timedelta(days=1)).isoformat()

    symbol_map = {
        symbol: yf_symbol(symbol)
        for symbol in sorted(symbols)
    }

    prices = {}

    try:
        downloaded = yf.download(
            tickers=list(symbol_map.values()),
            start=start,
            end=end,
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            threads=True,
            progress=False,
            multi_level_index=True,
        )
    except Exception as exc:
        print(f"Batch price download failed: {exc}")
        downloaded = pd.DataFrame()

    for symbol, ticker in symbol_map.items():
        close_value = None

        try:
            if not downloaded.empty:
                if isinstance(downloaded.columns, pd.MultiIndex):
                    first_level = set(
                        downloaded.columns.get_level_values(0)
                    )
                    second_level = set(
                        downloaded.columns.get_level_values(1)
                    )

                    if ticker in first_level:
                        series = downloaded[ticker]["Close"].dropna()
                    elif ticker in second_level and "Close" in first_level:
                        series = downloaded["Close"][ticker].dropna()
                    else:
                        series = pd.Series(dtype=float)
                else:
                    series = downloaded.get("Close", pd.Series(dtype=float)).dropna()

                if not series.empty:
                    close_value = float(series.iloc[-1])
        except Exception:
            close_value = None

        if close_value is None:
            try:
                fallback = yf.Ticker(ticker).history(
                    start=start,
                    end=end,
                    auto_adjust=False,
                    actions=False,
                )
                if not fallback.empty and "Close" in fallback.columns:
                    series = pd.to_numeric(
                        fallback["Close"], errors="coerce"
                    ).dropna()
                    if not series.empty:
                        close_value = float(series.iloc[-1])
            except Exception as exc:
                print(f"Price lookup failed for {symbol}: {exc}")

        if close_value is not None and close_value > 0:
            prices[symbol] = close_value

    return prices


def build_verified_official_lists(snapshot_date, provisional_lists):
    required_symbols = set()

    for ranked in provisional_lists.values():
        required_symbols.update(
            ranked["Symbol"].astype(str).str.strip().str.upper().tolist()
        )

    equivalents, missing_shares, share_errors = (
        load_official_share_equivalents(
            snapshot_date,
            required_symbols,
        )
    )

    if share_errors:
        print("Official share-check validation errors:")
        for error in share_errors:
            print(f" - {error}")

    if missing_shares:
        print(
            f"Official share verification incomplete for "
            f"{snapshot_date.isoformat()}: "
            f"{len(missing_shares)} symbols still missing."
        )
        print("Missing official-share symbols: " + ", ".join(missing_shares))
        return None

    prices = fetch_snapshot_close_prices(
        required_symbols,
        snapshot_date,
    )

    missing_prices = sorted(required_symbols - set(prices))
    if missing_prices:
        print(
            "Official snapshot cannot be finalized because closing prices "
            "are missing for: "
            + ", ".join(missing_prices)
        )
        return None

    verified_lists = {}

    for list_type, ranked in provisional_lists.items():
        verified = ranked.copy()
        verified["Symbol"] = (
            verified["Symbol"]
            .astype(str)
            .str.strip()
            .str.upper()
        )

        verified["MarketCap"] = verified["Symbol"].map(
            lambda symbol: equivalents[symbol] * prices[symbol]
        )

        verified_lists[list_type] = rank_list(verified)

    return verified_lists


def replace_snapshot(history, target_text, snapshots):
    history = history[
        history["SnapshotDate"].astype(str) != target_text
    ].copy()

    if snapshots:
        history = pd.concat(
            [history] + snapshots,
            ignore_index=True,
        )

    return history


def main():
    now = datetime.now(TIMEZONE)
    today = now.date()
    history = load_history()
    can_capture_today = market_closed_today(now)

    snapshot_targets = []

    for year in range(START_YEAR, today.year + 1):
        for target in quarter_end_dates(year):
            if year <= today.year:
                snapshot_targets.append(target)

    if not snapshot_targets:
        print("No quarterly snapshot dates are available.")
        return

    current_lists = None
    changed = False

    # Daily recovery is independent of historical official-share verification.
    # A delayed job can capture the last close before the next premarket.
    capture_date = daily_capture_date(now)
    latest_rows = history[history["SnapshotDate"].astype(str) == LATEST_KEY]
    latest_dates = set(latest_rows["DataDate"].astype(str))
    if capture_date is not None and (can_capture_today or latest_dates != {capture_date.isoformat()}):
        # A delayed capture must prove the list still reflects the intended
        # regular close, rather than a live premarket or stale prior quote.
        verify_date = capture_date if capture_date != today else None
        current_lists = fetch_current_lists(verify_date=verify_date)
        if daily_capture_date(datetime.now(TIMEZONE)) != capture_date:
            raise RuntimeError("Ranking fetch crossed the safe close-capture window; retry after market close.")
        source = "StockAnalysis" if capture_date == today else "StockAnalysis - delayed regular close capture (anchor prices verified)"
        latest_snapshots = [
            make_snapshot(ranked, list_type, capture_date, capture_date, "Daily", source)
            for list_type, ranked in current_lists.items()
        ]
        for snapshot in latest_snapshots:
            snapshot["SnapshotDate"] = LATEST_KEY
        history = replace_snapshot(history, LATEST_KEY, latest_snapshots)
        changed = True
        print(f"Refreshed daily Top 125 rankings for {capture_date.isoformat()} ({source}).")

    for target in snapshot_targets:
        target_text = target.isoformat()

        if snapshot_is_official(history, target_text):
            continue

        # Future quarterly dates are not daily placeholders anymore.
        if target > today:
            continue

        if target == today:
            if not can_capture_today:
                continue
            if current_lists is None:
                current_lists = fetch_current_lists()

            verified_lists = build_verified_official_lists(
                target,
                current_lists,
            )

            if verified_lists is not None:
                snapshots = [
                    make_snapshot(
                        ranked,
                        list_type,
                        target,
                        target,
                        "Official",
                        "Official shares outstanding x snapshot close",
                    )
                    for list_type, ranked in verified_lists.items()
                ]
                print(
                    f"Saved VERIFIED official Top 125 snapshots for "
                    f"{target_text}."
                )
            else:
                snapshots = [
                    make_snapshot(
                        ranked,
                        list_type,
                        target,
                        target,
                        "PendingOfficial",
                        "StockAnalysis - pending official shares check",
                    )
                    for list_type, ranked in current_lists.items()
                ]
                print(
                    f"Saved PendingOfficial snapshots for {target_text}; "
                    "they will not lock until every displayed company has "
                    "an official share-count verification."
                )

            history = replace_snapshot(
                history,
                target_text,
                snapshots,
            )
            changed = True
            continue

        # Past target: if it was captured as PendingOfficial on the true
        # snapshot day, keep that exact provisional universe and allow a later
        # official-share audit to finalize it using the original date's close.
        pending_rows = snapshot_rows(
            history,
            target_text,
            "PendingOfficial",
        )

        if not pending_rows.empty:
            provisional_lists = lists_from_snapshot_rows(pending_rows)

            if provisional_lists is None:
                print(
                    f"PendingOfficial snapshot {target_text} is incomplete; "
                    "leaving it unchanged."
                )
                continue

            verified_lists = build_verified_official_lists(
                target,
                provisional_lists,
            )

            if verified_lists is None:
                print(
                    f"PendingOfficial snapshot {target_text} still awaits "
                    "complete official share verification."
                )
                continue

            snapshots = [
                make_snapshot(
                    ranked,
                    list_type,
                    target,
                    target,
                    "Official",
                    "Official shares outstanding x snapshot close",
                )
                for list_type, ranked in verified_lists.items()
            ]

            history = replace_snapshot(
                history,
                target_text,
                snapshots,
            )
            changed = True
            print(
                f"Finalized verified Official snapshot for {target_text}."
            )
            continue

        # Historical dates that predate this verification workflow cannot be
        # reconstructed as truly official without a dedicated historical audit.
        # Preserve any complete existing snapshot; otherwise create a clearly
        # labeled Temporary placeholder instead of pretending it is Official.
        if snapshot_is_complete(history, target_text):
            continue

        if current_lists is None:
            current_lists = fetch_current_lists()

        snapshots = [
            make_snapshot(
                ranked,
                list_type,
                target,
                today,
                "Temporary",
                "StockAnalysis - historical placeholder",
            )
            for list_type, ranked in current_lists.items()
        ]

        history = replace_snapshot(
            history,
            target_text,
            snapshots,
        )
        changed = True
        print(
            f"Saved temporary placeholder for past target {target_text} "
            f"using data from {today.isoformat()}."
        )

    # Remove the superseded 2026-11-30 placeholder only after the replacement
    # is available. Never rewrite verified official historical records.
    for old, new in SNAPSHOT_DATE_OVERRIDES.items():
        if snapshot_is_complete(history, new.isoformat()):
            old_mask = (history["SnapshotDate"].astype(str) == old.isoformat()) & (history["Status"].astype(str) == "Temporary")
            if old_mask.any():
                history = history.loc[~old_mask].copy()
                changed = True

    if not changed:
        print("Quarterly Top 125 history is already up to date.")
        return

    history["Rank"] = pd.to_numeric(
        history["Rank"],
        errors="coerce",
    )

    history["MarketCap"] = pd.to_numeric(
        history["MarketCap"],
        errors="coerce",
    )

    history = history.sort_values(
        ["SnapshotDate", "ListType", "Rank"],
        ascending=[True, True, True],
    )

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = OUTPUT_FILE.with_suffix(".tmp")
    history.to_csv(temporary, index=False)
    temporary.replace(OUTPUT_FILE)

    print("\nSUCCESS")
    print(f"Snapshot dates stored: {history['SnapshotDate'].nunique()}")
    print(f"List types stored: {history['ListType'].nunique()}")
    print(f"Rows stored: {len(history)}")


if __name__ == "__main__":
    main()
