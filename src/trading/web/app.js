'use strict';

// --- token handling ---------------------------------------------------------
// The token may arrive in the URL (convenient for a bookmark) or be typed once
// and kept in localStorage, so this device still has it after the browser closes.

function readToken() {
  const url = new URL(window.location.href);
  const fromUrl = url.searchParams.get('token');
  if (fromUrl) {
    localStorage.setItem('api_token', fromUrl);
    url.searchParams.delete('token');
    window.history.replaceState({}, '', url.toString());
    return fromUrl;
  }
  // A tab opened before the token was kept for good still has it here.
  const old = sessionStorage.getItem('api_token');
  if (old && !localStorage.getItem('api_token')) localStorage.setItem('api_token', old);
  return localStorage.getItem('api_token') || '';
}

let TOKEN = readToken();
let busy = false;
let longSymbol = 'QQQ';
let shortSymbol = 'PSQ';
// Mutual-fund-only (PCRA) accounts trade this pair instead, at the closing NAV.
let fundLongSymbol = 'OTPIX';
let fundShortSymbol = 'SOPIX';
let assetVersion = null;

const $ = (id) => document.getElementById(id);
const fmtMoney = (n) =>
  n === null || n === undefined
    ? '—'
    : n.toLocaleString('en-US', { style: 'currency', currency: 'USD' });
const fmtNum = (n, d = 0) =>
  n === null || n === undefined ? '—' : Number(n).toLocaleString('en-US', {
    minimumFractionDigits: d, maximumFractionDigits: d,
  });
// Ladder prices can be sub-penny (PSQ steps by 0.005), so prices are never
// formatted with the 2-decimal money formatter.
const fmtPrice = (n, tick) => {
  if (n === null || n === undefined) return '—';
  const decimals = tick && tick < 0.01 ? 3 : 2;
  return `$${Number(n).toFixed(decimals)}`;
};
const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// --- orders go first ----------------------------------------------------------
// A browser opens six connections to a server and queues the rest, across all
// tabs. Reads still waiting for an answer could therefore hold an order back,
// so sending one drops them, here and in every other open tab. (What
// the page shows arrives over its own connection and never takes a slot.)
const ORDER_PATHS = ['/api/command', '/api/ladder/order', '/api/cancel-orders',
  '/api/order/cancel', '/api/orders/price', '/api/stops', '/api/stops/cancel'];
const openReads = new Set();
const orderChannel = 'BroadcastChannel' in window ? new BroadcastChannel('orders') : null;
function dropReads() {
  for (const c of openReads) c.abort();
  openReads.clear();
}
if (orderChannel) orderChannel.onmessage = (e) => { if (e.data === 'start') dropReads(); };

const READ_TIMEOUT_MS = 20000;   // a reply that got lost must not wait forever

async function api(path, options = {}) {
  if (!options.method) {
    const reading = new AbortController();
    const timer = setTimeout(() => reading.abort(), READ_TIMEOUT_MS);
    openReads.add(reading);
    try {
      return await request(path, { ...options, signal: reading.signal });
    } finally {
      clearTimeout(timer);
      openReads.delete(reading);
    }
  }
  if (!ORDER_PATHS.includes(path)) return request(path, options);
  dropReads();
  orderChannel?.postMessage('start');
  try {
    return await request(path, options);
  } finally {
    orderChannel?.postMessage('end');
  }
}

async function request(path, options) {
  const res = await fetch(path, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${TOKEN}`,
      ...(options.headers || {}),
    },
  });
  if (res.status === 401) {
    showTokenPrompt();
    throw new Error('Unauthorized');
  }
  const body = await res.json().catch(() => ({}));
  return { status: res.status, body };
}

function showTokenPrompt() { $('token-prompt').classList.remove('hidden'); }

$('token-save').addEventListener('click', () => {
  const value = $('token-input').value.trim();
  if (!value) return;
  TOKEN = value;
  localStorage.setItem('api_token', value);
  $('token-prompt').classList.add('hidden');
  startLive();
});

// --- live reload ------------------------------------------------------------
// The server serves the dashboard assets with no-store and fingerprints them
// in the version feed. When the fingerprint changes -- an edit to app.js, or a
// server restart -- the open page reloads itself instead of silently running
// stale code.

function checkVersion(body) {
  const stamp = `${body.assets}:${body.server_started_at}`;
  if (assetVersion === null) { assetVersion = stamp; return; }
  if (stamp === assetVersion) return;
  console.info('dashboard assets changed; reloading');
  // The page fills in asynchronously, so the browser's own scroll
  // restoration lands at the top. Carry the position across ourselves.
  try { sessionStorage.setItem('reload-scroll', String(window.scrollY)); } catch { /* storage off */ }
  window.location.reload();
}

// --- alerts -----------------------------------------------------------------

function setAlerts(items) {
  $('alerts').innerHTML = items
    .map((a) => `<div class="alert alert-${a.level}">${a.html}</div>`)
    .join('');
  const ackBtn = document.getElementById('ack-btn');
  if (ackBtn) ackBtn.addEventListener('click', acknowledge);
}

/** The outcome of an order: brought into view, since it may be up the page. */
function setResult(alert) {
  setAlerts([alert]);
  $('alerts').scrollIntoView({ block: 'center' });
}

async function acknowledge() {
  // The dashboard's own dialog, not confirm(): a browser that suppresses
  // pop-ups answers confirm() with "Cancel" and the click silently does nothing.
  if (!await askConfirm('Acknowledge the broker mismatch?',
    '<p>This only clears the warning and unblocks trading. It places, retries '
    + 'and cancels nothing.</p><p>Do it after you have checked each account\'s '
    + 'real positions.</p>')) return;
  await api('/api/acknowledge', {
    method: 'POST',
    body: JSON.stringify({ note: 'acknowledged from dashboard' }),
  });
  refresh();
}

// --- rendering --------------------------------------------------------------

function renderBanner(status) {
  const banner = $('mode-banner');
  banner.className = `banner banner-${status.mode}`;
  const label = status.mode === 'live'
    ? '⚠ LIVE TRADING — REAL MONEY'
    : status.mode === 'paper'
      ? 'PAPER TRADING'
      : 'DRY RUN — NO ORDERS ARE SENT';
  $('mode-text').textContent = label;
  const m = status.market || {};
  $('market-text').textContent =
    `${m.open ? 'Market open' : m.session === 'extended' ? 'Extended hours'
      : 'Market closed'} — ${m.reason} · ${m.now_eastern || ''}`;
}

function renderCombined(c) {
  longSymbol = c.long_symbol || 'QQQ';
  shortSymbol = c.short_symbol || 'PSQ';
  // Chart set is server-driven, so adding a reference symbol is a config
  // change rather than a frontend one.
  if (c.chart_symbols?.length) {
    const before = candleSymbols().join(',');
    chartSymbols = c.chart_symbols;
    // Charts load at startup before this list is known; fetch any new ones
    // now rather than at the next 60s refresh.
    if (candleSymbols().join(',') !== before) refreshCandles();
  }
  $('long-sub').textContent = longSymbol;
  $('short-sub').textContent = shortSymbol;

  // One row each for the QQQ/PSQ accounts and the mutual-fund accounts,
  // then the total of both.
  const g = c.groups || {};
  const row = (label, r, total = false) => {
    if (!r) return '';
    // The pair, then anything else the accounts hold.
    const others = Object.entries(r.holdings || {})
      .filter(([sym, n]) => n && sym !== r.long_symbol && sym !== r.short_symbol)
      .map(([sym, n]) => ` · ${fmtNum(n, n % 1 ? 3 : 0)} ${esc(sym)}`).join('');
    const shares = r.long_symbol
      ? `${fmtNum(r.long_shares, r.long_shares % 1 ? 3 : 0)} ${esc(r.long_symbol)} · ${fmtNum(r.short_shares, r.short_shares % 1 ? 3 : 0)} ${esc(r.short_symbol)}${others}`
      : '';
    return `<tr class="${total ? 'summary-total' : ''}">
      <th>${label}</th>
      <td data-label="Exposure">${r.exposure ? `<span class="pill pill-${r.exposure}">${r.exposure}</span>` : ''}</td>
      <td data-label="Shares" class="num">${shares}</td>
      <td data-label="Cash available" class="num">${fmtMoney(r.cash_available)}</td>
      <td data-label="Positions value" class="num">${fmtMoney(r.positions_market_value)}</td>
      <td data-label="Account value" class="num">${fmtMoney(r.account_value)}</td>
      <td data-label="Open orders" class="num">${fmtNum(r.open_orders)}</td>
      <td data-label="Accounts up" class="num">${r.connected} / ${r.accounts}</td></tr>`;
  };
  $('combined').innerHTML = `<table class="summary-table">
    <thead><tr><th></th><th>Exposure</th><th class="num">Shares</th>
      <th class="num">Cash available</th><th class="num">Positions value</th>
      <th class="num">Account value</th><th class="num">Open orders</th>
      <th class="num">Accounts up</th></tr></thead>
    <tbody>${row(`${esc(longSymbol)} / ${esc(shortSymbol)} accounts`, g.etf)}
      ${g.funds?.accounts ? row('Mutual-fund accounts', g.funds) : ''}
      ${row('Combined', g.all, true)}</tbody></table>`;
}

function renderBrokers(status) {
  const lastFills = status.last_fills || {};
  const symbols = [longSymbol, shortSymbol];

  $('brokers').innerHTML = Object.entries(status.brokers)
    .map(([name, b]) => {
      // Only what is wrong right now stays on the card. A failed command is
      // a past event and is announced once, as a toast (toastCommandErrors).
      const errorHtml = (b.error
        ? `<div class="alert alert-error" style="margin-top:10px">${esc(b.error)}</div>`
        : '')
        + (b.stale_since
          ? `<div class="alert alert-warn" style="margin-top:10px">${esc(b.broker_type === 'schwab' ? 'Schwab' : b.broker_type || 'Broker')}
             is slow to answer. Showing what it reported at
             ${new Date(b.stale_since * 1000).toLocaleTimeString()}; still updating.</div>`
          : '');
      const acct = b.account
        ? `${esc(b.account.display_id)}${b.account.is_paper ? ' <span class="pill pill-ok">PAPER</span>' : ''}`
        : '<span class="muted">none</span>';
      const roBadge = (b.read_only ? '<span class="badge-ro">READ-ONLY</span>' : '')
        + (b.fund_only ? '<span class="badge-fund">FUNDS</span>' : '');
      const fundRow = b.read_only ? '' : `<div class="kv"><span>Mutual funds only</span><span>
        <label class="fund-toggle"><input type="checkbox" class="fund-only-toggle"
          data-broker="${esc(name)}" ${b.fund_only ? 'checked' : ''}>
          ${b.fund_only ? `FUND buttons (${esc(fundLongSymbol)} / ${esc(fundShortSymbol)})`
            : `${esc(longSymbol)} / ${esc(shortSymbol)} buttons`}</label></span></div>`;
      const up = b.health ? b.health.tradable : (b.connected && !b.error);

      // Position is whatever the broker reports and nothing else. Last shares
      // is history -- what most recently filled -- and is shown beside it so
      // the two are never confused for one another.
      const fills = lastFills[name] || {};
      // The traded pair always, then every other symbol the broker reports.
      const unrecognized = b.unrecognized_funds || [];
      const pair = b.fund_only ? [fundLongSymbol, fundShortSymbol] : symbols;
      const shown = [...new Set([...pair, ...(b.positions || []).map((p) => p.symbol)])];
      const positionRows = shown.map((sym) => {
        const held = qty(b, sym);
        const last = fills[sym];
        const tick = window.__lastLadder?.symbols?.[sym]?.tick;
        // Say when, and whether it was a sale: "950 @ $26.21" alone reads
        // like a current figure when it may be weeks old.
        const when = last?.at
          ? new Date(last.at * 1000).toLocaleDateString('en-US',
              { month: 'short', day: 'numeric', timeZone: 'America/New_York' })
          : '';
        const lastCell = last
          ? `${last.side === 'SELL' ? 'sold ' : ''}${fmtNum(last.shares)}
             <span class="muted">@ ${fmtPrice(last.price, tick)}${
               when ? ` · ${when}` : ''}</span>`
          : '<span class="muted">—</span>';
        return `<tr>
          <td>${esc(sym)}${unrecognized.includes(sym)
            ? ' <span class="pill pill-warn" title="Not set up as a long or short fund">unrecognized</span>' : ''}</td>
          <td class="num">${fmtNum(held, held % 1 ? 3 : 0)}</td>
          <td class="num">${lastCell}</td>
        </tr>`;
      }).join('');

      const orders = (b.open_orders || []).filter((o) => o.state !== 'FILLED');
      const orderRows = orders.length
        ? orders.map((o) => {
            const tick = window.__lastLadder?.symbols?.[o.symbol]?.tick;
            const filled = o.filled_quantity || 0;
            const dollars = o.quantity_type === 'DOLLARS';
            const fund = o.order_type === 'MARKET' && o.quantity_type !== 'SHARES';
            const q = dollars ? fmtMoney(o.quantity)
              : o.quantity_type === 'ALL_SHARES' ? `all ${fmtNum(o.quantity)}`
              : filled > 0
              ? `${fmtNum(filled)} / ${fmtNum(o.quantity)}`
              : fmtNum(o.quantity);
            return `<tr>
              <td><span class="pill pill-${o.side === 'BUY' ? 'LONG' : 'SHORT'}">${esc(o.side)}</span></td>
              <td>${esc(o.symbol)}</td>
              <td class="num">${q}</td>
              <td class="num">${fund ? 'NAV' : (o.is_stop ? `stop ${fmtPrice(o.stop_price)} → ` : '') + fmtPrice(o.limit_price, tick)}</td>
              <td>${esc(o.state)}</td>
              <td class="order-actions">${b.read_only || b.fund_only || fund ? '' : `${o.is_stop ? '' : `
                <button class="small order-act" data-act="price" data-broker="${esc(name)}"
                  data-id="${esc(o.order_id)}" data-sym="${esc(o.symbol)}" data-side="${esc(o.side)}"
                  data-qty="${o.quantity - filled}" data-limit="${o.limit_price}">Change</button>`}
                <button class="small danger order-act" data-act="cancel" data-broker="${esc(name)}"
                  data-id="${esc(o.order_id)}" data-sym="${esc(o.symbol)}" data-side="${esc(o.side)}"
                  data-qty="${o.quantity - filled}" data-limit="${o.limit_price}">Cancel</button>`}</td>
            </tr>`;
          }).join('')
        : `<tr><td colspan="6" class="muted">no working orders</td></tr>`;

      return `<div class="panel">
        <div class="broker-head">
          <span class="broker-name">
            <span class="dot ${up ? 'dot-on' : 'dot-off'}"></span>${esc(name)}${roBadge}
          </span>
          <span class="pill pill-${b.exposure}">${b.exposure}</span>
        </div>
        <div class="kv"><span>Connection</span><span>${b.connected && !b.error ? 'connected' : 'disconnected'}</span></div>
        ${tradingRow(b.health)}
        <div class="kv"><span>Account</span><span>${acct}</span></div>
        ${fundRow}
        <div class="kv"><span>Cash available</span><span>${fmtMoney(b.balances?.cash_available)}</span></div>
        <div class="kv"><span>Buying power</span><span>${fmtMoney(b.balances?.buying_power)}</span></div>

        <h3 class="sub-head">Positions</h3>
        <table class="sub-table">
          <thead><tr><th>Symbol</th><th class="num">Held</th><th class="num">Last filled</th></tr></thead>
          <tbody>${positionRows}</tbody>
        </table>

        <h3 class="sub-head">
          Working orders
          <span class="pill ${orders.length ? 'pill-warn' : 'pill-UNKNOWN'}">${orders.length}</span>
        </h3>
        <table class="sub-table">
          <thead><tr><th>Side</th><th>Symbol</th><th class="num">Qty</th>
            <th class="num">Limit</th><th>State</th><th></th></tr></thead>
          <tbody>${orderRows}</tbody>
        </table>
        <p class="sub-note">
          A working order is not a position. Nothing is held until the broker
          reports the fill.
        </p>
        ${errorHtml}
      </div>`;
    })
    .join('');
}

/** The "Trading available" light: the last real check, and when it ran. */
function tradingRow(h) {
  if (!h) return '<div class="kv"><span>Trading</span><span class="muted">not checked yet</span></div>';
  const at = new Date(h.checked_at * 1000).toLocaleTimeString('en-US',
    { hour: 'numeric', minute: '2-digit', second: '2-digit' });
  const label = {
    ok: 'available', link_down: 'IBKR link down', unresponsive: 'unresponsive',
    login_required: 'log in required', down: 'unavailable',
  }[h.state] || h.state;
  const pill = `<span class="pill ${h.tradable ? 'pill-ok' : 'pill-bad'}">${esc(label)}</span>`;
  const msg = h.tradable ? ''
    : `<div class="trading-msg">${esc(h.message)}</div>`;
  return `<div class="kv"><span>Trading</span><span>${pill}
    <span class="muted">checked ${esc(at)}</span></span></div>${msg}`;
}

// Buy buttons are shared by every account. A red account is skipped by the
// server; the buttons only go grey when no account at all can trade.
// GO FLAT and Cancel are never blocked.
let noAccountTradable = false;
const BUY_BUTTONS = ['btn-long', 'btn-short'];

function redAccounts(status) {
  const accts = Object.entries(status.brokers || {}).filter(([, b]) => !b.read_only);
  const red = accts.filter(([, b]) => b.health && !b.health.tradable);
  // GO LONG / GO SHORT go only to the QQQ/PSQ accounts.
  const etf = accts.filter(([, b]) => !b.fund_only);
  noAccountTradable = etf.length > 0
    && etf.every(([, b]) => b.health && !b.health.tradable);
  return red;
}

/** The FUND buttons: shown while any account is marked mutual-fund only. */
function renderFundPanel(status) {
  const c = status.config || {};
  fundLongSymbol = c.fund_long_symbol || fundLongSymbol;
  fundShortSymbol = c.fund_short_symbol || fundShortSymbol;
  $('fund-long-sub').textContent = fundLongSymbol;
  $('fund-short-sub').textContent = fundShortSymbol;
  const names = fundAccountNames(status);
  $('fund-panel').classList.toggle('hidden', !names.length);
  $('fund-accounts').textContent = names.join(' · ');
  $('fund-note').textContent = "Schwab's API can't place mutual fund orders, so these "
    + 'buttons place nothing: they show the orders to enter on schwab.com, worked out from '
    + `each account now. Enter them before ${c.fund_order_cutoff || '16:00'} ET; they fill `
    + 'at the closing NAV.';
}

const fundAccountNames = (status) => Object.entries(status?.brokers || {})
  .filter(([, b]) => b.fund_only && !b.read_only).map(([n]) => n);

function applyTradingBlock() {
  const why = noAccountTradable
    ? 'No account can trade right now; see the Trading light on each account. GO FLAT and Cancel still work.'
    : '';
  for (const id of BUY_BUTTONS) {
    $(id).disabled = busy || noAccountTradable;
    $(id).title = why;
  }
  if (!noAccountTradable) return;
  for (const btn of document.querySelectorAll('.rung, .buy-btn, .buy-now-btn')) {
    btn.disabled = true;
    btn.title = why;
  }
}

function qty(broker, symbol) {
  const p = (broker.positions || []).find((x) => x.symbol === symbol);
  return p ? p.quantity : 0;
}

function renderHoldings(data) {
  const rows = [];
  for (const [name, b] of Object.entries(data.brokers || {})) {
    if (b.error) {
      rows.push(`<tr><td>${esc(name)}</td><td colspan="4" class="muted">${esc(b.error)}</td></tr>`);
      continue;
    }
    if (!b.positions?.length) {
      rows.push(`<tr><td>${esc(name)}</td><td class="muted">no positions</td><td>—</td><td>—</td><td>—</td></tr>`);
    }
    for (const p of b.positions || []) {
      rows.push(`<tr>
        <td>${esc(name)}</td>
        <td>${esc(p.symbol)}</td>
        <td>${fmtNum(p.quantity, p.quantity % 1 ? 3 : 0)}</td>
        <td>${fmtMoney(p.average_price)}</td>
        <td>${fmtMoney(p.market_value)}</td>
      </tr>`);
    }
    rows.push(`<tr><td>${esc(name)}</td><td class="muted">CASH</td><td>—</td><td>—</td>
      <td>${fmtMoney(b.balances?.cash_available)}</td></tr>`);
  }
  $('holdings').innerHTML = `<table>
    <thead><tr><th>Broker</th><th>Symbol</th><th>Qty</th><th>Avg price</th><th>Value</th></tr></thead>
    <tbody>${rows.join('')}</tbody></table>`;
}

const MAX_EVENTS_SHOWN = 25;

function renderEvents(events) {
  $('events').innerHTML = events
    .slice()
    .reverse()
    .slice(0, MAX_EVENTS_SHOWN)
    .map((e) => {
      const time = new Date(e.ts * 1000).toLocaleTimeString();
      const detail = summarise(e);
      return `<div class="event">
        <span class="event-ts">${time}</span>
        <span class="event-name">${esc(e.broker ? e.broker + '·' : '')}${esc(e.event)}</span>
        <span class="event-detail">${esc(detail)}</span>
      </div>`;
    })
    .join('') || '<div class="muted">no events yet</div>';
}

function summarise(e) {
  const d = e.data || {};
  if (d.quote) return `${d.symbol} bid ${d.quote.bid} ask ${d.quote.ask} (${d.quote.spread_bps} bps)`;
  if (d.order) return `${d.order.side} ${d.order.quantity} ${d.order.symbol} @ ${d.order.limit_price} → ${d.order.state}`;
  if (d.fill) return `${d.fill.side} ${d.fill.filled_quantity}/${d.fill.requested_quantity} ${d.fill.symbol} @ ${d.fill.average_price}`;
  if (d.sizing) return `${d.symbol}: ${d.sizing.quantity} shares, est ${d.sizing.estimated_cost}`;
  if (d.status) return `status ${d.status}`;
  if (d.message) return d.message;
  if (d.reason) return d.reason;
  if (d.summary) return d.summary;
  if (d.exposure) return `exposure ${d.exposure} (${d.label || ''})`;
  return JSON.stringify(d).slice(0, 200);
}

// --- ladder -----------------------------------------------------------------

function renderLadder(ladder) {
  if (!ladder.enabled) {
    $('ladder').innerHTML =
      '<div class="muted">Ladder disabled (LADDER_ENABLED=false).</div>';
    $('ladder-note').textContent = '';
    return;
  }

  const accounts = ladder.accounts || {};
  // Which price each account already has working, so a rung can show that
  // clicking it re-prices rather than adds.
  const workingBySymbol = {};
  for (const [name, acct] of Object.entries(accounts)) {
    for (const o of acct.open_orders || []) {
      if (o.side !== 'BUY' || o.is_stop) continue;
      (workingBySymbol[o.symbol] ||= []).push({ account: name, price: o.limit_price });
    }
  }

  const cards = Object.values(ladder.symbols || {}).map((entry) => {
    const sym = entry.symbol;
    const q = entry.quote || {};
    const tick = entry.tick;
    const working = workingBySymbol[sym] || [];

    if (entry.error && !(entry.rungs || []).length) {
      return `<div class="panel ladder-card">
        <div class="broker-head"><span class="broker-name">${esc(sym)}</span></div>
        <div class="alert alert-warn">${esc(entry.error)}</div>
      </div>`;
    }

    // Session structure: not just where the extremes are, but when, and what
    // price has done since each one.
    const ss = entry.session || {};
    const hhmm = (ts) => ts
      ? new Date(ts * 1000).toLocaleTimeString('en-US',
          { hour: 'numeric', minute: '2-digit', timeZone: 'America/New_York' })
        + ' ET'
      : '—';
    const level = (label, value, at, extra = '') =>
      `<div class="kv session-kv">
        <span>${label}</span>
        <span class="num">${fmtPrice(value || null, tick)}
          <span class="muted session-at">${at ? `at ${esc(hhmm(at))}` : ''}</span>
          ${extra}</span>
      </div>`;

    // Which extreme is the live one: after a low, the run-up is what matters.
    const upLeg = ss.low_came_first === true;
    const sessionHtml = ss.complete
      ? `${level('High of day', ss.day_high, ss.day_high_at)}
         ${level('Low of day', ss.day_low, ss.day_low_at)}
         ${level('High since low', ss.high_since_low, ss.high_since_low_at,
             upLeg ? '<span class="pill pill-anchor">LEG</span>' : '')}
         ${level('Low since high', ss.low_since_high, ss.low_since_high_at,
             upLeg === false ? '<span class="pill pill-anchor">LEG</span>' : '')}
         <div class="sub-note">
           From ${ss.bars_used} bar(s) this session; times are exact to
           ${ss.resolution_seconds >= 3600
             ? `the ${ss.resolution_seconds / 3600}h`
             : `${ss.resolution_seconds / 60} min`}.
           ${ss.note ? esc(ss.note) : ''}
         </div>`
      : `<div class="alert alert-warn">${esc(ss.note || 'no session data yet')}</div>`;

    const workingNote = working.length
      ? `<div class="alert alert-warn ladder-working">
           Working: ${working.map((w) =>
             `${esc(w.account)} @ ${fmtPrice(w.price, tick)}`).join(', ')}
           — clicking a price re-prices ${working.length > 1 ? 'these orders' : 'this order'}.
         </div>`
      : '';

    // Typed-in price: defaults to the bid, survives the 10s redraw.
    const ask = q.ask || 0;
    const draft = priceDrafts[sym];
    const startPrice = draft ?? (q.bid || q.last
      ? snapToTick(q.bid || q.last, tick).toFixed(priceDecimals(tick)) : '');
    const entryHtml = `<div class="order-entry">
        <div class="order-row">
          <button class="small step-btn" data-symbol="${esc(sym)}" data-dir="-1"
            title="Down one tick">−</button>
          <input class="price-input" data-symbol="${esc(sym)}" data-tick="${tick}"
            inputmode="decimal" autocomplete="off" value="${esc(startPrice)}">
          <button class="small step-btn" data-symbol="${esc(sym)}" data-dir="1"
            title="Up one tick">+</button>
          <button class="small buy-btn" data-symbol="${esc(sym)}">Buy</button>
          <button class="small reset-btn" data-symbol="${esc(sym)}"
            title="Reset to the bid">Bid</button>
        </div>
        <div class="order-hint" id="hint-${esc(sym)}"></div>
        <button class="small buy-now-btn" data-symbol="${esc(sym)}"
          data-price="${ask}" data-tick="${tick}" ${ask ? '' : 'disabled'}>
          Buy now @ ask ${fmtPrice(ask || null, tick)}</button>
      </div>`;

    // Only prices that wait are listed; anything at or above the ask is the
    // same action as "Buy now", so it is not repeated as a rung.
    const allRungs = entry.rungs || [];
    const restingRungs = allRungs.filter((r) => !r.marketable);
    const hiddenCount = allRungs.length - restingRungs.length;

    const rows = restingRungs.map((r) => {
      const isWorking = working.some(
        (w) => Math.abs(w.price - r.price) < (tick || 0.01) / 2);
      const badges = [
        r.offset_steps === 0
          ? `<span class="pill pill-anchor">${esc(r.anchor)}</span>` : '',
        r.marketable ? '<span class="pill pill-warn">FILLS NOW</span>' : '',
        isWorking ? '<span class="pill pill-ok">WORKING</span>' : '',
      ].filter(Boolean).join(' ');
      const cls = ['rung', r.marketable ? 'rung-marketable' : '',
        isWorking ? 'rung-working' : ''].filter(Boolean).join(' ');
      return `<button class="${cls}"
          data-symbol="${esc(sym)}" data-price="${r.price}" data-tick="${tick}">
        <span class="rung-price">${fmtPrice(r.price, tick)}</span>
        <span class="rung-label">${esc(r.label)}</span>
        <span class="rung-badges">${badges}</span>
      </button>`;
    }).join('');

    return `<div class="panel ladder-card">
      <div class="broker-head">
        <span class="broker-name">${esc(sym)}</span>
        <span class="muted">step ${fmtPrice(entry.step, tick)}</span>
      </div>
      ${sessionHtml}
      <div class="kv"><span>Last</span>
        <span class="num">${fmtPrice(q.last, tick)}</span></div>
      <div class="kv"><span>Bid / Ask</span>
        <span class="num">${fmtPrice(q.bid, tick)} / ${fmtPrice(q.ask, tick)}</span></div>
      ${entryHtml}
      ${workingNote}
      <div class="rungs">${rows || '<div class="muted">no resting rungs</div>'}</div>
      ${hiddenCount ? `<div class="sub-note">${hiddenCount} rung(s) at or above
        the ask hidden — they would fill now; use Buy now instead.</div>` : ''}
    </div>`;
  }).join('');

  // Redrawing replaces the input; put the cursor back if it was in one.
  const focused = document.activeElement;
  const focusSym = focused?.classList?.contains('price-input')
    ? focused.dataset.symbol : null;
  const caret = focusSym ? focused.selectionStart : null;

  $('ladder').innerHTML = cards || '<div class="muted">no symbols</div>';
  $('ladder-note').textContent = `${ladder.levels} level(s) each side of high and low`;

  for (const btn of document.querySelectorAll('.rung, .buy-now-btn')) {
    btn.addEventListener('click', (e) => {
      const el = e.currentTarget;
      sendLadderOrder(el.dataset.symbol, Number(el.dataset.price),
        Number(el.dataset.tick));
    });
  }
  for (const input of document.querySelectorAll('.price-input')) {
    const sym = input.dataset.symbol;
    updateOrderHint(sym);
    input.addEventListener('input', () => {
      priceDrafts[sym] = input.value;
      updateOrderHint(sym);
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') buyTypedPrice(sym);
      else if (e.key === 'ArrowUp') { e.preventDefault(); stepPrice(sym, 1); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); stepPrice(sym, -1); }
    });
    if (sym === focusSym) {
      input.focus({ preventScroll: true });
      if (caret !== null) input.setSelectionRange(caret, caret);
    }
  }
  for (const btn of document.querySelectorAll('.step-btn')) {
    btn.addEventListener('click', (e) => {
      const el = e.currentTarget;
      stepPrice(el.dataset.symbol, Number(el.dataset.dir));
    });
  }
  for (const btn of document.querySelectorAll('.buy-btn')) {
    btn.addEventListener('click', (e) => buyTypedPrice(e.currentTarget.dataset.symbol));
  }
  for (const btn of document.querySelectorAll('.reset-btn')) {
    btn.addEventListener('click', (e) => {
      delete priceDrafts[e.currentTarget.dataset.symbol];
      renderLadder(window.__lastLadder);
    });
  }
}

// --- typed-in price ---------------------------------------------------------

/** What the user has typed per symbol; absent means "use the bid". */
const priceDrafts = {};

const priceDecimals = (tick) => (tick && tick < 0.01 ? 3 : 2);

function snapToTick(price, tick) {
  const t = tick > 0 ? tick : 0.01;
  return Math.round(price / t) * t;
}

function priceInput(sym) {
  return document.querySelector(`.price-input[data-symbol="${CSS.escape(sym)}"]`);
}

function stepPrice(sym, dir) {
  const input = priceInput(sym);
  if (!input) return;
  const tick = Number(input.dataset.tick) || 0.01;
  const current = Number(input.value);
  const base = Number.isFinite(current) && current > 0
    ? current : (window.__lastLadder?.symbols?.[sym]?.quote?.bid || 0);
  if (!base) return;
  const next = snapToTick(base + dir * tick, tick);
  if (next <= 0) return;
  input.value = next.toFixed(priceDecimals(tick));
  priceDrafts[sym] = input.value;
  updateOrderHint(sym);
}

/** Say what the typed price will do before anything is clicked. */
function updateOrderHint(sym) {
  const hint = $(`hint-${sym}`);
  const input = priceInput(sym);
  if (!hint || !input) return;
  const tick = Number(input.dataset.tick) || 0.01;
  const price = Number(input.value);
  const q = window.__lastLadder?.symbols?.[sym]?.quote || {};
  hint.className = 'order-hint';
  if (!input.value.trim() || !Number.isFinite(price) || price <= 0) {
    hint.textContent = 'Enter a price.';
    hint.classList.add('order-hint-bad');
  } else if (q.ask && price >= q.ask) {
    hint.textContent = `Fills now at the market — ask is ${fmtPrice(q.ask, tick)}.`;
    hint.classList.add('order-hint-warn');
  } else {
    const ref = q.last || q.bid;
    const pct = ref ? ` (${(((price - ref) / ref) * 100).toFixed(2)}% from last)` : '';
    hint.textContent = `Rests until the price comes down to ${fmtPrice(price, tick)}${pct}.`;
  }
}

function buyTypedPrice(sym) {
  const input = priceInput(sym);
  if (!input) return;
  const tick = Number(input.dataset.tick) || 0.01;
  const typed = Number(input.value);
  if (!Number.isFinite(typed) || typed <= 0) {
    updateOrderHint(sym);
    input.focus();
    return;
  }
  // Brokers reject off-grid prices; snap and show the snapped value.
  const price = Number(snapToTick(typed, tick).toFixed(6));
  input.value = price.toFixed(priceDecimals(tick));
  priceDrafts[sym] = input.value;
  sendLadderOrder(sym, price, tick);
}

async function sendLadderOrder(symbol, price, tick) {
  if (busy) return;
  const requestId = `LADDER-${symbol}-${price}-${Date.now()}-${
    Math.random().toString(36).slice(2, 8)}`;
  setBusy(true);
  try {
    const body = { symbol, limit_price: price, request_id: requestId };
    let res = await api('/api/ladder/order', {
      method: 'POST', body: JSON.stringify(body),
    });

    if (res.status === 409 && res.body.status === 'CONFIRMATION_REQUIRED') {
      const ok = await askConfirm(
        `Buy ${symbol} at ${fmtPrice(price, tick)}`,
        ladderConfirmBody(symbol, price, tick, res.body),
      );
      if (!ok) { setBusy(false); return; }
      res = await api('/api/ladder/order', {
        method: 'POST',
        body: JSON.stringify({ ...body, confirm_token: res.body.confirm_token }),
      });
    }
    reportLadderResult(symbol, price, tick, res);
  } catch (err) {
    setAlerts([{ level: 'error', html: esc(String(err)) }]);
  } finally {
    setBusy(false);
    refresh();
  }
}

/** Say plainly what the click will do before it is confirmed. */
function ladderConfirmBody(symbol, price, tick, body) {
  const lines = [`<p>${esc(body.detail || '')}</p>`];
  const working = window.__lastLadder?.accounts || {};
  const existing = [];
  for (const [name, acct] of Object.entries(working)) {
    for (const o of acct.open_orders || []) {
      if (o.symbol === symbol && o.side === 'BUY' && !o.is_stop) {
        existing.push(`${esc(name)}: ${fmtNum(o.remaining_quantity ?? o.quantity)}
          @ ${fmtPrice(o.limit_price, tick)}`);
      }
    }
  }
  if (existing.length) {
    lines.push(`<p class="confirm-warn"><strong>This re-prices a working order.</strong>
      No new order is added.<br>${existing.join('<br>')}
      <br>→ ${fmtPrice(price, tick)}</p>`);
  } else {
    lines.push(`<p><strong>This places a new order</strong> sized against the
      whole account at ${fmtPrice(price, tick)}.</p>`);
  }

  const entry = window.__lastLadder?.symbols?.[symbol];
  const ask = entry?.quote?.ask;
  if (ask && price >= ask) {
    lines.push(`<p class="confirm-warn"><strong>This fills immediately.</strong>
      ${esc(symbol)} is offered at ${fmtPrice(ask, tick)}, so a buy limit at
      ${fmtPrice(price, tick)} crosses the spread and executes now at the
      market — it will not wait at this price.</p>`);
  }
  lines.push('<p class="muted">A filled order becomes a position only when the '
    + 'broker reports it. The dashboard will not show a position until then.</p>');
  return lines.join('');
}

function reportLadderResult(symbol, price, tick, res) {
  const b = res.body || {};
  if (b.status === 'OK' || b.status === 'PARTIAL') {
    const lines = (b.results || []).map((r) => {
      if (!r.ok) {
        return `${esc(r.broker)}: FAILED — ${(r.errors || []).map(esc).join('; ')}`;
      }
      const verb = { PLACED: 'placed', MODIFIED: 're-priced', RESIZED: 're-priced (resized)',
        UNCHANGED: 'already at this price' }[r.action] || r.action;
      const warn = (r.warnings || []).length
        ? `<br><span class="muted">${r.warnings.map(esc).join('<br>')}</span>` : '';
      return `${esc(r.broker)}: ${verb} ${fmtNum(r.quantity)} ${esc(symbol)}
        @ ${fmtPrice(r.limit_price, tick)}${warn}`;
    }).join('<br>');
    setResult({
      level: b.status === 'OK' ? 'ok' : 'error',
      html: `<strong>${esc(symbol)} @ ${fmtPrice(price, tick)}
        ${b.status === 'OK' ? 'done' : 'PARTIAL — accounts differ'}.</strong>
        <br>${lines}`,
    });
    return;
  }
  const detail = b.detail
    || (b.results || []).flatMap((r) => r.errors || []).map(esc).join('<br>')
    || JSON.stringify(b).slice(0, 400);
  setResult({
    level: 'error',
    html: `<strong>${esc(symbol)} @ ${fmtPrice(price, tick)} — ${
      esc(b.status || res.status)}</strong><br>${detail}`,
  });
}

// --- candles ----------------------------------------------------------------
// Hourly OHLC including extended hours. The server keeps 90 days cached and
// only re-fetches the recent edge, so changing range here is free -- it is a
// slice of data already in the browser, not a new request.

// Which US session a bar belongs to. Done in Eastern regardless of where the
// browser is, because 09:30-16:00 is defined in Eastern, not locally.
const ET_PARTS = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hour12: false,
});

function etMinutes(ts) {
  const parts = ET_PARTS.formatToParts(new Date(ts * 1000));
  const h = Number(parts.find((p) => p.type === 'hour').value);
  const m = Number(parts.find((p) => p.type === 'minute').value);
  return h * 60 + m;
}

const REGULAR_OPEN_MIN = 9 * 60 + 30;
const REGULAR_CLOSE_MIN = 16 * 60;
const isRegularSession = (ts) => {
  const m = etMinutes(ts);
  const day = new Date(ts * 1000).getUTCDay();   // same day in UTC at these hours
  return m >= REGULAR_OPEN_MIN && m < REGULAR_CLOSE_MIN && day > 0 && day < 6;
};

/** 4am-8pm Eastern on a weekday: the hours a stock's Keltner lines come from. */
const isDaySession = (ts) => {
  const m = etMinutes(ts);
  const day = new Date(ts * 1000).toLocaleString('en-US', { timeZone: 'America/New_York', weekday: 'short' });
  return m >= 4 * 60 && m < 20 * 60 && day !== 'Sat' && day !== 'Sun';
};

const RANGES = [
  { label: '1D', days: 1 },
  { label: '5D', days: 5 },
  { label: '1M', days: 30 },
  { label: '3M', days: 90 },
  { label: '6M', days: 182 },
  { label: '1Y', days: 365 },
  { label: '2Y', days: 730 },
  { label: '5Y', days: 1826 },
  { label: 'MAX', days: 20000 },
];
const INTERVALS = [
  { label: '1H', value: '1h' }, { label: '4H', value: '4h' },
  { label: 'D', value: '1d' }, { label: 'W', value: '1w' }, { label: 'M', value: '1mo' },
];
const ET_ZONE = 'America/New_York';
//: Whole-day bars: regular session only, stamped midnight Eastern.
const DAY_BARS = new Set(['1d', '1w', '1mo']);
const isDayBars = () => DAY_BARS.has(barSize);
//: Most candles drawn at once: every NDX trading day since 1985 fits.
const MAX_DRAWN_BARS = 15000;
//: Keltner channel, thinkorswim's KeltnerChannels defaults: SMA of close,
//: plus/minus factor x simple average of true range, both over `length`.
const KELTNER = { length: 20, factor: 1.5 };

const stored = (key, fallback) => {
  try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
};
const store = (key, value) => {
  try { localStorage.setItem(key, value); } catch { /* storage off */ }
};
let rangeDays = Number(stored('chart-range-days', 5)) || 5;
let barSize = stored('chart-bar-size', '1h');
if (!INTERVALS.some((i) => i.value === barSize)) barSize = '1h';
let showKeltner = stored('chart-keltner', 'on') !== 'off';
let candleData = {};
let expandedSymbol = null;
let chartSymbols = null;
const pickerHome = $('range-picker').parentElement;

function renderRangePicker() {
  const button = (cls, attr, on, label) =>
    `<button class="small ${cls} ${on ? 'range-on' : ''}" ${attr}>${label}</button>`;
  $('range-picker').innerHTML =
    INTERVALS.map((i) => button('interval-btn', `data-bar-size="${i.value}"`,
      i.value === barSize, i.label)).join('')
    + '<span class="range-sep"></span>'
    + RANGES.map((r) => button('range-btn', `data-days="${r.days}"`,
      r.days === rangeDays, r.label)).join('')
    + '<span class="range-sep"></span>'
    + button('keltner-btn', 'title="Keltner channels: SMA 20 ± 1.5 × ATR 20 (thinkorswim defaults)"',
      showKeltner, `Keltner ${showKeltner ? 'on' : 'off'}`);
  for (const btn of document.querySelectorAll('.range-btn')) {
    btn.addEventListener('click', (e) => {
      rangeDays = Number(e.currentTarget.dataset.days);
      store('chart-range-days', rangeDays);
      renderRangePicker();
      renderCandles();
      refreshCandles();   // loads older bars from the cache if needed
    });
  }
  for (const btn of document.querySelectorAll('.interval-btn')) {
    btn.addEventListener('click', (e) => {
      barSize = e.currentTarget.dataset.barSize;
      store('chart-bar-size', barSize);
      renderRangePicker();
      refreshCandles();
    });
  }
  document.querySelector('.keltner-btn')?.addEventListener('click', () => {
    showKeltner = !showKeltner;
    store('chart-keltner', showKeltner ? 'on' : 'off');
    renderRangePicker();
    renderCandles();
  });
}

/** Days to load: the range plus enough earlier bars to warm Keltner up.
 *  For D/W/M that also covers MIN_DAY_BARS plus Keltner's 20-bar warm-up. */
const WARMUP_DAYS = { '1h': 6, '4h': 20, '1d': 80, '1w': 380, '1mo': 1600 };
//: D/W/M charts show at least this many bars, however short the range, so a
//: 5D range on the weekly chart still draws weeks instead of nothing.
const MIN_DAY_BARS = 30;
const loadDays = () => Math.min(25000, rangeDays + WARMUP_DAYS[barSize]);

/** The bars drawn for a symbol: in range, at most MAX_DRAWN_BARS, newest. */
function visibleBars(symbol) {
  const data = candleData[symbol];
  if (!data || data.bar_size !== barSize) return { all: [], from: 0 };
  const all = data.bars || [];
  const cutoff = Date.now() / 1000 - rangeDays * 86400;
  let from = all.findIndex((b) => b[0] >= cutoff);
  if (from < 0) from = all.length;
  if (isDayBars()) from = Math.min(from, Math.max(0, all.length - MIN_DAY_BARS));
  from = Math.max(from, all.length - MAX_DRAWN_BARS);
  return { all, from };
}

/** {mid, upper, lower} per bar, null until there is enough history. */
function keltner(bars) {
  const { length, factor } = KELTNER;
  const out = [];
  let closeSum = 0;
  let trSum = 0;
  const trs = [];
  for (let i = 0; i < bars.length; i++) {
    const [, , h, l, c] = bars[i];
    const prevClose = i ? bars[i - 1][4] : c;
    const tr = Math.max(h - l, Math.abs(h - prevClose), Math.abs(l - prevClose));
    trs.push(tr);
    closeSum += c;
    trSum += tr;
    if (i >= length) {
      closeSum -= bars[i - length][4];
      trSum -= trs[i - length];
    }
    if (i < length - 1) { out.push(null); continue; }
    const mid = closeSum / length;
    const shift = factor * (trSum / length);
    out.push({ mid, upper: mid + shift, lower: mid - shift });
  }
  return out;
}

/** The channel for each drawn bar. It is worked out from the same bars as the
 *  stop lines, so the two agree, and holds still through a stock's night. */
function chartBands(symbol, all, from) {
  const lineBars = candleData[symbol]?.line_bars;
  if (!lineBars) return keltner(all).slice(from);
  const lines = keltner(lineBars);
  let j = -1;
  return all.slice(from).map((b) => {
    while (j + 1 < lineBars.length && lineBars[j + 1][0] <= b[0]) j++;
    return j < 0 ? null : lines[j];
  });
}

function candleSymbols() {
  return chartSymbols && chartSymbols.length
    ? chartSymbols
    : [longSymbol, shortSymbol];
}

// One feed per chart: the server sends the bars again when newer ones are
// stored. Called whenever the symbols, interval or range change.
const candleFeeds = new Map();   // symbol -> {key, stop}
function refreshCandles() {
  const symbols = candleSymbols();
  for (const [sym, feed] of candleFeeds) {
    if (!symbols.includes(sym)) { feed.stop(); candleFeeds.delete(sym); }
  }
  for (const sym of symbols) {
    const key = `candles?symbol=${encodeURIComponent(sym)}&bar_size=${barSize}&days=${loadDays()}&all_hours=1`;
    const old = candleFeeds.get(sym);
    if (old?.key === key) continue;
    candleFeeds.set(sym, { key, stop: Live.watch(key, (body) => onCandles(sym, body)) });
    old?.stop();
  }
}

function onCandles(sym, body) {
  if (body.bar_size !== barSize) return;
  if (candleData[sym] !== body) keepLiveBar(candleData[sym], body);
  candleData[sym] = body;
  applyLiveQuote(sym);   // the stored bars can trail the live quote
  $('candle-days').textContent = body.history_oldest
    ? `back to ${new Date(body.history_oldest * 1000).toLocaleDateString()}`
      + (body.history_complete ? '' : ' (still downloading older history)')
    : '';
  drawCandlesSoon();
}

// The charts' feeds arrive together, so they share one drawing. Nothing is
// drawn while another page is showing, or under the pointer, where it would blank the
// crosshair; the next change draws it.
let candlesDue = false;
const onPage = (id) => document.body.dataset.page === id;
// A finger leaves its "hover" behind after a tap, which would freeze the chart,
// so on a touch screen the crosshair only holds it for a few seconds.
const HAS_MOUSE = window.matchMedia('(hover: hover)').matches;
let crosshairAt = 0;
const pointerOnChart = () => document.querySelector('.candle-hit:hover')
  && (HAS_MOUSE || Date.now() - crosshairAt < 5000);
function drawCandlesSoon() {
  if (candlesDue || !onPage('charts')) return;
  candlesDue = true;
  requestAnimationFrame(() => {
    candlesDue = false;
    if (!pointerOnChart()) renderCandles();
  });
}

// --- live last candle ---------------------------------------------------------
// Between bar downloads, the newest candle follows the
// live quote: its close moves, its high and low stretch. The next download
// replaces it with the broker's own bar. Chart-only symbols use a live quote
// where a broker has one, otherwise their newest minute bar.

const BAR_SECONDS = { '1h': 3600, '4h': 14400, '1d': 86400, '1w': 7 * 86400, '1mo': 31 * 86400 };
const liveQuotes = {};

/** Stored bars can be a minute old: keep what the forming candle has since done. */
function keepLiveBar(old, fresh) {
  if (old?.bar_size !== fresh.bar_size) return;
  keepLastBar(old.bars, fresh.bars, fresh.bar_size);
  keepLastBar(old.line_bars, fresh.line_bars, fresh.bar_size);
}

function keepLastBar(old, fresh, size) {
  const was = old?.[old.length - 1];
  const now = fresh?.[fresh.length - 1];
  if (!was || !now || (was[0] + BAR_SECONDS[size]) * 1000 < Date.now()) return;
  if (was[0] > now[0]) {
    fresh.push(was);
  } else if (was[0] === now[0]) {
    now[2] = Math.max(now[2], was[2]);
    now[3] = Math.min(now[3], was[3]);
  }
}

function applyLiveQuote(sym) {
  const q = liveQuotes[sym];
  const data = candleData[sym];
  if (!q || !data?.bars?.length || data.bar_size !== barSize) return false;
  const price = q.last > 0 ? q.last : (q.bid > 0 && q.ask > 0 ? (q.bid + q.ask) / 2 : 0);
  if (!(price > 0)) return false;
  const at = q.timestamp || Date.now() / 1000;
  // Every bar is drawn; the Keltner lines leave a stock's night hours out.
  if (data.line_bars?.length && isDaySession(at)) moveLastBar(data.line_bars, price, at);
  return moveLastBar(data.bars, price, at);
}

/** Put a live price on the newest bar, or open the next one. True if changed. */
function moveLastBar(bars, price, at) {
  const period = BAR_SECONDS[barSize];
  const lastBar = bars[bars.length - 1];
  if (at < lastBar[0]) return false;
  // A day, week or month bar is only moved in place: where the next one
  // starts is the calendar's call, and the next download brings it.
  if (isDayBars() && (at >= lastBar[0] + period || !isRegularSession(at))) return false;
  if (at < lastBar[0] + period) {
    const [, , h, l, c] = lastBar;
    if (c === price && h >= price && l <= price) return false;
    lastBar[2] = Math.max(h, price);
    lastBar[3] = Math.min(l, price);
    lastBar[4] = price;
    return true;
  }
  // The quote is past the newest bar: open the next one, aligned to the
  // series' own boundaries. Only on a real trade, so a quiet overnight feed
  // does not draw flat bars the broker will never have.
  if (price === lastBar[4]) return false;
  const start = lastBar[0] + Math.floor((at - lastBar[0]) / period) * period;
  bars.push([start, lastBar[4], Math.max(lastBar[4], price),
    Math.min(lastBar[4], price), price, 0]);
  return true;
}

function onQuotes(body) {
  let changed = false;
  for (const [sym, e] of Object.entries({ ...body.reference, ...body.symbols })) {
    if (!e.quote) continue;
    liveQuotes[sym] = e.quote;
    if (applyLiveQuote(sym)) changed = true;
  }
  window.onStopQuotes?.();
  if (changed) drawCandlesSoon();
}

// A reload keeps the scroll position.
function restoreReloadScroll() {
  let y = null;
  try {
    y = sessionStorage.getItem('reload-scroll');
    sessionStorage.removeItem('reload-scroll');
  } catch { /* storage off */ }
  if (y !== null) window.scrollTo(0, Number(y) || 0);
}

/** Run a DOM rebuild without moving the page's scroll position. */
function keepPageScroll(fn) {
  const x = window.scrollX;
  const y = window.scrollY;
  fn();
  if (window.scrollX !== x || window.scrollY !== y) window.scrollTo(x, y);
}

function renderCandles() {
  if (!onPage('charts')) return;
  const symbols = candleSymbols();
  const host = $('candles');
  const charts = symbols.map((sym) => {
    const data = candleData[sym];
    if (!data) return `<div class="candle-block"><h3 class="sub-head">${esc(sym)}</h3>
      <div class="muted">loading…</div></div>`;
    const err = (data.refresh?.errors || []).length
      ? `<div class="alert alert-warn">${data.refresh.errors.map(esc).join('<br>')}</div>`
      : '';
    const isOpen = expandedSymbol === sym;
    const refBadge = (chartSymbols || []).includes(sym)
      && sym !== longSymbol && sym !== shortSymbol
      ? '<span class="pill pill-anchor">REFERENCE</span>' : '';
    const contract = data.contract
      ? `<span class="muted" title="Continuous front-month future, back-adjusted to this contract. Re-downloaded automatically at each roll.">front month ${esc(data.contract)} · back-adjusted</span>`
      : '';
    return `<div class="candle-block${isOpen ? ' candle-expanded' : ''}"
        data-block="${esc(sym)}">
      <h3 class="sub-head">${esc(sym)}${refBadge}${contract}
        <span class="muted">${(data.bars || []).length} bars cached</span>
        <button class="small expand-btn" data-expand="${esc(sym)}">
          ${isOpen ? '✕ Close' : '⤢ Full screen'}</button>
      </h3>
      ${err}
      ${candleChart(sym, data)}
    </div>`;
  }).join('');
  // The full-screen block scrolls on its own; rebuilding it would reset
  // that scroll to the top on every 60s refresh.
  const prev = host.querySelector('.candle-expanded');
  const prevSym = prev?.dataset.block;
  const prevTop = prev?.scrollTop ?? 0;
  // The interval/range picker moves into the full-screen block so it stays
  // usable there; take it back out first so the rebuild doesn't destroy it.
  const picker = $('range-picker');
  if (host.contains(picker)) pickerHome.appendChild(picker);
  keepPageScroll(() => { host.innerHTML = charts; });
  host.classList.toggle('has-expanded', expandedSymbol !== null);
  const next = host.querySelector('.candle-expanded');
  if (next) next.querySelector('.sub-head').after(picker);
  if (next && next.dataset.block === prevSym) next.scrollTop = prevTop;

  for (const btn of host.querySelectorAll('.expand-btn')) {
    btn.addEventListener('click', (e) => {
      const sym = e.currentTarget.dataset.expand;
      expandedSymbol = expandedSymbol === sym ? null : sym;
      renderCandles();
    });
  }
  for (const sym of symbols) attachCandleCrosshair(sym);
}

// Esc leaves the expanded chart, which is what a full-screen view should do.
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && expandedSymbol !== null) {
    expandedSymbol = null;
    renderCandles();
  }
});

/** Candlestick SVG for one symbol over the selected range. */
function candleChart(symbol, data) {
  const { all, from } = visibleBars(symbol);
  const bars = all.slice(from);
  if (bars.length < 2) {
    return '<div class="muted" style="padding:20px 0">'
      + (data.bar_size !== barSize ? 'loading…'
        : 'No bars in this range yet. Pick a longer range or a smaller interval.')
      + '</div>';
  }
  const bands = showKeltner ? chartBands(symbol, all, from) : [];

  // A taller viewBox when expanded: the SVG stretches to its container, so
  // more height here buys real vertical resolution rather than a scale-up.
  const isOpen = expandedSymbol === symbol;
  // As wide as the page, so the price labels are not squeezed on a phone.
  const W = isOpen ? window.innerWidth - 40 : $('candles').clientWidth || 1000;
  const H = isOpen ? 560 : 300;
  const M = { top: 10, right: 58, bottom: 22, left: 8 };
  const plotW = W - M.left - M.right;
  const plotH = H - M.top - M.bottom;

  let lo = Infinity;
  let hi = -Infinity;
  for (const b of bars) { if (b[3] < lo) lo = b[3]; if (b[2] > hi) hi = b[2]; }
  for (const k of bands) {
    if (k) { if (k.lower < lo) lo = k.lower; if (k.upper > hi) hi = k.upper; }
  }
  const pad = Math.max((hi - lo) * 0.06, 0.01);
  lo -= pad; hi += pad;

  // Bars are laid out by index, not by clock time. Extended-hours sessions
  // leave real gaps overnight and at weekends; spacing by time would render
  // those as wide dead bands and squeeze the actual trading into slivers.
  const slot = plotW / bars.length;
  const bodyW = Math.max(1, Math.min(isOpen ? 16 : 9, slot * 0.7));
  const cx = (i) => M.left + slot * (i + 0.5);
  const py = (v) => M.top + plotH - ((v - lo) / (hi - lo)) * plotH;

  const ticks = 4;
  const grid = Array.from({ length: ticks + 1 }, (_, i) => {
    const value = lo + ((hi - lo) * i) / ticks;
    const y = py(value);
    return `<line class="grid-line" x1="${M.left}" y1="${y}" x2="${M.left + plotW}" y2="${y}"/>
      <text class="axis-text" x="${M.left + plotW + 6}" y="${y + 3.5}"
        text-anchor="start">${value.toFixed(2)}</text>`;
  }).join('');

  // Extended-hours bars are in the data but look identical to regular ones
  // without this, which reads as "extended hours are missing".
  const dayBars = isDayBars();
  const extended = bars.map((b) => !dayBars && !isRegularSession(b[0]));
  const sessionBands = [];
  let runStart = null;
  for (let i = 0; i <= bars.length; i++) {
    if (i < bars.length && extended[i]) {
      if (runStart === null) runStart = i;
    } else if (runStart !== null) {
      sessionBands.push(`<rect class="session-band" x="${(M.left + slot * runStart).toFixed(2)}"
        y="${M.top}" width="${(slot * (i - runStart)).toFixed(2)}"
        height="${plotH}"/>`);
      runStart = null;
    }
  }
  const extendedCount = extended.filter(Boolean).length;

  const candles = bars.map((b, i) => {
    const [, o, h, l, c] = b;
    const up = c >= o;
    const cls = `${up ? 'candle-up' : 'candle-down'}${extended[i] ? ' candle-ext' : ''}`;
    const x = cx(i);
    const top = py(Math.max(o, c));
    const bottom = py(Math.min(o, c));
    const height = Math.max(1, bottom - top);
    return `<line class="wick ${cls}" vector-effect="non-scaling-stroke"
        x1="${x.toFixed(2)}" y1="${py(h).toFixed(2)}"
        x2="${x.toFixed(2)}" y2="${py(l).toFixed(2)}"/>
      <rect class="body ${cls}" vector-effect="non-scaling-stroke"
        x="${(x - bodyW / 2).toFixed(2)}" y="${top.toFixed(2)}"
        width="${bodyW.toFixed(2)}" height="${height.toFixed(2)}"/>`;
  }).join('');

  const kLine = (pick, cls) => {
    let d = '';
    bands.forEach((k, i) => {
      if (!k) return;
      d += `${d ? 'L' : 'M'}${cx(i).toFixed(1)},${py(pick(k)).toFixed(1)}`;
    });
    return d ? `<path class="${cls}" vector-effect="non-scaling-stroke" d="${d}"/>` : '';
  };
  const keltnerSvg = showKeltner
    ? kLine((k) => k.upper, 'keltner keltner-edge')
      + kLine((k) => k.mid, 'keltner keltner-mid')
      + kLine((k) => k.lower, 'keltner keltner-edge')
    : '';

  // The latest band values as tags on the price axis, pushed apart so the
  // three never overlap when the channel is narrow.
  const kNow = bands.length ? bands[bands.length - 1] : null;
  let keltnerTags = '';
  if (kNow) {
    const TAG_H = 13;
    const tags = [['upper', kNow.upper], ['mid', kNow.mid], ['lower', kNow.lower]]
      .map(([name, value]) => ({ name, value, y: py(value) }));
    for (let i = 1; i < tags.length; i++) {
      tags[i].y = Math.max(tags[i].y, tags[i - 1].y + TAG_H);
    }
    const overflow = tags[tags.length - 1].y - (M.top + plotH - TAG_H / 2);
    if (overflow > 0) for (const t of tags) t.y -= overflow;
    keltnerTags = tags.map((t) => `<g class="keltner-tag keltner-tag-${t.name}">
        <rect x="${M.left + plotW + 1}" y="${(t.y - TAG_H / 2).toFixed(1)}"
          width="${M.right - 2}" height="${TAG_H}" rx="2"/>
        <text x="${M.left + plotW + 5}" y="${(t.y + 3.5).toFixed(1)}">${t.value.toFixed(2)}</text>
      </g>`).join('');
  }

  const first = new Date(bars[0][0] * 1000);
  const last = new Date(bars[bars.length - 1][0] * 1000);
  const long = rangeDays > 300 || dayBars;
  const stamp = (d) => d.toLocaleString('en-US', long
    ? { year: 'numeric', month: 'short', day: 'numeric', ...(dayBars ? { timeZone: ET_ZONE } : {}) }
    : { month: 'short', day: 'numeric', hour: 'numeric' });
  const capped = from > 0 && all.length - from >= MAX_DRAWN_BARS
    ? ` · showing the newest ${MAX_DRAWN_BARS} bars${barSize === '1h' ? ' (4H shows further back)' : ''}`
    : '';
  const sessionNote = dayBars
    ? '· regular session'
    : `· <span class="band-key"></span> ${extendedCount} extended-hours
      (${bars.length - extendedCount} regular session)`;

  return `<figure class="chart-figure candle-figure" data-symbol="${esc(symbol)}">
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img"
        aria-label="${esc(symbol)} ${barSize} candles">
      ${sessionBands.join('')}${grid}${candles}${keltnerSvg}${keltnerTags}
      <line class="crosshair candle-cross" y1="${M.top}" y2="${M.top + plotH}"
        style="display:none"/>
      <rect class="candle-hit" x="${M.left}" y="${M.top}" width="${plotW}"
        height="${plotH}" fill="transparent"/>
    </svg>
    <div class="chart-tip candle-tip" style="display:none"></div>
    <figcaption class="muted">${esc(stamp(first))} → ${esc(stamp(last))}
      · ${bars.length} × ${esc(data.bar_size || '1h')} bars${capped}
      ${showKeltner ? `· <span class="keltner-key"></span> Keltner SMA ${KELTNER.length} ± ${KELTNER.factor}×ATR ${KELTNER.length}${kNow
        ? ` now <span class="keltner-now">${kNow.upper.toFixed(2)} / ${kNow.mid.toFixed(2)} / ${kNow.lower.toFixed(2)}</span> (upper / mid / lower)` : ''}` : ''}
      ${sessionNote}</figcaption>
  </figure>`;
}

function attachCandleCrosshair(symbol) {
  const fig = document.querySelector(`.candle-figure[data-symbol="${symbol}"]`);
  if (!fig) return;
  const svg = fig.querySelector('svg');
  const hit = fig.querySelector('.candle-hit');
  const line = fig.querySelector('.candle-cross');
  const tip = fig.querySelector('.candle-tip');
  if (!svg || !hit) return;

  const { all, from } = visibleBars(symbol);
  const bars = all.slice(from);
  if (!bars.length) return;
  const bands = showKeltner ? chartBands(symbol, all, from) : [];
  const W = svg.viewBox.baseVal.width, M = { left: 8, right: 58 };   // must match candleChart
  const plotW = W - M.left - M.right;
  const slot = plotW / bars.length;

  hit.addEventListener('mouseleave', () => {
    line.style.display = 'none'; tip.style.display = 'none';
  });
  hit.addEventListener('mousemove', (event) => {
    crosshairAt = Date.now();
    const box = svg.getBoundingClientRect();
    const svgX = (event.clientX - box.left) * (W / box.width);
    const i = Math.max(0, Math.min(bars.length - 1,
      Math.floor((svgX - M.left) / slot)));
    const [ts, o, h, l, c, v] = bars[i];
    const x = M.left + slot * (i + 0.5);
    line.setAttribute('x1', x); line.setAttribute('x2', x);
    line.style.display = '';
    const when = new Date(ts * 1000).toLocaleString('en-US', isDayBars()
      ? { weekday: barSize === '1d' ? 'short' : undefined, year: 'numeric',
        month: 'short', day: barSize === '1mo' ? undefined : 'numeric', timeZone: ET_ZONE }
      : { year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    tip.innerHTML = `<div class="tip-date">${esc(when)}</div>
      <div class="tip-row"><span>O</span><span class="tip-value">${o.toFixed(2)}</span></div>
      <div class="tip-row"><span>H</span><span class="tip-value">${h.toFixed(2)}</span></div>
      <div class="tip-row"><span>L</span><span class="tip-value">${l.toFixed(2)}</span></div>
      <div class="tip-row"><span>C</span><span class="tip-value">${c.toFixed(2)}</span></div>
      <div class="tip-row"><span>Vol</span><span class="tip-value">${fmtNum(v)}</span></div>`
      + (bands[i] ? `<div class="tip-row"><span>KC</span><span class="tip-value">${
        bands[i].lower.toFixed(2)} · ${bands[i].mid.toFixed(2)} · ${bands[i].upper.toFixed(2)}</span></div>` : '');
    tip.style.display = '';
    const left = (x / W) * box.width;
    tip.style.left = `${Math.min(Math.max(left + 12, 0), box.width - tip.offsetWidth - 4)}px`;
    tip.style.top = '8px';
  });
}

// --- performance -------------------------------------------------------------
// Series colors are the validated categorical slots 1-3 stepped for this light
// surface. They passed the lightness/chroma/CVD/normal-vision/contrast checks
// on the all-pairs list; swapping them by eye would break that.
const SERIES_COLORS = ['#2a78d6', '#c8501f', '#178a62'];
const KIND_NAMES = { etf: 'QQQ/PSQ accounts', funds: 'Mutual-fund accounts' };
const WINDOW_LABELS = ['1M', '3M', '6M', '9M', '1Y'];

const fmtPct = (v) => (v === null || v === undefined ? '—'
  : `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`);

function returnClass(w) {
  if (!w || w.twr_pct === null || w.twr_pct === undefined) return 'ret-none';
  const base = w.twr_pct >= 0 ? 'ret-pos' : 'ret-neg';
  return w.complete ? base : `${base} ret-partial`;
}

function renderReturns(perf) {
  const labels = perf.account_labels || {};
  const rows = [];

  const row = (name, sub, windows, extraClass = '') => {
    const cells = WINDOW_LABELS.map((label) => {
      const w = (windows || []).find((x) => x.label === label);
      const title = w?.note ? ` title="${esc(w.note)}"` : '';
      return `<div class="returns-cell ${returnClass(w)}"${title}>${
        fmtPct(w?.twr_pct ?? null)}</div>`;
    }).join('');
    rows.push(`<div class="returns-row ${extraClass}">
      <div class="returns-name">${name}${sub ? `<small>${sub}</small>` : ''}</div>
      ${cells}</div>`);
  };

  rows.push(`<div class="returns-row returns-head">
    <div>Account</div>${WINDOW_LABELS.map((l) => `<div>${l}</div>`).join('')}
  </div>`);

  // Each kind of account: its total, then the accounts in it.
  for (const group of perf.by_kind || []) {
    const count = group.accounts.length;
    row(`<strong>${esc(KIND_NAMES[group.kind] || group.kind)}</strong>`,
      `${count} account${count === 1 ? '' : 's'} · ${fmtMoney(group.current_nav)}`,
      group.windows, 'returns-group');
    for (const account of perf.accounts || []) {
      if (!group.accounts.includes(account.broker)) continue;
      const meta = labels[account.broker] || {};
      const badge = meta.read_only ? '<span class="badge-ro">READ-ONLY</span>' : '';
      const nav = account.current_nav !== null ? fmtMoney(account.current_nav) : '—';
      row(`${esc(account.broker)}${badge}`, `${esc(meta.display_id || '')} · ${nav}`,
        account.windows, 'returns-member');
    }
  }

  row('<strong>Combined</strong>',
    `every account · ${fmtMoney(perf.combined?.current_nav)}`,
    perf.combined?.windows, 'returns-total');

  $('returns').innerHTML = `<div class="returns-grid">${rows.join('')}</div>`;

  const starts = new Set();
  let estimated = false;
  for (const source of [...(perf.accounts || []), perf.combined || {}]) {
    for (const w of source.windows || []) {
      if (w.twr_pct !== null && !w.complete) starts.add(w.start_date);
      if ((w.sources || []).includes('reconstructed')) estimated = true;
    }
  }
  const lines = [];
  if (starts.size) {
    lines.push(`<strong>*</strong> Covers less than the whole period: history starts ${
      esc([...starts].sort().join(' or '))}. Point at a number for its own dates.`);
  }
  if (estimated) {
    lines.push('Days without a recorded value are worked out from transactions and '
      + 'closing prices; check them against your broker statement.');
  }
  $('perf-notes').innerHTML = lines.length
    ? `<div class="alert alert-warn" style="margin-top:12px">${lines.join('<br>')}</div>`
    : '';
}

/**
 * Series to plot: the QQQ/PSQ accounts, the mutual-fund accounts and the
 * combined portfolio — at most three, which is the validated cap for this palette.
 */
function chartSeries(perf) {
  const out = [];
  for (const group of perf.by_kind || []) {
    if ((group.series || []).length > 1) {
      out.push({ name: { etf: 'QQQ/PSQ', funds: 'Funds' }[group.kind], points: group.series });
    }
  }
  const combined = perf.combined?.series || [];
  if (combined.length > 1 && out.length !== 1) {
    out.push({ name: 'Combined', points: combined });
  }
  return out.slice(0, 3).map((s, i) => ({ ...s, color: SERIES_COLORS[i] }));
}

function renderChart(perf) {
  const host = $('nav-chart');
  const series = chartSeries(perf);
  $('chart-legend').innerHTML = series
    .map((s) => `<span class="legend-item">
      <span class="legend-swatch" style="background:${s.color}"></span>${esc(s.name)}
    </span>`).join('');

  if (!series.length) {
    host.innerHTML = '<div class="muted" style="padding:24px 0">'
      + 'No history yet. Account value is recorded once a day from now on, and '
      + 'the dashboard backfills what your brokers can supply.</div>';
    $('chart-caption').textContent = '';
    return;
  }

  // Every series is growth of 100 from its first point, deposits taken out by
  // the server. Accounts differ hugely in size; this puts them on ONE axis.
  const dates = [...new Set(series.flatMap((s) => s.points.map((p) => p.date)))].sort();
  const xOf = new Map(dates.map((d, i) => [d, i]));
  const indexed = series.map((s) => ({
    ...s,
    values: s.points.map((p) => ({
      date: p.date, x: xOf.get(p.date), y: p.index, nav: p.nav,
    })),
  }));

  const all = indexed.flatMap((s) => s.values.map((v) => v.y));
  let lo = Math.min(...all, 100);
  let hi = Math.max(...all, 100);
  const pad = Math.max((hi - lo) * 0.12, 0.5);
  lo -= pad; hi += pad;

  const W = host.clientWidth || 800, H = 240;
  const M = { top: 12, right: 70, bottom: 26, left: 46 };
  const plotW = W - M.left - M.right;
  const plotH = H - M.top - M.bottom;
  const px = (x) => M.left + (dates.length > 1 ? (x / (dates.length - 1)) * plotW : plotW / 2);
  const py = (y) => M.top + plotH - ((y - lo) / (hi - lo)) * plotH;

  const ticks = 4;
  const gridlines = Array.from({ length: ticks + 1 }, (_, i) => {
    const value = lo + ((hi - lo) * i) / ticks;
    const y = py(value);
    return `<line class="grid-line" x1="${M.left}" y1="${y}" x2="${M.left + plotW}" y2="${y}"/>
      <text class="axis-text" x="${M.left - 8}" y="${y + 3.5}" text-anchor="end">${value.toFixed(1)}</text>`;
  }).join('');

  const baseY = py(100);
  const baseline = baseY >= M.top && baseY <= M.top + plotH
    ? `<line class="baseline" x1="${M.left}" y1="${baseY}" x2="${M.left + plotW}" y2="${baseY}"/>` : '';

  const xLabels = [0, Math.floor((dates.length - 1) / 2), dates.length - 1]
    .filter((i, idx, arr) => i >= 0 && arr.indexOf(i) === idx)
    .map((i) => `<text class="axis-text" x="${px(i)}" y="${H - 8}" text-anchor="${
      i === 0 ? 'start' : i === dates.length - 1 ? 'end' : 'middle'}">${dates[i]}</text>`)
    .join('');

  // Direct labels sit beside each line's final point. Where two lines end
  // close together the labels would overlap, so push them apart vertically
  // and keep the stack inside the plot. The marker stays on the true value;
  // only the text moves.
  const LABEL_GAP = 12;
  const ends = indexed
    .map((s, i) => ({ i, y: py(s.values[s.values.length - 1].y) }))
    .sort((a, b) => a.y - b.y);
  for (let k = 1; k < ends.length; k++) {
    if (ends[k].y - ends[k - 1].y < LABEL_GAP) ends[k].y = ends[k - 1].y + LABEL_GAP;
  }
  const overflow = ends.length ? ends[ends.length - 1].y - (M.top + plotH) : 0;
  if (overflow > 0) for (const e of ends) e.y -= overflow;
  const labelY = new Map(ends.map((e) => [e.i, e.y]));

  const paths = indexed.map((s, i) => {
    const dAttr = s.values
      .map((v, j) => `${j === 0 ? 'M' : 'L'}${px(v.x).toFixed(1)},${py(v.y).toFixed(1)}`)
      .join(' ');
    const last = s.values[s.values.length - 1];
    const ty = labelY.get(i);
    // A leader line when the label had to move away from its point.
    const leader = Math.abs(ty - py(last.y)) > 2
      ? `<line class="grid-line" x1="${px(last.x) + 4}" y1="${py(last.y)}"
               x2="${px(last.x) + 7}" y2="${ty - 3}"/>`
      : '';
    return `<path class="series-line" d="${dAttr}" stroke="${s.color}"/>
      ${leader}
      <circle class="series-end" cx="${px(last.x)}" cy="${py(last.y)}" r="4" fill="${s.color}"/>
      <text class="series-label" x="${px(last.x) + 8}" y="${ty + 3.5}"
            fill="${s.color}">${esc(s.name)}</text>`;
  }).join('');

  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"
      role="img" aria-label="Growth of 100, deposits excluded">
    ${gridlines}${baseline}${xLabels}${paths}
    <line id="crosshair" class="crosshair" y1="${M.top}" y2="${M.top + plotH}" style="display:none"/>
    <rect id="hit" x="${M.left}" y="${M.top}" width="${plotW}" height="${plotH}" fill="transparent"/>
  </svg><div id="chart-tip" class="chart-tip" style="display:none"></div>`;

  $('chart-caption').textContent =
    `${dates[0]} to ${dates[dates.length - 1]} · ${dates.length} observations`;

  attachCrosshair(host, { dates, indexed, px, py, M, plotW, W });
}

function attachCrosshair(host, ctx) {
  const svg = host.querySelector('svg');
  const hit = host.querySelector('#hit');
  const line = host.querySelector('#crosshair');
  const tip = host.querySelector('#chart-tip');
  if (!svg || !hit) return;

  const hide = () => { line.style.display = 'none'; tip.style.display = 'none'; };

  hit.addEventListener('mouseleave', hide);
  hit.addEventListener('mousemove', (event) => {
    const box = svg.getBoundingClientRect();
    const scale = ctx.W / box.width;
    const svgX = (event.clientX - box.left) * scale;
    const ratio = (svgX - ctx.M.left) / ctx.plotW;
    const index = Math.max(0, Math.min(ctx.dates.length - 1,
      Math.round(ratio * (ctx.dates.length - 1))));
    const date = ctx.dates[index];

    line.setAttribute('x1', ctx.px(index));
    line.setAttribute('x2', ctx.px(index));
    line.style.display = '';

    const rows = ctx.indexed.map((s) => {
      const point = s.values.find((v) => v.date === date);
      if (!point) return '';
      return `<div class="tip-row">
        <span class="legend-swatch" style="background:${s.color}"></span>
        <span>${esc(s.name)}</span>
        <span class="tip-value">${point.y.toFixed(1)} · ${fmtMoney(point.nav)}</span>
      </div>`;
    }).join('');

    tip.innerHTML = `<div class="tip-date">${esc(date)}</div>${rows}`;
    tip.style.display = '';
    const left = (ctx.px(index) / ctx.W) * box.width;
    tip.style.left = `${Math.min(Math.max(left + 12, 0), box.width - tip.offsetWidth - 4)}px`;
    tip.style.top = '8px';
  });
}

// --- pages --------------------------------------------------------------------
// Charts are measured when drawn, so they are drawn when their page opens (nav.js)
// and again when the window's width changes.

function drawPage() {
  const perf = Live.last('performance');
  if (onPage('performance') && perf) renderChart(perf);
  renderCandles();
}
document.addEventListener('pagechange', () => { expandedSymbol = null; drawPage(); });
let drawnWidth = window.innerWidth;
window.addEventListener('resize', () => {
  if (window.innerWidth === drawnWidth) return;   // a phone's address bar only changes the height
  drawnWidth = window.innerWidth;
  drawPage();
});

// --- logins -----------------------------------------------------------------
// Schwab tokens die every 7 days and the IBKR gateway session can drop, so
// both logins live here rather than in a terminal. The Schwab consent page
// opens in its own tab; the server catches the redirect on the callback
// address and the panel follows along through the logins feed.

let loginsBusy = false;   // a login is in flight

function loginPill(state) {
  return {
    ok: '<span class="pill pill-ok">OK</span>',
    expiring: '<span class="pill pill-warn">RENEW SOON</span>',
    expired: '<span class="pill pill-bad">EXPIRED</span>',
    missing: '<span class="pill pill-bad">NOT LOGGED IN</span>',
    unreadable: '<span class="pill pill-bad">UNREADABLE</span>',
    unknown: '<span class="pill pill-warn">AGE UNKNOWN</span>',
    rejected: '<span class="pill pill-bad">REJECTED — LOG IN AGAIN</span>',
    shared: '<span class="pill pill-bad">SAME ACCOUNT AS ANOTHER LOGIN</span>',
  }[state] || '';
}

function renderLogins(data) {
  const rows = [];
  const schwab = data.schwab || {};
  const flow = schwab.flow || {};
  const flowActive = flow.state === 'waiting' || flow.state === 'exchanging';

  if (schwab.enabled && !schwab.configured) {
    rows.push(`<div class="login-row"><span class="login-name">Schwab</span>
      <span class="login-detail muted">Set SCHWAB_APP_KEY and SCHWAB_APP_SECRET in .env first.</span></div>`);
  } else if (schwab.enabled) {
    for (const l of schwab.logins || []) {
      const left = l.detail ? esc(l.detail)
        : l.days_left === null || l.days_left === undefined
          ? '' : l.days_left > 0 ? `${l.days_left.toFixed(1)} days left` : '';
      const label = schwab.logins.length > 1 ? `Schwab · ${esc(l.login)}` : 'Schwab';
      rows.push(`<div class="login-row">
        <span class="login-name">${label}</span>
        <span class="login-detail">${loginPill(l.state)} <span class="muted">${left}</span></span>
        <button class="small" data-schwab-login="${esc(l.login)}" ${flowActive ? 'disabled' : ''}>
          ${l.state === 'ok' ? 'Log in again' : 'Log in'}</button>
        ${l.state === 'missing' ? '' : `<button class="small" data-schwab-logout="${esc(l.login)}">Log out</button>`}
      </div>`);
    }
  }

  const ibkr = data.ibkr || {};
  const restart = ibkr.restart || {};
  const restarting = restart.state === 'restarting';
  const loggingOut = restart.state === 'logging_out';
  if (ibkr.enabled) {
    // A stopped gateway is the normal logged-out state, not a fault.
    const stopped = ibkr.gateway_running === false;
    const pill = ibkr.connected
      ? '<span class="pill pill-ok">LOGGED IN</span>'
      : '<span class="pill pill-bad">NOT LOGGED IN</span>';
    const note = restart.state && restart.state !== 'idle'
      ? `<span class="muted">${esc(restart.message || '')}</span>`
      : stopped ? '<span class="muted">Gateway stopped — IBKR is free for another browser.</span>'
      : (!ibkr.connected && ibkr.error ? `<span class="muted">${esc(ibkr.error)}</span>` : '');
    // Log out whenever the gateway holds (or may hold) the session.
    const showLogout = !restarting && (ibkr.connected || loggingOut || !stopped);
    const button = restarting
      ? '<button class="small" disabled>Waiting for phone approval…</button>'
      : showLogout
        ? `<button class="small" id="ibkr-logout" ${loggingOut ? 'disabled' : ''}>
            ${loggingOut ? 'Logging out…' : 'Log out'}</button>`
        : '<button class="small" id="ibkr-restart">Log in</button>';
    rows.push(`<div class="login-row">
      <span class="login-name">Interactive Brokers</span>
      <span class="login-detail">${pill} ${note}</span>
      ${button}
    </div>`);
  }

  $('logins').innerHTML = rows.join('') || '<div class="muted">No brokers need a login.</div>';

  for (const btn of document.querySelectorAll('[data-schwab-login]')) {
    btn.addEventListener('click', (e) => startSchwabLogin(e.currentTarget.dataset.schwabLogin));
  }
  for (const btn of document.querySelectorAll('[data-schwab-logout]')) {
    btn.addEventListener('click', (e) => logoutSchwab(e.currentTarget.dataset.schwabLogout));
  }
  const ib = document.getElementById('ibkr-restart');
  if (ib) ib.addEventListener('click', restartIbkr);
  const ibOut = document.getElementById('ibkr-logout');
  if (ibOut) ibOut.addEventListener('click', logoutIbkr);

  // The flow box is updated in place, never re-rendered, so a half-pasted
  // URL survives each update.
  const showFlow = flow.state && flow.state !== 'idle';
  $('login-flow').classList.toggle('hidden', !showFlow);
  if (showFlow) {
    const cls = flow.state === 'failed' ? 'alert alert-error'
      : flow.state === 'done' ? 'alert alert-ok' : 'alert alert-warn';
    $('login-flow-msg').className = cls;
    $('login-flow-msg').textContent = flow.message || '';
  }
  $('login-paste').classList.toggle('hidden', flow.state !== 'waiting');

  const wasBusy = loginsBusy;
  loginsBusy = flowActive || restarting || loggingOut;
  // A login just finished: the broker set changed. Show it now, and again a
  // few seconds on, once the fresh connections have settled.
  if (wasBusy && !loginsBusy) {
    refresh();
    setTimeout(refresh, 3000);
    setTimeout(refresh, 8000);
  }
}

/** A login changed something: have the server look again now. */
function refreshLogins() { Live.kick(); }

async function startSchwabLogin(login) {
  // Opened inside the click so the popup blocker allows it; pointed at
  // Schwab once the server has its listener up.
  const tab = window.open('about:blank', '_blank');
  const res = await api('/api/logins/schwab/start', {
    method: 'POST',
    body: JSON.stringify({ login }),
  });
  if (res.status !== 200) {
    if (tab) tab.close();
    alert(res.body.detail || 'Could not start the Schwab login.');
    return;
  }
  $('login-paste-input').value = '';
  if (tab) tab.location = res.body.auth_url;
  else window.open(res.body.auth_url, '_blank');
  refreshLogins();
}

async function logoutSchwab(login) {
  if (!await askConfirm(`Log out of Schwab · ${login}?`,
    `<p>The dashboard forgets this login, and its accounts can't be seen or traded
      here until you log in again.</p>
     <p><strong>Orders and stops already at Schwab keep working there.</strong> Logging
      out does not cancel them, and nothing is sold.</p>`)) return;
  try {
    const res = await api('/api/logins/schwab/logout', {
      method: 'POST', body: JSON.stringify({ login }) });
    if (res.status === 200) toast(`Logged out of Schwab · ${login}.`);
    else toast(res.body.detail || 'Could not log out of Schwab.', { error: true, ms: 10000 });
  } catch (err) {
    toast(`Schwab log out: no answer (${err}).`, { error: true, ms: 10000 });
  }
  refreshLogins();
}

async function submitPastedUrl() {
  const url = $('login-paste-input').value.trim();
  if (!url) return;
  $('login-paste-btn').disabled = true;
  try {
    const res = await api('/api/logins/schwab/paste', {
      method: 'POST',
      body: JSON.stringify({ url }),
    });
    if (res.status !== 200) alert(res.body.detail || 'That URL was not accepted.');
    else $('login-paste-input').value = '';
  } finally {
    $('login-paste-btn').disabled = false;
    refreshLogins();
  }
}

async function restartIbkr() {
  const res = await api('/api/logins/ibkr/restart', { method: 'POST' });
  toast(res.status === 200
    ? 'IBKR login started — approve it on your phone.'
    : (res.body.detail || 'IBKR login could not be started.'));
  refreshLogins();
}

function toast(message, { error = false, ms = 4500 } = {}) {
  let stack = $('toast-stack');
  if (!stack) {
    stack = document.createElement('div');
    stack.id = 'toast-stack';
    document.body.appendChild(stack);
  }
  const el = document.createElement('div');
  el.className = error ? 'toast toast-error' : 'toast';
  el.setAttribute('role', error ? 'alert' : 'status');
  el.textContent = message;
  el.title = 'Click to dismiss';
  const close = () => { el.classList.add('toast-out'); setTimeout(() => el.remove(), 500); };
  el.addEventListener('click', close);
  stack.appendChild(el);
  setTimeout(close, ms);
}

// Announce each failed command once, when it happens. Reloading the page
// does not replay it, and nothing older than a few minutes is shown.
const TOAST_MAX_AGE_S = 300;
function toastCommandErrors(status) {
  const last = status.state?.last_result;
  if (!last?.command_id) return;
  let seen = null;
  try { seen = sessionStorage.getItem('toasted-command'); } catch { /* storage off */ }
  if (seen === last.command_id) return;
  try { sessionStorage.setItem('toasted-command', last.command_id); } catch { /* storage off */ }
  const ageS = Date.now() / 1000 - (last.finished_at || 0);
  if (ageS > TOAST_MAX_AGE_S) return;
  const at = new Date((last.finished_at || 0) * 1000).toLocaleTimeString('en-US',
    { hour: 'numeric', minute: '2-digit', second: '2-digit', timeZone: 'America/New_York' });
  for (const r of last.results || []) {
    if (r.ok || !(r.errors || []).length) continue;
    toast(`${last.command} failed at ${r.broker} (${at}): ${r.errors[0]}`,
      { error: true, ms: 15000 });
  }
}

async function logoutIbkr() {
  if (!await askConfirm('Log out of IBKR?',
    '<p>IBKR accounts disappear from the dashboard; charts keep using Schwab.</p>')) return;
  await api('/api/logins/ibkr/logout', { method: 'POST' });
  refreshLogins();
}

$('login-paste-btn').addEventListener('click', submitPastedUrl);

// --- refresh ----------------------------------------------------------------

/** The accounts changed: have the server read them again now. */
function refresh() { Live.kick(); }

function onStatus(s) {
  window.__lastStatus = s;
  const scrollX = window.scrollX;
  const scrollY = window.scrollY;
  renderBanner(s);
  renderCombined(s.combined || {});
  renderSpreadControl(s.config || {});
  renderCancelButton(s);
  renderFundPanel(s);
  renderBrokers(s);
  window.renderStops?.();
  toastCommandErrors(s);
  const red = redAccounts(s);
  applyTradingBlock();

  const alerts = [];
  if (runningCommand) alerts.push(runningAlert(s));
  if (s.state?.mismatch) {
    alerts.push({
      level: 'error',
      html: `<strong>Brokers disagree.</strong> ${esc(s.state.mismatch.summary)}
             — trading is blocked until acknowledged.
             <button id="ack-btn" class="small danger">Acknowledge</button>`,
    });
  }
  if (!s.combined?.exposures_agree) {
    alerts.push({
      level: 'warn',
      html: '<strong>Exposure differs between brokers.</strong> Check each account on the <a href="#accounts">Accounts page</a>.',
    });
  }
  for (const [name, b] of red) {
    alerts.push({
      level: noAccountTradable ? 'error' : 'warn',
      html: `<strong>${esc(name)}: not tradable.</strong> ${esc(b.health.message)}
             — buy orders will skip this account.`,
    });
  }
  for (const w of s.environment_warnings || []) {
    alerts.push({ level: 'warn', html: esc(w) });
  }
  setAlerts(alerts);
  // Re-rendered sections can briefly change height; put the page back
  // exactly where the user had it.
  if (window.scrollX !== scrollX || window.scrollY !== scrollY) {
    window.scrollTo(scrollX, scrollY);
  }
  restoreReloadScroll();
}

function onLadder(body) {
  // Keep the every-second quotes over the ladder's slower ones.
  for (const [sym, e] of Object.entries(body.symbols || {})) {
    const q = liveQuotes[sym];
    if (q && (!e.quote || (q.timestamp || 0) > (e.quote.timestamp || 0))) e.quote = q;
  }
  window.__lastLadder = body;
  if (!busy) renderLadder(body);
}

// --- commands ---------------------------------------------------------------

// --- spread sliders ---------------------------------------------------------
// One slider per symbol, each in ticks of that symbol's own maximum spread:
// QQQ runs several cents wide at the open while PSQ is a penny wide, so they
// are never tied together. Each value is kept per browser; the defaults are
// the server's configured limits.

const SPREAD_MAX_TICKS = { long: 50, short: 10 };
const spreadDefaults = { long: null, short: null };
let spreadTickSize = 0.01;

const spreadSym = (which) => (which === 'long' ? longSymbol : shortSymbol);
const spreadKey = (which) => `spread_ticks_${spreadSym(which)}`;

function storedSpread(which) {
  try { return Number(localStorage.getItem(spreadKey(which))) || null; } catch { return null; }
}
function storeSpread(which, ticks) {
  try {
    if (ticks === null) localStorage.removeItem(spreadKey(which));
    else localStorage.setItem(spreadKey(which), String(ticks));
  } catch { /* storage unavailable: the slider still works for this page */ }
}

function renderSpreadControl(cfg) {
  spreadTickSize = cfg.tick_size || 0.01;
  for (const which of ['long', 'short']) {
    const def = cfg.max_spread_ticks?.[spreadSym(which)];
    if (!def) continue;
    const first = spreadDefaults[which] === null;
    spreadDefaults[which] = def;
    $(`spread-${which}-label`).textContent = spreadSym(which);
    const slider = $(`spread-${which}`);
    slider.max = String(Math.max(SPREAD_MAX_TICKS[which], def));
    if (first) slider.value = String(storedSpread(which) ?? def);
  }
  updateSpreadReadout();
}

/** Per-symbol overrides to send, or null when every slider is at default. */
function spreadOverrides() {
  const out = {};
  for (const which of ['long', 'short']) {
    const def = spreadDefaults[which];
    const ticks = Number($(`spread-${which}`).value);
    if (def && ticks !== def) out[spreadSym(which)] = ticks;
  }
  return Object.keys(out).length ? out : null;
}

function fmtSpread(ticks) {
  const dollars = ticks * spreadTickSize;
  return dollars < 1 ? `${+(dollars * 100).toFixed(1)}¢` : `$${dollars.toFixed(2)}`;
}

function updateSpreadReadout() {
  let allDefault = true;
  for (const which of ['long', 'short']) {
    const def = spreadDefaults[which];
    if (!def) continue;
    const ticks = Number($(`spread-${which}`).value);
    const isDefault = ticks === def;
    allDefault = allDefault && isDefault;
    const out = $(`spread-${which}-out`);
    out.textContent = `${fmtSpread(ticks)}${isDefault ? ' (default)' : ''}`;
    out.classList.toggle('spread-off-default', !isDefault);
  }
  $('spread-reset').disabled = allDefault || busy;
}

for (const which of ['long', 'short']) {
  $(`spread-${which}`).addEventListener('input', () => {
    const ticks = Number($(`spread-${which}`).value);
    storeSpread(which, ticks === spreadDefaults[which] ? null : ticks);
    updateSpreadReadout();
  });
}
$('spread-reset').addEventListener('click', () => {
  for (const which of ['long', 'short']) {
    if (!spreadDefaults[which]) continue;
    $(`spread-${which}`).value = String(spreadDefaults[which]);
    storeSpread(which, null);
  }
  updateSpreadReadout();
});

// --- cancel working orders ---------------------------------------------------

let workingOrderCount = 0;
let workingOrders = [];

/** Working QQQ/PSQ orders in tradable accounts: exactly what the button cancels. */
function renderCancelButton(status) {
  const syms = new Set([longSymbol, shortSymbol]);
  const open = Object.values(status.brokers || {})
    .filter((b) => !b.read_only)
    .flatMap((b) => b.open_orders || [])
    .filter((o) => ['PENDING', 'WORKING', 'PARTIALLY_FILLED'].includes(o.state));
  // QQQ/PSQ only: mutual fund orders are entered and cancelled on schwab.com.
  // Stops have their own panel and button, and these two leave them alone.
  const orders = open.filter((o) => syms.has(o.symbol) && !o.is_stop);
  workingOrders = orders;
  workingOrderCount = orders.length;
  $('btn-cancel-orders').disabled = busy || workingOrderCount === 0;
  $('btn-change-orders').disabled = orders.length === 0;
  $('btn-change-orders').textContent = orders.length
    ? `Change ${orders.length} working order${orders.length === 1 ? '' : 's'}`
    : 'Change working orders';
  $('btn-cancel-orders').textContent = workingOrderCount
    ? `Cancel ${workingOrderCount} working order${workingOrderCount === 1 ? '' : 's'}`
    : 'Cancel working orders';
  $('cancel-orders-note').textContent = workingOrderCount
    ? orders.map((o) => `${o.side} ${fmtNum(o.quantity)} ${o.symbol}`).join(' · ')
    : 'no working orders';
}

async function cancelWorkingOrders() {
  if (busy || !workingOrderCount) return;
  setBusy(true);
  try {
    const res = await api('/api/cancel-orders', { method: 'POST' });
    const b = res.body || {};
    const errors = Object.entries(b.results || {})
      .flatMap(([name, r]) => (r.errors || []).map((e) => `${name}: ${e}`));
    if (b.status === 'OK') {
      toast(`Cancelled ${b.cancelled} working order${b.cancelled === 1 ? '' : 's'}.`);
    } else if (b.status === 'LOCKED') {
      toast(`Not cancelled: a command is running. ${b.detail || ''}`, { error: true, ms: 10000 });
    } else {
      toast(`Cancelled ${b.cancelled || 0}; failed: ${errors.join('; ') || b.detail || res.status}`,
        { error: true, ms: 15000 });
    }
  } catch (err) {
    toast(String(err), { error: true });
  } finally {
    setBusy(false);
    refresh();
  }
}

$('btn-cancel-orders').addEventListener('click', cancelWorkingOrders);

// One price per symbol, applied to every working order in it, in every
// account. Like a single-order change, this works while a command runs.
async function changeWorkingOrders() {
  if (!workingOrders.length) return;
  const bySym = new Map();
  for (const o of workingOrders) {
    const g = bySym.get(o.symbol)
      || { sym: o.symbol, sides: new Set(), qty: 0, count: 0, limit: o.limit_price };
    g.sides.add(o.side);
    g.qty += o.quantity - (o.filled_quantity || 0);
    g.count += 1;
    bySym.set(o.symbol, g);
  }
  const groups = [...bySym.values()];
  const legs = groups.map((g) => {
    const side = [...g.sides].join(' & ');
    return { sym: g.sym, side: g.sides.size === 1 ? [...g.sides][0] : 'BUY',
      title: `${side} ${fmtNum(g.qty)} ${g.sym} — ${g.count} order${g.count === 1 ? '' : 's'}` };
  });
  const start = Object.fromEntries(groups.map((g) => [g.sym, g.limit]));
  const prices = await pickPrices(
    `Change ${workingOrders.length} working order${workingOrders.length === 1 ? '' : 's'}`,
    'Every working order in each symbol, in every account, is replaced at the price you set '
    + 'for the shares still unfilled.', legs, { start });
  if (!prices) return;
  const res = await api('/api/orders/price', {
    method: 'POST', body: JSON.stringify({ limit_prices: prices }) });
  const b = res.body || {};
  const n = (b.changed || []).length;
  if (res.status === 200) {
    toast(`Changed ${n} order${n === 1 ? '' : 's'}: `
      + Object.entries(prices).map(([s, p]) => `${s} @ ${fmtTick(p)}`).join(', '));
  } else {
    toast(`Changed ${n}; failed: ${(b.errors || []).join('; ') || b.detail || res.status}`,
      { error: true, ms: 15000 });
  }
  refresh();
}
$('btn-change-orders').addEventListener('click', changeWorkingOrders);

const COMMAND_BUTTONS = ['btn-long', 'btn-short', 'btn-flat'];

function setBusy(state) {
  busy = state;
  for (const id of COMMAND_BUTTONS) $(id).disabled = state;
  $('btn-cancel-orders').disabled = state || workingOrderCount === 0;
  for (const btn of document.querySelectorAll(
    '.rung, .buy-btn, .buy-now-btn, .step-btn, .reset-btn')) {
    btn.disabled = state || (btn.classList.contains('buy-now-btn')
      && !Number(btn.dataset.price));
  }
  applyTradingBlock();
  window.renderStops?.();
}

function askConfirm(title, body) {
  return new Promise((resolve) => {
    $('modal-title').textContent = title;
    $('modal-body').innerHTML = body;
    $('modal').classList.remove('hidden');
    $('modal').querySelector('.modal-box').scrollTop = 0;
    const close = (value) => {
      $('modal').classList.add('hidden');
      $('modal-confirm').onclick = null;
      $('modal-cancel').onclick = null;
      resolve(value);
    };
    $('modal-confirm').onclick = () => close(true);
    $('modal-cancel').onclick = () => close(false);
  });
}

// --- extended hours: you choose the limit ------------------------------------
// Outside the regular session the book is thin, so GO LONG / GO SHORT run only
// at prices typed here. The server refuses them without one, too.

function needsChosenLimit(command) {
  const s = window.__lastStatus || {};
  return ['GO_LONG', 'GO_SHORT', 'GO_FLAT'].includes(command)
    && s.market?.session === 'extended'
    && s.config?.extended_hours_require_limit !== false;
}

function pickQuote(sym) {
  const lq = window.__lastLadder?.symbols?.[sym]?.quote;
  if (lq && (lq.bid > 0 || lq.ask > 0)) return lq;
  for (const b of Object.values(window.__lastStatus?.brokers || {})) {
    const q = b.quotes?.[sym];
    if (q && (q.bid > 0 || q.ask > 0)) return q;
  }
  return {};
}

const heldAnywhere = (sym) => Object.values(window.__lastStatus?.brokers || {})
  .some((b) => !b.read_only && qty(b, sym) > 0);

const sharesHeld = (sym) => Object.values(window.__lastStatus?.brokers || {})
  .filter((b) => !b.read_only).reduce((n, b) => n + qty(b, sym), 0);

/** Orders are priced in whole ticks of the order tick, not the ladder's. */
const orderTick = () => Number(window.__lastStatus?.config?.tick_size) || 0.01;
/** Furthest the CHASE box may move a price, in cents (CHASE_MAX_TICKS_<SYM>). */
const chaseCents = (sym) =>
  Number(window.__lastStatus?.config?.chase_max_ticks?.[sym] ?? 0) * orderTick() * 100;
const fmtTick = (p) => (Number.isFinite(p) && p > 0 ? p.toFixed(2) : '');

/**
 * The ladder's levels (high/low of day, legs, steps from each) that make
 * sense as a resting price for this side: below the ask for a buy, above
 * the bid for a sell. Snapped to the order tick, nearest the market first.
 */
function channelPrices(sym, side) {
  const q = pickQuote(sym);
  const tick = orderTick();
  const seen = new Map();
  for (const r of window.__lastLadder?.symbols?.[sym]?.rungs || []) {
    const price = snapToTick(r.price, tick);
    const resting = side === 'BUY' ? (!q.ask || price < q.ask) : (!q.bid || price > q.bid);
    if (!resting || seen.has(price.toFixed(2))) continue;
    seen.set(price.toFixed(2), { price, label: r.label, anchor: r.offset_steps === 0 });
  }
  const list = [...seen.values()];
  list.sort((a, b) => (side === 'BUY' ? b.price - a.price : a.price - b.price));
  return list.slice(0, 12);
}

/**
 * One price picker per leg, laid out like the ladder card.
 * legs: [{ sym, side: 'BUY'|'SELL', title }]. Resolves {SYM: price} or null.
 * Defaults: a buy starts at the bid and waits there, like the ladder; a sell
 * starts at the bid so it fills, because an unfilled sell is cancelled at the
 * fill timeout. Every default is one click away from any other price.
 */
/** Cents past the ask (buy) or under the bid (sell) offered as fill-now picks. */
const CHASE_CENTS = [1, 2, 3, 5, 10, 15, 20, 30, 50];

// With offerChase, each leg has a CHASE box, unticked every time the picker
// opens. Only a ticked one lets the server move that unfilled price toward
// the market; the ticked symbols ride on the result as a non-enumerable
// `chase` list, so the {SYM: price} shape is unchanged everywhere else.
function pickPrices(title, intro, legs, { allowAuto = false, start = {}, offerChase = false } = {}) {
  const tick = orderTick();
  // A leg follows the market (its price box tracks the bid) until you touch
  // it: type, step, or click a chip or rung.
  const touched = new Set(Object.keys(start));
  const marketDefault = (sym) => {
    if (start[sym]) return snapToTick(start[sym], tick);
    const q = pickQuote(sym);
    const fromMarket = q.bid || q.last;
    return fromMarket ? snapToTick(fromMarket, tick) : 0;
  };
  const marketHtml = (leg) => {
    const q = pickQuote(leg.sym);
    const mid = q.bid > 0 && q.ask > 0 ? (q.bid + q.ask) / 2 : 0;
    const chip = (label, price) => price > 0
      ? `<button class="small pick-chip" data-sym="${esc(leg.sym)}"
           data-price="${snapToTick(price, tick)}">${label} ${fmtTick(snapToTick(price, tick))}</button>`
      : '';
    const rungs = channelPrices(leg.sym, leg.side).map((c) =>
      `<button class="pick-rung" data-sym="${esc(leg.sym)}" data-price="${c.price}">
         <span class="rung-price">${fmtTick(c.price)}</span>
         <span class="rung-label">${esc(c.label)}</span>
         ${c.anchor ? '<span class="pill pill-anchor">LEVEL</span>' : ''}
       </button>`).join('');
    // Marketable prices for a fast market: past the ask for a buy, under
    // the bid for a sell, so the order still fills after the quote moves.
    const edge = leg.side === 'BUY' ? q.ask : q.bid;
    const dir = leg.side === 'BUY' ? 1 : -1;
    const chase = edge > 0 ? CHASE_CENTS.map((c) => {
      const price = snapToTick(edge + dir * c / 100, tick);
      return price > 0 ? `<button class="pick-rung pick-chase" data-sym="${esc(leg.sym)}" data-price="${price}">
         <span class="rung-price">${fmtTick(price)}</span>
         <span class="rung-label">${leg.side === 'BUY' ? 'Ask +' : 'Bid −'}${fmtTick(c / 100)}</span>
       </button>` : '';
    }).join('') : '';
    return `<div class="pick-chips">${chip('Bid', q.bid)}${chip('Mid', mid)}${chip('Ask', q.ask)}${chip('Last', q.last)}</div>
      <div class="order-hint pick-hint" id="pick-hint-${esc(leg.sym)}"></div>
      ${chase ? `<div class="pick-sub muted">Fill now — ${leg.side === 'BUY' ? 'above the ask' : 'below the bid'}</div>
        <div class="pick-rungs">${chase}</div>` : ''}
      ${rungs ? `<div class="pick-sub muted">Wait — ${leg.side === 'BUY' ? 'below the ask' : 'above the bid'}</div>
        <div class="pick-rungs">${rungs}</div>` : ''}`;
  };
  const legHtml = legs.map((leg) => `<div class="pick-leg">
      <div class="pick-head"><strong>${esc(leg.title)}</strong></div>
      <div class="order-row">
        <button class="small pick-step" data-sym="${esc(leg.sym)}" data-dir="-1" title="Down one tick">−</button>
        <input class="pick-input" data-sym="${esc(leg.sym)}" inputmode="decimal"
          autocomplete="off" value="${fmtTick(marketDefault(leg.sym))}">
        <button class="small pick-step" data-sym="${esc(leg.sym)}" data-dir="1" title="Up one tick">+</button>
      </div>
      ${offerChase ? `<label class="pick-chase-opt">
        <input type="checkbox" class="pick-chase-on" data-sym="${esc(leg.sym)}">
        <strong>CHASE ${esc(leg.sym)}</strong>
        <span class="muted">if unfilled, move ${leg.side === 'BUY' ? 'up' : 'down'} toward the market,
          a cent every 2s (or straight to the ${leg.side === 'BUY' ? 'ask' : 'bid'} if it is further), at most ${chaseCents(leg.sym) > 0 ? Math.round(chaseCents(leg.sym)) + '¢' : 'the configured limit'} from your price.
          Unticked: your price never moves.</span>
      </label>` : ''}
      <div class="pick-market" data-sym="${esc(leg.sym)}">${marketHtml(leg)}</div>
    </div>`).join('');

  return new Promise((resolve) => {
    const box = $('modal').querySelector('.modal-box');
    const confirmText = $('modal-confirm').textContent;
    box?.classList.add('modal-wide');
    $('modal-title').textContent = title;
    $('modal-body').innerHTML = `<p class="muted">${intro}</p>${legHtml}
      ${allowAuto ? `<div class="pick-auto"><button class="small" id="pick-auto">Automatic price instead</button>
        <span class="muted">the app prices it off the live quote and reprices until it fills</span></div>` : ''}
      <div class="muted pick-age" id="pick-age"></div>
      <div id="limit-error" class="trading-msg"></div>`;
    $('modal').classList.remove('hidden');

    const input = (sym) => $('modal-body').querySelector(`.pick-input[data-sym="${CSS.escape(sym)}"]`);
    const read = () => {
      const out = {};
      for (const leg of legs) out[leg.sym] = Number(input(leg.sym).value);
      return out;
    };
    const chasing = () => legs.map((leg) => leg.sym).filter((sym) =>
      $('modal-body').querySelector(`.pick-chase-on[data-sym="${CSS.escape(sym)}"]`)?.checked);
    const update = () => {
      const prices = read();
      for (const leg of legs) {
        const p = prices[leg.sym];
        const q = pickQuote(leg.sym);
        const hint = $(`pick-hint-${leg.sym}`);
        hint.className = 'order-hint pick-hint';
        if (!(p > 0)) { hint.textContent = 'enter a price'; hint.classList.add('order-hint-bad'); continue; }
        const fills = leg.side === 'BUY' ? q.ask > 0 && p >= q.ask : q.bid > 0 && p <= q.bid;
        const gap = leg.side === 'BUY' ? q.ask - p : p - q.bid;
        hint.textContent = fills
          ? `fills now: ${leg.side === 'BUY' ? 'at or above the ask' : 'at or below the bid'}`
          : `waits: ${fmtTick(gap)} ${leg.side === 'BUY' ? 'below the ask' : 'above the bid'}`;
        if (fills) hint.classList.add('order-hint-warn');
        for (const el of $('modal-body').querySelectorAll(`[data-sym="${CSS.escape(leg.sym)}"][data-price]`)) {
          el.classList.toggle('pick-on', Math.abs(Number(el.dataset.price) - p) < tick / 2);
        }
      }
      $('modal-confirm').textContent = legs.map((leg) =>
        `${leg.side === 'BUY' ? 'Buy' : 'Sell'} ${leg.sym} ${prices[leg.sym] > 0 ? '@ ' + fmtTick(prices[leg.sym]) : ''}`
        + (chasing().includes(leg.sym) ? ' + CHASE' : ''))
        .join(' · ');
    };
    const set = (sym, price) => {
      touched.add(sym);
      input(sym).value = fmtTick(snapToTick(price, tick));
      update();
    };
    const step = (sym, dir) => {
      const cur = Number(input(sym).value) || marketDefault(sym);
      if (cur) set(sym, cur + dir * tick);
    };
    // Re-draw quotes, chips and rungs from fresh data while the box is open.
    const redraw = () => {
      for (const leg of legs) {
        const pane = $('modal-body').querySelector(`.pick-market[data-sym="${CSS.escape(leg.sym)}"]`);
        if (pane) pane.innerHTML = marketHtml(leg);
        if (!touched.has(leg.sym)) {
          const p = marketDefault(leg.sym);
          const el = input(leg.sym);
          const allSelected = document.activeElement === el
            && el.selectionStart === 0 && el.selectionEnd === el.value.length;
          if (p) el.value = fmtTick(p);
          if (allSelected) el.select();   // typing still replaces the price
        }
      }
      const at = quotesAt || window.__lastLadder?.generated_at;
      $('pick-age').textContent = at
        ? `Quotes as of ${new Date(at * 1000).toLocaleTimeString()} · updating live` : '';
      update();
    };
    let live = true;
    let quotesAt = 0;
    const stopQuotes = Live.watch('quotes', (body) => {
      const ladder = window.__lastLadder || (window.__lastLadder = { symbols: {} });
      ladder.symbols = ladder.symbols || {};
      for (const [sym, e] of Object.entries(body.symbols || {})) {
        if (!e.quote) continue;
        ladder.symbols[sym] = { ...(ladder.symbols[sym] || {}), quote: e.quote };
      }
      quotesAt = body.generated_at;
      if (live) redraw();
    });
    const stopLadder = Live.watch('ladder', () => { if (live) redraw(); });
    const close = (value) => {
      live = false;
      stopQuotes();
      stopLadder();
      $('modal').classList.add('hidden');
      box?.classList.remove('modal-wide');
      $('modal-confirm').textContent = confirmText;
      $('modal-confirm').onclick = null;
      $('modal-cancel').onclick = null;
      $('modal-body').onclick = null;
      resolve(value);
    };
    const submit = () => {
      const prices = read();
      const missing = legs.find((leg) => !(prices[leg.sym] > 0));
      if (missing) { $('limit-error').textContent = `Enter a price for ${missing.sym}.`; return; }
      if (offerChase) Object.defineProperty(prices, 'chase', { value: chasing() });
      close(prices);
    };

    // Delegated, because the chips and rungs are re-drawn on every update.
    $('modal-body').onclick = (e) => {
      if (e.target.closest('#pick-auto')) { close({}); return; }
      const pick = e.target.closest('.pick-chip, .pick-rung');
      if (pick) { set(pick.dataset.sym, Number(pick.dataset.price)); return; }
      const stepBtn = e.target.closest('.pick-step');
      if (stepBtn) step(stepBtn.dataset.sym, Number(stepBtn.dataset.dir));
    };
    for (const el of $('modal-body').querySelectorAll('.pick-chase-on')) {
      el.addEventListener('change', update);
    }
    for (const el of $('modal-body').querySelectorAll('.pick-input')) {
      el.addEventListener('input', () => { touched.add(el.dataset.sym); update(); });
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') submit();
        else if (e.key === 'Escape') close(null);
        else if (e.key === 'ArrowUp') { e.preventDefault(); step(el.dataset.sym, 1); }
        else if (e.key === 'ArrowDown') { e.preventDefault(); step(el.dataset.sym, -1); }
      });
    }
    $('modal-confirm').onclick = submit;
    $('modal-cancel').onclick = () => close(null);
    redraw();
    const first = $('modal-body').querySelector('.pick-input');
    // On a phone, focusing it would open the keyboard over the prices.
    if (HAS_MOUSE) { first?.focus({ preventScroll: true }); first?.select(); }
    if (box) box.scrollTop = 0;   // the title, so it is plain which order this is
  });
}

/**
 * Resolves {SYM: price}, {} for automatic pricing, or null if cancelled.
 * Every command goes through here, so each one is confirmed and can always
 * take a limit you choose. Only extended hours insists on one.
 */
async function askLimits(command) {
  const required = needsChosenLimit(command);
  const opts = { allowAuto: !required, offerChase: true };
  const how = required ? 'Extended hours: ' : '';
  if (command === 'GO_FLAT') {
    const held = [longSymbol, shortSymbol].filter(heldAnywhere);
    if (!held.length) {
      return await askConfirm('Confirm GO FLAT',
        '<p>Nothing is held, so nothing will be sold.</p>') ? {} : null;
    }
    return pickPrices('GO FLAT: set your sell prices',
      `${how}each sell goes in at exactly the price you choose and stays working `
      + 'until it fills. Change or cancel it any time from its account card.',
      held.map((sym) => ({ sym, side: 'SELL', title: `Sell all ${sym} (${fmtNum(sharesHeld(sym))} shares)` })),
      opts);
  }
  const target = command === 'GO_LONG' ? longSymbol : shortSymbol;
  const other = command === 'GO_LONG' ? shortSymbol : longSymbol;
  const legs = [];
  if (heldAnywhere(other)) {
    legs.push({ sym: other, side: 'SELL', title: `1. Sell all ${other} (${fmtNum(sharesHeld(other))} shares)` });
  }
  legs.push({ sym: target, side: 'BUY', title: `${legs.length ? '2. ' : ''}Buy ${target} with the cash` });
  return pickPrices(`${command.replace('_', ' ')}: set your price${legs.length > 1 ? 's' : ''}`,
    `${how}orders go in at exactly the prices you choose and stay working until they fill. `
    + 'Change or cancel any of them from its account card.'
    + (legs.length > 1 ? ' The sell must fill first: if it has not filled in 90s it keeps working, '
      + 'nothing is bought, and you press this button again once it has.' : ''),
    legs, opts);
}

let runningCommand = null;   // { command, limits, startedAt } while one is in flight

/** What the running command has working right now, from the account cards' data. */
function runningAlert(status) {
  const { command, startedAt } = runningCommand;
  const secs = Math.round((Date.now() - startedAt) / 1000);
  const orders = Object.entries(status.brokers || {}).flatMap(([name, b]) =>
    (b.open_orders || [])
      .filter((o) => ['PENDING', 'WORKING', 'PARTIALLY_FILLED'].includes(o.state))
      .map((o) => `${esc(name)}: ${esc(o.side)} ${fmtNum(o.quantity - (o.filled_quantity || 0))} `
        + `${esc(o.symbol)} @ ${fmtTick(o.limit_price)} ${esc(o.state)}`));
  const timeout = status.config?.order_fill_timeout_seconds || 90;
  return {
    level: 'warn',
    html: `<strong>${esc(command.replace('_', ' '))} running — ${secs}s of ${timeout}s.</strong> `
      + (orders.length
        ? `Live at the broker now:<br>${orders.join('<br>')}`
        : 'No order showing at the broker yet (the accounts refresh every 10s).')
      + (orders.length ? '<br>Change or cancel any of them from its card on the <a href="#accounts">Accounts page</a>.' : ''),
  };
}

// --- one working order: cancel it --------------------------------------
// Always available, even while a command runs. Price changes go through
// changeWorkingOrders, which moves every working order at once.

async function orderAction(btn) {
  const { broker, id, sym, side } = btn.dataset;
  const qty = Number(btn.dataset.qty);
  const limit = Number(btn.dataset.limit);
  const what = `${side} ${fmtNum(qty)} ${sym} @ ${fmtTick(limit)} in ${broker}`;
  if (!await askConfirm('Cancel this order?', `<p>${esc(what)}</p>
      <p>Cancels this one order. Nothing else is touched.</p>`)) return;
  const res = await api('/api/order/cancel', {
    method: 'POST', body: JSON.stringify({ broker, order_id: id }) });
  if (res.status === 200) toast(`Cancelled: ${what}`);
  else toast(`Cancel failed: ${res.body?.detail || res.status}`, { error: true, ms: 10000 });
  refresh();
}
// Mark an account mutual-fund only (FUND buttons) or back to QQQ/PSQ.
$('brokers').addEventListener('change', async (e) => {
  const box = e.target.closest('.fund-only-toggle');
  if (!box) return;
  const broker = box.dataset.broker;
  const want = box.checked;
  const ok = await askConfirm(
    want ? 'Mark as mutual-fund only?' : 'Back to QQQ / PSQ?',
    want
      ? `<p>${esc(broker)} will no longer take ${esc(longSymbol)}/${esc(shortSymbol)} orders.
         The FUND buttons show its ${esc(fundLongSymbol)} / ${esc(fundShortSymbol)} orders to enter by hand.</p>`
      : `<p>${esc(broker)} will take ${esc(longSymbol)}/${esc(shortSymbol)} orders from
         GO LONG / GO SHORT / GO FLAT again.</p>`);
  if (!ok) { box.checked = !want; return; }
  const res = await api('/api/accounts/fund-only', {
    method: 'POST', body: JSON.stringify({ broker, fund_only: want }) });
  if (res.status === 200) toast(`${broker}: ${want ? 'mutual funds only' : `${longSymbol}/${shortSymbol}`}`);
  else {
    box.checked = !want;
    toast(`Could not change ${broker}: ${res.body?.detail || res.status}`, { error: true, ms: 10000 });
  }
  refresh();
});
$('brokers').addEventListener('click', (e) => {
  const btn = e.target.closest('.order-act');
  if (!btn) return;
  if (btn.dataset.act === 'price') changeWorkingOrders();
  else orderAction(btn);
});

async function sendCommand(command) {
  if (busy) return;
  const requestId = `${command}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const body = { command, request_id: requestId };
  const spreads = spreadOverrides();
  if (spreads) body.max_spread_ticks = spreads;
  const limits = await askLimits(command);
  if (!limits) return;
  if (Object.keys(limits).length) body.limit_prices = limits;
  if (limits.chase?.length) body.chase = limits.chase;
  setBusy(true);
  runningCommand = { command, limits, startedAt: Date.now() };
  // Show the orders as soon as they are in, not on the next 10s tick.
  const early = [setTimeout(refresh, 3000), setTimeout(refresh, 6000)];
  try {
    let res = await api('/api/command', { method: 'POST', body: JSON.stringify(body) });

    if (res.status === 409 && res.body.status === 'CONFIRMATION_REQUIRED') {
      const ok = await askConfirm(
        `Confirm ${command.replace('_', ' ')}`,
        `<strong>This is a LIVE order and will deploy the whole account.</strong>
         <br><br>${esc(res.body.detail)}`,
      );
      if (!ok) { setBusy(false); return; }
      res = await api('/api/command', {
        method: 'POST',
        body: JSON.stringify({ ...body, confirm_token: res.body.confirm_token }),
      });
    }

    reportResult(command, res);
  } catch (err) {
    setAlerts([{ level: 'error', html: esc(String(err)) }]);
  } finally {
    early.forEach(clearTimeout);
    runningCommand = null;
    setBusy(false);
    refresh();
  }
}

function reportResult(command, res) {
  const b = res.body || {};
  if (b.status === 'OK') {
    const lines = (b.results || [])
      .map((r) => `${r.broker}: ${r.exposure_before} → ${r.exposure_after}` +
        (r.last_execution_price ? `, ${r.shares} @ ${fmtMoney(r.last_execution_price)}` : '') +
        (r.warnings || []).filter((w) => /working at|placed|left pending|proceeds|already/.test(w))
          .map((w) => ` · ${esc(w)}`).join(''))
      .join('<br>');
    setResult({ level: 'ok', html: `<strong>${command} complete.</strong><br>${lines}` });
    return;
  }
  if (b.status === 'PARTIAL') {
    const lines = (b.results || [])
      .map((r) => `${r.broker}: ${r.ok ? 'OK' : 'FAILED — ' + (r.errors || []).map(esc).join('; ')}`)
      .join('<br>');
    setResult({
      level: 'error',
      html: `<strong>${command} PARTIALLY completed — the brokers are not in the `
        + `same state.</strong><br>${lines}`,
    });
    return;
  }
  const detail = b.detail
    || (b.results || []).flatMap((r) => r.errors || []).map(esc).join('<br>')
    || JSON.stringify(b).slice(0, 400);
  setResult({ level: 'error', html: `<strong>${command} — ${esc(b.status || res.status)}</strong><br>${detail}` });
}

for (const id of COMMAND_BUTTONS) {
  $(id).addEventListener('click', (e) =>
    sendCommand(e.currentTarget.dataset.command));
}
$('btn-refresh').addEventListener('click', refresh);

// --- mutual-fund accounts: the orders to enter by hand -----------------------
// Schwab's API cannot place mutual fund orders, so the FUND buttons only read
// each fund account and show what to enter on schwab.com. Nothing is sent.

function showInfo(title, body) {
  const box = document.querySelector('#modal .modal-box');
  box?.classList.add('modal-plan');
  $('modal-confirm').classList.add('hidden');
  $('modal-cancel').textContent = 'Close';
  return askConfirm(title, body).finally(() => {
    box?.classList.remove('modal-plan');
    $('modal-confirm').classList.remove('hidden');
    $('modal-cancel').textContent = 'Cancel';
  });
}

function fundStepRow(name, step) {
  const amount = step.action === 'BUY'
    ? `<strong>${fmtMoney(step.dollars)}</strong>`
    : `<strong>All shares</strong> (${fmtNum(step.shares, 3)}, about ${fmtMoney(step.dollars)})`;
  const est = step.action === 'BUY' && step.shares != null ? `≈ ${fmtNum(step.shares, 3)} sh` : '';
  return `<tr><td>${esc(name)}</td>
    <td class="${step.action === 'BUY' ? 'pos' : 'neg'}">${esc(step.action)}</td>
    <td><strong>${esc(step.symbol)}</strong></td><td class="num">${amount}</td>
    <td class="num muted">${est}</td></tr>`;
}

function renderFundPlan(p) {
  const title = p.side === 'flat' ? 'FUND FLAT' : `FUND ${p.side.toUpperCase()}`;
  const rows = [];
  const notes = [];
  for (const a of p.accounts) {
    if (a.error) { notes.push(`<li><strong>${esc(a.broker)}:</strong> could not read: ${esc(a.error)}</li>`); continue; }
    for (const st of a.steps) rows.push(fundStepRow(a.broker, st));
    if (!a.steps.length) rows.push(`<tr><td>${esc(a.broker)}</td><td colspan="4" class="muted">nothing to enter</td></tr>`);
    for (const n of a.notes) notes.push(`<li><strong>${esc(a.broker)}:</strong> ${esc(n)}</li>`);
  }
  const navs = Object.entries(p.navs || {}).filter(([, v]) => v)
    .map(([k, v]) => `${esc(k)} ${fmtMoney(v)}`).join(' · ');
  const late = p.after_cutoff
    ? `<p class="neg"><strong>It is past the ${esc(p.cutoff)} ET cutoff (${esc(p.now_eastern)}).</strong>
       An order entered now prices at the next trading day's close.</p>` : '';
  const body = `${late}
    <p>Enter these on schwab.com (Trade → Mutual Funds). Nothing has been placed.
       Each fills at the closing NAV; enter before ${esc(p.cutoff)} ET.</p>
    <table class="fund-plan"><thead><tr><th>Account</th><th>Action</th><th>Fund</th>
      <th class="num">Amount</th><th class="num">Est.</th></tr></thead>
      <tbody>${rows.join('')}</tbody></table>
    ${navs ? `<p class="muted">Last NAV: ${navs}. Share counts are estimates; buys are by dollar amount
       (cash less the buffer).</p>` : ''}
    ${notes.length ? `<ul class="fund-notes">${notes.join('')}</ul>` : ''}`;
  return { title, body };
}

async function showFundPlan(side) {
  const btns = document.querySelectorAll('[data-fund-side]');
  btns.forEach((b) => { b.disabled = true; });
  try {
    const res = await api(`/api/fund-plan?side=${encodeURIComponent(side)}`);
    if (res.status !== 200) {
      toast(`Fund plan failed: ${res.body.error || res.body.detail || res.status}`, { error: true });
      return;
    }
    const { title, body } = renderFundPlan(res.body);
    await showInfo(title, body);
  } finally {
    btns.forEach((b) => { b.disabled = false; });
  }
}

for (const btn of document.querySelectorAll('[data-fund-side]')) {
  btn.addEventListener('click', (e) => showFundPlan(e.currentTarget.dataset.fundSide));
}

renderRangePicker();
// Everything below arrives by itself; see live.js.
Live.watch('version', checkVersion);
Live.watch('status', onStatus);
Live.watch('ladder', onLadder);
Live.watch('holdings', renderHoldings);
Live.watch('audit', (body) => renderEvents(body.events || []));
Live.watch('performance', (body) => { renderChart(body); renderReturns(body); });
Live.watch('logins', renderLogins);
Live.watch('quotes', onQuotes);
refreshCandles();

function startLive() { Live.start(TOKEN, { badToken: showTokenPrompt }); }
if (TOKEN) startLive(); else showTokenPrompt();
