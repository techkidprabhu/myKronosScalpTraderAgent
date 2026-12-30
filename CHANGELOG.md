# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/):

- **MAJOR** (2.0.0) - a change that breaks existing config or behaviour
  (e.g. a renamed config key, a different order flow).
- **MINOR** (1.1.0) - a new feature that keeps existing setups working.
- **PATCH** (1.0.1) - a bug fix only.

Add new entries under **Unreleased** as you work; when you release, rename
that heading to the new version and date, and tag the commit
(see [docs/VERSIONING.md](docs/VERSIONING.md)).

## [Unreleased]

### Fixed
- **Trades lost across restarts**: 55 trades since 12 Dec were written off as "closed outside the
  agent, P&L not recorded" (53 IG, 2 Tiger); 31 of the IG ones came within 30 minutes of a restart.
  - IG deal levels (entry, stop, limit, size) are saved in `data/ig_deal_levels.json` (7 days) instead
    of memory only, so a restarted agent still recognises and prices its own attached exits.
  - Before writing a vanished position off, the agent asks the broker how it closed - IG's activity
    history, Tiger's filled orders - and books that price (stop-loss / target when the broker says).
  - If the broker can't tell and the trade opened within 12 hours, it is booked at the live price,
    marked as an estimate ("≈" in Performance, noted in Telegram). Older rows are closed without
    P&L as before.

### Fixed
- **Exits with no price from the broker were booked at the entry (P&L 0)**: 213 of 380 IG trades
  from 14-29 Dec, mostly when IG's own stop / limit closed the deal and the closing level couldn't
  be read. Now a broker-side stop / target that fills without a price is booked at the level it
  rested at (the current - possibly trailed - stop, or the target), otherwise at the live price,
  never the entry. Such exits are marked `exit_estimated`, shown with "≈" in Performance and
  mentioned in Telegram. Recorded IG P&L since 14 Dec: -2,382; with the stop / target levels
  about -5,770.

### Added
- **`kronos_scalp.min_move_atr`** (off by default): Kronos's minimum forecast move in ATRs of the
  symbol's own candles (ATR 14), e.g. 0.25 - about 0.05% on a US stock's 3-minute candle, about
  0.01% on EUR/USD. A fixed `min_move_pct` that suits stocks blocked every IG forex / index signal
  (0 of 354 passed on 28 Dec). With both set, the larger edge counts; recorded with each decision;
  in the Config tab under Kronos.

### Changed
- **Control Center order**: key figures, Open positions / Activity, What the agent did today,
  Latest Kronos check, Broker connections, Scalp session, Stock ranking, then Controls.
- **Zerodha daily login** opens by itself only while Zerodha is the broker shown in the header;
  otherwise the Zerodha tile's Log in button opens it.

### Fixed
- **Kronos Scorecard had only about a day of history**: the snapshots table was cut to its newest
  2,000 rows on every write (about 25 hours on moomoo, 1.3 hours on IG). Now `scanning` rows (each
  candle's price, which the 30-day scorecard reads) are kept 35 days and other stages 3 days,
  pruned every 500 writes, with the newest 2,000 rows always kept and an 800,000-row ceiling.
- **Software exits booked the last price instead of the fill**: after a market close the agent read
  the order straight away. It now waits up to 6 s for the broker's fill (a partial fill's average
  after that, the last price only as a logged estimate).
- **Scalp session (VWAP, opening range) restarted at 00:00 UTC**: it now starts at the market's own
  midnight - New York for US and IG (as the indicator VWAP already did), Kolkata for NSE, and so on.
- **Unfilled entries used up `max_trades_per_day`**: an entry that expires or is cancelled with
  nothing filled gives its count back (same trading day only); the cooldown still runs.

### Changed
- **Control Center tidied**: status, broker connections, key figures, Kronos check, positions /
  activity, pipeline and scalp session first; then a **Controls** group (Who decides trades and
  Single-stock focus side by side, Pattern filter, CPR levels, Price alerts, Options read, Agent).
  Long cards fold with the arrow by their title (remembered per browser); Pattern filter starts
  folded. Tighter card spacing.
- **CPR levels**: the table scrolls inside the card (header stays put), one line per symbol (the
  session date shows on hover), a count above / below the band in the header, and the "Did it
  hold?" scorecard folds away. Price alerts' voice settings fold under "Spoken alerts".

### Changed
- **The previous-candle stop's 0.5 x ATR floor is on by default**: `risk.prev_candle_min_atr` unset
  (or null) now means 0.5; set 0 to turn the floor off. A 1-cent inside-bar stop on NVDA (21 Dec)
  sized 2,500 shares and lost 7R with the floor left unset.

### Added
- **Floor under the previous-candle stop** (`risk.prev_candle_min_atr`, off by default): a stop
  closer than that many ATRs is pushed out to it, so a small candle (inside bar, doji) can't put the
  stop inside the noise and size the trade huge. The PLTR trade of 18 Dec (stop $0.10 away, 250
  shares, -$192.50 = -7.7R) would have been about 61 shares at 0.5 x ATR.
- **Entry-fill guard** (`risk.max_fill_risk_multiple`, off by default; `risk.fill_risk_action`
  `tighten` | `exit`): when the actual fill leaves more than that x `max_loss_per_trade` at the
  stop, the stop moves in to the limit, or the position closes at once. Told in Telegram.
  Both in the Config tab and the Risk Model.

### Added
- **Money in each trade** (quantity x entry price) and **P&L %** of it, in the Control Center's
  Today's P&L breakdown and the Performance screen's Closed trades table, with totals: money traded,
  the most in use at the same moment (what a live account would have had to hold, since a closed
  trade frees its money for the next) and the largest trade. The Daily P&L calendar's tooltips show
  each day's traded and most-at-once amounts. `/api/overview` adds `funds_today`; `/api/performance`
  adds `funds` and per-day `traded` / `peak`.

### Added
- **Risk Model uses the new chart** in Live market view (same New chart switch as the Live
  Terminal): pan and zoom in every direction, any timeframe, the chart's Indicators menu and
  drawing tools, OpenAlgo history, pattern labels, Kronos path, the Buy / Sell panel (through the
  Risk Model's confirm with your saved settings) and your position with the agent's stop / target.
  Your settings' target, stop and trailing start are lines you drag on the candles; a drag only
  changes the page's unsaved values. Example view keeps the step-by-step drawing.
- Dragging the stop or target with the previous-candle stop on now sets its buffer and R.

### Changed
- `oac_terminal.js` builds charts from one factory (`makeChart`), used by the Live Terminal and the
  Risk Model; a chart only refreshes patterns / overlays / Kronos while it is on screen.

### Added
- **Previous-candle stop** (`risk.stop_from_prev_candle`, off by default): the stop goes at the
  last closed candle's low (BUY) / high (SELL) on the agent's timeframe, with an optional
  `prev_candle_buffer_pct`, and the target at `prev_candle_target_r` (default 3) x that distance.
  It replaces the ATR / % / points stop and target, and sizing still follows `max_loss_per_trade`.
  After the fill the stop stays at the candle's level and the target is recomputed from the fill.
  A signal whose price is already past the candle is skipped; a manual order falls back to the usual
  stop and says so. Settable globally or per broker in the Config tab and the Risk Model, which
  previews it on the live candles.

### Fixed
- **A close (or fill) from the dashboard shows without a page reload.** After
  a manual order finished, the dashboard still read positions from caches:
  its own (10 s) and moomoo OpenD's (`refresh_cache=False`), which can lag a
  fill on a paper account, so a closed position stayed on the chart and in
  Positions until a reload. For 90 s after a manual order finishes, the
  dashboard now asks the broker directly (moomoo: `refresh_cache=True`), at
  most once every 5 s to stay well within moomoo's 10 queries / 30 s. The
  agent's own position reads are unchanged.

### Added
- **New chart, step 3: orders from the chart, your position on it.**
  - A **Buy / Sell panel** on the chart (top left) shows the trade bar's
    quantity and the last price. A click opens the usual confirm card.
  - The right-click menu's **Buy market / Sell market** does the same.
  - Market orders only, as the trade bar sends them. The agent places the
    order with your configured order type and adds stop, target and trailing
    stop once it fills. No limit or stop entries, no modify or cancel from
    the chart.
  - The open position is drawn with its live P&L, plus the agent's **stop**
    (dashed while trailing) and **target**, all read-only. The ✕ on the
    position opens the Close confirm.
  - **PAPER / LIVE on every manual-order confirm** (the trade bar's and
    Positions tab's too): in the title, on the button, and a line saying
    "Paper account: no real money" or "LIVE account: real money".

### Fixed
- **Every-direction drag survives the chart's saved settings.** The new chart
  restores the state it saved in the browser shortly after it starts; records
  written before openalgo-charts 2.6.3 include the old horizontal-only drag and
  put it back (seen in Firefox). The chart now sets every-direction drag again
  once the restore is done, after a symbol change, and on its 2-second check.

### Fixed
- **Dashboard updates load straight away.** The page links its stylesheets and
  scripts with the file's modified time (`?v=...`), so after `git pull` and a
  restart the browser fetches the new files instead of a cached copy. Before,
  a browser could keep running an old `oac_terminal.js` (e.g. without the
  every-direction drag fix) until a hard refresh.

### Fixed
- **The new chart drags in every direction.** The ready-made widget limited
  mouse drags to left and right; the chart now pans up and down too, as on
  OpenAlgo's own Trading page. A vertical drag turns the price axis's
  auto-fit off; the auto-fit button at the bottom right turns it back on.

### Added
- **New chart, step 2: patterns, the filter's lines and the Kronos path.**
  The new Live Terminal chart now shows what the classic chart did:
  - **Pattern labels** (engulfing, hammer, shooting star, inside bar) from
    the agent's own detector on the latest 10 closed candles, with a
    **Patterns** checkbox.
  - **The indicator filter's lines**: its MAs, VWAP, RSI (in a panel with
    the "no BUY above / no SELL below" lines) and S/R levels, switched by the
    same MAs / VWAP / RSI / S/R checkboxes as the classic chart.
  - **The Kronos forecast path** with its high-low range, run once per closed
    candle on the agent's settings, with a **Kronos path** checkbox. The
    header badge shows the same verdict as on the classic chart.
  Patterns and lines are worked out from the candles the chart already holds
  (new `POST /api/chart/patterns` and `/api/chart/overlays`, using the
  classic chart's code), so they cost no broker request. Display only.

### Added
- **OpenAlgo as the dashboard's chart history source (optional).** When
  OpenAlgo runs on the same computer, logged in to Angel with the same Angel
  API key, the dashboard can ask it for candles (`/api/v1/history`) instead of
  calling Angel's candle API itself. One caller then uses the key's candle
  allowance, so the charts stop being refused for "access rate". Turned on in
  `.env` with `OPENALGO_CHART_HISTORY=true`, `OPENALGO_URL` (default
  `http://127.0.0.1:5000`) and `OPENALGO_API_KEY` (from OpenAlgo's API Key
  page). OpenAlgo isn't required: when it isn't running, the dashboard asks
  Angel directly, then Yahoo, and skips OpenAlgo for 30 s. Dashboard only;
  the agent's trading data, live ticks and orders never go through OpenAlgo.
  Both charts note "history via OpenAlgo".

### Fixed
- **The Yahoo fallback no longer hammers Yahoo.** After Yahoo answers 429 on
  every try, the dashboard leaves it alone for 10 minutes and says until when.

### Added
- **New chart on the Live Terminal (OpenAlgo Charts, step 1 of the port).**
  A "New chart" switch next to the chart controls replaces the classic chart
  with openalgo-charts 2.7.5 (Apache-2.0), the engine behind OpenAlgo's
  Trading page. It brings 113 indicators, 90 drawing tools, range buttons
  (1D to All), Go to date, replay, compare, log/percent scales and smooth pan
  and zoom. History loads once per symbol and interval from the new
  `/api/chart/bars` (Angel, with the Yahoo display fallback), and scroll-back
  or Go to pages older bars up to 1,500. Live candles are built in the browser
  from the `/api/ticks` stream, so the chart never re-asks the broker for
  history on a timer. The axis shows the exchange's time. Symbols picked in
  the chart's search become the dashboard's symbol, so the trade bar follows.
  Display only: the chart offers no order entry, and the trade bar is
  unchanged. Off by default; the switch is remembered per browser. The
  library files, its LICENSE and NOTICE are in
  `dashboard/static/vendor/openalgo-charts/` and load only when switched on.

### Added
- **Indicators picker on the Live Terminal chart.** A new "ƒx Indicators"
  button next to the MAs / VWAP / RSI / S/R toggles. Tick any of 16 indicators
  and change their settings: three moving averages (EMA, SMA, WMA, HMA or VWMA,
  any length), Bollinger Bands, Keltner, Donchian, Supertrend (green/red by
  trend), previous-session pivot points, and in their own panels under the
  chart RSI, MACD, Stochastic, ADX/DMI, ATR, OBV, MFI and volume ratio, with
  adjustable guide lines. The chart grows by a panel for each one. The server
  works them out with the agent's own indicator library. Picks are saved in
  the browser for every symbol. Display only: the agent's trading is unchanged.

### Fixed
- **Yahoo chart fallback failed with "Expecting value".** Yahoo turns scripts
  away without its cookie. The dashboard now keeps one Yahoo session, gets the
  cookie, retries, then tries Yahoo's second server. If all of that fails, the
  error shows what Yahoo replied (e.g. `HTTP 429 'Too Many Requests'`).

### Added
- **NSE charts fall back to Yahoo Finance when Angel refuses candle history.**
  The dashboard asks Yahoo (`SYMBOL.NS`, free, no key) for the candles instead
  of showing the error. Angel's live ticks still move the newest candle. The
  chart says "candles from Yahoo Finance" while this happens. Display only:
  the agent's trading decisions never use Yahoo, and the agent itself has no
  fallback.

### Fixed
- **Angel kept refusing candle history through the afternoon.** Requests
  30 s apart were refused too: Angel rations candle history over a longer
  window, and the dashboard spent it re-downloading the whole history every
  30 s (chart auto-refresh, forecast, Options card). The dashboard now keeps
  an Angel download until the current candle closes (NSE bars from 09:15
  IST; 30 min after the close or for daily candles) and moves the forming
  candle - or starts the next one - from Angel's live ticks meanwhile. A
  15-minute chart now costs one candle request per 15 minutes instead of
  about two a minute. The agent still downloads fresh every time.

### Fixed
- **Angel refused candles right after switching a symbol's timeframe.** The
  chart (400 candles with indicator warm-up) and the Kronos forecast (101)
  asked for the same symbol and timeframe at the same moment; the 15 s
  cache keyed by size treated them as different, so two candle requests hit
  Angel within a second and it refused the second. The dashboard now keeps
  one download per symbol and timeframe (the largest asked) and cuts smaller
  requests from it, a request arriving during that download waits for it,
  and candle requests to Angel are spaced 1 s apart (was 0.4 s).

### Fixed
- **Angel kept refusing candle history ("access rate") even when paced.**
  Once Angel blocks an account's candle history it stays blocked for
  minutes, and every further request - including our 1/2/4 s retries - can
  keep it shut. Now an "access rate" refusal gets one short retry, then
  candle requests pause for 1 min (doubling on each block in a row, up to
  15 min; reset on the first success) and fail at once with a clear message
  instead of hitting Angel. The chart says so and points to the 1-second
  live-tick view, which still works (as do quotes, positions and orders).

### Added
- **Buy / Sell / Close from the Live Terminal.** A trade bar under the chart
  for the symbol on screen: quantity (blank = your default), **Buy**,
  **Sell / Short**, and **Close** when you hold it (Cancel entry while it's
  pending). Same confirm dialog and order path as the Positions tab: the
  agent places it with your order type, then its stop, target and trailing
  stop. The confirm shows the live price and warns about an existing
  position or a custom symbol.

### Fixed
- **A manual order for a broker with no agent running sat in the queue.**
  Nothing places queued orders but that broker's agent, so an order for
  e.g. Angel (switched off for trading) never ran - or could fire minutes
  later at another price once an agent started. The dashboard now refuses it
  ("No agent is running for ... - nothing was queued").

### Fixed
- **Angel "Access denied because of exceeding access rate" on the dashboard.**
  Angel limits the account as a whole, and once tripped refuses everything
  for a while. The dashboard fires several Angel calls at once on each
  refresh (chart candles, forecast, Risk Model, quotes, positions, account,
  price alerts) through two clients (Angel, and Zerodha's data_source:
  angel), and each client only paced its own candle calls. Now every Angel
  REST call in a process shares one budget (3 a second), candle requests
  are spaced across all clients, a throttle reply pauses all Angel calls for
  3 s, and the dashboard (not the agent) reuses the same candles for 15 s so
  the chart, forecast and Risk Model share one fetch.

### Fixed
- **Custom symbols on a broker with no agent got no live data.** Live ticks
  come from each broker's agent, and Angel (switched off for trading) has
  none, so a viewed Angel symbol was never streamed. The dashboard now runs
  that broker's tick publisher itself, on its own data connection (Angel's
  WebSocket), only for the symbols you're viewing and only while no agent
  runs for it - so its live ticks and 1-second candles work too.
- **A chart that can't load said nothing.** The Live Terminal now shows the
  reason (and a toast for custom symbols), and Angel suggests the right
  symbol: "Unknown Angel instrument NSE.ASKAUTO - did you mean
  NSE.ASKAUTOLTD?".

### Added
- **Live Terminal: 1-second candles.** Candles -> **1 sec (live ticks)**. The
  agent's tick publisher folds every tick into 1-second candles (last 30 min
  per symbol) and writes those of the symbols you view to
  data/live/<broker>.sec.json; the chart loads them and then grows with each
  tick. Needs the Live ticks switch on. Kronos isn't run on 1-second candles
  (the badge says so); pick a minute timeframe for its forecast.
- **Live Terminal: any symbol.** An **Any symbol…** box next to the symbol
  buttons: candles, overlays and the Kronos forecast for any symbol the
  broker knows, and - with Live ticks on - the agent streams it too while you
  view it (data/live_watch.json, renewed by the page, dropped ~3 min after).
  Custom symbols stay as removable chips and aren't replaced by the status
  refresh. Display only - never traded. `POST /api/ticks/watch`,
  `GET /api/ticks/seconds`.

### Fixed
- **Price alerts on a broker with no agent never fired.** Alerts set while
  the dashboard shows a broker that is switched off for trading (e.g. Angel
  One, used only for data) were saved to that broker's database, but no
  agent runs for it, so nothing checked them. The dashboard now checks
  alerts for every broker whose agent isn't running, through its own data
  connection (speech + Telegram as usual); brokers with a running agent are
  left to it, so nothing fires twice. The card says who checks them.
- **An alert whose symbol can't be priced failed silently.** The card now
  shows why (e.g. "Unknown Angel instrument NSE.ASKAUTO" - the NSE symbol is
  ASKAUTOLTD) and "not checked yet" until the first check.

### Fixed
- **Piper wasn't found when installed in the virtualenv.** start.sh runs the
  venv's Python without putting venv/bin on PATH, so `piper` (from
  `pip install piper-tts`) was invisible. Speech now also looks next to the
  agent's Python. A voice in **models/piper/** (git-ignored) is used when no
  path is set, the Price alerts card has a **Piper voice** field, and the
  card says exactly what's missing (command, .onnx, its .onnx.json, player).

### Added
- **Price alerts with spoken announcements** (Command Center -> Price
  alerts). Set alerts from the dashboard - price above / below, or an open
  position within X % of its stop or target (`*` = every open position) -
  with a note and a repeat setting: once, or again after price crosses back,
  at most every 5 / 15 / 30 / 60 min. Pause, resume, re-arm, delete.
  - **Alert subagent** (src/price_alerts.py): a thread in each broker's agent
    checks them every 5 s (IG 15 s), using the live stream, then live ticks,
    then one snapshot call. A fired alert is logged, sent to Telegram and
    spoken. Alerts live in each broker's own database. Never places orders.
  - **Speech subagent** (src/speech.py): offline voice on the agent's
    computer - Piper (natural; set a voice model) or espeak-ng /
    speech-dispatcher / macOS say. Queued, one voice at a time across all
    broker agents (file lock), with volume and quiet hours. Switched on/off
    from the card (data/speech.json), no restart; **Test voice** button.
  - **Also speak in this browser**: the dashboard reads out every broker's
    alerts on whatever device has it open (phone, laptop).
  - `price_alerts:` in config.yaml (`enabled`, `telegram`, `poll_seconds`).
    Speech is off until you switch it on.

- **Zerodha daily login from the dashboard** (as in AiTradecall): Command
  Center -> Broker connections -> Zerodha -> **Log in**. Open the Kite login,
  paste the redirect URL back, Connect. Saves data/kite_access_token (0600),
  exactly like `python kite_login.py`, and the dashboard reconnects at once;
  running agents pick it up on their next reconnect. The panel opens by
  itself when there's no token since 06:00 IST. `GET /api/kite/login_url`,
  `POST /api/kite/token`.

### Fixed
- **Broker connections hid switched-off brokers the dashboard still uses.**
  Angel (options card / Zerodha's price source) showed nowhere and a down
  Zerodha was invisible. The card now also lists brokers with
  `enabled: false` that the dashboard connects to, plus Zerodha whenever
  KITE keys are set, marked "trading off"; the subtitle names the rest. The
  header badge still lists only the brokers that trade.

### Fixed
- **Broker connections: IG (and any broker the dashboard isn't showing) had
  no PAPER / LIVE tag.** The tag came only from the dashboard's own
  connection, which exists just for the broker being viewed. Each agent now
  records paper/live in its health check, and without either the dashboard
  reads it from the same `.env` settings the clients use (IG_ACC_TYPE,
  MOOMOO_TRADING_ENV, TIGER_SANDBOX; Zerodha/Angel are always live).

### Added
- **Broker connections** (ported from AiTradecall): a header badge with a
  status dot per enabled broker (green connected, amber reconnecting, red
  disconnected) plus PAPER/LIVE, and a Command Center card with one tile per
  broker: market, state and for how long, failed checks, whether its agent
  is running (and the market phase), the error when it's down, where prices
  come from, and a Show button to switch the dashboard to it. Uses each
  broker agent's own health check; falls back to the dashboard's connection
  when that agent isn't running. Refreshes every 20 s and never opens a
  broker connection. `GET /api/broker_connections`.
- **NSE F&O reads in the scalp loop** (Angel One / Zerodha; analysis only,
  both off by default, under `options_view:`):
  - `direction_filter: off | log | on` - the index option chain's mood
    (NIFTY by default) as a market-direction filter: no BUY while it reads
    Bearish or worse, no SELL while it reads Bullish or better
    (`filter_mood`). Read every 5 minutes, shared by all workers; lets
    trades through when it can't be read; brokers without option data
    (moomoo, IG, Tiger) are never filtered.
  - `futures_oi: true` - a **Futures OI** screener column: near-month
    stock futures price change + OI change since the last session = long
    buildup, short buildup, short covering or long unwinding. Shown only.
- **Options read card** (Command Center; `options_view.enabled`, off by
  default; Angel One or Zerodha as the data broker). Analysis only - it
  never places an option order. For NIFTY / BANKNIFTY or any F&O stock it
  reads the option chain around the spot and shows: put/call OI ratio, the
  put and call OI walls (support / resistance), ATM implied vol, the
  expected move to expiry from the ATM straddle (and per day), the
  20/50-day EMA trend and RSI, and a mood gauge from Strong bear to Strong
  bull with the reasons behind it. OI is saved once a session
  (data/options_oi.db, 10 days kept), so from the second session it also
  shows each strike's OI change and buildup (long/short buildup, short
  covering, long unwinding), coloured by what it means for the stock.
  Event warning on expiry day or when the weekly IV is well above the
  monthly. `GET /api/options_view`. The idea comes from Options Strategy
  Radar; the code is our own (that repo has no licence).
- **NSE screening from Market Lab's ideas** (Angel One / Zerodha; all off
  by default; see THIRD_PARTY_NOTICES.md):
  - `screener.sources: [fno]` - every NSE stock with futures (218 today),
    read from the broker's own instrument list (NSE's dummy test symbols
    and index futures left out).
  - `screener.momentum` - move since today's open as a share of the
    stock's normal daily range, and broke-yesterday's-high/low flags, from
    one bulk quote per stock (quotes now carry the day's open/high/low).
    rank: strongest toward a direction the broker trades first, and only
    the top `check_top` get the per-stock candle fetch; only: also drop
    moves under `min_displacement`.
  - Sector strength (`momentum.use_sectors`): Market Lab's NSE sector
    groups, industries from NSE's Nifty 500 list (downloaded weekly, or
    save the CSV as data/ind_nifty500list.csv), each sector's move against
    the whole list's.
  - Screener columns "Since open" and "Sector", and a sector summary.
- **CPR in the screener, and a CPR direction filter** (both off by default,
  per broker). `cpr.screen: log | rank | only` reads today's two-day CPR
  relationship for the top candidates: rank puts stocks whose bias points a
  way the broker trades first (bullish on a longs-only broker), only keeps
  just those. A "CPR today" column shows the bias, the width class and
  where price sits against the band. `cpr.direction_filter: log | on`
  blocks, after Kronos confirms, a BUY on a bearish CPR day and a SELL on a
  bullish one. Why: on moomoo's last 179 matched trades, longs with the bias
  won 39% (+686) and longs against it won 1 of 17 (-134). Narrow CPR did
  not pick bigger or trendier days on these markets, so width isn't used
  to rank. IG's 24-hour list isn't changed (no edge found on IG).
- **Indicators and trading on the Risk Model's Live market chart.** An
  "ƒx Indicators" picker (EMA ×2, SMA ×2, VWAP, Bollinger Bands,
  Supertrend on the price; Volume, RSI, MACD, Stochastic below the chart),
  each with editable settings, saved in the browser. Computed from the
  chart's own candles, so they move with live ticks. Display only - the
  agent's indicator filter is unchanged. Buy / Sell / Close buttons above
  the chart queue the same manual orders as the Positions tab, after the
  same confirmation; the quantity defaults to your risk sizing at the
  current stop, and the dialog warns when unsaved risk changes won't apply.
- **Live ticks on the Risk Model's Live market chart**: with the Live
  ticks switch on, its forming candle, price and the levels drawn from it
  move with each tick (redrawn at most twice a second, never while you
  drag a line). The broker price check behind that chart drops from every
  3 s to every 15 s while ticks are flowing.
- **Live ticks for moomoo** too: with the Live ticks switch on, the agent
  subscribes the watched codes to OpenD's quote push (one subscription
  slot each) and the charts move with every price change. Codes dropped
  from the watch list are unsubscribed after moomoo's one-minute minimum.
- **Pattern filter** (Command Center card; off by default, per broker, no
  restart). A table of every candlestick pattern and direction with its
  record: how often price had moved its way 1, 2 and 3 candles after it
  fired (every detection, traded or not), a test over stored candles, how
  often Kronos confirmed it, and its closed trades' win rate and P&L, with a
  suggestion (winning / good follow-through / coin flip / weak / losing /
  too little data). Tick the patterns to trade, save, and switch on: after
  Kronos confirms a signal, only ticked patterns go on to risk and the
  order; the rest are logged as rejected ("pattern filter: ..."). Applies
  to Kronos trading, not skill-file setups. New table pattern_outcomes.
- **Live ticks on the Live Terminal and the Command Center chart** (the
  "Live ticks" box next to Refresh, and on the Kronos chart; one switch,
  off by default, no restart needed). With it on, the last candle and the
  price move with every price change the agent receives, about twice a
  second, instead of waiting for the next 30 s / 1 min candle reload.
  IG: taken from the around-the-clock stream the agent already runs.
  Angel One: the agent opens Angel's SmartAPI WebSocket for the watched
  markets (and closes it when the box is turned off). The agent writes the
  latest tick per market to data/live/<broker>.json; the dashboard streams
  the chart's market from there (/api/ticks). Display only - signals,
  orders and exits don't read these ticks.
- **Restart from the dashboard** (Settings -> Dashboard -> Allow restarting
  the agent from the dashboard; off by default, takes effect at once). A new
  Agent card at the top of the Command Center shows the version the agent is
  running and since when, warns when newer code is on disk, and has Restart
  agent / Restart agent & dashboard buttons. Each asks first, then runs
  `./start.sh restart agent|all` in its own session (so it outlives the
  dashboard), shows progress until the agent reports its new start, and the
  page reloads itself after a full restart. If the agent isn't back after 2
  minutes the card shows the end of logs/restart.log.
- `./start.sh restart agent` / `restart dashboard` restart just one of them.

### Fixed
- Angel One: the instrument list is now swapped in whole when it reloads, so
  a lookup from another thread can't see it half-built.
- **Market sentiment showed no data on IG.** The meter had benchmarks only for
  stock markets (ETF tickers like US.SPY) and none for IG's around-the-clock
  market "IG24". IG now gets index CFDs: US 500, US Tech 100, Germany 40 and
  Hang Seng (override with `sentiment.benchmarks.IG`). To spare IG's weekly
  history allowance, the agent stores their daily candles once a day (one
  download, then 5 candles a day) and the dashboard reads them from the
  database; breadth on IG uses only candles already stored (CPR / base
  screen) instead of asking IG for 15 symbols every 15 minutes.
- Daily-candle store: the first download asks for one extra candle (the
  broker's answer includes today's unfinished one), so a symbol is not
  downloaded in full again every day.

### Fixed
- **Leftover pending entries could never be cleared.** A limit entry whose
  order no longer existed at the broker (expired, deleted by hand) made the
  fill check fail every cycle, blocked new trades on that symbol, and the
  dashboard's Close failed with IG's "working order not found" (AUD/JPY and
  NZD/USD entries from 24 Nov). When the broker says the order is gone and
  nothing is held in the symbol, the record is now cleared and reported; if
  something is held, it is left for the unmanaged-positions check.

### Fixed
- **IG: software exits never closed, and removed the stop each time** (bug in
  the attached-stops change). To close a trade itself (stop crossed, time
  stop, trailing stop) the agent cancels the stop and target and checks they
  are gone before closing at market. A level taken off a still-open position
  was reported as "still working", so the agent waited, retried next cycle,
  and never closed - while every retry stripped the stop. Positions sat for
  days with no stop at IG. A level no longer set on the position now counts
  as cancelled, so the exit goes through.
- `requirements.txt`: pandas capped below 3 (pandas 3 changes datetime units;
  candle times and daily candles come out wrong).

### Fixed
- **IG: leftover exit orders opened new positions.** Stops and targets were
  separate IG working orders, not tied to the position. When a trade closed
  another way (time stop, target, manual close), the leftover order later
  fired and OPENED a position the other way - on 24-25 Nov this left ten
  orphan deals (7 USD/SGD longs, 3 Euro Stoxx shorts). Stops and targets are
  now set ON the position (its stop and limit levels), so IG removes them with
  it. Trades saved before this keep their old orders and are handled as before.
- **An exit order the broker no longer knew stopped every check on a trade.**
  One unknown order id raised an error before the stop, the 30-minute time
  stop and re-arming ran, every cycle - Oil, DAX and ASX 200 sat open for a
  week. An order the broker says it doesn't know is now treated as gone; a
  network error still waits for the next cycle.
- **The unmanaged alert undercounted IG.** IG keeps each deal separate; the
  alert kept one per market. It now adds every deal up ("LONG 3.5 in 7
  deals") and lists stray working orders on markets the agent trades too.

### Added
- **Daily base-and-breakout pre-filter** (`screener.base.mode`, off by default;
  Settings -> Universe & screener). Each screened symbol gets a stage from its
  DAILY candles - Forming (a sideways pause after a rise, below its pivot =
  the base's highest close), Fresh breakout (closed above the pivot within 5
  sessions), Climbing, Played out - with squats and failed pokes flagged and,
  for stocks, an RS rating (1-99). `log` shows it on the ranking card, `rank`
  watches fresh breakouts and bases near their pivot first, `only` watches
  just those; entries are still found on the scalping candles. On IG only the
  top 20 markets by the IG score are checked, without RS. Daily candles are
  kept in the database (shared with CPR): one full download per symbol, then
  5 candles a day.

### Fixed
- Stock ranking card: hiding the score columns no longer depends on column
  position.

### Added
- **CPR levels and scorecard - step 1, watching only** (`cpr.enabled`, off by
  default; Settings -> CPR levels & scorecard). Once a day the agent stores each
  watched symbol's closed daily candles (the backfill the first time, the last
  5 days after that, a few symbols per 5 minutes). A new Command Center card
  shows today's Central Pivot Range per symbol: pivot, TC/BC, R1/S1, width
  (narrow / normal / wide against the symbol's own last 20 sessions), Ochoa's
  two-day relationship with its bias, and where the last price sits. A
  scorecard checks every past session against its CPR - size against the
  14-day average range, trend day, R1/S1 reached, traded into the band, closed
  beyond it - grouped by width and relationship, so you can see whether
  "narrow CPR = trend day" holds on your markets before anything trades on it.

### Fixed
- **IG: skill entries on indices and commodities were refused**
  (`ATTACHED_ORDER_LEVEL_ERROR`). Skill setups such as the VWAP pullback
  enter at the last close, and IG won't accept a limit order sitting on the
  price for many indices and oil. On IG, an entry priced at the market now goes
  as a market order; the skill's stop and target levels are unchanged, and a
  skill price away from the market (e.g. a Praga retest) is still a limit order.
- **IG: CHF pairs were never sized** ("No IG price to convert CHF into the
  account's SGD"). Currencies without a direct IG pair now convert through USD,
  then EUR.
- **Kronos rejections say what they mean.** "kronos confidence 0.00 below
  threshold" now reads "kronos disagrees with BUY: 0% of its forecast moves up"
  - 0.00 is Kronos expecting the opposite move, not a failure.

### Added
- **Single-stock focus** (Command Center card and Settings → Universe &
  screener; off by default). Instead of scanning every screener pick, the
  agent picks the ONE cleanest volume breakout and trades only that, one
  position at a time. The rule, on the last closed 1-5 min candle: close above
  the highest high of the last 20 candles, in the top half of its own range;
  volume at least 1.5x the 20-candle average; up-candle volume beating
  down-candle volume; above session VWAP; EMA 9 over EMA 21; RSI 55-80; and,
  for stocks and index CFDs, inside the first 2 hours after the open. The best
  score wins. The focus is dropped when price closes back below the level,
  volume fades, or 6 candles pass with no entry. A trade taken on the breakout
  candle itself (still confirmed by Kronos) puts its stop just below the level
  and its target at 2R. Every risk limit still applies, and open trades on
  other symbols keep being managed. The switch is live (data/focus_mode.json,
  no restart); the rule's numbers are under `screener.focus` in config.yaml.

### Added
- `trading_day_timezone` (Config & Risk -> Timeframe & schedule): where "today"
  starts. Today's P&L, the daily loss limit, the profit target and trades per day
  reset at midnight there; blank keeps the market's time zone (New York for US
  and IG24). Set it to Asia/Singapore to count your own day instead of one that
  starts at 13:00 Singapore time. Performance and Decisions count days the same way.
- Command Center: Today's P&L says when the day started ("2 closed since 00:00 SGT").
- Performance: a Today period (also in the command palette), matching the
  Command Center's day.

### Fixed
- IG: "Broker data unavailable (IG request budget (8 a minute for this
  process) is full)" on the dashboard. The dashboard was asking IG for things
  the agent had already fetched:
  - the running agent now publishes IG positions, working orders, account
    figures and streamed prices every 30 s, and the dashboard reads those
    (falling back to asking IG itself when the agent isn't running);
  - the symbol list fetched one price per symbol; it now uses one request
    for all of them, shared with the tables;
  - candles the dashboard does fetch from IG (e.g. a market whose saved
    candles are old) are reused for a minute instead of every 10 s refresh,
    which also spares the weekly price-history allowance;
  - when a budget is full, the message now says which requests used it.

### Fixed
- IG: every forex entry was refused ("IG rejected the deal: UNKNOWN", once
  INSUFFICIENT_FUNDS). Trades were sized as if one unit of IG "size" moved 1
  per point, like a share; on IG it is a contract, and one forex contract is
  100,000 of the base currency. A $20 max loss produced a size of 2,790
  contracts (about 279 million USD of USD/CAD, ~2,000,000 CAD at the stop).
  - Sizing now uses IG's own market details (`/markets/{epic}`: pip value,
    contract size, minimum deal size), converted into the account currency with
    IG's forex prices: size = max loss / (stop distance x value per point),
    rounded down to 0.01 contracts. A trade whose minimum size would already
    risk more than the max loss per trade is skipped with that reason. No
    contract details, or no conversion price: no trade.
  - Realised P&L, the daily loss limit and open risk at the stops count the
    contract value too (they would have counted fractions of a cent).
  - Orders carry the market's own currency code from IG (e.g. CAD for
    USD/CAD) instead of IG_CURRENCY on every market.
  - Sizes can be fractions (0.05 contracts) everywhere: positions, fills,
    exits, the dashboard's positions table and manual orders (IG only).
  - IG refusals now say what was sent: direction, size, epic, level, currency.

### Added
- Scalp skill: the four core scalping models. `ScalpStarterSkill.md` (v0.2)
  now describes Momentum / Breakout (ORB), Trend Pullback (VWAP / 9-EMA),
  **Mean Reversion** (close outside the Bollinger Band with RSI at 30/70, then
  a candle back inside; ranging markets only, ADX below 20; target the middle
  band) and **Liquidity Sweep** (a wick through the prior session's or a recent
  swing high/low that closes back inside with a rejection wick), plus which
  model fits which market. The `scalp_vwap_orb` engine trades all four;
  `setups:` takes a list (`[orb, pullback, mean_reversion, sweep]`, or `all`).
  `setups: both` still means ORB + pullback only, so existing skill files trade
  exactly as before.
- The VWAP-cross exit now applies only to ORB and pullback trades (mean-reversion
  and sweep trades often start on the far side of VWAP).

### Fixed
- IG: "exceeded-api-key-allowance" (403) lock-outs. IG allows 60 non-trading
  requests a minute per API key and 30 per account, shared by the agent and the
  dashboard, and both were going over:
  - the dashboard fetched each market's price with its own request every few
    seconds; now one request covers all of them, refreshed every 15 s, with
    positions/orders every 30 s, account figures every 60 s, and a health check
    every 2 minutes;
  - each order-status check fetched every position and working order; checks in
    the same few seconds now share one fetch (refreshed after any order);
  - each login with an encrypted-password account first sent a login IG was
    sure to refuse; the account's need for encryption is now remembered;
  - each process keeps to a share of the allowance (agent 20 a minute, dashboard
    8; `IG_REQUESTS_PER_MIN`), waiting for room rather than going over;
  - when IG does say an allowance is used up, the process pauses its non-order
    requests (1, 2, 4 ... up to 15 minutes) instead of retrying into a longer
    block. Orders are never held back.

### Added
- `kronos_scalp:` options for reading Kronos on scalps, all off by default (the
  default is exactly the original rule):
  - `confidence_method: paths` - confidence is the share of `paths` (default 10)
    separate Kronos forecasts whose last close is beyond the last close, instead
    of the share of the averaged forecast's candles (which, with a 3-candle
    horizon, can only be 0, 33, 67 or 100 %). One batched pass; more CPU.
  - `shadow_paths: true` - also work out the 'paths' confidence and only record
    it. Kronos Model Lab's "Is Kronos right?" scores it next to the rule in use.
  - `min_move_pct` - a forecast close only counts as agreeing if it is at least
    this % beyond the last close; set it to cover spread + fees.
  All editable under Config & Risk -> Kronos confirmation.
- "Skill + Kronos" in Who decides trades: the skill file finds setups and sets
  entry, stop, target and exits; Kronos must agree with each setup's direction
  (same threshold and options) before the entry goes in. It can stop an entry,
  never start one or change its levels. Verdicts appear in the scorecard too.

### Fixed
- Kronos forecast timestamps: the future candles' times were taken from the gap
  between the last two candles. On the first candle after the open (or after a
  weekend, IG's daily break or a missing candle) that gap is the whole night, so
  Kronos was told it was forecasting candles a day ahead. It now uses the
  timeframe's own candle length (agent, shadow model, dashboard forecast and scan).

### Changed
- The agent also scans 3 seconds after every candle closes (1-15 minute
  candles), instead of only every `polling_interval_seconds`. Turn off with
  `candle_close_poll: false`.
- Symbols that signal on the same candle are confirmed by Kronos together, in one
  batched pass of the same model (Kronos's own `predict_batch`), instead of one
  after another. Same settings and the same confirmation rule; older Kronos
  copies without batching are asked one at a time as before.

### Added
- Kronos Model Lab: "Is Kronos right?" - every Kronos verdict checked against the
  close `forecast_horizon` candles later: agreed vs disagreed, by confidence band,
  with the average move. Plus how long Kronos takes per symbol on this computer.

### Changed
- Theme: new **Auto** setting, now the default. It follows your computer: Light
  when the OS is light, Chronos when it's dark, switching live when the OS does.
  The theme button cycles Auto → Chronos → Classic → Light (a small "A" shows
  Auto); a look you pick stays even if the OS setting changes later. The command
  palette (Ctrl K) lists all four. Existing Classic or Light choices are kept;
  the old automatic "Chronos" default becomes Auto.
- Changing tab cross-fades the content (header, tab bar and market bar stay
  still); instant with reduced motion or in browsers without View Transitions.
- Cards lay out by their own width instead of the window's: the market clocks,
  sentiment meter and Kronos verdict card stack when they're narrow, the big
  numbers in the Command Center tiles scale with the tile, position cards show
  four figures across when wide, and the pattern/funnel bars tighten in narrow cards.

### Fixed
- Classic and Light themes: the header and tab bar no longer push the page
  wider than the window between phone and wide-laptop widths (900–1180 px).

### Changed
- Dashboard tables (decisions, positions, working orders, closed trades, screener,
  training runs, saved versions): click a column name to sort it, click again to
  reverse. Numbers, prices, P&L, dates and hold times sort by value, empty cells
  go last, and the order holds through every refresh and is remembered per table.
- Long tables (decisions, closed trades, screener) keep their column names in view
  while you scroll them.
- On a phone, or wherever a table is too narrow, each row becomes a card that
  shows every column name next to its value, so there's no sideways scrolling.
- Column explanations and a few chart settings have a "?" you can tap, click,
  focus or hover (hover works in browsers that support it). Esc or a tap outside closes it.
- The version details under the title close with Esc or a click outside, and stay
  on screen on a phone.

### Changed
- Dashboard: every "are you sure?" question (orders, risk-model save, fine-tuning,
  skill file switch, rules discard, risk limits, settings scope) now uses one native
  dialog. Focus starts on Cancel, Esc or a click outside cancels, and the page behind
  can't be clicked or scrolled.
- Dashboard: notifications stack in the corner. Errors stay until you close them;
  routine messages fade after 5 s (paused while the pointer is on them). Messages that
  arrive while a dialog is open wait until it closes. The last 20 are under
  "Recent notifications" in the command palette (Ctrl K).
- Dashboard: nothing polls the server while the browser tab is hidden; it refreshes
  straight away when you come back.
- Config & Risk: a number outside its allowed range is flagged with a written reason
  once you leave the field, the message clears as soon as it's fixed, and Save is
  refused (focusing the field) until it is.

### Fixed
- **24-hour markets card stayed empty while every market was closed** (the
  weekend). The agent sleeps then, and the screener only ran while awake.
  Around the clock, it now refreshes the market list every `refresh_minutes`
  while closed too (nothing is scanned), and the card shows when each market
  type opens again.
- **IG request limit during market search** (`exceeded-api-key-allowance`):
  searches are 3 s apart, and on that error the search pauses 60 s and
  retries the name once instead of skipping it.

### Fixed
- **IG around the clock found no markets** on accounts where IG answers 404
  for `/marketnavigation`. Discovery now falls back to looking up well-known
  24-hour markets by name (`/markets?searchTerm=`): 15 forex pairs, 10
  indices, 6 commodities, 5 cryptos - the CFD (expiry "-") of each. A failed
  discovery is retried after 10 minutes instead of every minute.
- The screener report is published even when nothing is picked, so the
  dashboard shows the markets and why each isn't scanned (closed for the
  weekend, not tradeable, spread...) or that discovery is still running.

### Added
- **IG around the clock** (broker market `IG24`): a 24-hour screener for IG
  forex, index, commodity and crypto CFDs.
  - Markets are found by browsing IG's market navigation in the background
    (cached a day in `data/ig_universe.json`), ranked every 15 min from price
    snapshots (status, spread, today's range and move - no history allowance
    used) and the best (max 40, IG's streaming limit) are streamed and scanned.
    Markets with an open trade are always kept. Crypto has its own spread limit.
  - **Live candles** from IG's streaming API (`src/brokers/ig_stream.py`,
    `lightstreamer-client-lib`): 1-minute chart candles folded into the
    agent's timeframe, saved in `data/ig_candles/`. History is fetched only
    to seed a new market or fill a gap, so IG's 10,000-points-a-week history
    allowance lasts; the dashboard reads the saved candles too. Live prices
    come from the stream. Without the package it falls back to history
    candles, fetching only new ones.
  - **Each market on its own hours** (`src/ig_hours.py`, New York time): forex
    Sun 17:00 - Fri 17:00; indices and commodities Sun 18:00 - Fri 17:00 with a
    daily 17:00-18:00 break; crypto always. Entries also need IG's live status
    TRADEABLE. Each trade is closed `flat_by_minutes_before_close` before its
    own market's next close; the entry window applies per market. The agent
    sleeps only when every chosen class is closed.
  - Dashboard: the screener card becomes **24-hour markets** (type, score,
    spread, range, today's move, status, streamed) with the live-stream and
    history-allowance status; Config & Risk section *IG around the clock*.

### Fixed
- **IG login on accounts that require an encrypted password**
  (`error.public-api.failure.encryption.required`). The agent now fetches IG's
  RSA key (`/session/encryptionKey`) and logs in with the password encrypted
  (PKCS#1 v1.5, `encryptedPassword: true`); other accounts log in as before.
  Needs the `cryptography` package (now in requirements.txt).

### Added - scalp agent (new repository, from the swing agent's history)
- **Scalp trade management** on every agent trade: a time stop
  (`scalp.max_hold_minutes`, closed at the market) and a break-even stop
  (`scalp.breakeven_at_r`, `breakeven_offset_pct`). A position's `opened_ts`
  now records when the entry filled, so the hold clock starts at the fill.
- **Starter scalp skill engine** `scalp_vwap_orb` (`src/scalp_engine.py`,
  `config/ScalpStarterSkill.md`): opening-range breakout on volume and VWAP /
  9 EMA pullback, long and short, 1.5R targets, VWAP-cross and
  max-hold-candles exits. Skill-file trading now handles shorts (entries,
  fills, stale-order checks, exits). Praga price action stays available.
- **Scalp session today** panel on the Command Center (`/api/scalp_stats`):
  trades, wins / losses, win rate, average R, average hold, trades an hour,
  how trades ended, open scalps with their age and break-even state, the
  last closed trades. Closed trades now record direction, initial stop,
  open and close times.
- Config & Risk: *Scalp trade management* section.

### Changed
- **3-minute candles** (`MIN_3`) for every broker: moomoo K_3M, Zerodha
  3minute, Angel One THREE_MINUTE, IG MINUTE_3, Tiger THREE_MINUTES; in the
  settings, the chart picker and the indicator / rules filters.
- Scalp defaults in `config.example.yaml`: MIN_3 candles, 300-candle
  lookback, Kronos horizon 3 (9 minutes), 1 ATR stop / 1.5R target, 6-minute
  entry timeout, 30-minute time stop, trailing stop on (0.3% / 0.2%) checked every 5 s, scans every
  15 s, max 20 trades a day, 5-minute cooldown, flat 10 minutes before the
  close, no entries in the first 5 / last 20 minutes, market mood on MIN_3.
- Starter scalp skill: opening range = the first 3-minute candle, exit after
  10 candles.
- Remaining "swing" names replaced with scalp ones (kit README, docs, comments).
- Zerodha and Angel One default to intraday products (MIS / INTRADAY); Zerodha
  exits default to SL-M / limit orders with MIS (no GTT for intraday), and
  both NSE brokers go flat 15 minutes before the close (before the brokers'
  own intraday square-off).
- Names: Kronos Scalp Agent; dashboard on port 5010 so it runs beside the
  swing agent's 5000. Default skill file: `config/ScalpStarterSkill.md`.

### Changed
- **Strategies & Tactics covers skill-file trading.** New card 6b explains
  the Who-decides-trades switch and the Praga engine (setup, retest entry,
  stop, target, exits) with your live settings from the skill file; a third
  flow line shows the skill pipeline (dimmed while Kronos decides). Cards 5,
  6, 8 and 9 and the project map note what changes in skill mode.

### Added
- **Who decides trades: Kronos or a skill file.** A switch on the Command
  Center (one for every broker, no restart) hands new trades to a skill file
  such as `config/PragaPriceActionSkill.md`. The file's ```yaml settings block
  (`strategy: praga_price_action`) drives a built-in, deterministic
  price-action engine (`src/skill_strategy.py`): bullish engulfing at a swing
  low, a higher swing low, a close above the engulfing, then a resting limit
  buy for the retest at the red candle's open (its high with a long upper
  wick); stop below the breakout candle; target under the nearest swing high;
  exits at a bearish engulfing close (a too-big one moves the target to the
  prior green candle's low) or when the trend ends. Long only. Kronos is not
  called in this mode. Max loss per trade sizes the position from the skill's
  stop, and the daily, per-stock and flat-by-close limits still apply. Trades
  keep the manager they were opened with when the switch changes. Default:
  Kronos (no switch file = Kronos).

### Fixed
- **Flat-by-close could never close a position (held overnight into a gap).**
  Closing cancels the resting target, and moomoo reports a cancel as
  "cancelling" for a moment, so the close waited for the next cycle. The
  position monitor then saw the cancelled target and re-placed it, the next
  close attempt cancelled that one, and so on until the market closed - so
  TSLA, NFLX and UBER shorts were held overnight on 17 Nov (TSLA opened 2.2%
  higher: -$440 against a $100 max loss). The close now waits up to 3 s for a
  cancel to settle, and a close the agent has started is finished on the next
  cycle instead of its exit orders being re-placed.

### Added
- **Config & Risk: every recent setting in one clear place.** A new *Daily
  limits* section groups the daily loss cap, the daily profit target (% and
  amount), max trades per day and the per-stock limits. A new *Self-learning*
  section holds all fine-tuning settings, adding ones that were only in
  config.yaml: collect on close, candles and symbols collected, batch size,
  learning rate, signal/held-out shares, tokenizer training, Train on
  (auto/cpu/cuda), runs kept and the saved-versions repository. Also new on the
  page: the skills.md rules file, the screener's relative-volume and squeeze
  periods, the closed-market position check, the connection timeout, the
  unmanaged-position check and the sentiment candle count. Settings missing
  from an older config.yaml show the value the code uses instead of a blank.
- **Live P&L % on the Command Center.** Today's P&L tile shows the result as
  a % of the account value at the start of the day, next to the amount, and
  each open position shows its % since entry. Both update live.
- **Daily profit target** (off by default): `risk.daily_profit_target_pct`
  (% of the start-of-day account value) and/or `risk.daily_profit_target`
  (amount; with both set the lower applies). Once today's closed trades
  reach it, no new entries until tomorrow. Everything else keeps running:
  patterns, indicators, your rules and Kronos are still evaluated and logged
  (the decision log says "daily profit target reached"), candles are still
  collected for self-learning, and open positions keep their stop, target
  and trailing stop. A loss on a still-open trade later doesn't reopen the
  day; raising or switching off the target does. The Today's P&L tile shows
  progress toward the target and a "TARGET HIT" badge; the settings are on
  Risk Model (daily section) and Config & Risk.

### Added
- **Per-stock daily limits** (off by default). `risk.max_symbol_loss_per_day`
  stops new entries in a stock once its closed trades that day have lost
  this much in total; `risk.max_losses_per_symbol_per_day` stops them after
  that many losing trades in it. Other stocks keep trading, exits are never
  blocked, and the counts reset at the exchange's midnight and survive a
  restart. The Risk Model tab shows each stock's result today and which are
  blocked; both settings are on Config & Risk too.
- **Percentage trailing stop** (off by default). `trailing_stop.trigger_pct`
  (% of the entry) and `trailing_stop.trail_pct` (% of the best price)
  replace the price-unit `trigger_points` / `trail_distance` when set. With a
  % stop and target, the trail then works the same on a $60 and a $500 stock.
  The old dollar settings never got going on cheaper stocks, because the 1%
  target was hit before a $2 trigger. Shown and draggable on Risk Model.

### Fixed
- **`trailing_stop.use_atr` had no effect.** The trailing stop was never
  given an ATR, so it always used the fixed distance. The agent now passes
  the ATR(14) of the latest closed candles; until the first candle is read
  after a start, the % or fixed distance is used.

### Added
- **Auto broker selection on the dashboard.** The broker selector has a new
  "Auto: open market" choice. The dashboard then shows the broker whose
  market is open (India via Zerodha/Angel 09:15-15:30 IST, the US via moomoo
  09:30-16:00 ET), or the one that opens next while both are closed, with
  holidays and early closes from the exchange calendars. It checks every
  minute and switches by itself, with a message, when the other market
  opens; choosing a broker by hand turns Auto off. The agent side needs no
  switch: every enabled broker already trades only during its own session.

### Added
- **Running version on the dashboard.** A chip under the title shows the last
  merged pull request (e.g. "PR #32"). Clicking it lists the dashboard's
  version, the agent's version and what is on disk, each with release tag,
  commit and date, plus a link to the pull request. The agent records the
  version it started with in each broker's audit DB, so a `git pull` without
  a restart shows up: the chip turns amber and says which one to restart.
  The same summary is in a line at the bottom of every page, and
  `/api/version` returns it. Read from git (`src/version.py`); local
  uncommitted changes are flagged too.

### Fixed
- **Command Center's Kronos card didn't update and the forecast looked
  wrong.** The candles were loaded once per signal and never refreshed, and
  the forecast was drawn once and squeezed into a fixed box several times
  wider per candle than the real ones. It also started one candle off,
  because the chart included the still-forming candle while Kronos forecasts
  from the last closed one. Now:
  - candles refresh every 30 s on the card's own clock (forming candle drawn
    dashed);
  - forecast candles sit on the same time axis as the real ones, so candles
    that close afterwards land on top of the forecast;
  - a new forecast is drawn when a candle has closed since the last one (at
    most every 3 minutes, only while the page is visible), or on "Draw
    forecast again";
  - the signal candle is marked, and the history shown is shorter so the
    forecast is readable.

### Added
- **Your own rules in plain Markdown (`config/skills.md`), off by default.**
  A new step between the indicator check and Kronos. Each rule is a "## "
  heading with `applies to`, optional `patterns`, `block if` / `only if`
  conditions and a `why` note. Conditions use 21 measures worked out from
  the signal's candles (VWAP distance, EMA 20/50/200 distance, RSI, ADX,
  ATR%, volume ratio, candle size in ATRs, gap, day change, room to the
  recent high/low, minutes since the open / to the close, trend vs the trade,
  pattern). Like the indicator check, a rule can only stop a signal, never
  create one or change what Kronos sees. A rule that can't be checked right
  now lets the signal pass, and an unreadable rule is skipped and reported.
  - `skills.enabled` / `skills.mode` (`log` records what would have been
    stopped; `filter` stops it). Also on Config & Risk.
  - `config/skills.example.md`: 11 common price-action rules to start from,
    read until your own `config/skills.md` exists. That file is kept out of
    git like config.yaml. Rule edits are picked up without a restart.
  - Strategies & Tactics: new step 5 card and a rules editor. Save keeps the
    previous file in config/backups/, shows what the agent understood, and
    flags each rule's errors. "Check now" tries the saved rules on a symbol's
    latest candle and shows the measures.
  - Rule stops show as "Your rules" in the decision log, the Decisions
    filters and funnel, and the Command Center pipeline. Scan Bar Now
    applies them too.
  Later step numbers on Strategies & Tactics move up by one.

### Changed
- **Strategies & Tactics rewritten to match the agent as it is now.** It now
  shows the real pipeline in order (brokers and sessions, screener,
  patterns, indicator check, Kronos, risk rules, orders and exits, managing
  open trades) and the self-learning loop (collect, train here or on a GPU,
  compare, shadow test, use, saved versions). Each card says what the step
  does, shows your current settings for the selected broker, and names the
  config keys and code files involved. A project map lists every part of the
  folder. Corrected earlier errors: Kronos confidence is the share of
  forecast candles that agree (not a vote of separate paths), the pattern
  list and strengths match src/patterns.py, and suggestions that named
  settings or models that don't exist are gone.

### Added
- **Training kit without Hugging Face.** "Include the Kronos model" next to
  Export for GPU training (or `./start.sh finetune export --with-model`)
  packs the original Kronos model and tokenizer from this computer's offline
  copy into the kit. The kit now always carries the Kronos model code too.
  The trainer then loads everything from the kit with Hugging Face switched
  off, and keeps the model in `~/.kronos-trainer/models`, so later kits can be
  exported without it. Reports still name the original model as the agent
  knows it (e.g. NeoQuasar/Kronos-base), so Back to original keeps working.

### Added
- **Saved model versions on GitHub Releases.** "Save as version" on a
  training run (Kronos Model Lab -> Self-learning) uploads it to your own
  repository as release `model-v<N>`, with the scores, the device it was
  trained on and your note; it never becomes the repository's "latest"
  release. "Saved versions" lists them, marks the one in use and those on
  this computer, and "Download" brings any of them back into `models/`
  (checksum-verified), ready for Shadow test or Use this model. Runs whose
  weights were cleaned up locally can be downloaded again. Needs
  `GITHUB_TOKEN` in `.env` (fine-grained, this repository only, Contents:
  Read and write); the repository is `finetune.releases_repo` or this
  clone's GitHub origin. Also `./start.sh finetune versions | save <run>
  [note] | restore <n>`. Saving or downloading never changes the model the
  agent trades with.
- **Chronos look for the dashboard, now the default.** Deep ocean-blue
  surfaces, amber reserved for Kronos, Unbounded for headings and figures and
  Instrument Sans for text (both bundled under `dashboard/static/fonts`, SIL
  Open Font License, so no internet is needed). On wide screens the tabs
  become an icon rail on the left. The theme button now cycles Chronos ->
  Classic (the previous dark look) -> Light, and the choice is remembered.
- **Kronos verdict card** at the top of the Command Center: the latest signal
  the agent asked Kronos about, with its recorded confidence against your
  threshold, the five gates it went through (pattern, indicators, Kronos,
  risk, order) and why it stopped where it did, plus recent candles and a
  Kronos forecast drawn from the latest closed candle (line = forecast close,
  band = forecast high-to-low). The forecast is drawn once per new signal, at
  most every 3 minutes, or on "Draw forecast again"; the agent's own verdict
  is shown as recorded, never re-run.

### Added
- **Train Kronos on another computer with an NVIDIA GPU.** Kronos Model Lab
  -> Self-learning has two new buttons:
  - *Export for GPU training* downloads one zip: the collected candles, the
    times of the agent's signals, the window settings Kronos is asked with,
    and a self-contained trainer (`train.bat` / `train.sh`). It holds no
    credentials, no `config.yaml` and no audit databases.
  - On the GPU computer the trainer sets up PyTorch once (shared by later
    exports), fine-tunes from the original model, compares the result with
    the original on held-out candles and writes `kronos-ft-...-result.zip`.
  - *Import trained model* takes that file (checked: one run folder, only
    the expected files) and lists the run under Training runs like a local
    one, with Shadow test and Use this model. Nothing is used for trading
    until chosen there.
  Also `./start.sh finetune export` and `./start.sh finetune import <zip>`.
  The local trainer now uses a GPU too when PyTorch can (`finetune.device`,
  default `auto`); on a computer without one nothing changes.

### Fixed
- **Raising the daily loss cap did not lift a halt.** Once the cap was
  breached, the "halted" flag was stored and trusted until the next trading
  day, even after `risk.max_daily_loss` was raised above today's loss and the
  agent restarted. The halt is now re-checked against the configured cap at
  startup: a restart alone still never lifts it, a raised cap does, and a
  lowered cap applies immediately. Today's loss keeps counting toward the new
  cap. The rejection reason now shows today's P&L and the cap in force.

### Added
- **Shadow mode for fine-tuned Kronos models** (`finetune.shadow_model`, off
  by default). "Shadow test" on a training run makes the agent hand every
  signal's candles to that model as well, on a background thread. Only the
  trading model's answer is used; the shadow's answer is recorded in
  `data/shadow.db`. Kronos Model Lab -> Self-learning shows how often the two
  agreed and, from the collected candles, how often each was right about the
  price direction, plus the latest disagreements. A shadow model that fails
  to load or errors is logged and ignored; it can never place or block a
  trade.

### Added
- **Self-learning Kronos (fine-tuning), off by default.** New `src/finetune`
  package, following the fine-tuning method in the Kronos repository.
  - *Collect:* with `finetune.enabled`, each broker loop saves the candles of
    every symbol it screened, decided on or traded into `data/training/` when
    its market closes (US via moomoo / Tiger, India via Zerodha / Angel).
    "Collect candles now" on the dashboard does it on demand.
  - *Train:* `./start.sh finetune train`, the dashboard button, or a schedule
    (`finetune.train_time` / `train_days`, only while every market is
    closed). CPU-only, low priority, separate process, hard time limit. 30%
    of each batch is drawn from the bars where the agent asked Kronos for a
    verdict - winning and losing signals alike.
  - *Evaluate:* the most recent 15% of candles are held out by date. Each run
    reports prediction loss and forecast-direction hit rate for the original
    and the fine-tuned model, with a verdict (better / no gain / worse).
    Models that are not better are not kept.
  - *Use:* a new model is never used for trading automatically. "Use this
    model" / "Back to original" on Kronos Model Lab -> Self-learning rewrite
    `kronos.model_name`; restart the agent to apply. Training always starts
    from the original model, so runs do not stack.
  - `./start.sh finetune check` times real training steps on this computer
    and estimates a run; `finetune status` lists data and runs.
  The trading pipeline is unchanged: Kronos is loaded and asked exactly as
  before, from whichever model folder the config names.

### Added
- **moomoo Market Movers as the screener's first stage** (moomoo US/HK; off
  by default). `screener.sources` takes any of `top_gainers`, `top_losers`,
  `hot_list`, `movers_5min` and `short_selling`; `per_source` (default 30)
  sets how many symbols to take from each. The lists are read on every
  screener refresh, merged with `candidate_symbols`, and then pass through
  the same price / volume / ATR filters, stock score, patterns, Kronos and
  risk rules as any other symbol. A list that can't be read is logged and
  skipped; if none can be read and there is no fixed list, the agent keeps
  its current symbols instead of scanning the whole market. The Stock
  ranking card shows which list each symbol came from. Needs a recent
  `moomoo-api` and OpenD (the ranking calls are in moomoo-api 10.12).

### Changed
- **Dates and times are unambiguous.** Every screen used the browser's
  default style, which on many devices is US month/day with a 12-hour clock
  ("11/12/2026, 4:59:19 AM" for 12 November). All dates and times now use
  day-month and a 24-hour clock in the device's time zone, e.g.
  "Thu 12 Nov, 04:59:19" (the year is shown only if it isn't the current
  one). The Decisions & Audit Log also shows the exchange's own time under
  each row when it differs, e.g. "NY 15:59 Wed" for a US stock.

### Fixed
- **Decision Pipeline card on the Live Terminal.** It showed only the newest
  snapshot of any symbol, which is nearly always "scanning", and never
  received the details, so the Kronos, risk and order steps almost never lit
  up (and could show "Inside Bar (BUY)" or "NaN%" placeholders). It now shows
  the newest signal's whole trip - the selected symbol's if it had one today -
  with the symbol and time: pattern and indicator check, Kronos confidence
  against your configured threshold, the risk decision with quantity and max
  loss, and whether the order was placed or why it failed. Steps the signal
  never reached are greyed out. Step 1 shows how many symbols were scanned in
  the last 15 minutes.

### Added
- **Positions screen: show All / Agent trades / My holdings.** A filter above
  the cards and table, remembered per browser. A line under it states the
  rules in force (intraday-only or swing; holdings protected or not).
- **Intraday-only mode closes leftovers.** With
  `risk.flat_by_minutes_before_close` set, a position still open from an
  earlier day (agent was down at the close, or the exit failed) is closed as
  soon as the market opens. A failed end-of-day close is reported on Telegram
  once per symbol and retried every cycle.

### Changed
- **Holdings the agent did not open are protected by default.** The
  dashboard no longer shows a Close button for them, and the agent refuses a
  close request for one. Set `unmanaged_positions.allow_manual_close: true`
  to get the old behaviour back. (The agent itself never sold them: it does
  not trade a symbol already held, and an exit sells only its own quantity.)
- The Open Positions tile counts the agent's trades only; own holdings are
  mentioned beside it instead of being flagged as a warning.

### Fixed
- The "Not managed by the agent" banner and two pipeline step titles said
  "moomoo" whichever broker was selected. They now use the selected broker's
  name, and the banner no longer suggests closing holdings: it explains that
  the agent leaves positions it did not open alone.

### Added
- **Support and resistance on the Live Terminal chart.** A new "S/R" toggle
  next to MAs / VWAP / RSI draws up to three support (green) and three
  resistance (red) levels. Levels come from swing highs and lows that sit
  within half an ATR of each other; each line runs from its first touch to
  the latest bar, is labelled with its touch count ("R x4") and is thicker
  when touched four or more times. They are recomputed from the latest
  candles on every chart refresh, so a broken resistance turns into support
  and stale levels drop out. The legend shows the nearest level on each side
  with its distance. Display only: no trading decision uses them.

### Fixed
- **Angel One: candle requests were throttled.** Angel allows about three
  candle requests a second; over that it sends an empty reply, which made
  the screener skip stocks ("Screener failed to evaluate NSE.LT"). Candle
  requests are now spaced 0.4 s apart across all threads and retried up to
  three times with a growing wait. Real errors (bad token, unknown symbol)
  are not retried.

### Fixed
- **Today's P&L counted holdings the agent does not manage.** With a broker
  account that also holds long-term shares (e.g. Zerodha), the Command
  Center's Today's P&L and the Live Terminal's Daily P&L added those
  holdings' daily move, showing a profit before the agent had traded. They
  now count the agent's own trades only. Other holdings get their own line
  on the tile and their own "not counted" list in the breakdown.

### Fixed
- **Dollar sign shown for non-USD brokers.** The Live Terminal's latest price,
  loss cap, pipeline price, order and position prices, and the strategy
  page's price range and loss cap all printed a hard-coded "$". They now use
  the current broker's currency symbol (₹ for NSE, S$ for SGX, HK$, ...).
- The Live Terminal's "Risk Limits / Daily P&L" tile was a fixed "$0.00"; it
  now shows today's P&L, and the pipeline's risk step shows the real daily
  loss budget instead of a fixed "$300".

### Added
- **Currencies on Config & Risk.** Money and price-distance fields (max daily
  loss, max loss per trade, stop / target distance, trailing distances,
  screener price range) now show their currency: "(INR)" when a broker's own
  settings are open, and under Shared settings a line with each running
  broker's effective value and currency ("moomoo: 600 USD · Zerodha: 500
  INR"). A shared number that is used as-is by brokers in different
  currencies is highlighted. Display only - no setting or trading behaviour
  changes.

### Added
- **`start.sh`** - one script to run the agent and the dashboard in the
  background from any folder: `./start.sh` (both), `agent`, `dashboard`,
  `stop`, `restart`, `status`, `logs`, `link`. Finds the active virtualenv or
  `venv/` in the project or its parent folder, writes to `logs/agent.log` and
  `logs/dashboard.log`, refuses to start a second copy, and prints the
  dashboard login link. `DASHBOARD_HOST` / `DASHBOARD_PORT` set the address.
- **Price data from another broker** (`brokers.<name>.data_source`). A broker
  can now read all its prices - candles for patterns and Kronos, the
  screener's snapshots, live prices for stops and the dashboard - from a
  different broker's API, while orders, positions, funds and exits stay with
  the trading broker. Made for Zerodha's free "Personal" API plan, which has
  no market data: set `data_source: angel` under `brokers.zerodha` to use
  Angel One's free NSE data (needs the `ANGEL_*` login in `.env`; Angel does
  not have to be enabled for trading). Also settable on Config & Risk as
  "Price data from". Off unless set; both connections must be healthy, and
  the broker status shows "prices from <source>".
- **Stock score for the screener** (switched off by default). Ranks the
  candidates that pass the price, volume and ATR filters on three readings
  taken from the agent's own timeframe bars:
  - relative strength: return over `rs_lookback` bars against the market's
    benchmark ETF (US.SPY, SG.ES3, NSE.NIFTYBEES, or one you set)
  - relative volume: the last few bars' volume against the usual
  - squeeze: how tight the Bollinger bands are against the symbol's own
    recent history
  `screener.score.mode` is `disabled`, `log` (show the score, keep picking by
  ATR % as before) or `rank` (pick the top scores). Weights, benchmark and an
  optional minimum relative strength are editable on Config & Risk.
  The score only chooses which symbols are scanned; patterns, the indicator
  check, Kronos and the risk rules are unchanged.
- **Stock ranking card** on the Command Center, shown once the agent has run
  the screener with the score in `log` or `rank` mode: each candidate's score,
  readings and whether it is being scanned. New read-only `/api/screener`.

### Fixed
- **Today's P&L counted earlier days' gains.** The Command Center tile added
  each open position's whole profit or loss since entry, so a position bought
  on an earlier day pushed its old gains into "today". Open positions now
  count only today's part: everything since entry if opened today, otherwise
  the broker's own "today's P&L" (moomoo) moved to the live price, or the
  change since the previous close (Tiger, Zerodha, Angel). Where none of those
  is available the tile says how many positions are still counted since entry.

### Added
- **Today's P&L breakdown.** Tap the Today's P&L tile to list the trades closed
  today (time, exit reason, P&L) and each open position's share of today,
  with totals. Explains why the tile can differ from the Positions screen,
  which shows open positions only.
- Broker quote snapshots now include the previous close where the broker
  provides it, and moomoo positions carry today's P&L.

### Added
- **Light theme, command palette and phone layout** (dashboard redesign phase 4).
  - The sun/moon button in the header switches between dark and light themes.
    The choice is saved in the browser and applied before the page paints, so
    there is no flash. The candlestick chart follows the theme.
  - All colours in the stylesheet are now theme variables (68 hard-coded hex
    colours replaced), so every panel, select, toast and badge reads well in
    both themes.
  - **Ctrl+K / Cmd+K** (or `/`) opens a command palette with fuzzy search over
    tabs, symbols you hold or watch, and actions (scan now, auto-refresh,
    theme, positions view, performance range, decision filters, reload).
    Arrow keys move, Enter runs, Esc closes and returns focus.
  - Keys **1–9** jump straight to a tab. Shortcuts are ignored while typing in
    a field, holding a modifier, or with an order dialog open.
  - Phones (up to 640px wide): sticky, swipeable tab bar with 44px touch
    targets; KPI tiles in two columns (one under 400px); panels, settings and
    strategy cards stack; nothing scrolls sideways on any tab.
  - Card shadows, smoother transitions and visible keyboard focus outlines.
  - The toast is announced to screen readers.

### Fixed
- The active tab is now highlighted correctly when switching to Kronos Model
  Lab or Config & Risk from code (palette, shortcuts).

### Added
- **Performance tab** (dashboard redesign phase 3), for 7 days / 30 / 90 /
  1 year / all: net P&L, win rate and streaks, profit factor and payoff,
  expectancy per trade and average R, max drawdown, trades and average
  holding time; an equity curve with a drawdown band and hover readout; a
  daily P&L calendar; the distribution of results in R (P&L / planned risk
  at the stop); results by pattern, symbol and exit reason; win rate by
  Kronos confidence at entry; and the last 100 closed trades with R.
  `GET /api/performance?days=`.
- **Decisions & Audit analytics**: signal funnel with pass rates
  (signals -> indicators -> Kronos -> risk -> orders), outcome per day,
  Kronos confidence histogram (confirmed vs not), top rejection reasons,
  and filter chips (opened / indicators / Kronos / risk / manual / errors)
  on the audit table, which now loads the last 200 decisions.
  `GET /api/decision_stats?days=`; `/api/decisions` rows carry `stage`.

### Added
- **Live Terminal, phase 2**: the Kronos forecast is drawn as a shaded cone
  (predicted highs to lows) fanning out from the last closed candle, with
  the dashed path now joined to it. The agent's own trades are marked on
  the candles - entries (cyan; manual orders amber) and exits with P&L and
  reason - and a held position gets entry, stop / trailing stop and target
  lines that follow the live stream. The price flashes on each tick.
  `GET /api/trade_marks?symbol=` serves the marks.
- **Position cards** (Positions tab, with a Cards / Table switch): live
  price, P&L, R from the original stop, a stop -> entry -> target track
  with the price moving along it, profit locked by the stop, best price,
  time held, and Chart / Close buttons. A trailing stop that moves our way
  makes the card glow and pops a notification.
- **Command Center** (new home tab, dashboard redesign phase 1): today's
  session bar with the entry window and flat-by time, animated KPI tiles
  (today's P&L closed + open, 30-day P&L with sparkline, win rate ring and
  profit factor, trades today vs limit, risk at the stops vs the daily cap,
  account equity and cash split), the agent pipeline for today (watching ->
  bars checked -> patterns -> indicators -> Kronos -> risk -> orders) with
  rejection counts and top reasons, open-position cards showing where price
  sits between stop and target in R, and a live activity feed with toasts
  for entries, exits and errors. Respects reduced-motion settings.
- **Live updates**: `GET /api/stream` (server-sent events) pushes the
  overview and positions as soon as they change; the Positions tab uses it
  too. Polling pauses while the stream is connected and resumes as a
  fallback if it drops. `GET /api/overview` returns the same summary.

### Fixed
- Header, tab bar and sentiment bar no longer push the page sideways on
  phone-width screens.
- Flat-by-close check ignores a non-numeric setting instead of raising.

### Added
- **Day-trader risk rules** (from the Day Trader skill pack), all off by
  default: risk-based position sizing (max loss per trade, max % of
  account, cash buffer), min reward:risk, max trades per day, daily loss
  cap counting open risk at the stops, ATR-based stop and R-multiple
  target (kept through the fill), min stop distance, entry window (first /
  last N minutes, early closes handled), flat-by-close day-trade mode and a
  blocked-symbols list. They act after Kronos approves a signal and never
  block exits. New Settings section, Risk Model "Day-trader rules" card
  with a session timeline, and config cross-checks.
- `/api/risk_state` also returns `trades_today` and `open_risk`.

### Added
- **Risk Model - Live market graph**: switch the trade graph from the
  example path to real candles for any watched or held symbol, with the
  live quote updating every 3 s. For a symbol you hold it shows your actual
  entry, live P&L, the stop / target the agent is really using and how far
  price is from each; otherwise it shows where your settings would place a
  long or short entered at the live price. Levels stay draggable.
- **Risk Model screen** (new tab): an interactive diagram of one trade -
  entry, stop loss, take profit, trailing-stop trigger and trail distance on
  an example price path (long or short), using the same trailing logic as
  the agent. Drag a level or type a value to edit it. Shows risk and reward
  per trade, reward:risk, break-even win rate and how many stop-outs the
  daily cap allows, plus account limits: open-position slots (live), daily
  loss cap with today's P&L, per-symbol cooldown with symbols cooling down
  now, and order size / lot size / shorts. Saves through the Settings API
  (validated, comments kept, backup made) to shared or per-broker settings.
- `GET /api/risk_state`: today's daily P&L, halt flag, open positions and
  cooldowns from the agent's own records (read-only).
- **Audit trail prices**: new "Price at Decision -> Now" column on the
  Decision & Audit Log screen. Shows the entry price for opened orders (or
  the closed-bar price the agent evaluated for rejected signals), the live
  price now, and the % move in the signal's direction ("with" / "against
  signal").

### Fixed
- Risk Model example graph: shaded risk / reward zones were not drawn for
  short trades (negative SVG height).

### Changed
- Live quotes are cached per symbol for 3 s and shared by the Positions
  table and the audit trail, so the two don't make separate broker calls.

## [1.0.0] - 2026-11-07

First version under Git. Everything below was built before the project
moved to GitHub, so it is recorded here as one release instead of
separate commits.

### Core (unchanged by everything below)
- Closed-bar candlestick pattern detection (`patterns.py`) -> indicator gate
  -> offline Kronos foundation-model confirmation (`kronos_agent.py`) ->
  hard risk rules (`risk.py`) -> bracket entry on moomoo OpenD.
- Software trailing stop (`trailing_stop.py`), SQLite audit log, Telegram
  reports, token-protected Flask dashboard.

### Added
- **Indicator gate & skills library** (`src/kronos_indicators`,
  `indicator_gate.py`): EMA stack, SMA, RSI, MACD, ADX, Supertrend,
  Bollinger, Donchian, volume/VWAP confirmation between pattern and Kronos;
  chart overlays for them on the Live Terminal.
- **Dynamic screener** with configurable universe and refresh interval;
  symbols dropped while holding a position stay monitored.
- **Multi-broker framework** (`src/brokers`, `broker_config.py`,
  `multi_broker.py`): one orchestrator thread per broker, shared Kronos
  model, per-broker settings overrides, audit DB, risk state and calendar.
  Adapters: moomoo, Tiger, IG (experimental), Zerodha Kite Connect (GTT
  exits, daily `kite_login.py`), Angel One SmartAPI (TOTP, marketable limits).
- **NSE/BSE market support** with tick-size rounding and holiday calendar.
- **Dashboard**: broker switcher; schema-driven Settings tab that writes
  `config.yaml` while preserving comments (with timestamped backups);
  market clocks and agent phase bar.
- **Market Sentiment Meter** (`sentiment.py`): benchmark trend + breadth
  gauge showing Up trend / Down trend / Sideways / Stable.
- **Full-screen live chart** on the Live Terminal.
- **Live Kronos badge** on the chart, re-run on every new closed bar.
- **Manual override** on the Positions tab: Buy, Sell / Short and per-row
  Close / Cancel, queued to the agent so manual trades get the usual
  bracket, trailing stop, audit trail and Telegram alert.
- Faster positions refresh (about 3 s) while the Positions tab is open.

### Fixed
- Bracket stop/target are anchored to the actual fill price, not the signal
  bar close (a gap-down fill had put a BUY's stop above the entry).
- Positions table showed stale prices and P&L from OpenD's cached position
  data; it now uses live quotes, like the Live Terminal.
- Kronos badge was stale or wrong: it ran only on symbol change, included
  the still-forming bar, used a hard-coded horizon and showed an
  unconfirmed SELL in green.
- Sentiment needle could point bullish while the label said Sideways.
- Chart did not shrink back after leaving full screen until a page refresh.
- Angel / Kite stop prices were rounded the wrong way (now directional).
- Legacy `/api/config` save rejected configs containing a `brokers` section.
