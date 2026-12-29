(function (root) {
  function escape(value) {
    return String(value ?? "").replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" })[c]);
  }

  function render(rows, now = new Date()) {
    const expected = [
      ["S&P 500", ["factset-sp500-ntm", "hom-sp500-etf-fy1fy2"]],
      ["Nasdaq-100", ["hom-ndx-etf-fy1fy2"]]
    ];
    if (rows.length !== expected.length) throw new Error("Unexpected valuation source count");
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(now);
    return expected.map(([index, ids]) => {
      const matches = rows.filter(row => row.Index === index && ids.includes(row.SourceId));
      if (matches.length !== 1) throw new Error("Missing or duplicate valuation source");
      const row = matches[0];
      const value = Number(row.ForwardPE);
      const date = String(row.Date || "");
      const url = new URL(row.SourceURL);
      if (!Number.isFinite(value) || value <= 1 || value >= 100 ||
          !/^\d{4}-\d{2}-\d{2}$/.test(date) || !Number.isFinite(Date.parse(date)) ||
          date > today || url.protocol !== "https:") {
        throw new Error("Invalid valuation reference");
      }
      const age = (Date.parse(today) - Date.parse(date)) / 86400000;
      const warning = age > 14 ? '<span class="data-warning">来源观测超过14天，等待新数据</span>' : "";
      const formatted = value.toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 2 });
      return `<div class="risk-summary-card">
        <div class="risk-summary-title">${escape(row.Index)} Forward P/E</div>
        <div class="risk-summary-value">${formatted}×</div>
        <span class="risk-small">${escape(row.Kind)}${row.SourceId === "hom-sp500-etf-fy1fy2" ? " · 周报缺期时使用" : ""}</span>
        <span class="risk-small">${escape(row.DateType)}：${escape(date)}</span>
        ${warning}
        <a class="risk-small" href="${escape(url.href)}" target="_blank" rel="noopener noreferrer">${escape(row.Source)} ↗</a>
        <p class="risk-small">${escape(row.Method)}</p>
      </div>`;
    }).join("");
  }

  if (typeof module !== "undefined" && module.exports) module.exports = { render };
  root.Valuation = { render };
})(typeof window === "undefined" ? globalThis : window);
