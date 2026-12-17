/*
 * New Live Terminal chart (step 1 of the OpenAlgo port): openalgo-charts 2.7.5,
 * Apache-2.0, vendored in /static/vendor/openalgo-charts (LICENSE + NOTICE there).
 *
 * Orders (step 3): the Buy / Sell panel on the chart and the right-click menu's
 * "Buy market" / "Sell market" open the dashboard's confirm card - the trade
 * bar's own path to /api/manual_order, with PAPER or LIVE on it. Nothing is sent
 * without that confirm. Market only: our order path has no limit or stop entry,
 * so the menu greys those rows out. The open position, the agent's stop and
 * target are drawn read-only; the position's close button opens the Close confirm.
 *
 * Data comes from our own endpoints through ScalpFeed:
 *   history  -> /api/chart/bars (broker, with the Yahoo display fallback for NSE)
 *   live     -> /api/ticks server-sent events, folded into candles by the
 *               library's CandleBuilder. History is fetched once per symbol and
 *               interval (and on scroll-back), never on a timer.
 *
 * The library and its ~1.7 MB of script load only when the switch is turned on.
 *
 * One chart per screen: makeChart(cfg) builds an instance, used twice -
 * window.oacTerminal (Live Terminal) and window.oacRiskModel (the Risk Model's
 * Live market view, which adds its draggable risk levels through
 * widget().chart.addPriceLine). Both share the library and the New chart switch.
 */
(function () {
  "use strict";

  const VENDOR = "/static/vendor/openalgo-charts/";
  const VERSION = "2.7.5";
  const FILES = [
    "openalgo-charts.standalone.js",
    "openalgo-charts.draw.standalone.js",
    "openalgo-charts.indicators.standalone.js",
    "openalgo-charts.widget.standalone.js",
  ];
  // The chart's interval codes and the timeframes our brokers serve.
  const TF = { "1m": "MIN_1", "3m": "MIN_3", "5m": "MIN_5", "15m": "MIN_15", "1h": "HOUR_1", "4h": "HOUR_4", "D": "DAY" };
  const TF_CODE = Object.fromEntries(Object.entries(TF).map(([k, v]) => [v, k]));
  const SECONDS = { "1m": 60, "3m": 180, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "D": 86400 };
  const HISTORY_MAX = 1500;          // /api/chart/bars caps a request here
  const FIRST_LOAD = 500;            // bars on first load
  const PREF = "oac-on";
  // Market prefixes we split into the widget's exchange field ("NSE.RELIANCE").
  // Anything else (IG epics such as CS.D.EURUSD.CFD.IP) is one symbol.
  const EXCHANGES = new Set(["US", "HK", "SG", "SH", "SZ", "NSE", "BSE", "NFO", "MCX", "CDS", "BFO", "JP", "AU", "MY", "CA"]);
  // Where a session opens in UTC seconds of the day, so live candles start where
  // the broker's do when no history bar is there to align to.
  // Exchange time on the axis, as the classic chart shows; anything else in your own time.
  const ZONE = { NSE: "Asia/Kolkata", BSE: "Asia/Kolkata", NFO: "Asia/Kolkata", MCX: "Asia/Kolkata", CDS: "Asia/Kolkata",
                 BFO: "Asia/Kolkata", US: "America/New_York", HK: "Asia/Hong_Kong", SG: "Asia/Singapore",
                 SH: "Asia/Shanghai", SZ: "Asia/Shanghai", JP: "Asia/Tokyo", AU: "Australia/Sydney", MY: "Asia/Kuala_Lumpur",
                 CA: "America/Toronto" };
  function zoneFor(exchange) {
    if (ZONE[exchange]) return ZONE[exchange];
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (e) { return "UTC"; }
  }
  const SESSION_ANCHOR = { NSE: 3 * 3600 + 45 * 60, BSE: 3 * 3600 + 45 * 60, US: 14 * 3600 + 30 * 60 };
  let loading = null;                 // the library loads once for every chart on the page
  const PAT_PREF = "oac-patterns", KR_PREF = "oac-kronos";
  function patternsOn() { try { return localStorage.getItem(PAT_PREF) !== "0"; } catch (e) { return true; } }
  function kronosOn() { try { return localStorage.getItem(KR_PREF) !== "0"; } catch (e) { return true; } }
  function pref() { try { return localStorage.getItem(PREF) === "1"; } catch (e) { return false; } }
  function setPref(on) { try { localStorage.setItem(PREF, on ? "1" : "0"); } catch (e) {} }

  function makeChart(cfg) {
  let shownZone = null;
  function applyZone(exchange) {
    const z = zoneFor(exchange);
    if (!widget || z === shownZone) return;
    try { widget.chart.setTimezone(z); shownZone = z; } catch (e) {}
  }
  let widget = null;
  let building = null;
  let shownSymbol = null;
  let card = null;
  let box = null;
  let lastSource = null;
  let ticksSeen = 0;

  // ---- Candle pattern labels (engulfing, hammer, shooting star, inside bar) ----
  // The chart posts its closed candles to /api/chart/patterns, which runs the
  // agent's own detector (src/patterns.py) - the same labels as the classic
  // chart, on the latest 10 candles, with no extra broker request. The forming
  // candle is labelled once it closes.
  let patLayer = null, patSeries = null, patKey = "", patBusy = false, patTimer = null;
  function clearPatterns() {
    if (patLayer) { try { patLayer.setMarkers([]); } catch (e) {} }
    patKey = "";
  }
  async function refreshPatterns(force) {
    if (!widget || patBusy) return;
    if (!patternsOn()) { clearPatterns(); return; }
    let bars;
    try { bars = widget.chart.primaryBars(); } catch (e) { return; }
    if (!bars || bars.length < 3) return;
    const closed = bars.slice(0, -1);
    const key = `${shownSymbol}|${closed[0].time}|${closed[closed.length - 1].time}|${closed.length}`;
    if (!force && key === patKey) return;
    let series;
    try { series = widget.chart.primarySeries(); } catch (e) { series = null; }
    if (!series) return;
    if (series !== patSeries) { patLayer = series.createMarkers(); patSeries = series; }
    patBusy = true;
    try {
      const tail = closed.slice(-40).map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 }));
      const res = await fetch("/api/chart/patterns", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ bars: tail }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      if (!patternsOn()) { clearPatterns(); return; }
      patLayer.setMarkers((data.patterns || []).map(m => ({
        time: m.time, position: m.position, shape: m.shape, size: "small", color: m.color, text: m.text,
      })));
      patKey = key;
    } catch (e) {
      // leave the last labels; the next check tries again
    } finally {
      patBusy = false;
    }
  }
  function startPatterns() {
    if (!patTimer) patTimer = setInterval(() => {
      // only while this chart is on screen (classic chart, other tab or hidden page: skip)
      if (!card || !card.classList.contains("oac-on") || !box || box.hidden || document.hidden || box.offsetParent === null) return;
      keepFreePan();
      syncBuySell();
      syncTradeLines();
      refreshPatterns(false); refreshOverlays(false); refreshForecast(false);
      if (cfg.onTimer) { try { cfg.onTimer(api); } catch (e) { console.warn("New chart timer", e); } }
    }, 2000);
    refreshPatterns(true);
  }

  // ---- The indicator filter's lines (MAs, VWAP, RSI) and S/R levels ----
  // Worked out on the server from the candles the chart holds (/api/chart/overlays,
  // the classic chart's own code), redrawn when a candle closes. The MAs / VWAP /
  // RSI / S/R checkboxes next to the chart switch them, as on the classic chart.
  const SR_COLOR = { support: "rgba(16, 185, 129, 0.6)", resistance: "rgba(239, 68, 68, 0.6)" };
  const ovSeries = [];
  let ovData = null, ovKey = "", ovBusy = false, rsiPane = null;
  function ovPrefs() {
    try { if (typeof overlayPrefs === "object" && overlayPrefs) return overlayPrefs; } catch (e) {}
    return { ma: true, vwap: true, rsi: true, sr: true };
  }
  function dropSeries(list) {
    list.splice(0).forEach(sr => { try { sr.remove(); } catch (e) {} });
  }
  function addLine(color, style, paneIndex) {
    const opts = { style: Object.assign({ color, lineWidth: 1, priceLineVisible: false, lastValueVisible: false }, style || {}) };
    if (paneIndex != null) opts.paneIndex = paneIndex;
    return widget.chart.addSeries("line", opts);
  }
  function drawOverlays() {
    if (!widget) return;
    dropSeries(ovSeries);
    // Close the RSI panel we opened, so switching RSI off leaves no empty panel.
    if (rsiPane) {
      try {
        const i = widget.chart.panes().indexOf(rsiPane);
        if (i > 0) widget.chart.removePane(i);
      } catch (e) {}
      rsiPane = null;
    }
    const ov = ovData;
    if (!ov) return;
    const p = ovPrefs();
    try {
      for (const line of ov.lines || []) {
        if (!p[line.group] || !line.data || !line.data.length) continue;
        const sr = addLine(line.color, { title: line.label });
        sr.setData(line.data);
        ovSeries.push(sr);
      }
      if (p.sr) {
        for (const lv of ov.levels || []) {
          if (lv.from == null || lv.to == null || lv.from >= lv.to) continue;
          const sr = addLine(SR_COLOR[lv.kind] || "rgba(148, 163, 184, 0.6)", {
            lineWidth: lv.strength >= 3 ? 2 : 1, lineStyle: lv.strength >= 2 ? "solid" : "dashed",
            lastValueVisible: true, title: `${lv.kind === "support" ? "S" : "R"} ×${lv.touches}`,
          });
          sr.setData([{ time: lv.from, value: lv.price }, { time: lv.to, value: lv.price }]);
          ovSeries.push(sr);
        }
      }
      const rsi = ov.rsi;
      if (p.rsi && rsi && rsi.data && rsi.data.length) {
        let pane = 1;
        try { pane = widget.chart.panes().length; } catch (e) {}
        const line = addLine(rsi.color, { lineWidth: 2, lastValueVisible: true, title: `RSI ${rsi.period}` }, pane);
        line.setData(rsi.data);
        ovSeries.push(line);
        try { rsiPane = widget.chart.panes()[pane] || null; } catch (e) { rsiPane = null; }
        const first = rsi.data[0].time, last = rsi.data[rsi.data.length - 1].time;
        const guide = (value, color, title) => {
          const g = addLine(color, { lineStyle: "dashed", lastValueVisible: !!title, title: title || "" }, pane);
          g.setData([{ time: first, value }, { time: last, value }]);
          ovSeries.push(g);
        };
        if (rsi.upper != null) guide(rsi.upper, "rgba(239, 68, 68, 0.7)", "no BUY above");
        if (rsi.lower != null) guide(rsi.lower, "rgba(16, 185, 129, 0.7)", "no SELL below");
        guide(50, "rgba(148, 163, 184, 0.35)", "");
      }
    } catch (e) {
      console.warn("New chart: indicator lines failed", e);
    }
  }
  async function refreshOverlays(force) {
    if (!widget || ovBusy) return;
    const p = ovPrefs();
    if (!p.ma && !p.vwap && !p.rsi && !p.sr) { ovKey = ""; ovData = null; dropSeries(ovSeries); return; }
    let bars;
    try { bars = widget.chart.primaryBars(); } catch (e) { return; }
    if (!bars || bars.length < 3) return;
    const closed = bars.slice(0, -1);
    const interval = widget.interval();
    const key = `${shownSymbol}|${interval}|${closed[0].time}|${closed[closed.length - 1].time}`;
    if (!force && key === ovKey) return;
    ovBusy = true;
    try {
      const tail = closed.slice(-600).map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0 }));
      const res = await fetch("/api/chart/overlays", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bars: tail, timeframe: TF[interval] || "MIN_5" }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      ovData = data.overlays;
      ovKey = key;
      drawOverlays();
    } catch (e) {
      // keep the last lines; the next check tries again
    } finally {
      ovBusy = false;
    }
  }

  // ---- The Kronos forecast path ----
  // /api/forecast runs the offline model the agent uses, on closed candles, once
  // per closed candle and symbol - the classic chart's call. The badge in the
  // panel header shows the same verdict (kronosVerdict in index.html).
  const fcSeries = [];
  let fcKey = "", fcBusy = false, fcRetry = null;
  function badge(cls, text, tip) { if (!cfg.kronosBadge) return; try { if (typeof setKronosBadge === "function") setKronosBadge(cls, text, tip || ""); } catch (e) {} }
  function clearForecast() { dropSeries(fcSeries); fcKey = ""; }
  function drawForecast(data, bars) {
    dropSeries(fcSeries);
    const pts = (data.forecast_bars || []).map(b => ({ time: b.time, value: b.close }));
    if (!pts.length) return;
    const anchor = bars.find(b => b.time === data.based_on_bar);
    const lead = anchor && anchor.time < pts[0].time ? [{ time: anchor.time, value: anchor.close }] : [];
    const path = addLine("#a855f7", { lineWidth: 2, lineStyle: "dashed", lastValueVisible: true, title: "Kronos" });
    path.setData(lead.concat(pts));
    fcSeries.push(path);
    for (const edge of ["high", "low"]) {                       // the forecast's range, faint
      const s2 = addLine("rgba(168, 85, 247, 0.35)", { lineStyle: "dotted" });
      s2.setData(lead.concat((data.forecast_bars || []).map(b => ({ time: b.time, value: b[edge] }))));
      fcSeries.push(s2);
    }
  }
  async function refreshForecast(force) {
    if (!widget || fcBusy) return;
    if (!kronosOn()) { clearForecast(); return; }
    const interval = widget.interval();
    const tf = TF[interval];
    let bars;
    try { bars = widget.chart.primaryBars(); } catch (e) { return; }
    if (!bars || bars.length < 3) return;
    const lastClosed = bars[bars.length - 2].time;
    const key = `${shownSymbol}|${interval}|${lastClosed}`;
    if (!force && key === fcKey) return;
    if (!tf) { clearForecast(); fcKey = key; return; }
    const symbol = shownSymbol;
    fcBusy = true;
    fcKey = key;
    badge("purple", "Kronos: forecasting…", "Running the offline Kronos model on the last closed candles");
    try {
      const res = await fetch("/api/forecast", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol, timeframe: tf }),
      });
      const data = await res.json();
      if (symbol !== shownSymbol || interval !== widget.interval()) return;     // moved on meanwhile
      if (res.status === 429) {
        badge("purple", "Kronos: busy - retrying…", data.error || "");
        fcKey = "";
        clearTimeout(fcRetry);
        fcRetry = setTimeout(() => refreshForecast(true), 15000);
        return;
      }
      if (!res.ok || data.error || !data.forecast_bars || !data.forecast_bars.length) {
        badge("warning", "Kronos: unavailable", data.error || "No forecast returned");
        dropSeries(fcSeries);
        return;
      }
      if (!kronosOn()) return;
      drawForecast(data, bars);
      if (cfg.kronosBadge) { try { if (typeof kronosVerdict === "function") kronosVerdict(data); } catch (e) {} }
    } catch (err) {
      badge("warning", "Kronos: unavailable", String(err));
    } finally {
      fcBusy = false;
    }
  }

  function keepFreePan() {
    if (!widget) return;
    try {
      const nav = widget.chart.navigationOptions();
      if (!nav || nav.mousePan !== "both") widget.chart.setNavigationOptions({ mousePan: "both" });
    } catch (e) {
      try { widget.chart.setNavigationOptions({ mousePan: "both" }); } catch (e2) {}
    }
  }

  // ---- Orders from the chart ----
  // Market orders only, no modify or cancel from the chart: the menu greys out
  // the rest with the library's own note.
  const CHART_ORDER_CAPS = { place: true, modify: false, cancel: false, orderTypes: ["MARKET"] };
  function tell(msg) { try { if (typeof showToast === "function") showToast(msg); } catch (e) {} }
  function onChartOrder(order) {
    if (!order) return;
    if (order.type && order.type !== "MARKET") {
      tell("Only market orders can be sent from the chart. The agent adds the stop and target once it fills.");
      return;
    }
    if (order.side !== "BUY" && order.side !== "SELL") return;
    if (typeof cfg.trade !== "function") { tell("Order entry isn't available on this page"); return; }
    // Open the confirm card once the click is over: the chart reports a press
    // before the browser's click lands, and a click on the card's backdrop
    // cancels it - so opening it at once made it vanish. Nothing is sent before
    // you confirm.
    setTimeout(() => cfg.trade(order.side), 0);
  }

  let buySell = null, clickOff = null;
  function chartQty() {
    const el = document.getElementById(cfg.qtyId);
    const v = el && (el.value.trim() || (el.placeholder || "").trim());
    try { return v || String(typeof manualDefaultQty !== "undefined" ? manualDefaultQty : 1); } catch (e) { return v || "1"; }
  }
  function attachBuySell() {
    const C = window.OpenAlgoCharts;
    if (!widget || !C || !C.BuySellButtons) return;
    try {
      buySell = new C.BuySellButtons({ id: "trade", position: "top-left", margin: { x: 8, y: 30 }, qty: chartQty(), scale: 0.85 });
      widget.chart.addPrimitive(buySell, 0);
      clickOff = widget.chart.subscribeClick(id => {
        if (id === "trade:buy") onChartOrder({ side: "BUY", type: "MARKET" });
        else if (id === "trade:sell") onChartOrder({ side: "SELL", type: "MARKET" });
        else if (id === "trade:qty") {
          const el = document.getElementById(cfg.qtyId);
          if (el) { el.focus(); el.select(); }
        }
      });
      widget.chart.on("trading:position_close", () => {
        const pos = posFor(shownSymbol);
        if (pos && typeof openManualConfirm === "function") setTimeout(() => openManualConfirm("CLOSE", null, { pos }), 0);
      });
    } catch (e) {
      console.warn("New chart: Buy/Sell panel unavailable", e);
    }
  }
  function syncBuySell() {
    if (!buySell) return;
    try {
      buySell.setQty(chartQty());
      const bars = widget.chart.primaryBars();
      let px = bars && bars.length ? bars[bars.length - 1].close : null;
      const lt = cfg.lastTick ? cfg.lastTick() : null;
      if (lt && lt.symbol === shownSymbol && lt.price > 0) px = lt.price;
      if (px) buySell.setMark(px);
    } catch (e) {}
  }

  // ---- Your position on the chart: entry, the agent's stop and target (read-only) ----
  let tradeKey = "";
  function posFor(sym) {
    try {
      return (lastPositions || []).find(p => p.symbol === sym && p.state !== "missing_at_broker") || null;
    } catch (e) { return null; }
  }
  function money(v) {
    if (v == null || !Number.isFinite(Number(v))) return undefined;
    const n = Number(v);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}`;
  }
  function syncTradeLines() {
    if (!widget || !cfg.tradeLines) return;
    let tr;
    try { tr = widget.chart.trading; } catch (e) { return; }
    if (!tr) return;
    const pos = posFor(shownSymbol);
    const positions = [], orders = [];
    if (pos && pos.quantity) {
      const long = pos.side === "LONG";
      const exit = long ? "sell" : "buy";
      const size = Number(pos.quantity);
      if (pos.state === "pending_entry") {
        if (pos.avg_cost) orders.push({ id: "entry", type: "limit", side: long ? "buy" : "sell", price: Number(pos.avg_cost), size, readOnly: true });
      } else if (pos.avg_cost) {
        positions.push({ id: "pos", side: long ? "long" : "short", entryPrice: Number(pos.avg_cost), size,
                         pnlText: money(pos.unrealized_pnl), readOnly: false });
      }
      if (pos.stop) orders.push({ id: "sl", type: "stop", side: exit, price: Number(pos.stop), size, parentId: "pos",
                                  bracketRole: "sl", readOnly: true, lineStyle: pos.trail_active ? "dashed" : "solid" });
      if (pos.target) orders.push({ id: "tp", type: "limit", side: exit, price: Number(pos.target), size, parentId: "pos",
                                    bracketRole: "tp", readOnly: true });
    }
    const key = JSON.stringify([shownSymbol, positions.map(p => [p.side, p.entryPrice, p.size]), orders.map(o => [o.id, o.price, o.size])]);
    try {
      if (key !== tradeKey) {
        tr.syncState({ positions, orders, trades: [] });
        tradeKey = key;
      } else if (positions.length && positions[0].pnlText) {
        tr.updatePositionPnl("pos", positions[0].pnlText);
      }
    } catch (e) {
      console.warn("New chart: position lines failed", e);
    }
  }

  function split(full) {
    const i = full.indexOf(".");
    if (i > 0 && EXCHANGES.has(full.slice(0, i))) return { exchange: full.slice(0, i), symbol: full.slice(i + 1) };
    return { exchange: "", symbol: full };
  }
  const join = (symbol, exchange) => (exchange ? `${exchange}.${symbol}` : symbol);

  function loadScripts() {
    if (window.OpenAlgoCharts && window.OpenAlgoCharts.widget) return Promise.resolve();
    if (loading) return loading;
    loading = FILES.reduce((chain, file) => chain.then(() => new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = `${VENDOR}${file}?v=${VERSION}`;
      s.onload = resolve;
      s.onerror = () => reject(new Error(`Couldn't load ${file}`));
      document.head.appendChild(s);
    })), Promise.resolve());
    loading.catch(() => { loading = null; });
    return loading;
  }

  function setNote(text) {
    const el = document.getElementById(cfg.noteId);
    if (el) el.textContent = text;
  }
  function noteSource(source) {
    lastSource = source || null;
    setNote(source === "yahoo"
      ? "New chart · candles from Yahoo Finance (Angel is refusing history; display only)"
      : source === "openalgo"
        ? "New chart · history via OpenAlgo, live ticks build the candles"
        : "New chart · history loads once, live ticks build the candles");
  }

  // ---- The data feed the chart calls ------------------------------------
  class ScalpFeed {
    constructor() { this.held = new Map(); }       // symbol|interval -> bars the chart holds

    async fetchBars(req, count, before) {
      const tf = TF[req.interval];
      if (!tf) throw new Error(`The ${req.interval} interval isn't offered here. Pick 1m, 3m, 5m, 15m, 1h, 4h or D.`);
      const key = `${join(req.symbol, req.exchange)}|${req.interval}`;
      const params = new URLSearchParams({
        symbol: join(req.symbol, req.exchange), timeframe: tf,
        count: String(Math.max(1, Math.min(HISTORY_MAX, Math.round(count || FIRST_LOAD)))),
      });
      if (before != null) {
        params.set("before", String(Math.floor(before)));
        params.set("have", String(Math.min(HISTORY_MAX, this.held.get(key) || 0)));
      }
      const res = await fetch(`/api/chart/bars?${params}`, { signal: req.signal });
      let data = {};
      try { data = await res.json(); } catch (e) {}
      if (!res.ok || data.error) throw new Error(data.error || `The dashboard answered HTTP ${res.status}`);
      noteSource(data.source);
      return { key, data };
    }

    async getBars(req) {
      const { key, data } = await this.fetchBars(req, req.countBack || FIRST_LOAD, null);
      this.held.set(key, data.bars.length);
      return data.bars;
    }

    async getBarsPage(req) {
      const { key, data } = await this.fetchBars(req, req.countBack, req.before);
      this.held.set(key, (this.held.get(key) || 0) + data.bars.length);
      return { bars: data.bars, hasMore: !!data.has_more && data.bars.length > 0 };
    }

    subscribeBars(req, onBar, opts) {
      const full = join(req.symbol, req.exchange);
      const step = SECONDS[req.interval];
      if (!step) return () => {};
      const seed = opts && opts.seedFrom;
      // Align live buckets to the broker's own bar times: the last history bar's
      // open is a known session-aligned time (09:15 IST on NSE, 09:30 ET on US).
      const anchor = seed ? seed.time : (SESSION_ANCHOR[req.exchange] || 0);
      const builder = new window.OpenAlgoCharts.CandleBuilder({
        intervalSec: step, volumeMode: "ltq-sum", lateTickPolicy: "foldIntoBar", sessionAnchorSec: anchor,
      });
      if (seed) builder.seed(seed);
      // A custom symbol is streamed only while someone asks for it.
      try { if (typeof isCustom === "function" && isCustom(full) && typeof watchSymbol === "function") watchSymbol(full, true); } catch (e) {}
      const es = new EventSource(`/api/ticks?symbol=${encodeURIComponent(full)}`);
      es.addEventListener("tick", ev => {
        let q;
        try { q = JSON.parse(ev.data); } catch (e) { return; }
        const price = Number(q.price);
        if (!(price > 0)) return;
        const time = Math.floor((Number(q.ts_ms) || Date.now()) / 1000);
        const upd = builder.onTick({ time, price });
        ticksSeen++;
        if (upd) onBar(upd.bar, { provisional: !!upd.provisional });
      });
      return () => es.close();
    }

    async searchSymbols({ query }) {
      const q = String(query || "").trim().toUpperCase();
      const known = [];
      try { if (typeof symbolDetails === "object" && symbolDetails) known.push(...Object.keys(symbolDetails)); } catch (e) {}
      try { if (Array.isArray(customSymbols)) known.push(...customSymbols); } catch (e) {}
      const seen = new Set();
      const out = [];
      for (const s of known) {
        if (seen.has(s) || (q && !s.toUpperCase().includes(q))) continue;
        seen.add(s);
        let name;
        try { name = symbolDetails[s] && symbolDetails[s].name; } catch (e) {}
        out.push({ ...split(s), name: name && name !== s ? name : undefined });
      }
      // What you typed is always offered too, so any symbol the broker knows can be viewed.
      if (q && /^[A-Z0-9][A-Z0-9.\-_]{0,39}$/.test(q) && !seen.has(q)) out.push({ ...split(q), name: "View this symbol" });
      return out.slice(0, 40);
    }
  }

  // ---- Theme ------------------------------------------------------------
  function themeName() {
    const t = document.documentElement.dataset.theme || "dark";
    return t === "light" ? "light" : "dark";
  }
  new MutationObserver(() => { if (widget) { try { widget.setTheme(themeName()); } catch (e) {} } })
    .observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

  // ---- Show / hide -------------------------------------------------------
  function elements() {
    card = card || document.getElementById(cfg.cardId);
    box = box || document.getElementById(cfg.boxId);
    return card && box;
  }

  async function build(symbol, timeframe) {
    await loadScripts();
    const C = window.OpenAlgoCharts;
    const { symbol: sym, exchange } = split(symbol);
    widget = C.widget.createWidget(box, {
      feed: new ScalpFeed(),
      symbol: sym,
      exchange,
      interval: TF_CODE[timeframe] || "5m",
      intervals: Object.keys(TF),
      theme: themeName(),
      mobile: "auto",
      persist: cfg.persist,
      onOrder: onChartOrder,                  // right-click "Buy market" / "Sell market" -> the confirm card
      tradingCapabilities: CHART_ORDER_CAPS,
    });
    shownSymbol = symbol;
    // Drag in every direction, as on OpenAlgo's own Trading page. The widget
    // starts with mouse drags horizontal only, and then restores the chart state
    // it saved in this browser - records from before library 2.6.3 store every
    // navigation option, the horizontal-only drag included - so set it now,
    // again once the restore is done (widget.ready), and keep it on the timer.
    // A vertical drag turns the price axis's auto-fit off; the auto-fit button
    // at the bottom right turns it back on.
    keepFreePan();
    Promise.resolve(widget.ready).then(keepFreePan, keepFreePan);
    attachBuySell();
    applyZone(exchange);
    startPatterns();
    // A symbol picked in the chart's own search becomes the dashboard's symbol,
    // so the trade bar and the rest of the page always follow the chart.
    widget.on("symbol", ({ symbol: s, exchange: ex }) => {
      const full = join(s, ex);
      if (full === shownSymbol) return;
      shownSymbol = full;
      applyZone(ex);
      if (cfg.onSymbol) cfg.onSymbol(full);
    });
    if (cfg.onBuilt) Promise.resolve(widget.ready).then(() => cfg.onBuilt(api), () => cfg.onBuilt(api));
  }

  async function show(symbol, timeframe) {
    if (!elements() || !symbol) return;
    card.classList.add("oac-on");
    box.hidden = false;
    try {
      if (!widget) {
        if (building) return building;
        box.textContent = "";
        setNote("New chart · loading…");
        building = build(symbol, timeframe);
        try { await building; } finally { building = null; }
      } else if (symbol !== shownSymbol) {
        shownSymbol = symbol;
        const { symbol: sym, exchange } = split(symbol);
        widget.setSymbol(sym, exchange);
        applyZone(exchange);
        keepFreePan();
      }
      if (lastSource === null) noteSource(null);
    } catch (err) {
      widget = null;
      box.innerHTML = "";
      const msg = document.createElement("div");
      msg.className = "oac-msg oac-err";
      msg.textContent = `The new chart couldn't start: ${err && err.message ? err.message : err}. Switch it off to use the classic chart.`;
      box.appendChild(msg);
    }
  }

  function hide() {
    if (!elements()) return;
    card.classList.remove("oac-on");
    box.hidden = true;
    setNote("");
  }

  function setEnabled(on) {
    setPref(on);
    if (cfg.onSwitch) cfg.onSwitch(on);
  }

  const api = { patterns: () => (patLayer && patKey ? patKey : ""), enabled: pref, show, hide, setEnabled,
                widget: () => widget, symbol: () => shownSymbol,
                overlaysChanged: () => { const p = ovPrefs(); if (!ovData && (p.ma || p.vwap || p.rsi || p.sr)) refreshOverlays(true); else drawOverlays(); },
                kronosChanged: on => { if (on) refreshForecast(true); else clearForecast(); },
                patternsChanged: on => { if (on) refreshPatterns(true); else clearPatterns(); }, ticks: () => ticksSeen, _split: split, _Feed: ScalpFeed };
  return api;
  }   // makeChart

  // ---- Live Terminal --------------------------------------------------------
  window.oacTerminal = makeChart({
    cardId: "chart-card", boxId: "oac-terminal", noteId: "chart-updated", persist: "scalp-live-terminal",
    qtyId: "lt-qty", kronosBadge: true, tradeLines: true,
    lastTick: () => { try { return lastTick; } catch (e) { return null; } },
    trade: side => ltTrade(side, { fromChart: true }),
    onSymbol: full => {
      if (typeof activeSymbol !== "undefined" && activeSymbol !== full && typeof selectSymbol === "function") selectSymbol(full);
    },
    onSwitch: on => {
      const sw = document.getElementById("chart-new");
      if (sw) sw.checked = on;
      if (on) {
        const sym = typeof activeSymbol !== "undefined" ? activeSymbol : null;
        const tf = typeof effectiveChartTimeframe === "function" ? effectiveChartTimeframe() : "";
        window.oacTerminal.show(sym, tf);
      } else {
        window.oacTerminal.hide();
        try { if (typeof activeSymbol !== "undefined" && activeSymbol && typeof loadChartData === "function") loadChartData(activeSymbol, { fit: true }); } catch (e) {}
      }
      try { if (typeof rmNewChartSwitched === "function") rmNewChartSwitched(on); } catch (e) {}
    },
  });

  // ---- Risk Model (Live market view) -----------------------------------------
  // Same chart and switch; the Risk Model draws its draggable levels on top
  // (rmOacLevels in index.html) and its Buy / Sell go to the Risk Model's own
  // confirm path (rmTrade), with your saved stop and target.
  window.oacRiskModel = makeChart({
    cardId: "rm-chart-wrap", boxId: "rm-oac", noteId: "rm-oac-note", persist: "scalp-risk-model",
    qtyId: "rm-qty", kronosBadge: false, tradeLines: true,
    lastTick: () => { try { return RM.live.lastTick; } catch (e) { return null; } },
    trade: side => rmTrade(side),
    onSymbol: full => { try { if (typeof rmChartSymbol === "function") rmChartSymbol(full); } catch (e) {} },
    onBuilt: () => { try { if (typeof rmSync === "function") rmSync(); } catch (e) {} },
    onTimer: () => { try { if (typeof rmOacTimer === "function") rmOacTimer(); } catch (e) {} },
  });

  // Both charts share the switches: the Live Terminal's MAs / VWAP / RSI / S/R
  // boxes, and the Patterns and Kronos path boxes (one copy on each screen).
  const CHARTS = [window.oacTerminal, window.oacRiskModel];
  document.addEventListener("DOMContentLoaded", () => {
    const sw = document.getElementById("chart-new");
    if (sw) {
      sw.checked = pref();
      sw.addEventListener("change", () => window.oacTerminal.setEnabled(sw.checked));
    }
    for (const id of ["ov-ma", "ov-vwap", "ov-rsi", "ov-sr"]) {
      const box = document.getElementById(id);
      // the classic chart's handler updates overlayPrefs first; then redraw here
      if (box) box.addEventListener("change", () => setTimeout(() => CHARTS.forEach(c => c.overlaysChanged()), 0));
    }
    const pair = (ids, key, on) => {
      const boxes = ids.map(i => document.getElementById(i)).filter(Boolean);
      boxes.forEach(b => {
        b.checked = on();
        b.addEventListener("change", () => {
          try { localStorage.setItem(key, b.checked ? "1" : "0"); } catch (e) {}
          boxes.forEach(o => { o.checked = b.checked; });
          CHARTS.forEach(c => (key === KR_PREF ? c.kronosChanged(b.checked) : c.patternsChanged(b.checked)));
        });
      });
    };
    pair(["chart-kronos", "rm-chart-kronos"], KR_PREF, kronosOn);
    pair(["chart-patterns", "rm-chart-patterns"], PAT_PREF, patternsOn);
  });
})();
