// Made-up example data and the small facts / mouse-over details built from it.
// Nothing here talks to the server.
const money = (n) => n.toLocaleString('en-US', { style: 'currency', currency: 'USD' });
const num = (n) => n.toLocaleString('en-US');
const pct = (n) => `${n >= 0 ? '+' : '−'}${Math.abs(n).toFixed(1)}%`;
const tone = (n) => (n >= 0 ? 'pos' : 'neg');

const ACCOUNTS = [
  ['Schwab 1', '0001', 'etf', 100, 500], ['Schwab 2', '0002', 'etf', 60, 300],
  ['Schwab 3', '0003', 'etf', 40, 200], ['IBKR', '0004', 'etf', 20, 100],
  ['Schwab 5', '0005', 'funds', 400, 0], ['Schwab 6', '0006', 'funds', 300, 0],
  ['Schwab 7', '0007', 'funds', 200, 0], ['Schwab 8', '0008', 'funds', 100, 0],
].map(([name, id, kind, shares, cash]) => {
  const price = kind === 'etf' ? 600 : 50;
  const avg = kind === 'etf' ? 596.4 : 48.1;
  return { name, id, kind, shares, cash, avg, symbol: kind === 'etf' ? 'QQQ' : 'OTPIX', value: shares * price };
});
const sum = (list, key) => list.reduce((t, a) => t + a[key], 0);
const group = (kind) => ACCOUNTS.filter((a) => !kind || a.kind === kind);
const total = (kind) => sum(group(kind), 'value') + sum(group(kind), 'cash');

function rng(seed) { return () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }; }

// One simulated year for each kind of account; every return shown comes from it.
function walk(seed, drift, vol) {
  const r = rng(seed); const out = [100];
  for (let i = 1; i < 253; i++) out.push(out[i - 1] * (1 + drift + (r() + r() + r() - 1.5) * vol));
  return out;
}
const ETF = walk(77, 0.0009, 0.012);
const FUNDS = walk(4242, 0.0005, 0.010);
const SERIES = [
  { name: 'QQQ/PSQ', v: ETF }, { name: 'Funds', v: FUNDS },
  { name: 'Combined', v: ETF.map((x, i) => x * 0.72 + FUNDS[i] * 0.28) },
];
const PERIODS = [['1M', 21], ['3M', 63], ['6M', 126], ['9M', 189], ['1Y', 252]];
const ret = (s, days) => (s.v[252] / s.v[252 - days] - 1) * 100;

// Simulated 1-hour bars, ending at the example prices.
const QBARS = (() => {
  const r = rng(991); let c = 100; const b = [];
  for (let i = 0; i < 140; i++) {
    const o = c; c = o * (1 + (r() - 0.47) * 0.007);
    b.push([o, Math.max(o, c) * (1 + r() * 0.002), Math.min(o, c) * (1 - r() * 0.002), c]);
  }
  return b.map((x) => x.map((p) => (p * 600) / c));
})();
const BARS = {
  QQQ: QBARS, PSQ: QBARS.map(([o, h, l, c]) => [o, l, h, c].map((p) => 30 * (2 - p / 600))),
  NDX: QBARS.map((b) => b.map((p) => p * 41)), NQ: QBARS.map((b) => b.map((p) => p * 41.4)),
};

const LOGINS = [
  ['Schwab · first login', 'warn', 'OK', '1.4 days left', 'Log in again'],
  ['Schwab · second login', 'ok', 'OK', '6.2 days left', 'Log in again'],
  ['Interactive Brokers', 'ok', 'LOGGED IN', '', 'Log out'],
];
const EVENTS = [
  ['11:02 AM', 'Stop placed', 'Exit QQQ stop 591.20, limit 590.95, 4 accounts'],
  ['9:41 AM', 'Filled', 'BUY 220 QQQ @ 596.40, 4 accounts'],
  ['9:41 AM', 'GO LONG', 'Sent to 4 QQQ/PSQ accounts, limit 596.45'],
  ['9:40 AM', 'Filled', 'SELL 4,380 PSQ @ 30.21, 4 accounts'],
  ['9:12 AM', 'Fund plan', 'OTPIX: no change needed in 4 accounts'],
  ['8:55 AM', 'Login', 'Interactive Brokers logged in'],
];
const ZONES = [ // timeframe, position in channel 0-1 (outside = beyond a band), direction
  ['Month', 1.08, 'rising'], ['Week', 0.82, 'rising'], ['Day', 0.66, 'rising'],
  ['4h', 0.71, 'rising'], ['2h', 0.88, 'rising'], ['1h', 1.05, 'rising'],
  ['30m', 0.74, 'flat'], ['15m', 0.52, 'falling'], ['5m', 0.35, 'falling'],
];
const zoneName = (p) => (p > 1 ? 'Above upper' : p > 0.55 ? 'Upper half' : p >= 0.45 ? 'At middle' : p >= 0 ? 'Lower half' : 'Below lower');
const zoneColor = (p) => (p > 1 ? '#15803d' : p > 0.55 ? '#86d19a' : p >= 0.45 ? '#8a929c' : p >= 0 ? '#f3a6a6' : '#c62828');

const SECTIONS = [
  ['home', 'Dashboard', 'M3 11l9-8 9 8v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z'],
  ['trading', 'Trading', 'M7 4v16M7 4L3 8M7 4l4 4M17 20V4M17 20l-4-4M17 20l4-4'],
  ['charts', 'Charts', 'M6 3v4M6 15v4M4 7h4v8H4zM17 5v3M17 16v4M15 8h4v8h-4z'],
  ['study', 'Study', 'M3 6h18M3 12h18M3 18h18M8 4v4M15 10v4M11 16v4'],
  ['accounts', 'Accounts', 'M3 4h7v7H3zM14 4h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'],
  ['holdings', 'Holdings', 'M4 5h16M4 10h16M4 15h16M4 20h10'],
  ['performance', 'Performance', 'M3 20h18M4 16l5-6 4 3 7-9'],
  ['activity', 'Activity', 'M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z'],
  ['logins', 'Logins', 'M8 11V7a4 4 0 0 1 8 0v4M5 11h14v10H5z'],
  ['settings', 'Settings', 'M4 7h10M18 7h2M4 17h2M10 17h10M16 5v4M8 15v4'],
].map(([id, name, path]) => ({
  id, name, icon: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`,
}));
const section = (id) => SECTIONS.find((s) => s.id === id);

/** The key detail each section shows on the main dashboard. */
const FACTS = {
  trading: { big: 'LONG QQQ', sub: '1 stop at $591.20 · no working orders', cls: 'pos' },
  charts: { big: '$600.00', sub: 'QQQ last · low 594.10, high 601.40' },
  study: { big: '6 of 9 rising', sub: 'Day in upper half · 1h above upper band' },
  accounts: { big: '8 of 8 up', sub: '4 QQQ/PSQ · 4 mutual fund' },
  holdings: { big: money(total()), sub: `220 QQQ · 1,000 OTPIX · ${money(1100)} cash` },
  performance: { big: pct(ret(SERIES[2], 63)), sub: 'Combined, last 3 months', cls: tone(ret(SERIES[2], 63)) },
  activity: { big: 'Stop placed', sub: '11:02 AM · exit QQQ, 4 accounts' },
  logins: { big: '1.4 days left', sub: 'Schwab first login expires next', cls: 'warn' },
  settings: { big: '10¢ / 3¢', sub: 'Max spread, QQQ / PSQ (defaults)' },
};

const kv = (rows) => `<dl class="kv">${rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>`;
const pill = (t, c) => `<span class="pill ${c}">${t}</span>`;

/** The extra detail shown on mouse-over. */
const PEEKS = {
  trading: () => kv([
    ['QQQ/PSQ accounts', pill('LONG', 'ok')], ['Mutual-fund accounts', pill('LONG', 'ok')],
    ['Exit QQQ stop', '591.20 → limit 590.95'], ['Enter PSQ stop', 'none'],
    ['QQQ bid / ask', '599.99 / 600.01'], ['PSQ bid / ask', '29.995 / 30.000']]),
  charts: () => `<div class="mini-candles">${candles('QQQ', { w: 340, h: 120, n: 60, axis: false })}</div>${kv([
    ['QQQ', '600.00'], ['PSQ', '30.000'], ['NDX', '24,600.00'], ['NQ', '24,840.00']])}`,
  study: () => ZONES.map(([tf, p, d]) => zoneRow(tf, p, d)).join(''),
  accounts: () => kv(ACCOUNTS.map((a) => [`<i class="dot"></i>${a.name}`, money(a.value + a.cash)])),
  holdings: () => kv([['220 QQQ', money(sum(group('etf'), 'value'))], ['1,000 OTPIX', money(sum(group('funds'), 'value'))],
    ['Cash', money(sum(ACCOUNTS, 'cash'))], ['QQQ/PSQ accounts', money(total('etf'))],
    ['Mutual-fund accounts', money(total('funds'))], ['<b>Combined</b>', `<b>${money(total())}</b>`]]),
  performance: () => returnsTable(),
  activity: () => EVENTS.slice(0, 5).map(eventRow).join(''),
  logins: () => kv(LOGINS.map(([n, c, t, d]) => [n, `${pill(t, c)} ${d}`])),
  settings: () => kv([['QQQ max spread', '10¢ (range 1–50¢)'], ['PSQ max spread', '3¢ (range 1–10¢)'],
    ['QQQ spread now', '2¢'], ['PSQ spread now', '0.5¢']]),
};
