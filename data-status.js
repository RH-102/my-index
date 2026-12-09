(function () {
  const names = { index: "指数", benchmarks: "基准", valuation: "最新估值参考", risk: "历史风险指标", top125: "Top 125 排行榜" };
  const maxAgeDays = {
    "Nasdaq-100 Forward P/E": 14, "S&P 500 Forward P/E": 14,
    "Nasdaq Cushion": 14, "S&P 500 Cushion": 14,
    "科技/AI估值风险": 14, "整体美股估值风险": 14, "S&P 500建议持仓": 14,
    "DFII10 (10Y Real Yield)": 7, "HY OAS 3M Change": 7,
    "C&I SLOOS": 150, "Credit-to-GDP Gap": 210
  };

  function escape(value) {
    return String(value ?? "").replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" })[c]);
  }

  function riskIsStale(row, now = new Date()) {
    if (row.Rating === "暂不可用") return true;
    const limit = maxAgeDays[row.Indicator];
    if (limit === undefined) return false;
    const date = (String(row.DataDate || "").match(/\d{4}-\d{2}-\d{2}/g) || []).sort()[0];
    if (!date) return true;
    const parts = new Intl.DateTimeFormat("en-US", {timeZone:"America/New_York",year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(now);
    const part = name => parts.find(p => p.type === name).value;
    const today = Date.UTC(+part("year"), +part("month") - 1, +part("day"));
    const age = (today - Date.parse(date + "T00:00:00Z")) / 86400000;
    return !Number.isFinite(age) || age < 0 || age > limit;
  }

  function riskDateNote(row) {
    const limit = maxAgeDays[row.Indicator];
    if (limit === undefined) return "";
    const dates = String(row.DataDate || "").match(/\d{4}-\d{2}-\d{2}/g) || [];
    const date = dates.sort()[0];
    if (riskIsStale(row)) {
      return '<span class="data-warning">' + (date ? '历史数据截至 ' + escape(date) + '；不作为当前评级' : '关键输入缺失或超期；当前评级不可用') + '</span>';
    }
    const summaryDate = row.RowType === "Summary"
      ? `<span class="risk-small">评级依据截至 ${escape(date)}</span>` : "";
    return summaryDate;
  }

  function render(report, now = new Date()) {
    if (!report.modules || !Number.isFinite(Date.parse(report.generated_at)) ||
        !Number.isFinite(Date.parse(report.next_update_due_at)) ||
        !/^\d{4}-\d{2}-\d{2}$/.test(report.expected_market_date)) {
      throw new Error("Incomplete update status");
    }
    const overdue = now > new Date(report.next_update_due_at);
    const time = new Date(report.generated_at).toLocaleString("zh-CN", {
      timeZone: "America/New_York", hour12: false
    });
    const html = Object.entries(names).map(([key, label]) => {
      const sourceDated = ["risk", "valuation"].includes(key);
      const module = report.modules[key] || {};
      let style = "", title = "更新正常";
      let detail = module.data_date ? `数据截至 ${module.data_date}` :
        (sourceDated ? "各项来源日期见下表" : "数据日期缺失");
      let extra = "";
      if (module.state === "failed") {
        style = "failed";
        title = "更新失败";
        detail += "；已保留上一份完整数据";
      } else if (module.state === "cached") {
        style = "warning";
        title = "部分来源刷新失败";
        detail += "；使用缓存数据";
      } else if (module.state !== "success" || !["current", "stale"].includes(module.freshness) ||
                 (!sourceDated && module.freshness === "current" && module.data_date !== report.expected_market_date)) {
        style = "warning";
        title = "状态无法核验";
      }
      if (module.freshness === "stale") {
        style ||= "warning";
        if (title === "更新正常") title = sourceDated ? "部分来源数据较旧" : "数据尚未跟上交易日";
        detail += sourceDated
          ? `；${(module.indicators || []).filter(item => item.stale).length} 项超过提醒阈值`
          : `；应更新至 ${report.expected_market_date}`;
      }
      if (module.state === "failed" || module.state === "cached" || module.freshness === "unknown") {
        if (module.error) extra += `<span class="status-detail">${escape(module.error)}</span>`;
        extra += `<a href="data/${key}_update.log">查看更新日志</a>`;
      }
      if (sourceDated && module.freshness === "stale") {
        const items = (module.indicators || []).filter(item => item.stale);
        if (items.length) {
          extra += '<details class="status-detail"><summary>查看超期指标与来源日期</summary>' +
            items.map(item => `<div>${escape(item.indicator)} · ${escape(item.data_date || "日期缺失")}</div>`).join("") +
            "</details>";
        }
      }
      if (key === "risk" && module.allocation_suspended) {
        extra += '<span class="data-warning">关键模型输入超期或缺失，仓位建议已暂停</span>';
      }
      if (key === "top125" && (module.pending_official_dates || []).length) {
        extra += `<span class="data-warning">历史快照 ${escape(module.pending_official_dates.join("、"))} 待官方股数核验</span>`;
      }
      if (overdue) {
        style ||= "warning";
        if (title === "更新正常") title = "更新记录待刷新";
        detail += "；已超过下一交易日的预期更新时间";
      }
      if (key === "top125" && !style) title = "日榜更新正常";
      return `<div class="status-card ${style}"><strong>${label} · ${escape(title)}</strong>` +
        `<span class="status-detail">${escape(detail)}</span>` +
        `<span class="status-detail">后台检查 ${escape(time)} ET</span>${extra}</div>`;
    }).join("");
    document.getElementById("dataStatus").innerHTML = html;
  }

  async function load() {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch("data/update_status.json?v=" + Date.now(), {
        cache: "no-store", signal: controller.signal
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
    } catch (error) {
      const reason = controller.signal.aborted ? "请求超时" :
        (error instanceof SyntaxError || error.message === "Incomplete update status" ?
          "状态文件格式异常" : error.message);
      document.getElementById("dataStatus").innerHTML =
        '<div class="status-card warning"><strong>更新状态暂时无法读取</strong>' +
        `<span class="status-detail">${escape(reason)}。请参考下方各项数据日期。</span>` +
        '<button type="button" id="retryStatus">重新读取状态</button></div>';
      document.getElementById("retryStatus").onclick = function () {
        this.disabled = true;
        this.textContent = "正在读取…";
        load();
      };
      console.error(error);
    } finally {
      clearTimeout(timeout);
    }
  }

  window.DataStatus = { render, riskDateNote, riskIsStale };
  load();
})();
