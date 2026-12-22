// The Stops panel: an exit and an entry stop-limit for each symbol. Loaded
// after app.js and uses its helpers. The stop price is typed or taken from a
// Keltner line; the limit follows it at a gap. Nothing here moves an order by
// itself: a picked line updates the price shown, and Move sends it.

const STOP_TFS = [
  // label, bar size, days to load, seconds per bar (null: a calendar month)
  ['5m', '5min', 5, 300], ['15m', '15min', 7, 900], ['30m', '30min', 10, 1800],
  ['1h', '1h', 10, 3600], ['2h', '2h', 20, 7200], ['4h', '4h', 40, 14400],
  ['D', '1d', 70, 86400], ['W', '1w', 320, 7 * 86400], ['M', '1mo', 1100, null],
];
const STOP_LINES = [['upper', 'Upper'], ['mid', 'Middle'], ['lower', 'Lower']];
const stopRows = {};

function stopRow(sym, side) {
  const key = `${side}-${sym}`;
  return (stopRows[key] ||= {
    key, sym, side, price: '', typed: false, line: null, sending: false,
    gap: stored(`stop-gap-${key}`, ''), tf: stored(`stop-tf-${key}`, ''),
    band: stored(`stop-band-${key}`, side === 'SELL' ? 'lower' : 'upper'),
  });
}

/** What the accounts hold and which stops are working, for one row. */
function stopFacts(row) {
  const accounts = Object.values(window.__lastStatus?.brokers || {})
    .filter((b) => !b.read_only && !b.fund_only);
  const stops = accounts.flatMap((b) => (b.open_orders || []).filter((o) =>
    o.is_stop && o.side === row.side && o.symbol === row.sym));
  const holding = accounts.filter((b) => qty(b, row.sym) > 0);
  const uncovered = holding.filter((b) => !(b.open_orders || []).some((o) =>
    o.is_stop && o.side === 'SELL' && o.symbol === row.sym));
  const flat = accounts.filter((b) => ![longSymbol, shortSymbol].some((s) => qty(b, s) > 0));
  return { stops, holding, uncovered, flat };
}

function stopLast(sym) {
  const q = liveQuotes[sym] || {};
  return q.last > 0 ? q.last : q.bid || 0;
}

const stopGapCents = (row) => {
  const n = Number(row.gap);
  if (row.gap !== '' && Number.isFinite(n) && n >= 0) return n;
  return Math.round(window.__lastStatus?.config?.max_slippage_ticks?.[row.sym] ?? 10);
};

function stopTerms(row) {
  const stop = Math.round(Number(row.price) * 100) / 100;
  if (!(stop > 0)) return null;
  const gap = stopGapCents(row) / 100;
  const limit = Math.round((row.side === 'SELL' ? stop - gap : stop + gap) * 100) / 100;
  return limit > 0 ? { stop, limit } : null;
}

/** One line on what pressing the button would do. Bad: it would be refused. */
function stopHint(row) {
  const t = stopTerms(row);
  if (!t) return { text: 'Enter a stop price or pick a Keltner line.', bad: true };
  const last = stopLast(row.sym);
  const wrong = last && (row.side === 'SELL' ? t.stop >= last : t.stop <= last);
  if (wrong) {
    return { bad: true, text: `${row.sym} is at ${fmtPrice(last)}. ${
      row.side === 'SELL' ? 'An exit stop must be below' : 'An entry stop must be above'} that.` };
  }
  const away = last ? ` (${fmtPrice(Math.abs(last - t.stop))}, ${
    (Math.abs(last - t.stop) / last * 100).toFixed(2)}% away)` : '';
  return { text: `${row.side === 'SELL' ? 'Sells' : 'Buys'} if ${row.sym} ${
    row.side === 'SELL' ? 'falls' : 'rises'} to ${fmtPrice(t.stop)}${away}, at ${
    fmtPrice(t.limit)} or better.` };
}

function stopStatusText(row, { stops, holding, uncovered }) {
  if (stops.length) {
    const terms = [...new Set(stops.map((o) =>
      `stop ${fmtPrice(o.stop_price)} / limit ${fmtPrice(o.limit_price)}`))].join(', ');
    const shares = stops.reduce((n, o) => n + (o.remaining_quantity || 0), 0);
    const missing = row.side === 'SELL' && uncovered.length
      ? ` — ${uncovered.length} account${uncovered.length === 1 ? '' : 's'} holding ${row.sym} without a stop` : '';
    return `Working: ${terms} · ${fmtNum(shares)} shares in ${stops.length} account${
      stops.length === 1 ? '' : 's'}${missing}`;
  }
  if (row.side === 'BUY') return 'No entry stop working.';
  return holding.length ? 'No exit stop working.' : `Not holding ${row.sym}.`;
}

function buildStops() {
  const option = (v, label, on) => `<option value="${v}" ${on ? 'selected' : ''}>${label}</option>`;
  $('stops').innerHTML = [longSymbol, shortSymbol].flatMap((sym) =>
    ['SELL', 'BUY'].map((side) => {
      const r = stopRow(sym, side);
      return `<div class="stop-row" data-key="${esc(r.key)}">
        <h3>${side === 'SELL' ? 'Exit' : 'Enter'} ${esc(sym)} <span class="muted stop-last"></span></h3>
        <div class="stop-status muted"></div>
        <div class="stop-fields">
          <label>Keltner <select class="stop-tf" aria-label="Keltner timeframe">
            ${option('', 'off', !r.tf)}${STOP_TFS.map(([l]) => option(l, l, l === r.tf)).join('')}</select></label>
          <select class="stop-band" aria-label="Keltner line">
            ${STOP_LINES.map(([v, l]) => option(v, l, v === r.band)).join('')}</select>
          <span class="stop-line muted"></span>
        </div>
        <div class="stop-fields">
          <label>Stop $ <input class="stop-price" type="number" step="0.01" min="0" inputmode="decimal"></label>
          <label>Limit gap ¢ <input class="stop-gap" type="number" step="1" min="0" inputmode="numeric"></label>
        </div>
        <div class="order-hint stop-hint"></div>
        <div class="stop-fields">
          <button class="small stop-place" type="button">Place</button>
          <button class="small stop-move" type="button">Move</button>
          <button class="small danger stop-cancel" type="button">Cancel stop</button>
        </div></div>`;
    })).join('');
}

let stopsBuiltFor = '';
window.renderStops = function renderStops() {
  const pair = `${longSymbol}/${shortSymbol}`;
  if (stopsBuiltFor !== pair) { buildStops(); stopsBuiltFor = pair; }
  for (const el of document.querySelectorAll('.stop-row')) {
    const row = stopRows[el.dataset.key];
    const facts = stopFacts(row);
    // With nothing typed or picked, show the stop that is working.
    if (!row.typed && !row.tf) row.price = facts.stops[0]?.stop_price?.toFixed(2) || '';
    const set = (cls, value) => {
      const input = el.querySelector(cls);
      if (document.activeElement !== input && input.value !== String(value)) input.value = value;
    };
    set('.stop-price', row.price);
    set('.stop-gap', stopGapCents(row));
    const last = stopLast(row.sym);
    el.querySelector('.stop-last').textContent = last ? `now ${fmtPrice(last)}` : '';
    el.querySelector('.stop-status').textContent = stopStatusText(row, facts);
    el.querySelector('.stop-line').textContent = row.tf ? row.line || 'loading…' : '';
    const hint = stopHint(row);
    const hintEl = el.querySelector('.stop-hint');
    hintEl.textContent = hint.text;
    hintEl.classList.toggle('order-hint-bad', !!hint.bad && row.price !== '');
    const off = busy || row.sending;
    const n = facts.stops.length;
    const room = row.side === 'SELL' ? facts.uncovered.length : facts.flat.length > n;
    el.querySelector('.stop-place').disabled = off || !!hint.bad || !room;
    el.querySelector('.stop-move').disabled = off || !!hint.bad || !n;
    el.querySelector('.stop-cancel').disabled = off || !n;
  }
};
window.onStopQuotes = () => window.renderStops();

// --- Keltner lines ------------------------------------------------------------

/** Is this bar over? The line is read from finished bars, so it holds still. */
function stopBarClosed(bar, size, seconds, now) {
  if (seconds && seconds < 86400) return bar[0] + seconds <= now;
  if (size === '1d') return bar[0] + 16 * 3600 <= now;   // stamped midnight Eastern
  if (size === '1w') return bar[0] + 4 * 86400 + 16 * 3600 <= now;   // Friday's close
  const next = new Date((bar[0] + 32 * 86400) * 1000);
  return Date.UTC(next.getUTCFullYear(), next.getUTCMonth(), 1) / 1000 <= now;
}

async function loadStopLine(row, tries = 0) {
  const tf = STOP_TFS.find(([l]) => l === row.tf);
  if (!tf) return;
  const [label, size, days, seconds] = tf;
  const band = row.band;
  const stale = () => row.tf !== label || row.band !== band;
  try {
    const res = await api(`/api/candles?symbol=${encodeURIComponent(row.sym)}&refresh=true`
      + `&bar_size=${size}&days=${days}`);
    if (stale()) return;
    const now = Date.now() / 1000;
    const bars = (res.body?.bars || []).filter((b) => stopBarClosed(b, size, seconds, now));
    const k = keltner(bars).at(-1);
    if (k) {
      const at = new Date(bars.at(-1)[0] * 1000).toLocaleString('en-US', {
        timeZone: ET_ZONE, month: 'short', day: 'numeric',
        ...(seconds && seconds < 86400 ? { hour: 'numeric', minute: '2-digit' } : {}) });
      row.line = `${fmtPrice(k[band])} · last finished bar ${at}`;
      if (!row.typed) row.price = k[band].toFixed(2);
    } else {
      row.line = 'not enough bars';
      if (!row.typed) row.price = '';
    }
    window.renderStops();
    if (res.body?.refreshing && tries < 3) setTimeout(() => {
      if (!stale()) loadStopLine(row, tries + 1);
    }, 2500);
  } catch { /* the next minute retries */ }
}
setInterval(() => {
  if (document.hidden || busy || !TOKEN) return;
  for (const row of Object.values(stopRows)) if (row.tf) loadStopLine(row);
}, 30000);

// --- buttons --------------------------------------------------------------------

async function sendStop(row, moveOnly) {
  const t = stopTerms(row);
  if (!t || row.sending) return;
  const what = `${row.side === 'SELL' ? 'Exit' : 'Enter'} ${row.sym}: stop ${
    fmtPrice(t.stop)}, limit ${fmtPrice(t.limit)}`;
  const body = { symbol: row.sym, side: row.side, stop_price: t.stop,
    limit_price: t.limit, move_only: moveOnly };
  await stopRequest(row, what, async () => {
    let res = await api('/api/stops', { method: 'POST', body: JSON.stringify(body) });
    if (res.status === 409 && res.body.status === 'CONFIRMATION_REQUIRED') {
      const { stops, holding } = stopFacts(row);
      const ok = await askConfirm(`${what}?`, `<p>${row.side === 'SELL'
        ? `Sells every ${esc(row.sym)} share in ${holding.length} account${holding.length === 1 ? '' : 's'}`
        : `Buys ${esc(row.sym)} with the cash in each account holding neither symbol`}
        if the price ${row.side === 'SELL' ? 'falls' : 'rises'} to ${fmtPrice(t.stop)}.</p>
        <p>It fills only at ${fmtPrice(t.limit)} or better, so a fast move past that can leave it
        unfilled. It ends at today's close.</p>${stops.length
          ? '<p class="confirm-warn">Stops already working on this side move to these prices.</p>' : ''}`);
      if (!ok) return null;
      res = await api('/api/stops', { method: 'POST',
        body: JSON.stringify({ ...body, confirm_token: res.body.confirm_token }) });
    }
    if (res.status === 200) row.typed = false;
    return res;
  });
}

async function stopRequest(row, what, send) {
  row.sending = true;
  window.renderStops();
  try {
    const res = await send();
    if (!res) return;
    const b = res.body || {};
    const results = Object.entries(b.results || {});
    const count = (a) => results.filter(([, r]) => r.action === a).length;
    const failed = results.filter(([, r]) => r.action === 'ERROR')
      .map(([name, r]) => `${name}: ${r.message}`);
    const did = ['PLACED', 'MOVED', 'UNCHANGED', 'CANCELLED'].filter(count)
      .map((a) => `${a === 'CANCELLED' ? 'canceled' : a.toLowerCase()} in ${count(a)}`).join(', ');
    if (res.status === 200) toast(`${what} — ${did} account${did.endsWith(' 1') ? '' : 's'}.`);
    else {
      const why = failed.join('; ') || b.detail
        || (b.status === 'NOTHING_TO_DO' ? 'no account to do it in' : res.status);
      toast(`${what} — ${did ? `${did}; ` : ''}FAILED: ${why}`, { error: true, ms: 15000 });
    }
  } catch (err) {
    toast(`${what}: no answer (${err}). Check the working orders before trying again.`,
      { error: true, ms: 15000 });
  } finally {
    row.sending = false;
    window.renderStops();
    refresh();
  }
}

$('stops').addEventListener('input', (e) => {
  const el = e.target.closest('.stop-row');
  if (!el) return;
  const row = stopRows[el.dataset.key];
  if (e.target.matches('.stop-price')) {
    row.price = e.target.value;
    row.typed = row.price !== '';
  } else if (e.target.matches('.stop-gap')) {
    row.gap = e.target.value;
    store(`stop-gap-${row.key}`, row.gap);
  } else if (e.target.matches('.stop-tf, .stop-band')) {
    row.tf = el.querySelector('.stop-tf').value;
    row.band = el.querySelector('.stop-band').value;
    store(`stop-tf-${row.key}`, row.tf);
    store(`stop-band-${row.key}`, row.band);
    row.typed = false;
    row.line = null;
    row.price = '';
    loadStopLine(row);
  }
  window.renderStops();
});
$('stops').addEventListener('click', (e) => {
  const el = e.target.closest('.stop-row');
  if (!el) return;
  const row = stopRows[el.dataset.key];
  if (e.target.matches('.stop-place')) sendStop(row, false);
  else if (e.target.matches('.stop-move')) sendStop(row, true);
  else if (e.target.matches('.stop-cancel')) {
    stopRequest(row, `${row.side === 'SELL' ? 'Exit' : 'Entry'} stop for ${row.sym}`, () =>
      api('/api/stops/cancel', { method: 'POST',
        body: JSON.stringify({ symbol: row.sym, side: row.side }) }));
  }
});

window.renderStops();
for (const row of Object.values(stopRows)) if (row.tf) loadStopLine(row);
