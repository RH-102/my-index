"""Dated, independently labelled risk estimates for missing consensus updates.

The original consensus history supplies only the percentile distribution.
Levels, changes and dates come from one reference series at a time. Never
write back into the historical index series or reconstruct old snapshots.
"""

from datetime import datetime

import pandas as pd

import update_risk as risk
from update_valuation import FACTSET, MAX_AGE_DAYS, NDX_ETF, SPX_ETF

SOURCES = {
    NDX_ETF: ("Nasdaq-100", "History of Market ETF"),
    FACTSET: ("S&P 500", "FactSet 周报"),
    SPX_ETF: ("S&P 500", "History of Market ETF"),
}
INDICES = {
    "Nasdaq-100": ("nasdaq", "Nasdaq Cushion", "科技/AI估值风险"),
    "S&P 500": ("sp500", "S&P 500 Cushion", "整体美股估值风险"),
}


def series(frame, today, minimum=1):
    """Use validated, unambiguous observations only. Keep merge_asof dtypes aligned."""
    values = frame[["Date", "Value"]].copy()
    values["Date"] = pd.to_datetime(values["Date"], format="%Y-%m-%d").astype("datetime64[ns]")
    values["Value"] = pd.to_numeric(values["Value"])
    if (len(values) < minimum or values.isna().any().any() or values["Date"].duplicated().any()
            or values["Date"].max() > pd.Timestamp(today) or not values.Value.abs().lt(float("inf")).all()):
        raise ValueError("Invalid, duplicate, insufficient or future-dated risk inputs")
    return values.sort_values("Date").reset_index(drop=True)


def reference_series(data, source_id, today):
    """Match the selected card to its own complete history before using it."""
    index, _ = SOURCES[source_id]
    saved = pd.read_csv(data / "valuation_reference_history.csv")
    rows = saved[saved.SourceId.eq(source_id)]
    if not rows.Index.eq(index).all():
        raise ValueError("Reference index mismatch")
    pe = series(rows.rename(columns={"ForwardPE": "Value"}), today)
    if not pe.Value.between(1, 100, inclusive="neither").all():
        raise ValueError("Invalid reference P/E")
    return pe


def active_reference(data, index, today):
    active = pd.read_csv(data / "valuation_latest.csv")
    card = active[active.Index.eq(index)]
    if len(card) != 1 or SOURCES.get(card.iloc[0].SourceId, (None,))[0] != index:
        raise ValueError(f"Unknown or ambiguous source for {index}")
    selected = card.iloc[0]
    ref = reference_series(data, selected.SourceId, today)
    last = ref.iloc[-1]
    if str(last.Date.date()) != selected.Date or last.Value != float(selected.ForwardPE):
        raise ValueError(f"Latest {index} reference does not match its history")
    return selected.SourceId, ref


def change_text(values, column, unit):
    """Only compare like observations. Do not span long gaps in publication."""
    latest = values.iloc[-1]
    changes = []
    for months in (1, 3):
        target = latest.Date - pd.DateOffset(months=months)
        prior = values[values.Date.between(target - pd.Timedelta(days=10), target)]
        change = "--" if prior.empty else risk.fmt_num(latest[column] - prior.iloc[-1][column], unit, 2, True)
        changes.append(f"{months}M {change}")
    return " | ".join(changes)


def estimate_rows(index, source_id, reference, baseline, yields, updated_at):
    """Compute a separate time series. No look-ahead or cross-source returns."""
    _, cushion_name, summary_name = INDICES[index]
    source = "参考估算 · " + SOURCES[source_id][1]
    history = risk.cushion_history(baseline, yields)
    paired = risk.cushion_history(reference, yields)
    rows = []
    for i, point in enumerate(paired.itertuples(index=False)):
        as_of = point.Date
        old_pe = baseline[baseline.Date <= as_of]
        old_cushion = history[history.Date <= as_of]
        if old_pe.empty or old_cushion.empty:
            continue
        pe_pct = risk.percentile_rank(old_pe.Value, point.ForwardPE)
        cushion_pct = risk.percentile_rank(old_cushion.Cushion, point.Cushion)
        pe_level = risk.risk_high_percentile(pe_pct)
        cushion_level = max(risk.risk_low_percentile(cushion_pct), risk.cushion_absolute_risk(point.Cushion))
        date = as_of.date().isoformat()
        dates = f"PE {date} · DFII10 {point.RealYieldDate.date()}"
        note = (f"{source}。百分位以截至 {old_pe.Date.iloc[-1].date()} 的原始指数历史为参照，"
                "不同来源的计算口径可能有差异。月度变化只比较同一来源。")
        same_source = paired.iloc[:i + 1]
        pe_row = risk.metric_row(
            index + " Forward P/E", risk.fmt_num(point.ForwardPE, "x"), risk.fmt_percentile(pe_pct),
            change_text(same_source, "ForwardPE", "x"), pe_level, date, source, note, updated_at)
        cushion_row = risk.metric_row(
            cushion_name, risk.fmt_num(point.Cushion, "%"), risk.fmt_percentile(cushion_pct),
            change_text(same_source, "Cushion", "pp"), cushion_level, dates, source,
            "Cushion = 100 / Forward P/E − 10年期实际收益率。" + note, updated_at)
        summary = risk.summary_row(summary_name, max(pe_level, cushion_level),
                                   "取 Forward P/E 和 Cushion 两项中较高的风险等级。" + note, updated_at)
        summary.update(DataDate=dates, Source=source)
        for row, value, unit in [(pe_row, point.ForwardPE, "x"), (cushion_row, point.Cushion, "%"),
                                 (summary, None, "")]:
            rows.append(dict(row, SnapshotDate=date, SourceId=source_id, NumericValue=value, Unit=unit,
                             YieldDate=point.RealYieldDate.date()))
    return rows


def publish(data, now):
    today = now.date()
    dashboard = pd.read_csv(data / "risk_dashboard.csv", keep_default_na=False)
    known = set(pd.read_csv(data / "valuation_reference_history.csv", usecols=["SourceId"]).SourceId)
    yields = series(pd.read_csv(data / "risk_source_dfii10.csv"), today)
    all_rows = []
    for index, (key, _, _) in INDICES.items():
        original = series(pd.read_csv(data / f"risk_source_{key}_forward_pe.csv"), today, 100)
        source_id, ref = active_reference(data, index, today)
        last = ref.iloc[-1]
        stamp = now.isoformat(timespec="seconds")
        rows = estimate_rows(index, source_id, ref, original, yields, stamp)
        all_rows.extend(rows)
        for other in sorted(known.intersection(SOURCES) - {source_id}):
            if SOURCES[other][0] == index:
                alt = reference_series(data, other, today)
                all_rows.extend(estimate_rows(index, other, alt, original, yields, stamp))
        # Keep original data whenever it is current. Never use an old yield
        # paired with a different P/E date just to obtain a newer status.
        if (today - original.Date.iloc[-1].date()).days <= MAX_AGE_DAYS:
            continue
        if (not rows or rows[-1]["SnapshotDate"] != last.Date.date().isoformat()
                or (today - last.Date.date()).days > MAX_AGE_DAYS
                or (today - rows[-1]["YieldDate"]).days > MAX_AGE_DAYS
                or (today - yields.Date.iloc[-1].date()).days > 7):
            print(f"{index}: no fresh, date-aligned reference. Keeping historical ratings.")
            continue
        for row in rows[-3:]:
            mask = dashboard.Indicator.eq(row["Indicator"])
            if mask.sum() != 1:
                raise ValueError(f"Missing or ambiguous risk row: {row['Indicator']}")
            for name in risk.OUTPUT_COLUMNS:
                dashboard.loc[mask, name] = row[name]
        print(f"{index}: {rows[-1]['Source']} · {rows[-1]['DataDate']} · {rows[-1]['Rating']}")
    # Keep the backfilled data file stable between refreshes.
    pd.DataFrame(all_rows).drop(columns=["UpdatedAt", "YieldDate"]).to_csv(
        data / "risk_reference_history.csv", index=False)
    dashboard.to_csv(data / "risk_dashboard.csv", index=False)


if __name__ == "__main__":
    publish(risk.DATA_DIR, datetime.now(risk.TIMEZONE))
