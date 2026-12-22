'use strict';
// Keeps the Study page's current bars moving. Every second the live price is
// applied to the forming bar of each timeframe; every 15 seconds the newest
// stored bars replace what the price built. Only the end of each series is
// recalculated, so a tick costs the same however long the history is.
(() => {
  const QUOTE_MS = 1000, BARS_MS = 15000;
  const TAIL = 2500;     // rows looked at per series: about two weeks of 5-minute bars
  const WARMUP = 30;     // bars needed before a Keltner reading is exact
  const SECONDS = { '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '2h': 7200, '4h': 14400 };
  const live = {};       // tf -> [ts, high, low] the live price has made on the forming bar
  let quote = null, paused = false, stale = false, heatBars = 0;

  const usable = () => study.raw && study.H.length && !document.hidden && !paused;

  // An order anywhere on this computer comes first: drop open reads and wait.
  let resume = null;
  const orders = 'BroadcastChannel' in window ? new BroadcastChannel('orders') : null;
  if (orders) {
    orders.onmessage = (e) => {
      paused = e.data === 'start';
      clearTimeout(resume);
      if (!paused) return;
      reads.abort();
      reads = new AbortController();
      resume = setTimeout(() => { paused = false; }, 120000);   // that tab was closed
    };
  }

  /** Start of the bar of `tf` holding time `at`; 2h and 4h bars start at 1am Eastern. */
  function barStart(tf, at) {
    if (tf !== '2h' && tf !== '4h') return at - (at % SECONDS[tf]);
    const n = SECONDS[tf] / 3600, hour = Math.floor(etMinute(at) / 60);
    return at - (at % 3600) - (((hour - 1) % n + n) % n) * 3600;
  }

  function regularHours(at) {
    const m = etMinute(at), day = new Date((at + etOffset.get(Math.floor(at / DAY)) * 60) * 1000).getUTCDay();
    return m >= RTH_OPEN && m < RTH_CLOSE && day > 0 && day < 6;
  }

  // `changed` maps a timeframe to the start of its earliest changed bar.
  const mark = (changed, tf, ts) => { changed[tf] = Math.min(changed[tf] ?? Infinity, ts); };

  /** Put the price on every forming bar. */
  function applyQuote(changed) {
    if (!quote || quote.symbol !== study.symbol) return;
    const at = Math.floor(quote.timestamp || 0), price = quote.price;
    for (const { tf } of TFS) {
      const rows = study.raw[tf], last = rows && rows[rows.length - 1];
      if (!last || at < last[0]) continue;
      if (SECONDS[tf]) {
        const start = barStart(tf, at);
        if (start > last[0]) {
          // Open a new bar on a real trade only, and never bridge a gap: the
          // next download brings what was missed.
          if (price === last[4] || start - last[0] > 2 * SECONDS[tf]) continue;
          rows.push([start, last[4], Math.max(last[4], price), Math.min(last[4], price), price, 0]);
          live[tf] = [start, rows[rows.length - 1][2], rows[rows.length - 1][3]];
          mark(changed, tf, start);
          continue;
        }
      } else {
        // Day, week and month bars are regular-session prices, moved in place.
        const end = tf === 'D' ? last[0] + DAY : tf === 'W' ? last[0] + 7 * DAY : endOf('M', { ts: last[0] });
        if (at >= end || !regularHours(at)) continue;
      }
      if (last[4] === price && last[2] >= price && last[3] <= price) continue;
      last[2] = Math.max(last[2], price); last[3] = Math.min(last[3], price); last[4] = price;
      live[tf] = [last[0], last[2], last[3]];
      mark(changed, tf, last[0]);
    }
  }

  /** Merge downloaded rows into the stored ones. */
  function merge(series, changed) {
    for (const { tf, size } of TFS) {
      const got = series[size];
      if (!got || !got.length) continue;
      const old = study.raw[tf] || (study.raw[tf] = []);
      // The download can be a minute old: keep the forming bar's live range.
      const last = got[got.length - 1], seen = live[tf], tail = old[old.length - 1];
      const forming = tail && endOf(tf, { ts: tail[0] }) > now();
      if (forming && seen && seen[0] === last[0]) {
        last[2] = Math.max(last[2], seen[1]); last[3] = Math.min(last[3], seen[2]);
      }
      if (forming && seen && tail[0] === seen[0] && tail[0] > last[0]) got.push(tail);
      let k = 0, i = lowerBound(old, got[0][0], (r) => r[0]);
      while (k < got.length && i < old.length && old[i].every((v, j) => j === 5 || v === got[k][j])) { i++; k++; }
      if (k === got.length && i === old.length) continue;
      const first = Math.min(got[k] ? got[k][0] : Infinity, old[i] ? old[i][0] : Infinity);
      old.length = i;
      for (; k < got.length; k++) old.push(got[k]);
      mark(changed, tf, first);
    }
  }

  /** Recalculate the changed end of each series. False when that is too far back. */
  function recalculate(changed) {
    const rth = session === 'rth', from = { ...changed };
    // In regular hours the 2h and 4h bars are rebuilt from the hourly ones.
    if (rth) for (const tf of ['2h', '4h']) { delete from[tf]; if (from['1h']) from[tf] = from['1h']; }
    const tails = {};
    for (const { tf } of TFS) tails[tf] = (study.raw[tf] || []).slice(-TAIL);
    const rows = rth ? rthRows(tails) : tails;
    for (const [tf, ts] of Object.entries(from)) {
      const all = rows[tf], series = study.series[tf];
      if (!all.length) continue;
      const first = Math.max(0, lowerBound(all, ts + 1, (r) => r[0]) - 1);   // the bar holding `ts`
      if (first <= WARMUP && (study.raw[tf].length > TAIL || rth)) return false;
      const begin = Math.max(0, first - WARMUP);
      const fresh = features(tf, all.slice(begin), rth).slice(first - begin);
      series.length = lowerBound(series, fresh[0].ts);
      for (const b of fresh) series.push(b);
    }
    return true;
  }

  /** Redraw after a change, without moving a view that was scrolled back. */
  function refreshPage(changed) {
    if (!Object.keys(changed).length) return;
    const pan = $('pan'), count = base.length;
    const atEnd = !count || +pan.value >= +pan.max, keep = atEnd ? Infinity : clockOf(i1);
    const tail = recalculate(changed);
    if (!tail) buildSeries();
    if (study.H.length !== heatBars) {   // an hour finished: one more sample to count
      heatBars = study.H.length;
      if (window.onStudyData) window.onStudyData();
    }
    if (!tail) base = study.series[BASE[chartTf]];
    if ($('zones').matches(':hover')) {
      if (!stale) pan.dataset.keep = keep;
      stale = true;
      return;
    }
    stale = false;
    if (!tail || base.length !== count) setChart(chartTf, keep);
    else if (atEnd) draw();
    renderSnapshot(pinned);
  }
  // Redrawing under the pointer would blank the crosshair; catch up afterwards.
  window.onStudyLeave = () => {
    if (!stale) return;
    stale = false;
    setChart(chartTf, +$('pan').dataset.keep || Infinity);
  };

  const clock = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit', second: '2-digit' });
  const note = (text) => { $('updated').textContent = `· ${text}`; };

  let asking = false;
  async function pollQuote() {
    if (asking || !usable()) return;
    asking = true;
    try {
      const body = await api('/api/quotes');
      const q = { ...body.reference, ...body.symbols }[study.symbol]?.quote;
      if (!q || !usable()) return;
      const price = q.last > 0 ? q.last : (q.bid > 0 && q.ask > 0 ? (q.bid + q.ask) / 2 : 0);
      if (!(price > 0)) return;
      quote = { symbol: study.symbol, price, timestamp: q.timestamp };
      const changed = {};
      applyQuote(changed);
      refreshPage(changed);
      note(`${price.toFixed(2)} at ${clock.format(new Date(q.timestamp * 1000))} ET`);
    } catch (e) {
      if (e.name !== 'AbortError') note(`live price failed: ${e.message}`);
    } finally {
      asking = false;
    }
  }

  let loading = false, again = null;
  async function pollBars() {
    if (loading || !usable()) return;
    loading = true;
    clearTimeout(again);
    const symbol = study.symbol;
    try {
      // Reach back past the newest minute bar on the page, e.g. after a night asleep.
      const m5 = study.raw['5m'], newest = m5.length ? m5[m5.length - 1][0] : now();
      const days = Math.min(400, Math.max(3, Math.ceil((now() - newest) / DAY) + 2));
      const body = await api(`/api/candles/recent?symbol=${encodeURIComponent(symbol)}&days=${days}`);
      if (symbol !== study.symbol || !study.raw) return;
      const changed = {};
      merge(body.series, changed);
      applyQuote(changed);   // the live price is newer than any download
      refreshPage(changed);
      if (body.refreshing) again = setTimeout(pollBars, 2500);   // newer ones are on the way
    } catch (e) {
      if (e.name !== 'AbortError') note(`update failed: ${e.message}`);
    } finally {
      loading = false;
    }
  }

  window.studyLive = { applyQuote, merge, recalculate, setQuote: (q) => { quote = q; } };   // for tests
  window.onStudyLoaded = () => {
    for (const tf of Object.keys(live)) delete live[tf];
    quote = null; stale = false; heatBars = study.H.length;
    note('');
    pollBars(); pollQuote();
  };
  setInterval(pollQuote, QUOTE_MS);
  setInterval(pollBars, BARS_MS);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { pollBars(); pollQuote(); } });
})();
