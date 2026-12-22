// AlphaPulse A-Share Stock Analysis & Recommendation Agent Frontend (Quant + PA + Sentiment)

const state = {
  currentChartSeries: [],
  currentPriceAction: null,
  chatHistory: [],
};

document.addEventListener("DOMContentLoaded", () => {
  initTabs();
  initQuickChips();
  initSettingsModal();
  initChat();
  initRecommendTab();
  initBacktestTab();
  initAutoTraderTab();

  loadConfigStatus();
  loadMarketIndices();
  analyzeStock("300750");

  document.getElementById("btn-analyze").addEventListener("click", () => {
    const val = document.getElementById("stock-input").value.trim();
    if (val) analyzeStock(val);
  });

  document.getElementById("stock-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const val = e.target.value.trim();
      if (val) analyzeStock(val);
    }
  });
});

function initTabs() {
  const btns = document.querySelectorAll(".tab-btn");
  const contents = document.querySelectorAll(".tab-content");

  btns.forEach((btn) => {
    btn.addEventListener("click", () => {
      btns.forEach((b) => b.classList.remove("active"));
      contents.forEach((c) => c.classList.remove("active"));
      btn.classList.add("active");
      const targetId = btn.getAttribute("data-tab");
      document.getElementById(targetId).classList.add("active");

      if (targetId === "tab-recommend" && !document.getElementById("rec-cards-grid").children.length) {
        runRecommendationScan();
      }
      if (targetId === "tab-backtest" && document.getElementById("bt-winrate").textContent === "--") {
        runBacktest();
      }
      if (targetId === "tab-autotrader") {
        loadAutoTraderStatus();
      }
    });
  });
}

function initQuickChips() {
  document.querySelectorAll("#quick-stock-chips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const code = chip.getAttribute("data-code");
      document.getElementById("stock-input").value = code;
      analyzeStock(code);
    });
  });
}

async function loadMarketIndices() {
  try {
    const res = await fetch("/api/market");
    const data = await res.json();
    const bar = document.getElementById("market-indices-bar");
    bar.innerHTML = (data.indices || [])
      .map((idx) => {
        const isUp = idx.change_pct >= 0;
        const cls = isUp ? "up-color" : "down-color";
        const sign = isUp ? "+" : "";
        return `
          <div class="index-pill">
            <strong>${idx.name}</strong>
            <span class="${cls}">${idx.price.toFixed(2)} (${sign}${idx.change_pct.toFixed(2)}%)</span>
          </div>
        `;
      })
      .join("");
  } catch (e) {
    console.error("Failed to load indices:", e);
  }
}

async function analyzeStock(stockInput) {
  const btn = document.getElementById("btn-analyze");
  const reportBox = document.getElementById("agent-report-content");
  btn.disabled = true;
  btn.textContent = "⏳ 正在调取前复权K线与PA结构...";
  reportBox.innerHTML =
    "<p>🔄 Agent 正在获取前复权行情、识别 PA 价格行为结构(HH/HL、H1/H2、Pin Bar、供需区)、计算量化指标并扫描最新资讯...</p>";

  try {
    const res = await fetch(`/api/analyze?code=${encodeURIComponent(stockInput)}`);
    const data = await res.json();
    if (data.error) {
      reportBox.innerHTML = `<p class="up-color">分析出错：${data.error}</p>`;
      return;
    }
    renderStockAnalysis(data);
  } catch (err) {
    reportBox.innerHTML = `<p class="up-color">请求失败：${err.message}</p>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "🚀 三维深度诊断";
  }
}

function renderStockAnalysis(d) {
  const q = d.quote;
  const tp = d.trade_plan;
  const tech = d.technical;
  const ind = tech.indicators;
  const pa = d.price_action || {};
  const sent = d.sentiment;

  const isUp = q.change_pct >= 0;
  const colorCls = isUp ? "up-color" : "down-color";
  const sign = isUp ? "+" : "";

  document.getElementById("st-name").textContent = q.name;
  document.getElementById("st-code").textContent = q.code;
  document.getElementById("st-sector").textContent = q.sector || "A股";
  document.getElementById("st-source").textContent =
    q.source === "simulated_sandbox" ? "前复权仿真行情" : "实盘前复权(qfq)";

  const priceEl = document.getElementById("st-price");
  priceEl.textContent = q.price.toFixed(2);
  priceEl.className = `big-price ${colorCls}`;

  const chgEl = document.getElementById("st-change");
  chgEl.textContent = `${sign}${q.change.toFixed(2)}`;
  chgEl.className = `price-change ${colorCls}`;

  const pctEl = document.getElementById("st-change-pct");
  pctEl.textContent = `(${sign}${q.change_pct.toFixed(2)}%)`;
  pctEl.className = `price-change-pct ${colorCls}`;

  document.getElementById("st-open-prev").textContent = `${q.open.toFixed(2)} / ${q.prev_close.toFixed(2)}`;
  document.getElementById("st-high-low").textContent = `${q.high.toFixed(2)} / ${q.low.toFixed(2)}`;
  document.getElementById("st-vol-turnover").textContent = `${q.volume_ratio}x / ${q.turnover_rate}%`;

  const inflowEl = document.getElementById("st-inflow");
  const inflowVal = q.main_net_inflow_wan || 0;
  inflowEl.textContent = `${inflowVal >= 0 ? "+" : ""}${inflowVal.toLocaleString()} 万元`;
  inflowEl.className = inflowVal >= 0 ? "up-color" : "down-color";

  // 4 Score Rings (Composite + Quant 40% + PA 30% + Sentiment 30%)
  document.getElementById("score-composite").textContent = d.composite_score;
  document.getElementById("score-tech").textContent = d.technical_score;
  document.getElementById("score-pa").textContent = d.pa_score || "--";
  document.getElementById("score-sent").textContent = d.sentiment_score;

  // Trade Plan (Explicit Entry & Selling Prices)
  const actEl = document.getElementById("tp-action");
  actEl.textContent = tp.action;
  actEl.className = `action-badge ${tp.badge_class}`;

  document.getElementById("tp-entry").textContent =
    `头仓: ${tp.entry_aggressive_price} 元 | 低吸: ${tp.entry_pullback_price} 元 (均价 ${tp.ideal_avg_entry} 元 · 今日高低: ${tp.day_range || "--"})`;
  document.getElementById("tp-target").textContent =
    `T1减半: ${tp.sell_tp1_price} 元 (+${tp.sell_tp1_upside_pct}%) | T2清仓: ${tp.sell_tp2_price} 元 (+${tp.expected_upside_pct}%)`;
  document.getElementById("tp-stoploss").textContent =
    `锁仓卖出点: ${tp.dynamic_exit_price || tp.breakeven_sell_price} 元 | 保本: ${tp.breakeven_sell_price} 元 | 止损: ${tp.stop_loss} 元 (-${tp.risk_downside_pct}%)`;
  document.getElementById("tp-pos-rr").textContent = `${tp.holding_advice || tp.suggested_position} | 盈亏比 ${tp.risk_reward_ratio}:1`;

  // PA & Quant details
  document.getElementById("pa-rating-badge").textContent = pa.pa_rating || tech.trend_rating;
  document.getElementById("pa-structure").textContent = pa.market_structure || "--";
  document.getElementById("pa-setup").textContent = pa.al_brooks_setup || "--";
  document.getElementById("pa-demand").textContent =
    (pa.zones && pa.zones.demand_zone_str) ? `${pa.zones.demand_zone_str} (SL:${pa.swing_levels.last_swing_low})` : "--";
  document.getElementById("pa-supply").textContent =
    (pa.zones && pa.zones.supply_zone_str) ? `${pa.zones.supply_zone_str} (SH:${pa.swing_levels.last_swing_high})` : "--";
  document.getElementById("ind-ma-macd").textContent =
    `MA20:${ind.ma20} | DIF:${ind.macd_dif} DEA:${ind.macd_dea}`;
  document.getElementById("ind-rsi-kdj").textContent =
    `RSI:${ind.rsi14} | J:${ind.kdj_j} | ${tech.volume_price_status.slice(0, 6)}`;

  const patternItems = (pa.recent_bar_patterns || []).map(
    (p) => `<li><strong>[裸K形态 ${p.date}]</strong> ${p.name}</li>`
  );
  const paBullItems = (pa.bullish_pa_signals || []).map((s) => `<li>${s}</li>`);
  document.getElementById("pa-signal-list").innerHTML = [...paBullItems, ...patternItems].join("");

  document.getElementById("tech-bull-list").innerHTML = (tech.bullish_signals || [])
    .map((s) => `<li>${s}</li>`)
    .join("");
  document.getElementById("tech-bear-list").innerHTML = [
    ...(pa.bearish_pa_signals || []),
    ...(tech.bearish_signals || []),
  ]
    .map((s) => `<li>${s}</li>`)
    .join("");

  // Tool traces & Markdown report
  const traceContainer = document.getElementById("tool-trace-pills");
  traceContainer.innerHTML = (d.tool_traces || [])
    .map((t) => `<span class="trace-pill" title="${t.summary}">✓ ${t.tool}</span>`)
    .join("");

  document.getElementById("engine-badge").textContent = `⚡ ${d.engine_used || "三维专家引擎"}`;
  document.getElementById("agent-report-content").innerHTML = renderMarkdown(d.agent_report || "");

  // News & Sentiment
  document.getElementById("sent-cycle-badge").textContent = sent.emotion_cycle;
  document.getElementById("sent-summary-bar").innerHTML = `
    <span class="sent-pill up-color">🔥 利好: ${sent.counts.bullish}</span>
    <span class="sent-pill">⚖️ 中性: ${sent.counts.neutral}</span>
    <span class="sent-pill down-color">⚠️ 利空/提示: ${sent.counts.bearish}</span>
    <span class="sent-pill">情绪评级: <strong>${sent.sentiment_label}</strong></span>
  `;

  document.getElementById("news-list-container").innerHTML = (sent.news_items || [])
    .map(
      (n) => `
      <div class="news-item">
        <div class="news-item-top">
          <span class="news-tag ${n.sentiment}">${n.tag}</span>
          <span style="font-size:11.5px;color:#94a3b8">${n.source} · ${n.published_at}</span>
        </div>
        <div class="news-title">${n.title}</div>
        <div class="news-summary">${n.summary}</div>
      </div>
    `
    )
    .join("");

  // Draw K-Line + PA Demand/Supply Zones + MA + MACD Chart
  state.currentChartSeries = tech.chart_series || [];
  state.currentPriceAction = pa;
  drawKlineAndMacdChart(state.currentChartSeries, -1, pa);
}

// ============================================================================
// Interactive HTML5 Canvas K-Line + PA Supply/Demand Zones + MA + MACD
// ============================================================================
function drawKlineAndMacdChart(series, hoverIdx = -1, pa = null) {
  const canvas = document.getElementById("kline-canvas");
  if (!canvas || !series || !series.length) return;
  const paData = pa || state.currentPriceAction || {};
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;

  ctx.clearRect(0, 0, W, H);

  const padL = 60;
  const padR = 22;
  const padT = 18;
  const kHeight = 265;
  const macdTop = padT + kHeight + 28;
  const macdHeight = 105;
  const plotW = W - padL - padR;

  // Price range
  let minP = Infinity;
  let maxP = -Infinity;
  series.forEach((b) => {
    minP = Math.min(minP, b.low, b.ma5 || b.low, b.ma20 || b.low, b.ma60 || b.low);
    maxP = Math.max(maxP, b.high, b.ma5 || b.high, b.ma20 || b.high, b.ma60 || b.high);
  });
  if (paData.zones) {
    if (paData.zones.demand_zone) minP = Math.min(minP, paData.zones.demand_zone[0]);
    if (paData.zones.supply_zone) maxP = Math.max(maxP, paData.zones.supply_zone[1]);
  }
  const marginP = (maxP - minP) * 0.06 || 1;
  minP -= marginP;
  maxP += marginP;

  const yPrice = (p) => padT + kHeight - ((p - minP) / (maxP - minP)) * kHeight;

  // 1. Draw PA Supply Zone (Resistance Band) & PA Demand Zone (Order Block Support Band)
  if (paData.zones) {
    const [dzLow, dzHigh] = paData.zones.demand_zone || [];
    if (dzLow && dzHigh) {
      const yTop = Math.max(padT, yPrice(dzHigh));
      const yBot = Math.min(padT + kHeight, yPrice(dzLow));
      ctx.fillStyle = "rgba(16, 185, 129, 0.13)";
      ctx.fillRect(padL, yTop, plotW, Math.max(4, yBot - yTop));
      ctx.strokeStyle = "rgba(16, 185, 129, 0.45)";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, yTop);
      ctx.lineTo(W - padR, yTop);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#34d399";
      ctx.font = "11px sans-serif";
      ctx.fillText(`PA多头需求区/订单块 (${dzLow}~${dzHigh})`, padL + 8, yBot - 4);
    }

    const [szLow, szHigh] = paData.zones.supply_zone || [];
    if (szLow && szHigh) {
      const yTop = Math.max(padT, yPrice(szHigh));
      const yBot = Math.min(padT + kHeight, yPrice(szLow));
      ctx.fillStyle = "rgba(244, 63, 94, 0.12)";
      ctx.fillRect(padL, yTop, plotW, Math.max(4, yBot - yTop));
      ctx.strokeStyle = "rgba(244, 63, 94, 0.45)";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, yBot);
      ctx.lineTo(W - padR, yBot);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#fb7185";
      ctx.font = "11px sans-serif";
      ctx.fillText(`PA空头供给区/前高阻力 (${szLow}~${szHigh})`, padL + 8, yTop + 13);
    }
  }

  // Horizontal grid lines for K-line
  ctx.strokeStyle = "rgba(255,255,255,0.06)";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#94a3b8";
  ctx.font = "11px monospace";
  for (let i = 0; i <= 4; i++) {
    const y = padT + (kHeight / 4) * i;
    const val = maxP - ((maxP - minP) / 4) * i;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(W - padR, y);
    ctx.stroke();
    ctx.fillText(val.toFixed(2), 6, y + 4);
  }

  const n = series.length;
  const stepX = plotW / n;
  const candleW = Math.max(3, Math.min(11, stepX * 0.68));

  // Draw candlesticks (A-share Red = Up, Green = Down)
  series.forEach((bar, i) => {
    const cx = padL + i * stepX + stepX / 2;
    const isUp = bar.close >= bar.open;
    const color = isUp ? "#f43f5e" : "#10b981";
    ctx.strokeStyle = color;
    ctx.fillStyle = color;

    ctx.beginPath();
    ctx.moveTo(cx, yPrice(bar.high));
    ctx.lineTo(cx, yPrice(bar.low));
    ctx.stroke();

    const yOpen = yPrice(bar.open);
    const yClose = yPrice(bar.close);
    const topY = Math.min(yOpen, yClose);
    const bodyH = Math.max(1.5, Math.abs(yClose - yOpen));
    ctx.fillRect(cx - candleW / 2, topY, candleW, bodyH);
  });

  // Helper to draw MA lines
  function drawLine(key, color) {
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    let started = false;
    series.forEach((bar, i) => {
      const val = bar[key];
      if (val == null) return;
      const cx = padL + i * stepX + stepX / 2;
      const cy = yPrice(val);
      if (!started) {
        ctx.moveTo(cx, cy);
        started = true;
      } else {
        ctx.lineTo(cx, cy);
      }
    });
    ctx.stroke();
  }

  drawLine("ma5", "#f59e0b");
  drawLine("ma10", "#38bdf8");
  drawLine("ma20", "#e879f9");
  drawLine("ma60", "#4ade80");

  // MACD Subchart
  let maxMacd = 0.01;
  series.forEach((b) => {
    maxMacd = Math.max(
      maxMacd,
      Math.abs(b.dif || 0),
      Math.abs(b.dea || 0),
      Math.abs(b.macd_hist || 0)
    );
  });
  maxMacd *= 1.15;
  const macdZeroY = macdTop + macdHeight / 2;
  const yMacd = (v) => macdZeroY - (v / maxMacd) * (macdHeight / 2);

  ctx.strokeStyle = "rgba(255,255,255,0.12)";
  ctx.beginPath();
  ctx.moveTo(padL, macdZeroY);
  ctx.lineTo(W - padR, macdZeroY);
  ctx.stroke();
  ctx.fillStyle = "#94a3b8";
  ctx.font = "11px monospace";
  ctx.fillText("MACD", 10, macdTop + 12);

  series.forEach((b, i) => {
    const cx = padL + i * stepX + stepX / 2;
    const hVal = b.macd_hist || 0;
    ctx.fillStyle = hVal >= 0 ? "#f43f5e" : "#10b981";
    const yVal = yMacd(hVal);
    const top = Math.min(macdZeroY, yVal);
    const height = Math.max(1, Math.abs(yVal - macdZeroY));
    ctx.fillRect(cx - candleW / 2, top, candleW, height);
  });

  function drawMacdLine(key, color) {
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    series.forEach((b, i) => {
      const cx = padL + i * stepX + stepX / 2;
      const cy = yMacd(b[key] || 0);
      if (i === 0) ctx.moveTo(cx, cy);
      else ctx.lineTo(cx, cy);
    });
    ctx.stroke();
  }
  drawMacdLine("dif", "#f59e0b");
  drawMacdLine("dea", "#38bdf8");

  if (hoverIdx >= 0 && hoverIdx < n) {
    const cx = padL + hoverIdx * stepX + stepX / 2;
    ctx.strokeStyle = "rgba(255,255,255,0.35)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(cx, padT);
    ctx.lineTo(cx, macdTop + macdHeight);
    ctx.stroke();
    ctx.setLineDash([]);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const canvas = document.getElementById("kline-canvas");
  if (!canvas) return;
  canvas.addEventListener("mousemove", (e) => {
    const series = state.currentChartSeries;
    if (!series || !series.length) return;
    const rect = canvas.getBoundingClientRect();
    const scaleX = canvas.width / rect.width;
    const x = (e.clientX - rect.left) * scaleX;
    const padL = 60;
    const padR = 22;
    const plotW = canvas.width - padL - padR;
    const idx = Math.floor(((x - padL) / plotW) * series.length);
    if (idx >= 0 && idx < series.length) {
      const b = series[idx];
      drawKlineAndMacdChart(series, idx, state.currentPriceAction);
      document.getElementById("chart-tooltip").innerHTML =
        `📅 <strong>${b.date}</strong> | 开:${b.open} 高:${b.high} 低:${b.low} 收:<strong>${b.close}</strong> (${b.change_pct >= 0 ? "+" : ""}${b.change_pct}%) | ` +
        `MA5:${b.ma5 || "-"} MA20:${b.ma20 || "-"} | MACD(DIF:${b.dif} DEA:${b.dea} 柱:${b.macd_hist}) | RSI14:${b.rsi14 || "-"}`;
    }
  });
});

// ============================================================================
// TAB 2: Smart Stock Recommendation Radar (with PA Price Action Strategy)
// ============================================================================
function initRecommendTab() {
  document.getElementById("btn-run-recommend").addEventListener("click", () => {
    runRecommendationScan(false);
  });
  const unlockBtn = document.getElementById("btn-unlock-recommend");
  if (unlockBtn) {
    unlockBtn.addEventListener("click", () => {
      runRecommendationScan(true);
    });
  }
  const recSelect = document.getElementById("rec-strategy-select");
  if (recSelect) {
    recSelect.addEventListener("change", () => runRecommendationScan(false));
  }
}

async function runRecommendationScan(forceUnlock = false) {
  const reqId = (state.recReqId = (state.recReqId || 0) + 1);
  const strategy = document.getElementById("rec-strategy-select").value;
  const customCodes = document.getElementById("rec-custom-codes").value.trim();
  const grid = document.getElementById("rec-cards-grid");
  const banner = document.getElementById("rec-regime-banner");

  grid.innerHTML = forceUnlock
    ? "<p>🔓 正在解除今日锁定池，重新扫描整个沪深A股市场（自动剔除 688/689 科创板及 ST 股）并锁定最新 Top 6 靶向池...</p>"
    : "<p>⏳ 正在基于【🔒 今日锁定靶向池】实时刷新盘中最新价、分时均价线(VWAP)与买卖执行信号（固定 Top 6 绝不跳票）...</p>";

  try {
    const url = `/api/recommend?strategy=${encodeURIComponent(strategy)}&codes=${encodeURIComponent(customCodes)}&unlock=${forceUnlock ? "1" : "0"}`;
    const res = await fetch(url);
    if (reqId !== state.recReqId) return;
    let data;
    const text = await res.text();
    try {
      data = JSON.parse(text);
    } catch (e) {
      throw new Error(`服务器响应异常 (${res.status}): ${text.slice(0, 120)}`);
    }

    if (!res.ok || data.error) {
      grid.innerHTML = `<p class="up-color">扫描出错：${data.error || text}</p>`;
      return;
    }

    const lockBadge = data.is_daily_locked
      ? `<span style="color:#fbbf24;font-weight:700">🔒 今日靶向池已锁定 (${data.locked_date || "今日"} 盘中固定 Top 6 不跳票 · 仅实时刷新买卖点)</span>`
      : `<span style="color:#38bdf8">📋 自定义股票池实时诊断</span>`;

    const th = data.sentiment_thermometer || {};
    const thScore = data.sentiment_score_0_100 !== undefined ? Number(data.sentiment_score_0_100).toFixed(1) : (th.score_0_100 !== undefined ? Number(th.score_0_100).toFixed(1) : "--");
    const thMult = data.regime_mult !== undefined ? Number(data.regime_mult) : (th.regime_mult !== undefined ? Number(th.regime_mult) : 1.0);
    const thLabel = th.regime_label || "正常/强势满额";
    const thColor = thMult <= 0 ? "#fb7185" : (thMult < 1 ? "#fbbf24" : "#34d399");
    const thBadge = th.available
      ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:rgba(15,23,42,0.55);border:1px solid ${thColor}55;font-size:12.5px;">
           <strong style="color:${thColor};">🌡️ 情绪分级仓位：${thScore}/100（${thLabel} · 仓位×${thMult.toFixed(1)}）</strong>
           <span style="color:#cbd5e1;margin-left:8px;">上涨 ${th.up_ratio_pct ?? "--"}% · 炸板率 ${th.blown_board_rate_pct ?? "--"}% · 真跌停 ${th.real_limit_down_cnt ?? 0} 家（&lt;30空仓 / 30~55半仓 / ≥55满额）</span>
         </div>`
      : "";

    const freezeBanner = data.sentiment_freeze
      ? `<div style="margin-top:6px;padding:6px 10px;background:rgba(244,63,94,0.16);border:1px solid rgba(244,63,94,0.45);border-radius:6px;color:#fda4af;font-weight:700;">${data.sentiment_freeze_msg}</div>`
      : "";

    const unlockWarnBanner = forceUnlock
      ? `<div style="margin-top:8px;padding:8px 12px;background:rgba(245,158,11,0.14);border:1px solid rgba(245,158,11,0.48);border-radius:8px;color:#fde68a;font-size:12.5px;line-height:1.55;">
          ⚠️ <strong>手动换池防误导提示：</strong>盘中手动换池容易将刚刚瞬间急拉脉冲的股票排到 Top#1，<strong>榜单排名 ≠ 立即买入信号</strong>！请以每张卡片上的推送状态为准，未触发自动买点推送前<strong>切勿盲目追高</strong>（优先等待 10:00–10:35 / 14:00–14:57 黄金窗推送）。
        </div>`
      : "";

    banner.innerHTML = `
      <strong>📌 选股策略：</strong>${data.strategy_title} &nbsp;|&nbsp;
      ${lockBadge} &nbsp;|&nbsp;
      <strong>🛡️ 权限过滤：</strong><span style="color:#34d399">${data.board_filter || "已剔除科创板(688/689)"}</span>
      ${thBadge}
      ${freezeBanner}
      ${unlockWarnBanner}
    `;

    grid.innerHTML = (data.recommendations || [])
      .map((r) => {
        const isUp = r.change_pct >= 0;
        const cls = isUp ? "up-color" : "down-color";
        const sign = isUp ? "+" : "";
        const scoreLabel = strategy === "limit_up" ? "涨停游资分" : (strategy === "chase_limit" ? "弱转强评分" : (strategy === "sniper" ? "狙击胜率分" : "三维综合分"));
        const scoreVal = strategy === "limit_up" ? (r.limit_up_score || r.composite_score) : (strategy === "sniper" ? (r.sniper_score || r.composite_score) : r.composite_score);
        // Deduplicate PA signal so it doesn't repeat limit_up_tag word-for-word
        let cleanPaSig = String(r.top_pa_signal || "");
        if (r.limit_up_tag && cleanPaSig.includes(r.limit_up_tag)) {
          cleanPaSig = cleanPaSig.replace(r.limit_up_tag, "").replace(/^\s*\|\s*/, "").trim();
        }
        const quantLine = (r.top_bullish_signals || []).slice(0, 1).join("；");
        const isBoilerplateCat = !r.top_catalyst || String(r.top_catalyst).includes("已关闭模板假新闻");
        const pushBadge = r.pushed_buy_today
          ? `<div class="rec-status-pill rec-status-ok">✅ 已触发买点推送 · ${r.pushed_buy_time || "--"} @ ${r.pushed_buy_price ? r.pushed_buy_price.toFixed(2) + "元" : "--"}</div>`
          : `<div class="rec-status-pill rec-status-wait">⏸ 观察池 · 尚未触发买点推送（勿盲目追高）</div>`;
        const vetoBadge = r.risk_veto
          ? `<div class="rec-status-pill rec-status-danger">🚨 公告一票否决（禁买）：${r.risk_veto_reason || "重大利空"}</div>`
          : (r.risk_veto_reason
              ? `<div class="rec-status-pill rec-status-safe">🛡️ ${r.risk_veto_reason}</div>`
              : "");
        return `
          <div class="rec-stock-card rec-card-v3">
            <div class="rec-card-top" style="gap:8px;align-items:center;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;">
                <span class="rank-num" style="white-space:nowrap;">TOP #${r.rank}</span>
                <strong style="font-size:17px;color:#f8fafc;white-space:nowrap;">${r.name}</strong>
                <span class="code-badge" style="white-space:nowrap;">${r.code}</span>
                <span class="sector-badge" style="white-space:nowrap;">${r.sector}</span>
              </div>
              <span class="action-badge ${r.badge_class}" style="white-space:nowrap;flex-shrink:0;">${r.action}</span>
            </div>

            <div class="rec-status-stack">
              ${pushBadge}
              ${vetoBadge}
            </div>

            <div class="rec-kpi-strip">
              <div class="rec-kpi-cell">
                <span class="rec-kpi-lbl">最新价 / 涨幅</span>
                <strong class="${cls}" style="font-size:17.5px;">${r.price.toFixed(2)} <span style="font-size:13px;">(${sign}${r.change_pct.toFixed(2)}%)</span></strong>
              </div>
              <div class="rec-kpi-cell" style="text-align:center;">
                <span class="rec-kpi-lbl">${scoreLabel}</span>
                <strong style="font-size:17.5px;color:#fbbf24;">${scoreVal} 分</strong>
              </div>
              <div class="rec-kpi-cell" style="text-align:right;">
                <span class="rec-kpi-lbl">量化 / PA / 换手</span>
                <strong style="font-size:14px;">${r.technical_score} / <span style="color:#c084fc">${r.pa_score}</span> / <span style="color:#38bdf8">${Number(r.turnover_rate || 0).toFixed(1)}%</span></strong>
              </div>
            </div>

            <div style="display:flex;gap:6px;flex-wrap:wrap;font-size:11.5px;">
              <span style="padding:3px 8px;border-radius:6px;background:${r.is_shrink_wash ? "rgba(56,189,248,0.16)" : "rgba(148,163,184,0.10)"};border:1px solid ${r.is_shrink_wash ? "rgba(56,189,248,0.45)" : "rgba(148,163,184,0.20)"};color:${r.is_shrink_wash ? "#7dd3fc" : "#cbd5e1"};font-weight:${r.is_shrink_wash ? "700" : "500"};">
                ${r.is_shrink_wash ? "💧 昨日缩量洗盘" : "📉 昨5日量比"}: ${Number(r.prev_vol_ratio_5d ?? 1.0).toFixed(2)}x
              </span>
              <span style="padding:3px 8px;border-radius:6px;background:rgba(148,163,184,0.10);border:1px solid rgba(148,163,184,0.20);color:#cbd5e1;">
                📊 今日量比: ${Number(r.volume_ratio ?? 1.0).toFixed(2)}x
              </span>
              <span style="padding:3px 8px;border-radius:6px;background:rgba(148,163,184,0.10);border:1px solid rgba(148,163,184,0.20);color:${Number(r.open_gap_pct || 0) >= 0 ? "#fda4af" : "#6ee7b7"};">
                🎯 今日开盘: ${Number(r.open_gap_pct || 0) >= 0 ? "+" : ""}${Number(r.open_gap_pct || 0).toFixed(2)}%
              </span>
            </div>

            <div class="rec-diag-list">
              ${r.limit_up_tag ? `<div class="rec-diag-row rec-diag-hot"><span class="rec-diag-k">🔥 策略</span><span class="rec-diag-v">${r.limit_up_tag}</span></div>` : ""}
              <div class="rec-diag-row"><span class="rec-diag-k">🕯️ 结构</span><span class="rec-diag-v">${r.pa_setup || ""}${cleanPaSig ? " · " + cleanPaSig : ""}</span></div>
              ${quantLine ? `<div class="rec-diag-row"><span class="rec-diag-k">📈 量化</span><span class="rec-diag-v">${quantLine}</span></div>` : ""}
              ${!isBoilerplateCat ? `<div class="rec-diag-row"><span class="rec-diag-k">📰 催化</span><span class="rec-diag-v">${r.top_catalyst}</span></div>` : ""}
            </div>

            <div class="rec-plan-box">
              <div class="rec-plan-head">
                <span style="color:#7dd3fc;font-weight:700;">📥 交易计划与防守位</span>
                <span style="color:#94a3b8;font-size:11.5px;">日内 ${r.day_range || "--"} · 盈亏比 ${r.risk_reward_ratio}:1</span>
              </div>
              <div class="rec-plan-grid">
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">头仓试探 (40%)</span>
                  <strong style="color:#f8fafc;">${r.entry_aggressive_price} 元</strong>
                </div>
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">回踩低吸 (60%)</span>
                  <strong style="color:#34d399;">${r.entry_pullback_price} 元</strong>
                </div>
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">锁仓动态防守</span>
                  <strong style="color:#fbbf24;">${r.dynamic_exit_price || r.breakeven_sell_price} 元</strong>
                </div>
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">T1 减半止盈</span>
                  <strong class="up-color">${r.sell_tp1_price} <span style="font-size:11px;">(+${r.sell_tp1_upside_pct}%)</span></strong>
                </div>
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">T2 清仓目标</span>
                  <strong class="up-color">${r.sell_tp2_price} <span style="font-size:11px;">(+${r.expected_upside_pct}%)</span></strong>
                </div>
                <div class="rec-plan-cell">
                  <span class="rec-plan-lbl">破位止损线</span>
                  <strong class="down-color">${r.stop_loss} <span style="font-size:11px;">(-${r.risk_downside_pct}%)</span></strong>
                </div>
              </div>
              <div class="rec-hold-tip">🛡️ ${r.holding_advice || `跌破 ${r.dynamic_exit_price || r.breakeven_sell_price} 元止盈离场`}</div>
            </div>

            <div class="rec-card-actions">
              <button class="btn btn-primary" style="flex:1.2;padding:9px 10px;font-size:12.5px;white-space:nowrap;" onclick="quickOrderFromCard('${r.code}', '${r.name}', ${r.price})">
                ⚡ 一键委托买入
              </button>
              <button class="btn btn-secondary" style="flex:0.9;padding:9px 10px;font-size:12.5px;white-space:nowrap;" onclick="copyThsCommand('BUY', '${r.code}', '${r.name}', ${r.price}, ${Math.max(100, Math.floor(25000 / (r.price * 100)) * 100)})">
                🍎 同花顺打开
              </button>
              <button class="btn btn-secondary" style="flex:0.8;padding:9px 10px;font-size:12.5px;white-space:nowrap;" onclick="jumpToStockAnalysis('${r.code}')">
                🔍 深度研报
              </button>
            </div>
          </div>
        `;
      })
      .join("");
  } catch (err) {
    grid.innerHTML = `<p class="up-color">扫描出错：${err.message}</p>`;
  }
}

window.jumpToStockAnalysis = function (code) {
  document.querySelector('[data-tab="tab-analyze"]').click();
  document.getElementById("stock-input").value = code;
  analyzeStock(code);
};

// ============================================================================
// TAB 3: Historical Strategy Backtest Lab (胜率 / 盈亏 / 资金净值曲线)
// ============================================================================
function initBacktestTab() {
  const btn = document.getElementById("btn-run-backtest");
  if (btn) {
    btn.addEventListener("click", () => runBacktest());
  }
  ["bt-strategy", "bt-topk", "bt-days", "bt-hold", "bt-tp-sl"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("change", () => runBacktest());
    }
  });
}

async function runBacktest() {
  const reqId = (state.backtestReqId = (state.backtestReqId || 0) + 1);
  const btn = document.getElementById("btn-run-backtest");
  const strategyEl = document.getElementById("bt-strategy");
  const strategy = strategyEl.value;
  const strategyText = strategyEl.options[strategyEl.selectedIndex]
    ? strategyEl.options[strategyEl.selectedIndex].text
    : strategy;
  const topkEl = document.getElementById("bt-topk");
  const topk = topkEl ? topkEl.value : "1";
  const days = document.getElementById("bt-days").value;
  const hold = document.getElementById("bt-hold").value;
  const [tp, sl] = document.getElementById("bt-tp-sl").value.split(",");

  btn.disabled = true;
  btn.textContent = "⏳ 正在逐日回放历史K线...";
  const summaryBox = document.getElementById("bt-summary-box");
  if (summaryBox) {
    summaryBox.innerHTML = `
      <div>⏳ <strong>正在同步回测策略：</strong><span style="color:#fbbf24">${strategyText}</span></div>
      <div>⚙️ <strong>当前参数：</strong>每日选 Top ${topk} 标的 | 回测 ${days} 个交易日 | 持仓 T+${hold} 日 | 止盈 +${tp}% / 止损 -${sl}%</div>
    `;
  }
  document.getElementById("bt-tradelog-container").innerHTML =
    `<p>🔄 正在严格按历史时间切片计算【${strategyText}】量化与PA价格行为评分，模拟 T+1 买入、顺势锁仓与阶梯止盈...</p>`;

  try {
    const url = `/api/backtest?strategy=${encodeURIComponent(strategy)}&topk=${topk}&days=${days}&hold=${hold}&tp=${tp}&sl=${sl}`;
    const res = await fetch(url);
    if (reqId !== state.backtestReqId) return;
    let data;
    const text = await res.text();
    try {
      data = JSON.parse(text);
    } catch (e) {
      throw new Error(`服务器响应格式异常 (${res.status}): ${text.slice(0, 120)}`);
    }

    if (!res.ok || data.error) {
      document.getElementById("bt-tradelog-container").innerHTML = `<p class="up-color">回测出错：${data.error || text}</p>`;
      return;
    }
    renderBacktestResult(data);
  } catch (err) {
    if (reqId !== state.backtestReqId) return;
    document.getElementById("bt-tradelog-container").innerHTML = `<p class="up-color">回测请求失败：${err.message}</p>`;
  } finally {
    if (reqId === state.backtestReqId) {
      btn.disabled = false;
      btn.textContent = "🚀 开始历史回测";
    }
  }
}

function renderBacktestResult(bt) {
  const p = bt.params;
  const m = bt.metrics;

  const winCls = m.win_rate_pct >= 50 ? "up-color" : "down-color";
  const retCls = m.total_return_pct >= 0 ? "up-color" : "down-color";
  const alphaCls = m.alpha_pct >= 0 ? "up-color" : "down-color";
  const retSign = m.total_return_pct >= 0 ? "+" : "";
  const alphaSign = m.alpha_pct >= 0 ? "+" : "";
  const profSign = m.net_profit_rmb >= 0 ? "+" : "";

  const winEl = document.getElementById("bt-winrate");
  winEl.textContent = `${m.win_rate_pct}% (${m.winning_trades}胜/${m.losing_trades}负)`;
  winEl.className = winCls;

  const retEl = document.getElementById("bt-totalret");
  retEl.textContent = `${retSign}${m.total_return_pct}% (上证指数 ${m.benchmark_return_pct >= 0 ? "+" : ""}${m.benchmark_return_pct}%)`;
  retEl.className = retCls;

  const alphaEl = document.getElementById("bt-alpha");
  alphaEl.textContent = `${alphaSign}${m.alpha_pct}%`;
  alphaEl.className = alphaCls;

  const capEl = document.getElementById("bt-capital");
  capEl.textContent = `${m.final_capital.toLocaleString()} 元 (${profSign}${m.net_profit_rmb.toLocaleString()}元)`;
  capEl.className = retCls;

  document.getElementById("bt-avgtrade").textContent =
    `${m.avg_trade_return_pct >= 0 ? "+" : ""}${m.avg_trade_return_pct}% (均盈+${m.avg_win_pct}% / 均亏${m.avg_loss_pct}%)`;
  document.getElementById("bt-rr-pf").textContent = `${m.win_loss_ratio}:1 / PF=${m.profit_factor}`;
  document.getElementById("bt-mdd").textContent = `-${m.max_drawdown_pct}%`;
  document.getElementById("bt-sharpe").textContent = `${m.sharpe_ratio}`;

  const best = bt.best_trade;
  const worst = bt.worst_trade;
  document.getElementById("bt-summary-box").innerHTML = `
    <div>📌 <strong>回测策略：</strong>${p.strategy_title}</div>
    <div>📅 <strong>测试时段：</strong><code>${p.start_date}</code> 至 <code>${p.end_date}</code> (${p.lookback_days} 个交易日)</div>
    <div>⚙️ <strong>执行纪律：</strong>每日选 Top ${p.top_k} 标的 | 持仓 T+${p.hold_days} 日 | 止盈 +${p.take_profit_pct}% / 止损 -${p.stop_loss_pct}% | 双边摩擦成本 ${p.fee_pct}%</div>
    <hr class="divider"/>
    ${
      best
        ? `<div>🔥 <strong>单笔最佳盈利：</strong><span class="up-color"><strong>+${best.net_return_pct}%</strong></span> — <code>${best.name}(${best.code})</code> [${best.signal_date} -> ${best.exit_date}] (${best.exit_reason})</div>`
        : ""
    }
    ${
      worst
        ? `<div style="margin-top:6px">⚠️ <strong>单笔最大回撤：</strong><span class="down-color"><strong>${worst.net_return_pct}%</strong></span> — <code>${worst.name}(${worst.code})</code> [${worst.signal_date} -> ${worst.exit_date}] (${worst.exit_reason})</div>`
        : ""
    }
  `;

  drawEquityCurveChart(bt.equity_curve || []);

  // Render trade log table
  const rowsHtml = (bt.trade_log || [])
    .map((tr, idx) => {
      const cls = tr.net_return_pct >= 0 ? "up-color" : "down-color";
      const sign = tr.net_return_pct >= 0 ? "+" : "";
      const badge = tr.is_win ? "✅ 盈利" : "❌ 亏损";
      return `
        <tr>
          <td>#${idx + 1}</td>
          <td><code>${tr.entry_date || tr.signal_date}</code></td>
          <td><code>${tr.exit_date}</code> (${tr.hold_days}日)</td>
          <td><strong>${tr.name}</strong> (<code>${tr.code}</code>)</td>
          <td>${tr.tech_score} / <span style="color:#c084fc">${tr.pa_score}</span></td>
          <td>
            <strong>${tr.entry_price.toFixed(2)} 元</strong><br/>
            <span style="font-size:11px;color:#38bdf8">建议建仓: ${tr.suggested_entry_zone || "-"}</span><br/>
            <span style="font-size:11px;color:#94a3b8">买日高低: ${tr.entry_day_range || "-"}</span>
          </td>
          <td>
            <span class="up-color" style="font-weight:600">T1: ${tr.target_sell_price ? tr.target_sell_price.toFixed(2) : "-"}</span><br/>
            <span style="font-size:11.5px;color:#a78bfa">T2: ${tr.target_tp2_price ? tr.target_tp2_price.toFixed(2) : "-"}</span><br/>
            <span class="down-color" style="font-size:11px">止损: ${tr.stop_sell_price ? tr.stop_sell_price.toFixed(2) : "-"}</span>
          </td>
          <td>
            <strong>${tr.exit_price.toFixed(2)} 元</strong><br/>
            <span style="font-size:11px;color:#94a3b8">卖日高低: ${tr.exit_day_range || "-"}</span>
          </td>
          <td class="${cls}"><strong>${sign}${tr.net_return_pct.toFixed(2)}%</strong></td>
          <td>${badge} · ${tr.exit_reason}</td>
        </tr>
      `;
    })
    .join("");

  document.getElementById("bt-tradelog-container").innerHTML = `
    <table>
      <thead>
        <tr>
          <th>序号</th>
          <th>推荐买入日</th>
          <th>平仓卖出日</th>
          <th>股票名称(代码)</th>
          <th>量化/PA分</th>
          <th>📥 实际建仓价 (建议建仓区间)</th>
          <th>📤 预设止盈卖出价(T1减半/T2清仓) / 止损价</th>
          <th>📤 实际成交卖出价</th>
          <th>净收益率(扣费后)</th>
          <th>卖出触发原因</th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
    </table>
  `;
}

function drawEquityCurveChart(curve) {
  const canvas = document.getElementById("bt-equity-canvas");
  if (!canvas || !curve || !curve.length) return;
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);

  const padL = 62;
  const padR = 24;
  const padT = 20;
  const padB = 30;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  let minV = 0.95;
  let maxV = 1.05;
  curve.forEach((pt) => {
    minV = Math.min(minV, pt.strategy_nav, pt.benchmark_nav);
    maxV = Math.max(maxV, pt.strategy_nav, pt.benchmark_nav);
  });
  const margin = (maxV - minV) * 0.1 || 0.02;
  minV -= margin;
  maxV += margin;

  const yNav = (v) => padT + plotH - ((v - minV) / (maxV - minV)) * plotH;

  // Grid lines
  ctx.strokeStyle = "rgba(255,255,255,0.06)";
  ctx.fillStyle = "#94a3b8";
  ctx.font = "11px monospace";
  for (let i = 0; i <= 4; i++) {
    const y = padT + (plotH / 4) * i;
    const val = maxV - ((maxV - minV) / 4) * i;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(W - padR, y);
    ctx.stroke();
    ctx.fillText(val.toFixed(3), 6, y + 4);
  }

  // Baseline 1.000
  if (minV <= 1.0 && maxV >= 1.0) {
    const y1 = yNav(1.0);
    ctx.strokeStyle = "rgba(255,255,255,0.22)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(padL, y1);
    ctx.lineTo(W - padR, y1);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  const n = curve.length;
  const xIdx = (i) => padL + (i / Math.max(n - 1, 1)) * plotW;

  // Benchmark line (blue dashed)
  ctx.strokeStyle = "#38bdf8";
  ctx.lineWidth = 1.8;
  ctx.beginPath();
  curve.forEach((pt, i) => {
    const x = xIdx(i);
    const y = yNav(pt.benchmark_nav);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // Strategy NAV line (red bold + gradient fill)
  ctx.strokeStyle = "#f43f5e";
  ctx.lineWidth = 2.6;
  ctx.beginPath();
  curve.forEach((pt, i) => {
    const x = xIdx(i);
    const y = yNav(pt.strategy_nav);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // Date labels on X axis
  ctx.fillStyle = "#94a3b8";
  ctx.fillText(curve[0].date, padL, H - 8);
  if (n > 2) {
    const mid = Math.floor(n / 2);
    ctx.fillText(curve[mid].date, xIdx(mid) - 30, H - 8);
  }
  ctx.fillText(curve[n - 1].date, W - padR - 68, H - 8);
}

// ============================================================================
// TAB 3: Interactive AI Agent Chat
// ============================================================================
function initChat() {
  const input = document.getElementById("chat-input");
  const btn = document.getElementById("btn-send-chat");

  btn.addEventListener("click", () => {
    const text = input.value.trim();
    if (text) sendChatMessage(text);
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const text = input.value.trim();
      if (text) sendChatMessage(text);
    }
  });

  document.querySelectorAll(".prompt-btn").forEach((b) => {
    b.addEventListener("click", () => {
      const prompt = b.getAttribute("data-prompt");
      sendChatMessage(prompt);
    });
  });
}

async function sendChatMessage(text) {
  const input = document.getElementById("chat-input");
  const container = document.getElementById("chat-messages");
  input.value = "";

  container.insertAdjacentHTML(
    "beforeend",
    `<div class="message user">
      <div class="msg-avatar">👤</div>
      <div class="msg-bubble">${escapeHtml(text)}</div>
    </div>`
  );

  const loadingId = "msg-" + Date.now();
  container.insertAdjacentHTML(
    "beforeend",
    `<div class="message assistant" id="${loadingId}">
      <div class="msg-avatar">🤖</div>
      <div class="msg-bubble">⏳ Agent 正在调用A股前复权行情、PA价格行为学引擎、量化指标与新闻情绪工具进行深度研判...</div>
    </div>`
  );
  container.scrollTop = container.scrollHeight;

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: text,
        history: state.chatHistory,
      }),
    });
    const data = await res.json();
    const traceHtml = (data.tool_traces || [])
      .map((t) => `<div style="font-size:12px;color:#6ee7b7;margin-bottom:4px;">🔧 <strong>调用工具 [${t.tool}]</strong>: ${escapeHtml(t.summary)}</div>`)
      .join("");

    const bubbleEl = document.querySelector(`#${loadingId} .msg-bubble`);
    bubbleEl.innerHTML = `
      ${traceHtml ? `<div style="background:rgba(16,185,129,0.08);border:1px solid rgba(16,185,129,0.25);padding:8px 10px;border-radius:6px;margin-bottom:10px;">${traceHtml}</div>` : ""}
      <div class="markdown-body">${renderMarkdown(data.reply || "")}</div>
    `;

    state.chatHistory.push({ role: "user", content: text });
    state.chatHistory.push({ role: "assistant", content: data.reply || "" });
  } catch (err) {
    const bubbleEl = document.querySelector(`#${loadingId} .msg-bubble`);
    bubbleEl.innerHTML = `<span class="up-color">请求出错：${err.message}</span>`;
  }
  container.scrollTop = container.scrollHeight;
}

// ============================================================================
// Settings Modal & Lightweight Markdown Renderer
// ============================================================================
function initSettingsModal() {
  const modal = document.getElementById("settings-modal");
  document.getElementById("btn-open-settings").addEventListener("click", () => {
    modal.classList.remove("hidden");
  });
  document.getElementById("btn-close-settings").addEventListener("click", () => {
    modal.classList.add("hidden");
  });
  document.getElementById("btn-save-settings").addEventListener("click", async () => {
    const payload = {
      provider: document.getElementById("cfg-provider").value,
      gemini_api_key: document.getElementById("cfg-gemini-key").value,
      gemini_model: document.getElementById("cfg-gemini-model").value,
      openai_base_url: document.getElementById("cfg-openai-url").value,
      openai_api_key: document.getElementById("cfg-openai-key").value,
      openai_model: document.getElementById("cfg-openai-model").value,
    };
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const cfg = await res.json();
    updateEngineBadge(cfg);
    modal.classList.add("hidden");
  });
}

async function loadConfigStatus() {
  try {
    const res = await fetch("/api/config");
    const cfg = await res.json();
    document.getElementById("cfg-provider").value = cfg.provider || "auto";
    document.getElementById("cfg-gemini-model").value = cfg.gemini_model || "gemini-2.5-flash";
    document.getElementById("cfg-openai-url").value = cfg.openai_base_url || "https://api.deepseek.com/v1";
    document.getElementById("cfg-openai-model").value = cfg.openai_model || "deepseek-chat";
    updateEngineBadge(cfg);
  } catch (e) {
    console.error(e);
  }
}

function updateEngineBadge(cfg) {
  const badge = document.getElementById("engine-badge");
  if (cfg.active_engine === "gemini") {
    badge.textContent = `⚡ Gemini (${cfg.gemini_model})`;
  } else if (cfg.active_engine === "openai") {
    badge.textContent = `⚡ LLM (${cfg.openai_model})`;
  } else {
    badge.textContent = "⚡ 内置A股[量化+PA+情绪]三维引擎";
  }
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function renderMarkdown(md) {
  if (!md) return "";
  let html = escapeHtml(md);

  html = html.replace(
    /(?:^|\n)(\|.+\|\n\|[-:| ]+\|\n(?:\|.*\|\n?)+)/g,
    (match) => {
      const lines = match.trim().split("\n");
      const headers = lines[0]
        .split("|")
        .slice(1, -1)
        .map((c) => `<th>${c.trim()}</th>`)
        .join("");
      const rows = lines
        .slice(2)
        .map((r) => {
          const cols = r
            .split("|")
            .slice(1, -1)
            .map((c) => `<td>${c.trim()}</td>`)
            .join("");
          return `<tr>${cols}</tr>`;
        })
        .join("");
      return `<table><thead><tr>${headers}</tr></thead><tbody>${rows}</tbody></table>`;
    }
  );

  html = html
    .replace(/^#### (.*$)/gim, "<h4>$1</h4>")
    .replace(/^### (.*$)/gim, "<h3>$1</h3>")
    .replace(/^## (.*$)/gim, "<h3>$1</h3>")
    .replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/^&gt; (.*$)/gim, "<blockquote>$1</blockquote>")
    .replace(/^- (.*$)/gim, "<li>$1</li>")
    .replace(/^---$/gim, "<hr class='divider'/>")
    .replace(/\n\n/g, "<br/><br/>");

  return html;
}

// ============================================================================
// TAB 5: Galaxy Securities x Tonghuashun Auto-Trader & Execution Center
// ============================================================================
let autoPatrolIntervalId = null;
let lastAnnouncedAlertId = null;

function speakTradeAlert(text) {
  try {
    const voiceEl = document.getElementById("at-voice");
    if (voiceEl && !voiceEl.checked) return;
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = "zh-CN";
      utter.rate = 1.08;
      window.speechSynthesis.speak(utter);
    }
  } catch (e) {
    // ignore speech error
  }
}

function initAutoTraderTab() {
  const syncThsBtn = document.getElementById("btn-at-sync-ths");
  if (syncThsBtn) {
    syncThsBtn.addEventListener("click", () => syncMacTonghuashun());
  }
  const toggleCalBtn = document.getElementById("btn-at-toggle-cal");
  const calBox = document.getElementById("at-calibrate-box");
  if (toggleCalBtn && calBox) {
    toggleCalBtn.addEventListener("click", () => {
      calBox.style.display = calBox.style.display === "none" ? "block" : "none";
    });
  }
  const submitCalBtn = document.getElementById("btn-at-submit-cal");
  if (submitCalBtn) {
    submitCalBtn.addEventListener("click", async () => {
      const rawText = (document.getElementById("at-cal-text").value || "").trim();
      const cashVal = parseFloat(document.getElementById("at-cal-cash").value || "0") || 0;
      const holdings = [];
      rawText.split(/\n+/).forEach((line) => {
        const parts = line.trim().split(/[\s,，]+/);
        if (parts.length >= 3) {
          const code = parts[0].trim();
          const shares = parseInt(parts[1], 10);
          const entry_price = parseFloat(parts[2]);
          if (code && shares > 0 && entry_price > 0) {
            holdings.push({ code, shares, entry_price, entry_date: "2026-11-20", entry_time: "实盘校准" });
          }
        }
      });
      if (holdings.length === 0) return;
      submitCalBtn.disabled = true;
      submitCalBtn.textContent = "⏳ 正在校准并重算...";
      try {
        const res = await fetch("/api/autotrader/calibrate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ holdings, cash_available: cashVal }),
        });
        const data = await res.json();
        renderAutoTraderState(data);
        if (calBox) calBox.style.display = "none";
      } finally {
        submitCalBtn.disabled = false;
        submitCalBtn.textContent = "✅ 立即校准并重算止盈止损";
      }
    });
  }
  const patrolBtn = document.getElementById("btn-at-patrol");
  if (patrolBtn) {
    patrolBtn.addEventListener("click", () => runAutoTraderPatrol(true));
  }
  const timerBtn = document.getElementById("btn-at-timer");
  if (timerBtn) {
    timerBtn.addEventListener("click", () => toggleAutoPatrolTimer());
  }
  const resetBtn = document.getElementById("btn-at-reset");
  if (resetBtn) {
    resetBtn.addEventListener("click", async () => {
      const res = await fetch("/api/autotrader/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ initial_capital: 100000 }),
      });
      const data = await res.json();
      renderAutoTraderState(data);
    });
  }
  const manualBuyBtn = document.getElementById("btn-at-manual-buy");
  if (manualBuyBtn) {
    manualBuyBtn.addEventListener("click", async () => {
      const code = document.getElementById("at-manual-code").value.trim();
      if (!code) return;
      const pVal = document.getElementById("at-manual-price").value;
      const sVal = document.getElementById("at-manual-shares").value;
      manualBuyBtn.disabled = true;
      manualBuyBtn.textContent = "⏳ 正在报单...";
      try {
        const res = await fetch("/api/autotrader/buy", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            code,
            price: pVal ? parseFloat(pVal) : null,
            shares: sVal ? parseInt(sVal, 10) : null,
            reason: "📥 托管台手动指定委托建仓",
            force_now: true,
          }),
        });
        const data = await res.json();
        if (!data.ok) {
          document.getElementById("at-status-banner").innerHTML = `<span class="up-color">⚠️ 报单拦截：${data.error}</span>`;
        } else if (data.status) {
          renderAutoTraderState(data.status);
          speakTradeAlert(`银河同花顺托管台已买入 ${data.order.name} ${data.order.shares}股`);
        }
      } finally {
        manualBuyBtn.disabled = false;
        manualBuyBtn.textContent = "📥 立即委托买入";
      }
    });
  }

  ["at-mode", "at-channel", "at-strategy", "at-entry-window", "at-budget", "at-maxpos", "at-enforce-t1", "at-voice"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("change", () => saveAutoTraderConfig());
    }
  });
  const saveCfgBtn = document.getElementById("btn-at-save-cfg");
  if (saveCfgBtn) {
    saveCfgBtn.addEventListener("click", () => saveAutoTraderConfig());
  }
  const auditDaysEl = document.getElementById("at-audit-days");
  if (auditDaysEl) {
    auditDaysEl.addEventListener("change", () => loadThsTradeAudit());
  }
  const refreshAuditBtn = document.getElementById("btn-at-refresh-audit");
  if (refreshAuditBtn) {
    refreshAuditBtn.addEventListener("click", () => loadThsTradeAudit());
  }
  const toggleAlertsBtn = document.getElementById("btn-at-toggle-alerts");
  if (toggleAlertsBtn) {
    toggleAlertsBtn.addEventListener("click", () => {
      const box = document.getElementById("at-alerts-container");
      if (box) box.style.display = box.style.display === "none" ? "block" : "none";
    });
  }
  const clearAlertsBtn = document.getElementById("btn-at-clear-alerts");
  if (clearAlertsBtn) {
    clearAlertsBtn.addEventListener("click", async () => {
      try {
        const res = await fetch("/api/autotrader/clear_alerts", { method: "POST" });
        const data = await res.json();
        renderAutoTraderState(data);
      } catch (e) {}
    });
  }
}

async function saveAutoTraderConfig() {
  const payload = {
    execution_mode: document.getElementById("at-mode").value,
    broker_channel: document.getElementById("at-channel").value,
    strategy: document.getElementById("at-strategy").value,
    entry_window_mode: document.getElementById("at-entry-window") ? document.getElementById("at-entry-window").value : "golden_dual",
    max_single_order_rmb: parseFloat(document.getElementById("at-budget").value || "25000"),
    max_positions: parseInt(document.getElementById("at-maxpos").value || "3", 10),
    enforce_t1_rule: document.getElementById("at-enforce-t1").checked,
    enable_voice_alert: document.getElementById("at-voice").checked,
    bridge_url: (document.getElementById("at-bridge-url") ? document.getElementById("at-bridge-url").value.trim() : "") || "http://127.0.0.1:8899",
    galaxy_account_id: document.getElementById("at-account-id") ? document.getElementById("at-account-id").value.trim() : "",
  };
  const res = await fetch("/api/autotrader/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  renderAutoTraderState(data);
}

async function deletePushedSignal(sigId) {
  if (!sigId) return;
  try {
    const res = await fetch("/api/autotrader/delete_signal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: sigId }),
    });
    const data = await res.json();
    renderAutoTraderState(data);
  } catch (e) {}
}
window.deletePushedSignal = deletePushedSignal;

async function loadAutoTraderStatus() {
  try {
    const res = await fetch("/api/autotrader/status");
    const data = await res.json();
    renderAutoTraderState(data);
  } catch (e) {
    // ignore
  }
}

// Quiet 8-second live UI auto-refresh when Tab 5 is active (pulls 6s native Swift daemon updates automatically)
setInterval(() => {
  const tabEl = document.getElementById("tab-autotrader");
  if (tabEl && tabEl.classList.contains("active") && !document.hidden) {
    loadAutoTraderStatus();
  }
}, 8000);

async function loadThsTradeAudit() {
  const daysEl = document.getElementById("at-audit-days");
  const days = daysEl ? daysEl.value : "60";
  const diagEl = document.getElementById("at-audit-diagnosis");
  const tableEl = document.getElementById("at-audit-table-container");
  try {
    const res = await fetch(`/api/autotrader/trade_audit?days=${encodeURIComponent(days)}`);
    const data = await res.json();
    if (!data || !data.ok) return;
    const s = data.summary || {};

    if (diagEl) {
      diagEl.innerHTML = `<strong>🔍 实盘操盘行为复盘诊断：</strong><span>${s.diagnosis || "--"}</span>`;
    }
    const wrEl = document.getElementById("aud-winrate");
    if (wrEl) {
      wrEl.className = s.win_rate_pct >= 50 ? "up-color" : "down-color";
      wrEl.textContent = `${s.win_rate_pct}% (${s.win_count}胜 / ${s.loss_count}负)`;
    }
    const agWrEl = document.getElementById("aud-agent-winrate");
    const agSubEl = document.getElementById("aud-agent-sub");
    if (agWrEl) {
      const aWr = Number(s.agent_advice_win_rate_pct || 0);
      agWrEl.className = aWr >= 50 ? "up-color" : "down-color";
      agWrEl.textContent = `${aWr}% (${s.agent_advice_win_count || 0}胜 / ${s.agent_advice_loss_count || 0}负)`;
    }
    if (agSubEl) {
      const wrD = Number(s.agent_advice_wr_delta || 0);
      const alphaRmb = Number(s.agent_advice_alpha_rmb || 0);
      const wrSign = wrD >= 0 ? "+" : "";
      const rmbSign = alphaRmb >= 0 ? "+" : "";
      const followTxt =
        (s.agent_followed_count || 0) > 0
          ? ` | 直接跟单 ${s.agent_followed_count}笔(${s.agent_followed_win_rate_pct}%)`
          : "";
      agSubEl.textContent = `较实盘 ${wrSign}${wrD.toFixed(1)}% | 盈亏改善 ${rmbSign}${Math.round(alphaRmb).toLocaleString()}元${followTxt}`;
    }
    const pnlEl = document.getElementById("aud-pnl");
    if (pnlEl) {
      const sign = s.total_pnl_rmb >= 0 ? "+" : "";
      pnlEl.className = s.total_pnl_rmb >= 0 ? "up-color" : "down-color";
      pnlEl.textContent = `${sign}${Number(s.total_pnl_rmb || 0).toLocaleString()} 元`;
    }
    const rrEl = document.getElementById("aud-rr-pf");
    if (rrEl) {
      rrEl.textContent = `${s.win_loss_ratio}:1 / PF=${s.profit_factor} (均盈+${s.avg_win_pct}% / 均亏${s.avg_loss_pct}%)`;
    }
    const slEl = document.getElementById("aud-oversl");
    if (slEl) {
      slEl.textContent = `${s.over_sl_count} 笔 (${Number(s.over_sl_loss_rmb || 0).toLocaleString()} 元)`;
    }

    const trades = data.closed_trades || [];
    if (tableEl) {
      if (trades.length === 0) {
        tableEl.innerHTML = `<p style="color:#94a3b8;">该统计周期内暂无已平仓的同花顺实盘闭环交易记录。</p>`;
      } else {
        tableEl.innerHTML = `
          <table>
            <thead>
              <tr>
                <th>股票名称(代码)</th>
                <th>实盘买入时间 & 均价</th>
                <th>实盘卖出时间 & 均价</th>
                <th>股数(持仓)</th>
                <th>实盘净盈亏 / 收益率</th>
                <th>🤖 依据Agent建议操作结果</th>
                <th>指令来源比对 (Agent vs 人为)</th>
                <th>买点时段 & 止盈止损纪律归因</th>
              </tr>
            </thead>
            <tbody>
              ${trades
                .map((t) => {
                  const cls = t.is_win ? "up-color" : "down-color";
                  const sign = t.pnl_rmb >= 0 ? "+" : "";
                  const srcColor = t.source_tag.includes("Agent") ? "#34d399" : "#fbbf24";
                  let agentCellHtml = `<span style="color:#64748b;font-size:11px;">${t.agent_sim_reason || "暂无次日K线"}</span>`;
                  if (t.agent_sim_pnl_pct !== null && t.agent_sim_pnl_pct !== undefined) {
                    const aCls = t.agent_sim_is_win ? "up-color" : "down-color";
                    const aSign = t.agent_sim_pnl_pct >= 0 ? "+" : "";
                    const dSign = (t.agent_vs_human_diff_pct || 0) >= 0 ? "+" : "";
                    const dColor = (t.agent_vs_human_diff_pct || 0) >= 0 ? "#34d399" : "#fb7185";
                    agentCellHtml = `
                      <div class="${aCls}"><strong>${aSign}${Number(t.agent_sim_pnl_pct).toFixed(2)}%</strong> <span style="font-size:11px;">(${aSign}${Number(t.agent_sim_pnl_rmb || 0).toLocaleString()}元)</span></div>
                      <div style="font-size:11px;color:#cbd5e1;">${t.agent_sim_reason} @ ${Number(t.agent_sim_exit_price || 0).toFixed(2)}元</div>
                      <div style="font-size:11px;color:${dColor};">较人为 ${dSign}${Number(t.agent_vs_human_diff_pct || 0).toFixed(2)}%</div>
                    `;
                  }
                  return `
                    <tr>
                      <td><strong>${t.name}</strong> (<code>${t.code}</code>)</td>
                      <td><code>${t.buy_date} ${t.buy_time.slice(0, 5)}</code><br/><strong>${Number(t.buy_price).toFixed(3).replace(/0$/, "")} 元</strong></td>
                      <td><code>${t.sell_date} ${t.sell_time.slice(0, 5)}</code><br/><strong>${Number(t.sell_price).toFixed(3).replace(/0$/, "")} 元</strong></td>
                      <td>${t.shares} 股<br/><span style="font-size:11px;color:#94a3b8">持${t.hold_days}天</span></td>
                      <td class="${cls}">
                        <strong>${sign}${t.pnl_rmb.toLocaleString()} 元</strong><br/>
                        <strong>${sign}${t.pnl_pct.toFixed(2)}%</strong>
                      </td>
                      <td style="font-size:12px;">${agentCellHtml}</td>
                      <td style="font-size:12px;">
                        <div style="color:${srcColor};font-weight:700;">${t.source_tag}</div>
                        <div style="color:#94a3b8;font-size:11px;">${t.diff_note}</div>
                      </td>
                      <td style="font-size:12px;">
                        <div>${t.timing_tag}</div>
                        <div style="color:${t.exec_tag.includes("🚨") ? "#fb7185" : "#cbd5e1"};font-weight:600;">${t.exec_tag}</div>
                      </td>
                    </tr>
                  `;
                })
                .join("")}
            </tbody>
          </table>
        `;
      }
    }
  } catch (e) {
    if (diagEl) diagEl.textContent = `加载同花顺实盘复盘失败: ${e.message}`;
  }
}

async function syncMacTonghuashun() {
  const btn = document.getElementById("btn-at-sync-ths");
  const banner = document.getElementById("at-patrol-banner") || document.getElementById("at-status-banner");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 正在直读Mac同花顺实时持仓...";
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  let feedbackText = "";
  try {
    const res = await fetch("/api/autotrader/sync_ths", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: true }),
      signal: ctrl.signal,
    });
    const text = await res.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch (e) {
      throw new Error(`返回格式异常 (${res.status})`);
    }
    if (!res.ok || data.error) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    renderAutoTraderState(data);
    const posCnt = (data.positions || []).length;
    const cashVal = Number((data.account || {}).cash || 0);
    const summaryStr = String((data.account || {}).last_patrol_summary || "");
    const isWarn = summaryStr.includes("⚠️");
    feedbackText = isWarn
      ? "⚠️ 未检测到持仓表（请切到同花顺持仓页）"
      : `✅ 已同步 (${posCnt}只持仓 · 可用${Math.round(cashVal).toLocaleString()}元)`;
    if (banner) {
      banner.style.transition = "box-shadow 0.25s ease";
      banner.style.boxShadow = isWarn
        ? "0 0 0 2px rgba(245,158,11,0.75)"
        : "0 0 0 2px rgba(16,185,129,0.75)";
      setTimeout(() => {
        banner.style.boxShadow = "";
      }, 2200);
    }
    speakTradeAlert("已从Mac同花顺实时同步您的银河证券持仓并更新止盈止损点");
  } catch (err) {
    const msg = err.name === "AbortError" ? "读取超时(15s)" : (err.message || "网络异常");
    feedbackText = `❌ 同步失败：${msg}`;
    if (banner) {
      banner.textContent = `❌ 同步 Mac 同花顺实时持仓失败：${msg}（请确认同花顺已打开并停留在【交易 → 持仓】页面）`;
      banner.style.boxShadow = "0 0 0 2px rgba(244,63,94,0.75)";
      setTimeout(() => {
        banner.style.boxShadow = "";
      }, 3000);
    }
  } finally {
    clearTimeout(timer);
    if (btn) {
      btn.textContent = feedbackText || "🍎 同步Mac同花顺实时持仓";
      setTimeout(() => {
        btn.disabled = false;
        btn.textContent = "🍎 同步Mac同花顺实时持仓";
      }, feedbackText.startsWith("❌") || feedbackText.startsWith("⚠️") ? 3500 : 2500);
    }
  }
}

async function runAutoTraderPatrol(autoBuy = true) {
  const btn = document.getElementById("btn-at-patrol");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 正在巡检盘中实时买卖点...";
  }
  try {
    const res = await fetch("/api/autotrader/patrol", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_buy: autoBuy }),
    });
    const data = await res.json();
    renderAutoTraderState(data);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "⚡ 立即巡检并自动捕捉买卖点";
    }
  }
}

function toggleAutoPatrolTimer() {
  const btn = document.getElementById("btn-at-timer");
  if (autoPatrolIntervalId) {
    clearInterval(autoPatrolIntervalId);
    autoPatrolIntervalId = null;
    btn.textContent = "⏱️ 开启每20秒自动盯盘";
    btn.className = "btn btn-secondary";
  } else {
    runAutoTraderPatrol(true);
    autoPatrolIntervalId = setInterval(() => {
      runAutoTraderPatrol(true);
    }, 20000);
    btn.textContent = "🟢 自动盯盘巡检运行中 (每20秒 · 点击停止)";
    btn.className = "btn btn-primary";
    speakTradeAlert("已开启每20秒自动盯盘与下单托管");
  }
}

window.quickOrderFromCard = async function (code, name, price) {
  // Switch to Tab 5 and place order immediately
  const tabBtn = document.querySelector('[data-tab="tab-autotrader"]');
  if (tabBtn) tabBtn.click();
  const res = await fetch("/api/autotrader/buy", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      code,
      price,
      reason: `⚡ 从智能选股雷达一键委托买入 ${name}(${code})`,
      force_now: true,
    }),
  });
  const data = await res.json();
  if (!data.ok) {
    await loadAutoTraderStatus();
    document.getElementById("at-status-banner").innerHTML = `<span class="up-color">⚠️ 委托拦截：${data.error}</span>`;
  } else if (data.status) {
    renderAutoTraderState(data.status);
    speakTradeAlert(`已为您委托建仓 ${name}，买入价 ${price}元`);
  }
};

window.manualSellPosition = async function (code, ratio, bypassT1 = false) {
  const res = await fetch("/api/autotrader/sell", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      code,
      ratio,
      bypass_t1: bypassT1,
      reason: ratio < 0.9 ? "📤 手动触发 T1 减半仓止盈并推保本" : "📤 手动触发全额平仓卖出",
    }),
  });
  const data = await res.json();
  if (!data.ok) {
    document.getElementById("at-status-banner").innerHTML = `<span class="up-color">⚠️ 平仓提示：${data.error}</span>`;
  } else if (data.status) {
    renderAutoTraderState(data.status);
    speakTradeAlert(`已平仓卖出 ${data.order.name} ${data.order.shares}股`);
  }
};

window.confirmPendingOrder = async function (orderId) {
  const res = await fetch("/api/autotrader/confirm", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order_id: orderId }),
  });
  const data = await res.json();
  if (data.status) renderAutoTraderState(data.status);
};

window.cancelPendingOrder = async function (orderId) {
  const res = await fetch("/api/autotrader/cancel", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order_id: orderId }),
  });
  const data = await res.json();
  if (data.status) renderAutoTraderState(data.status);
};

window.copyThsCommand = async function (dir, code, name, price, shares) {
  const act = dir === "BUY" ? "买入" : "卖出";
  const text = `【银河证券·Mac同花顺委托】${act} ${name}(${code}) | 限价: ${Number(price).toFixed(2)}元 | 数量: ${shares}股`;
  if (navigator.clipboard) {
    navigator.clipboard.writeText(code).catch(() => {});
  }
  try {
    const res = await fetch("/api/autotrader/mac_ths", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: dir,
        code,
        name,
        price,
        shares,
      }),
    });
    const data = await res.json();
    const banner = document.getElementById("at-status-banner");
    if (banner) {
      banner.innerHTML = `<span style="color:#34d399;font-weight:700;">🍎 ${data.msg || text}（已在 Mac 同花顺为您自动输入代码 ${code} 并切入该股，也可直接按 ⌘+V 粘贴）</span>`;
    }
  } catch (e) {
    const banner = document.getElementById("at-status-banner");
    if (banner) {
      banner.innerHTML = `<span style="color:#34d399;font-weight:700;">📋 已复制股票代码 <code>${code}</code> 至 Mac 剪贴板！${text}（直接在 Mac 同花顺按 ⌘+V 即可粘贴代码）</span>`;
    }
  }
};

function renderAutoTraderState(st) {
  if (!st || !st.account || !st.config) return;
  const cfg = st.config;
  const acc = st.account;

  // Sync controls
  const modeEl = document.getElementById("at-mode");
  if (modeEl) modeEl.value = cfg.execution_mode || "paper_auto";
  const chEl = document.getElementById("at-channel");
  if (chEl) chEl.value = cfg.broker_channel || "mac_ths_native";
  const strEl = document.getElementById("at-strategy");
  if (strEl) strEl.value = cfg.strategy || "limit_up";
  const winEl = document.getElementById("at-entry-window");
  if (winEl) winEl.value = cfg.entry_window_mode || "golden_dual";
  const budEl = document.getElementById("at-budget");
  if (budEl) budEl.value = String(Math.round(cfg.max_single_order_rmb || 25000));
  const mpEl = document.getElementById("at-maxpos");
  if (mpEl) mpEl.value = String(cfg.max_positions || 3);
  const t1El = document.getElementById("at-enforce-t1");
  if (t1El) t1El.checked = Boolean(cfg.enforce_t1_rule);
  const vEl = document.getElementById("at-voice");
  if (vEl) vEl.checked = Boolean(cfg.enable_voice_alert);
  const urlEl = document.getElementById("at-bridge-url");
  if (urlEl && cfg.bridge_url) urlEl.value = cfg.bridge_url;
  const accIdEl = document.getElementById("at-account-id");
  if (accIdEl && cfg.galaxy_account_id !== undefined) accIdEl.value = cfg.galaxy_account_id;

  // Check if new alert should be voice-announced
  if (st.latest_alerts && st.latest_alerts.length > 0) {
    const topAlert = st.latest_alerts[0];
    if (lastAnnouncedAlertId && lastAnnouncedAlertId !== topAlert.id) {
      speakTradeAlert(`${topAlert.title}，${topAlert.detail.slice(0, 45)}`);
    }
    lastAnnouncedAlertId = topAlert.id;
  }

  // Pre-fill manual calibration box with current positions & cash
  const calTextEl = document.getElementById("at-cal-text");
  if (calTextEl && !calTextEl.matches(":focus") && (st.positions || []).length > 0) {
    calTextEl.value = (st.positions || [])
      .map((p) => `${p.code},${p.shares},${p.entry_price}`)
      .join("\n");
  }
  const calCashEl = document.getElementById("at-cal-cash");
  if (calCashEl && !calCashEl.matches(":focus")) {
    calCashEl.value = String(acc.cash ?? 0);
  }

  // Banner
  const banner = document.getElementById("at-status-banner");
  if (banner) {
    const th = st.sentiment_thermometer || {};
    const tScore = th.score_0_100 !== undefined ? Number(th.score_0_100).toFixed(1) : "--";
    const tMult = th.regime_mult !== undefined ? Number(th.regime_mult) : 1.0;
    const tLabel = th.regime_label || "正常/强势满额";
    const baseCap = Number(cfg.max_single_order_rmb || 35000);
    const effCap = Math.round(baseCap * tMult);
    const tColor = tMult <= 0 ? "#fb7185" : (tMult < 1 ? "#fbbf24" : "#34d399");
    const tBg = tMult <= 0 ? "rgba(244,63,94,0.14)" : (tMult < 1 ? "rgba(245,158,11,0.14)" : "rgba(16,185,129,0.12)");
    const tBorder = tMult <= 0 ? "rgba(244,63,94,0.45)" : (tMult < 1 ? "rgba(245,158,11,0.45)" : "rgba(16,185,129,0.38)");
    const thermoRow = th.available
      ? `<div style="margin-top:7px;padding:6px 10px;border-radius:6px;background:${tBg};border:1px solid ${tBorder};display:flex;flex-wrap:wrap;gap:10px;align-items:center;font-size:12.5px;">
           <strong style="color:${tColor};">🌡️ 情绪分级仓位：${tScore} / 100（${tLabel} · 仓位系数 ×${tMult.toFixed(1)}）</strong>
           <span style="color:#e2e8f0;">有效单笔上限：<strong style="color:${tColor};">${effCap.toLocaleString()} 元</strong>（原 ${baseCap.toLocaleString()} 元）</span>
           <span style="color:#94a3b8;font-size:12px;">上涨 ${th.up_ratio_pct ?? "--"}% · 炸板率 ${th.blown_board_rate_pct ?? "--"}% · 真跌停 ${th.real_limit_down_cnt ?? 0} 家（&lt;30冰点空仓 / 30~55半仓 / ≥55满额）</span>
         </div>`
      : "";
    banner.innerHTML = `
      <div>
        <strong>📡 实时巡检汇报：</strong><span>${acc.last_patrol_summary || "--"}</span> &nbsp;|&nbsp;
        <strong>🔌 交易通道：</strong><span style="color:#fbbf24">${acc.bridge_status_msg || "--"}</span>
      </div>
      ${thermoRow}
    `;
  }

  // Account Metrics
  const pnlSign = acc.total_pnl >= 0 ? "+" : "";
  const pnlCls = acc.total_pnl >= 0 ? "up-color" : "down-color";
  const assetsEl = document.getElementById("at-total-assets");
  if (assetsEl) {
    assetsEl.className = pnlCls;
    assetsEl.textContent = `${acc.total_assets.toLocaleString()} 元 (${pnlSign}${acc.total_pnl.toLocaleString()}元 / ${pnlSign}${acc.total_pnl_pct}%)`;
  }
  const cashEl = document.getElementById("at-cash-mv");
  if (cashEl) {
    cashEl.textContent = `可用 ${acc.cash.toLocaleString()} 元 / 市值 ${acc.market_value.toLocaleString()} 元`;
  }
  const posCntEl = document.getElementById("at-pos-count");
  if (posCntEl) {
    posCntEl.textContent = `持仓 ${(st.positions || []).length} / ${cfg.max_positions} 只 (今日已买 ${acc.today_buy_count || 0}/${cfg.daily_max_buys} 次 | 历史 ${acc.win_count || 0}胜/${acc.loss_count || 0}负)`;
  }
  const brEl = document.getElementById("at-bridge-badge");
  if (brEl) {
    brEl.style.color = acc.bridge_online ? "#34d399" : "#fbbf24";
    if (cfg.broker_channel === "mac_ths_native" && acc.bridge_online) {
      brEl.textContent = "🍎 Mac 原生同花顺.app 直连就绪 (零 Windows)";
    } else {
      brEl.textContent = acc.bridge_online ? "🟢 银河/同花顺实盘网关已连接" : "🟢 Mac本地1:1实盘账本运行中";
    }
  }
  const timeEl = document.getElementById("at-last-patrol-time");
  if (timeEl) {
    timeEl.textContent = `最近巡检: ${acc.last_patrol_at || "--"}`;
  }

  // Pending Orders (Semi-Auto)
  const pendingSec = document.getElementById("at-pending-section");
  const pendingCont = document.getElementById("at-pending-container");
  const pendingList = st.pending_orders || [];
  if (pendingSec && pendingCont) {
    if (pendingList.length === 0) {
      pendingSec.style.display = "none";
    } else {
      pendingSec.style.display = "block";
      pendingCont.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>方向</th>
              <th>股票名称(代码)</th>
              <th>建议委托限价</th>
              <th>委托股数(金额)</th>
              <th>预设 T1 / T2 / 止损</th>
              <th>触发原因</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${pendingList
              .map(
                (po) => `
              <tr>
                <td><code>${po.created_at}</code></td>
                <td><span class="up-color"><strong>买入</strong></span></td>
                <td><strong>${po.name}</strong> (<code>${po.code}</code>)</td>
                <td><strong>${po.price.toFixed(2)} 元</strong></td>
                <td>${po.shares} 股 (${po.amount.toLocaleString()} 元)</td>
                <td>T1:${po.t1_price} / T2:${po.t2_price} / 损:${po.stop_loss_price}</td>
                <td>${po.reason}</td>
                <td>
                  <button class="btn btn-primary" style="padding:4px 10px;font-size:12px;" onclick="confirmPendingOrder('${po.order_id}')">✅ 确认下单</button>
                  <button class="btn btn-secondary" style="padding:4px 10px;font-size:12px;" onclick="copyThsCommand('BUY','${po.code}','${po.name}',${po.price},${po.shares})">🍎 唤醒Mac同花顺切股</button>
                  <button class="btn btn-secondary" style="padding:4px 10px;font-size:12px;" onclick="cancelPendingOrder('${po.order_id}')">✕ 撤销</button>
                </td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>
      `;
    }
  }

  // Active Positions Table
  const posCont = document.getElementById("at-positions-container");
  const positions = st.positions || [];
  if (posCont) {
    if (positions.length === 0) {
      posCont.innerHTML = `<p style="color:#94a3b8;">当前暂无持仓。点击上方【⚡ 立即巡检并自动捕捉买卖点】即可自动买入今日锁定池中符合从容买点（-2.8%~+6.2%）的 Top 标的，或在【🎯 智能选股推荐雷达】卡片上点击【⚡ 一键委托买入】。</p>`;
    } else {
      posCont.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>建仓日期/时间</th>
              <th>股票名称(代码)</th>
              <th>建仓均价</th>
              <th>最新价 / 分时均线</th>
              <th>持仓股数 (T+1可卖)</th>
              <th>持仓市值 / 浮动盈亏</th>
              <th>🎯 自动盯盘止盈(T1/T2) & 🛡️ 锁仓/止损线</th>
              <th>盯盘状态</th>
              <th>实盘操作</th>
            </tr>
          </thead>
          <tbody>
            ${positions
              .map((p) => {
                const isUp = p.unrealized_pnl >= 0;
                const cls = isUp ? "up-color" : "down-color";
                const sign = isUp ? "+" : "";
                return `
                  <tr>
                    <td><code>${p.entry_date} ${p.entry_time || ""}</code></td>
                    <td><strong>${p.name}</strong> (<code>${p.code}</code>)<br/><span style="font-size:11px;color:#94a3b8">${p.sector}</span></td>
                    <td><strong>${Number(p.entry_price).toFixed(3).replace(/0$/, "")} 元</strong></td>
                    <td>
                      <strong class="${p.day_change_pct >= 0 ? "up-color" : "down-color"}">${p.current_price.toFixed(2)} 元 (${p.day_change_pct >= 0 ? "+" : ""}${p.day_change_pct.toFixed(2)}%)</strong><br/>
                      <span style="font-size:11px;color:#38bdf8">分时均线: ${(p.intraday_vwap || p.current_price).toFixed(2)} 元</span>
                    </td>
                    <td><strong>${p.shares} 股</strong><br/><span style="font-size:11px;color:${p.available_shares > 0 ? "#34d399" : "#fbbf24"}">可卖: ${p.available_shares} 股</span></td>
                    <td class="${cls}">
                      <strong>${p.market_value.toLocaleString()} 元</strong><br/>
                      <strong>${sign}${p.unrealized_pnl.toFixed(2)} 元 (${sign}${p.unrealized_pnl_pct.toFixed(2)}%)</strong>
                    </td>
                    <td>
                      <span class="up-color">T1减半: ${p.t1_price} 元</span> | <span style="color:#a78bfa">T2清仓: ${p.t2_price} 元</span><br/>
                      <span style="color:#fbbf24">锁仓防守: ${p.dynamic_exit_price} 元</span> | <span class="down-color">止损: ${p.stop_loss_price} 元</span>
                    </td>
                    <td><span style="font-size:12px;color:#fde68a">${p.status_tag || "🛡️ 盯盘中"}</span></td>
                    <td>
                      <div style="display:flex;flex-wrap:wrap;gap:4px;">
                        <button class="btn btn-secondary" style="padding:3px 8px;font-size:11.5px;" onclick="manualSellPosition('${p.code}', 0.5, true)">📤 T1减半仓</button>
                        <button class="btn btn-primary" style="padding:3px 8px;font-size:11.5px;" onclick="manualSellPosition('${p.code}', 1.0, true)">📤 全额平仓</button>
                        <button class="btn btn-secondary" style="padding:3px 8px;font-size:11.5px;" onclick="copyThsCommand('SELL','${p.code}','${p.name}',${p.current_price},${p.shares})">🍎 唤醒Mac同花顺卖出</button>
                      </div>
                    </td>
                  </tr>
                `;
              })
              .join("")}
          </tbody>
        </table>
      `;
    }
  }

  // Render Pushed BUY/SELL Signal Notifications (Separate from Real Tonghuashun Fills)
  const alertsCont = document.getElementById("at-alerts-container");
  const alertsCntEl = document.getElementById("at-alerts-count");
  const pushedSignals = st.pushed_signals || [];
  if (alertsCntEl) {
    alertsCntEl.textContent = `${pushedSignals.length} 条`;
  }
  if (alertsCont) {
    if (pushedSignals.length === 0) {
      alertsCont.innerHTML = `<p style="color:#94a3b8;font-size:12.5px;">暂无已推送的买卖信号提醒（交易时段每 45 秒后台自动巡检，触发买点/止盈/止损将自动记录于此）</p>`;
    } else {
      alertsCont.innerHTML = `
        <table>
          <thead>
            <tr>
              <th style="white-space:nowrap;">推送时间</th>
              <th style="white-space:nowrap;">类型</th>
              <th style="white-space:nowrap;">信号标题</th>
              <th>建议价位与触发详情</th>
              <th style="white-space:nowrap;">操作</th>
            </tr>
          </thead>
          <tbody>
            ${pushedSignals
              .slice(0, 30)
              .map((sig) => {
                let typeBadge = `<span style="color:#94a3b8;white-space:nowrap;">🔔 提醒</span>`;
                if (sig.type === "BUY") {
                  typeBadge = `<span class="up-color" style="white-space:nowrap;font-weight:700;">📥 买入提醒</span>`;
                } else if (sig.type === "SELL") {
                  typeBadge = `<span style="color:#38bdf8;white-space:nowrap;font-weight:700;">📤 卖出提醒</span>`;
                }
                const sid = String(sig.id || "").replace(/'/g, "");
                return `
                  <tr>
                    <td style="white-space:nowrap;"><code>${sig.time || "--"}</code></td>
                    <td style="white-space:nowrap;">${typeBadge}</td>
                    <td style="white-space:nowrap;font-weight:700;color:#e2e8f0;">${sig.title || "--"}</td>
                    <td style="font-size:12px;color:#cbd5e1;">${sig.detail || "--"}</td>
                    <td style="white-space:nowrap;">
                      <button class="btn btn-secondary" style="padding:3px 8px;font-size:11.5px;" onclick="deletePushedSignal('${sid}')">✕ 删除</button>
                    </td>
                  </tr>
                `;
              })
              .join("")}
          </tbody>
        </table>
      `;
    }
  }

  // Real Tonghuashun Execution Records Only — Grouped by Date (Zero Duplication, Clean Layout)
  const histCont = document.getElementById("at-history-container");
  const realFills = st.ths_real_fills || [];
  if (histCont) {
    if (realFills.length === 0) {
      histCont.innerHTML = `<p style="color:#94a3b8;">暂未读取到 Mac 同花顺实盘交易记录</p>`;
    } else {
      // Group fills by date while preserving descending order
      const groups = [];
      const groupMap = {};
      realFills.forEach((f) => {
        const d = f.date || String(f.datetime || "").slice(0, 10) || "未知日期";
        if (!groupMap[d]) {
          groupMap[d] = {
            date: d,
            suggested: f.daily_suggested_buys || "—",
            suggestedCount: Number(f.daily_suggested_count || 0),
            items: [],
          };
          groups.push(groupMap[d]);
        }
        groupMap[d].items.push(f);
      });

      const rowsHtml = groups
        .map((g) => {
          const sugPills =
            g.suggested && g.suggested !== "—"
              ? g.suggested
                  .split("、")
                  .map(
                    (s) =>
                      `<span style="display:inline-block;padding:1px 7px;margin:2px 4px 2px 0;border-radius:4px;background:rgba(251,191,36,0.12);border:1px solid rgba(251,191,36,0.35);color:#fbbf24;font-size:11.5px;">${s}</span>`
                  )
                  .join("")
              : `<span style="color:#64748b;font-size:11.5px;">无当日推荐存档</span>`;

          const headerRow = `
            <tr style="background:rgba(30,41,59,0.85);border-top:2px solid rgba(56,189,248,0.28);">
              <td colspan="7" style="padding:8px 12px;">
                <div style="display:flex;align-items:flex-start;flex-wrap:wrap;gap:6px 8px;">
                  <span style="font-weight:700;color:#38bdf8;font-size:12.5px;white-space:nowrap;padding-top:2px;">📅 ${g.date}</span>
                  <span style="color:#94a3b8;font-size:12px;white-space:nowrap;padding-top:2px;">🎯 当日建议买入${g.suggestedCount > 0 ? `(${g.suggestedCount}只)` : ""}：</span>
                  <div style="display:flex;flex-wrap:wrap;align-items:center;flex:1;min-width:260px;">${sugPills}</div>
                </div>
              </td>
            </tr>
          `;

          const itemRows = g.items
            .map((f) => {
              const isBuy = f.direction === "BUY";
              const dirBadge = isBuy
                ? `<span class="up-color" style="white-space:nowrap;font-weight:700;">📥 买入</span>`
                : `<span style="color:#38bdf8;white-space:nowrap;font-weight:700;">📤 卖出</span>`;
              const tOnly = String(f.time || String(f.datetime || "").slice(11, 19) || "--").slice(0, 8);
              const pStr = Number(f.price || 0).toFixed(3).replace(/0$/, "");
              const shStr = f.shares > 0 ? ` × ${f.shares}股` : "";
              const amtStr =
                f.shares > 0
                  ? `<span style="white-space:nowrap;">${Number(f.amount || 0).toLocaleString()} 元</span>`
                  : f.pnl_rmb !== null && f.pnl_rmb !== undefined
                  ? `<span class="${f.pnl_rmb >= 0 ? "up-color" : "down-color"}" style="white-space:nowrap;font-weight:700;">平仓盈亏 ${f.pnl_rmb >= 0 ? "+" : ""}${Number(f.pnl_rmb).toLocaleString()} 元</span>`
                  : "--";

              let matchHtml = `<span style="color:#64748b;font-size:12px;">—</span>`;
              if (f.agent_rec_matched) {
                matchHtml = `
                  <span style="color:#34d399;font-weight:700;font-size:12px;">${f.agent_rec_text.replace("命中Agent推荐：", "命中推荐 ")}</span>
                  <span style="color:#94a3b8;font-size:11px;margin-left:6px;">${f.agent_rec_detail || ""}</span>
                `;
              } else if (isBuy && g.suggestedCount > 0) {
                matchHtml = `<span style="color:#94a3b8;font-size:12px;">🖐️ 自主操作（未买推荐股）</span>`;
              }

              const srcShort = String(f.source || "").includes("UI")
                ? `<span style="color:#fbbf24;font-size:11.5px;white-space:nowrap;">⚡ UI实时</span>`
                : `<span style="color:#94a3b8;font-size:11.5px;white-space:nowrap;">🍎 交割单</span>`;

              return `
                <tr>
                  <td style="white-space:nowrap;"><code>${tOnly}</code></td>
                  <td style="white-space:nowrap;">${dirBadge}</td>
                  <td style="white-space:nowrap;"><strong>${f.name}</strong> <code style="color:#94a3b8;">${f.code}</code></td>
                  <td style="white-space:nowrap;"><strong>${pStr} 元</strong>${shStr}</td>
                  <td style="white-space:nowrap;">${amtStr}</td>
                  <td style="font-size:12px;">${matchHtml}</td>
                  <td style="white-space:nowrap;">${srcShort}</td>
                </tr>
              `;
            })
            .join("");

          return headerRow + itemRows;
        })
        .join("");

      histCont.innerHTML = `
        <table>
          <thead>
            <tr>
              <th style="white-space:nowrap;">时间</th>
              <th style="white-space:nowrap;">方向</th>
              <th style="white-space:nowrap;">股票名称(代码)</th>
              <th style="white-space:nowrap;">实际成交价 × 股数</th>
              <th style="white-space:nowrap;">成交金额 / 盈亏</th>
              <th style="white-space:nowrap;">🤖 Agent 推荐比对</th>
              <th style="white-space:nowrap;">来源</th>
            </tr>
          </thead>
          <tbody>
            ${rowsHtml}
          </tbody>
        </table>
      `;
    }
  }
}
