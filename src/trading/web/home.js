'use strict';
// The dashboard page: one sentence on where things stand, then a tile per
// section with its key detail. Pointing at a tile swaps in more; on a phone the
// first tap does that and the second opens the page. Everything here is read
// from what app.js already receives. Nothing on this page sends an order
// except the GO buttons, which are app.js's own.

const homeSub = (n, word) => `${fmtNum(n)} ${word}${n === 1 ? '' : 's'}`;
const homeKv = (rows) => `<dl class="tile-kv">${rows.filter(Boolean).map(([k, v]) =>
  `<div><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>`;
const homePill = (x) => `<span class="pill pill-${esc(x || 'UNKNOWN')}">${esc(x || 'UNKNOWN')}</span>`;
const homeTime = (ts) => new Date(ts * 1000).toLocaleString('en-US', {
  timeZone: ET_ZONE, hour: 'numeric', minute: '2-digit',
  ...(Date.now() / 1000 - ts > 64800 ? { month: 'short', day: 'numeric' } : {}) });
const homeShares = (n) => fmtNum(n, n % 1 ? 3 : 0);
const LOADING = { big: '…', sub: 'loading' };

function homeOrders(status) {
  const open = Object.values(status.brokers || {}).filter((b) => !b.read_only)
    .flatMap((b) => b.open_orders || [])
    .filter((o) => ['PENDING', 'WORKING', 'PARTIALLY_FILLED'].includes(o.state));
  return { stops: open.filter((o) => o.is_stop), working: open.filter((o) => !o.is_stop) };
}

/** Each distinct stop once: "Exit QQQ" -> its prices. */
function homeStops(stops) {
  const out = new Map();
  for (const o of stops) {
    const name = `${o.side === 'SELL' ? 'Exit' : 'Enter'} ${o.symbol}`;
    out.set(name, new Set([...(out.get(name) || []), fmtPrice(o.stop_price)]));
  }
  return [...out].map(([name, prices]) => [name, [...prices].join(', ')]);
}

const homeQuote = (sym) => liveQuotes[sym] || pickQuote(sym);
const homeBidAsk = (sym) => {
  const q = homeQuote(sym);
  const tick = window.__lastLadder?.symbols?.[sym]?.tick;
  return q.bid > 0 && q.ask > 0 ? `${fmtPrice(q.bid, tick)} / ${fmtPrice(q.ask, tick)}` : '—';
};

// --- Study tile: the same zones as the Study page's "now" -----------------------
const homeZones = { raw: null, long: {}, rows: [] };

function zoneNow(tf, bars, t) {
  const last = bars[bars.length - 1];
  if (last && last.end > t && last.ts <= t && last.zone !== undefined) return last;   // still forming
  const done = bars.filter((b) => b.end <= t).pop();
  return done && done.zone !== undefined && t - done.end <= staleAfter(tf) ? done : null;
}

function readZones() {
  if (!homeZones.raw) return;
  const raw = {};
  for (const { tf, size } of TFS) {
    const fresh = homeZones.raw[size] || [];
    const older = (homeZones.long[size] || []).filter((r) => !fresh.length || r[0] < fresh[0][0]);
    raw[tf] = [...older, ...fresh];
  }
  const rth = stored('study-session', 'ext') === 'rth';
  const rows = rth ? rthRows(raw) : raw;
  const now = Date.now() / 1000;
  homeZones.rows = TFS.map(({ tf }) => ({ tf, bar: zoneNow(tf, features(tf, rows[tf], rth), now) }));
}

function followZones() {
  // Three weeks covers every timeframe up to daily; weeks and months need
  // more than the feed carries, so their older bars are read once.
  Live.watch(`recent?symbol=${encodeURIComponent(longSymbol)}&days=21`, (body) => {
    homeZones.raw = body.series;
    readZones();
    drawHomeSoon();
  });
  for (const [size, days] of [['1w', 320], ['1mo', 1100], ['1d', 90]]) {
    api(`/api/candles?symbol=${encodeURIComponent(longSymbol)}&bar_size=${size}&days=${days}&refresh=false&all_hours=true`)
      .then(({ body }) => { homeZones.long[size] = body.bars || []; readZones(); drawHomeSoon(); })
      .catch(() => { /* those rows say "no data" */ });
  }
}

const zoneGauge = ({ tf, bar }) => {
  if (!bar) return `<div class="tile-zone"><b>${tf}</b><span></span><span>no data</span><span></span></div>`;
  const at = (Math.max(-2, Math.min(2, bar.z)) + 2) / 4 * 100;
  return `<div class="tile-zone"><b>${tf}</b><span class="tile-gauge"><i style="left:${at}%;background:${ZCOL[bar.zone]}"></i></span>
    <span>${ZNAME[bar.zone]}</span><span>${bar.dir === undefined ? '' : ARROW[bar.dir].replace(/>\S+ /, '>')}</span></div>`;
};

/** The newest candles of the traded symbol, at the Charts page's own bar size. */
function homeCandles() {
  const bars = (candleData[longSymbol]?.bars || []).slice(-60);
  if (bars.length < 2) return '';
  const w = 320, h = 84, step = w / bars.length;
  const lo = Math.min(...bars.map((b) => b[3])), hi = Math.max(...bars.map((b) => b[2]));
  const y = (p) => 2 + (hi - p) / (hi - lo || 1) * (h - 4);
  return `<svg class="tile-chart" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">${bars.map(([, o, hh, l, c], i) => {
    const x = (i + 0.5) * step;
    return `<g class="${c >= o ? 'up' : 'dn'}"><line x1="${x}" x2="${x}" y1="${y(hh)}" y2="${y(l)}"/><rect x="${x - step * 0.35}" width="${step * 0.7}" y="${y(Math.max(o, c))}" height="${Math.max(1, Math.abs(y(o) - y(c)))}"/></g>`;
  }).join('')}</svg>`;
}

// --- one entry per tile: {big, sub, tone, art, more} -----------------------------
const TILES = {
  trading(s) {
    if (!s) return LOADING;
    const g = s.combined?.groups || {};
    const { stops, working } = homeOrders(s);
    const side = g.etf?.exposure;
    const sym = { LONG: longSymbol, SHORT: shortSymbol }[side];
    const quotes = [longSymbol, shortSymbol].map((x) => [`${esc(x)} bid / ask`, homeBidAsk(x)]);
    return {
      big: esc(sym ? `${side} ${sym}` : side || 'UNKNOWN'), tone: { LONG: 'pos', SHORT: 'neg' }[side] || '',
      sub: `${stops.length ? homeSub(stops.length, 'stop') : 'no stops'} · ${working.length ? homeSub(working.length, 'working order') : 'no working orders'}`,
      art: homeKv(quotes),
      more: homeKv([[`${esc(longSymbol)}/${esc(shortSymbol)} accounts`, homePill(side)],
        g.funds?.accounts ? ['Mutual-fund accounts', homePill(g.funds.exposure)] : null,
        ...(stops.length ? homeStops(stops).map(([n, p]) => [`${esc(n)} stop`, p]) : [['Stops', 'none']]),
        ['Working orders', working.length ? [...new Set(working.map((o) => `${esc(o.side)} ${esc(o.symbol)} @ ${fmtPrice(o.limit_price)}`))].join('<br>') : 'none'],
        ...quotes]),
    };
  },
  charts() {
    const q = homeQuote(longSymbol);
    const day = window.__lastLadder?.symbols?.[longSymbol]?.session;
    const price = q.last > 0 ? q.last : q.bid;
    return {
      big: price > 0 ? fmtPrice(price) : '—',
      sub: `${esc(longSymbol)} last${day?.complete ? ` · low ${day.day_low.toFixed(2)}, high ${day.day_high.toFixed(2)}` : ''}`,
      art: homeCandles(),
      more: homeCandles() + homeKv(candleSymbols().map((sym) => {
        const x = homeQuote(sym);
        const p = x.last > 0 ? x.last : x.bid;
        return [esc(sym), p > 0 ? fmtNum(p, 2) : '—'];
      })),
    };
  },
  study() {
    const rows = homeZones.rows.filter((r) => r.bar);
    if (!rows.length) return { big: '—', sub: homeZones.raw ? 'no bars stored' : 'loading' };
    const up = rows.filter((r) => r.bar.dir === 1).length;
    const day = rows.find((r) => r.tf === 'D');
    return { big: `${up} of ${rows.length} rising`,
      sub: `${esc(longSymbol)}${day ? ` · day: ${ZNAME[day.bar.zone].toLowerCase()}` : ''}`,
      art: homeZones.rows.filter((r) => ['D', '4h', '1h'].includes(r.tf)).map(zoneGauge).join(''),
      more: homeZones.rows.map(zoneGauge).join('') };
  },
  accounts(s) {
    if (!s) return LOADING;
    const all = Object.entries(s.brokers || {});
    const up = all.filter(([, b]) => (b.health ? b.health.tradable : b.connected && !b.error)).length;
    return { big: `${up} of ${all.length} up`, tone: up < all.length ? 'warn' : '',
      sub: up < all.length ? `${all.length - up} can't trade right now` : 'all can trade',
      art: `<div class="tile-dots">${all.map(([n, b]) => `<i class="${(b.health ? b.health.tradable : b.connected && !b.error) ? 'on' : 'off'}" title="${esc(n)}"></i>`).join('')}</div>`,
      more: homeKv(all.map(([n, b]) => [`<i class="dot ${(b.health ? b.health.tradable : b.connected && !b.error) ? 'dot-on' : 'dot-off'}"></i>${esc(n)}`,
        b.balances?.account_value != null ? fmtMoney(b.balances.account_value) : homePill(b.exposure)])) };
  },
  holdings(s) {
    const g = s?.combined?.groups;
    if (!g?.all) return LOADING;
    const held = {};
    for (const b of Object.values(s.brokers || {})) {
      for (const p of b.positions || []) if (p.quantity) held[p.symbol] = (held[p.symbol] || 0) + p.quantity;
    }
    const list = Object.entries(held);
    const groups = [[`${esc(longSymbol)}/${esc(shortSymbol)} accounts`, fmtMoney(g.etf?.account_value)],
      g.funds?.accounts ? ['Mutual-fund accounts', fmtMoney(g.funds.account_value)] : null];
    return { big: fmtMoney(g.all.account_value),
      sub: list.length ? list.map(([sym, n]) => `${homeShares(n)} ${esc(sym)}`).join(' · ') : 'nothing held',
      art: homeKv(groups),
      more: homeKv([...list.map(([sym, n]) => [esc(sym), `${homeShares(n)} shares`]),
        ['Cash available', fmtMoney(g.all.cash_available)], ...groups, ['<b>Combined</b>', `<b>${fmtMoney(g.all.account_value)}</b>`]]) };
  },
  performance() {
    const perf = Live.last('performance');
    if (!perf) return LOADING;
    const of = (x, label) => x?.windows?.find((w) => w.label === label);
    const kinds = [...(perf.by_kind || []).map((k) => [KIND_NAMES[k.kind] || k.kind, k]), ['Combined', perf.combined]];
    const w = of(perf.combined, '3M');
    const cell = (x) => `<span class="${returnClass(x)}">${fmtPct(x?.twr_pct ?? null)}</span>`;
    return { big: fmtPct(w?.twr_pct ?? null), tone: w?.twr_pct == null ? '' : w.twr_pct >= 0 ? 'pos' : 'neg',
      sub: `Combined, ${w && !w.complete && w.start_date ? `since ${esc(w.start_date)}` : 'last 3 months'}`,
      art: homeKv(kinds.slice(0, -1).map(([n, k]) => [`${esc(n)}, 3M`, cell(of(k, '3M'))])),
      more: `<table class="tile-returns"><thead><tr><th></th>${kinds.map(([n]) => `<th>${esc(n.replace(' accounts', '').replace('Mutual-fund', 'Funds'))}</th>`).join('')}</tr></thead><tbody>${
        WINDOW_LABELS.map((l) => `<tr><th>${l}</th>${kinds.map(([, k]) => `<td>${cell(of(k, l))}</td>`).join('')}</tr>`).join('')}</tbody></table>` };
  },
  activity(s) {
    const events = (Live.last('audit')?.events || []).slice().reverse();
    const last = s?.state?.last_result;
    const line = (e) => `<div class="tile-event"><span>${homeTime(e.ts)}</span><b>${esc(e.event)}</b></div>`;
    if (!last?.command && !events.length) return { big: '—', sub: 'nothing yet' };
    return { big: last?.command ? esc(last.command.replace('_', ' ')) : 'No commands yet',
      sub: last?.command ? `last command · ${homeTime(last.finished_at)} · ${esc(last.status)}` : `${esc(events[0].event)} · ${homeTime(events[0].ts)}`,
      art: events.slice(0, 2).map(line).join(''),
      more: events.slice(0, 7).map(line).join('') || 'no events yet' };
  },
  logins() {
    const d = Live.last('logins');
    if (!d) return LOADING;
    const list = (d.schwab?.enabled && d.schwab.logins) || [];
    const bad = list.filter((l) => !['ok', 'expiring', 'unknown'].includes(l.state));
    const days = list.map((l) => l.days_left).filter((n) => n != null);
    const least = days.length ? Math.min(...days) : null;
    const ib = d.ibkr?.enabled ? (d.ibkr.connected ? 'IBKR logged in' : 'IBKR not logged in') : '';
    const big = bad.length ? 'Log in needed' : least !== null ? `${least.toFixed(1)} days left` : list.length ? 'Age unknown' : ib || '—';
    return { big, tone: bad.length ? 'neg' : least !== null && least < 2 ? 'warn' : '',
      sub: [bad.length ? `Schwab · ${bad.map((l) => esc(l.login)).join(', ')}` : least !== null ? 'until a Schwab login expires' : '', ib].filter(Boolean).join(' · '),
      art: least !== null && !bad.length ? `<div class="tile-meter"><i class="${least < 2 ? 'low' : ''}" style="width:${Math.max(3, Math.min(100, least / 7 * 100))}%"></i></div>` : '',
      more: homeKv([...list.map((l) => [`Schwab · ${esc(l.login)}`, `${loginPill(l.state)}${l.days_left > 0 ? ` ${l.days_left.toFixed(1)} days` : ''}`]),
        d.ibkr?.enabled ? ['Interactive Brokers', d.ibkr.connected ? '<span class="pill pill-ok">LOGGED IN</span>' : '<span class="pill pill-bad">NOT LOGGED IN</span>'] : null]) };
  },
  settings() {
    const each = ['long', 'short'].map((w) => {
      const ticks = Number($(`spread-${w}`).value);
      const q = homeQuote(spreadSym(w));
      return { sym: esc(spreadSym(w)), max: fmtSpread(ticks), off: spreadDefaults[w] !== null && ticks !== spreadDefaults[w],
        now: q.bid > 0 && q.ask > 0 ? `${+((q.ask - q.bid) * 100).toFixed(1)}¢` : '—' };
    });
    const changed = each.some((e) => e.off);
    return { big: each.map((e) => e.max).join(' / '), tone: changed ? 'warn' : '',
      sub: `Max spread, ${each.map((e) => e.sym).join(' / ')}${changed ? ' (changed)' : ''}`,
      art: homeKv(each.map((e) => [`${e.sym} spread now`, e.now])),
      more: homeKv(each.flatMap((e) => [[`${e.sym} max spread`, `${e.max}${e.off ? ' (changed)' : ' (default)'}`], [`${e.sym} spread now`, e.now]])) };
  },
};

/** The sentence at the top. It never claims more than the accounts reported. */
function drawHeadline(s) {
  if (!s) return;
  const g = s.combined?.groups || {};
  const e = g.etf || {};
  const sym = { LONG: longSymbol, SHORT: shortSymbol }[e.exposure];
  const holding = sym ? Object.values(s.brokers || {}).filter((b) => !b.fund_only && qty(b, sym) > 0).length : 0;
  $('home-state').textContent = !g.all?.connected ? 'No account is connected.'
    : sym ? `You are ${e.exposure.toLowerCase()} ${sym} in ${homeSub(holding, 'account')}.`
      : e.exposure === 'FLAT' ? `You are flat: no ${longSymbol} or ${shortSymbol} held.`
        : e.exposure === 'MIXED' ? 'Your accounts are not all on the same side.' : 'Your position is not known right now.';
  const { stops } = homeOrders(s);
  const parts = [];
  if (g.all?.connected) parts.push(`${fmtMoney(g.all.account_value)} across ${g.all.connected} of ${g.all.accounts} accounts.`);
  if (g.funds?.accounts && g.funds.exposure) parts.push(`Funds: ${g.funds.exposure.toLowerCase()}.`);
  const list = homeStops(stops);
  if (list.length) parts.push(`Stops: ${list.map(([n, p]) => `${n.toLowerCase().replace(/\S+$/, (x) => x.toUpperCase())} at ${p}`).join('; ')}.`);
  else if (sym) parts.push('No stops working.');
  $('home-sub').textContent = parts.join(' ') || 'Open Logins to log in.';
}

// --- drawing ------------------------------------------------------------------
const HOME_ORDER = ['trading', 'charts', 'study', 'accounts', 'holdings', 'performance', 'activity', 'logins', 'settings'];
$('tiles').innerHTML = HOME_ORDER.map((id) => {
  const p = PAGES.find((x) => x.id === id);
  return `<a class="tile" data-tile="${id}" href="${id === 'study' ? '/study' : `#${id}`}">
    <span class="tile-name">${p.icon}${p.name}</span>
    <span class="tile-less"><strong></strong><span class="tile-sub"></span><span class="tile-art"></span></span>
    <span class="tile-more"><span class="tile-detail"></span><span class="tile-open">Open ${p.name} →</span></span></a>`;
}).join('');

/** Only what changed is touched, so a tile being read is never rebuilt under you. */
function put(el, html) {
  if (el.__html === html) return;
  el.__html = html;
  el.innerHTML = html;
}

let homeDue = false;
function drawHomeSoon() {
  if (homeDue || !onPage('home')) return;
  homeDue = true;
  requestAnimationFrame(() => { homeDue = false; drawHome(); });
}
function drawHome() {
  const s = window.__lastStatus;
  drawHeadline(s);
  for (const el of $('tiles').children) {
    let t;
    try { t = TILES[el.dataset.tile](s); } catch (err) { console.error(err); t = { big: '—', sub: 'could not be shown' }; }
    const big = el.querySelector('strong');
    put(big, t.big);
    big.className = t.tone ? `tone-${t.tone}` : '';
    put(el.querySelector('.tile-sub'), t.sub || '');
    put(el.querySelector('.tile-art'), t.art || '');
    put(el.querySelector('.tile-detail'), t.more || t.sub || '');
  }
}
for (const feed of ['status', 'ladder', 'audit', 'performance', 'logins', 'quotes']) Live.watch(feed, drawHomeSoon);
document.addEventListener('pagechange', () => { look(null); drawHomeSoon(); });
$('spread-reset').addEventListener('click', drawHomeSoon);
if (TOKEN) followZones();
else $('token-save').addEventListener('click', () => { if (TOKEN) followZones(); }, { once: true });
drawHomeSoon();

// --- pointing and tapping -------------------------------------------------------
let lookTimer = null;
let byTouch = false;
function look(tile) {
  clearTimeout(lookTimer);
  for (const el of $('tiles').children) el.classList.toggle('look', el === tile);
}
document.addEventListener('pointerdown', (e) => { byTouch = e.pointerType !== 'mouse'; }, true);
document.addEventListener('pointerover', (e) => {
  if (e.pointerType !== 'mouse') return;
  const tile = e.target.closest('.tile');
  if (tile?.classList.contains('look')) { clearTimeout(lookTimer); return; }
  clearTimeout(lookTimer);
  lookTimer = setTimeout(() => look(tile), tile ? 120 : 0);
});
$('tiles').addEventListener('focusin', (e) => { if (!byTouch) look(e.target.closest('.tile')); });
document.addEventListener('click', (e) => {
  if (!byTouch) return;
  const tile = e.target.closest('.tile');
  if (tile && !tile.classList.contains('look')) {
    e.preventDefault();
    look(tile);
    tile.scrollIntoView({ block: 'nearest' });
  } else if (!tile) look(null);
});
