/*
 * New Live Terminal chart (step 1 of the OpenAlgo port): openalgo-charts 2.7.5,
 * Apache-2.0, vendored in /static/vendor/openalgo-charts (LICENSE + NOTICE there).
 *
 * Display only. The widget gets no order handler, so it offers no order entry;
 * the trade bar under the chart is unchanged and still asks you to confirm.
 *
 * Data comes from our own endpoints through ScalpFeed:
 *   history  -> /api/chart/bars (broker, with the Yahoo display fallback for NSE)
 *   live     -> /api/ticks server-sent events, folded into candles by the
 *               library's CandleBuilder. History is fetched once per symbol and
 *               interval (and on scroll-back), never on a timer.
 *
 * The library and its ~1.7 MB of script load only when the switch is turned on.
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
  let shownZone = null;
  function applyZone(exchange) {
    const z = zoneFor(exchange);
    if (!widget || z === shownZone) return;
    try { widget.chart.setTimezone(z); shownZone = z; } catch (e) {}
  }
  const SESSION_ANCHOR = { NSE: 3 * 3600 + 45 * 60, BSE: 3 * 3600 + 45 * 60, US: 14 * 3600 + 30 * 60 };

  let loading = null;
  let widget = null;
  let shownSymbol = null;
  let card = null;
  let box = null;
  let lastSource = null;
  let ticksSeen = 0;

  function pref() { try { return localStorage.getItem(PREF) === "1"; } catch (e) { return false; } }
  function setPref(on) { try { localStorage.setItem(PREF, on ? "1" : "0"); } catch (e) {} }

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
    const el = document.getElementById("chart-updated");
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
    card = card || document.getElementById("chart-card");
    box = box || document.getElementById("oac-terminal");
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
      persist: "scalp-live-terminal",
    });
    shownSymbol = symbol;
    applyZone(exchange);
    // A symbol picked in the chart's own search becomes the dashboard's symbol,
    // so the trade bar and the rest of the page always follow the chart.
    widget.on("symbol", ({ symbol: s, exchange: ex }) => {
      const full = join(s, ex);
      if (full === shownSymbol) return;
      shownSymbol = full;
      applyZone(ex);
      if (typeof activeSymbol !== "undefined" && activeSymbol !== full && typeof selectSymbol === "function") selectSymbol(full);
    });
  }

  async function show(symbol, timeframe) {
    if (!elements() || !symbol) return;
    card.classList.add("oac-on");
    box.hidden = false;
    try {
      if (!widget) {
        box.textContent = "";
        setNote("New chart · loading…");
        await build(symbol, timeframe);
      } else if (symbol !== shownSymbol) {
        shownSymbol = symbol;
        const { symbol: sym, exchange } = split(symbol);
        widget.setSymbol(sym, exchange);
        applyZone(exchange);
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
    const sw = document.getElementById("chart-new");
    if (sw) sw.checked = on;
    if (on) {
      const sym = typeof activeSymbol !== "undefined" ? activeSymbol : null;
      const tf = typeof effectiveChartTimeframe === "function" ? effectiveChartTimeframe() : "";
      show(sym, tf);
    } else {
      hide();
      try { if (typeof activeSymbol !== "undefined" && activeSymbol && typeof loadChartData === "function") loadChartData(activeSymbol, { fit: true }); } catch (e) {}
    }
  }

  window.oacTerminal = { enabled: pref, show, hide, setEnabled, widget: () => widget, ticks: () => ticksSeen, _split: split, _Feed: ScalpFeed };

  document.addEventListener("DOMContentLoaded", () => {
    const sw = document.getElementById("chart-new");
    if (!sw) return;
    sw.checked = pref();
    sw.addEventListener("change", () => setEnabled(sw.checked));
  });
})();
