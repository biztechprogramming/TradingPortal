'use strict';
// Keltner study page: every timeframe's Keltner zone on one time axis, a
// snapshot of all timeframes at one moment, and (study-heat.js) what followed
// each state. Read-only: it only calls GET /api/config and GET /api/candles.

function readToken() {
  const url = new URL(window.location.href);
  const fromUrl = url.searchParams.get('token');
  if (fromUrl) {
    sessionStorage.setItem('api_token', fromUrl);
    url.searchParams.delete('token');
    window.history.replaceState({}, '', url.toString());
    return fromUrl;
  }
  return sessionStorage.getItem('api_token') || '';
}
let TOKEN = readToken();
const $ = (id) => document.getElementById(id);

async function api(path) {
  const res = await fetch(path, { headers: { Authorization: `Bearer ${TOKEN}` } });
  if (res.status === 401) {
    $('token-box').style.display = 'block';
    throw new Error('the API token is missing or wrong: enter it above');
  }
  if (!res.ok) throw new Error(`${path.split('?')[0]}: HTTP ${res.status}`);
  return res.json();
}

const DAY = 86400;
//: Rows top to bottom. `size` is the /api/candles bar size.
const TFS = [
  { tf: 'M', size: '1mo', group: 'Regime' }, { tf: 'W', size: '1w' }, { tf: 'D', size: '1d' },
  { tf: '4h', size: '4h', group: 'Setup' }, { tf: '2h', size: '2h' }, { tf: '1h', size: '1h' },
  { tf: '30m', size: '30min', group: 'Trigger' }, { tf: '15m', size: '15min' }, { tf: '5m', size: '5min' },
];
const ZCOL = ['#15803d', '#86d19a', '#8a929c', '#f3a6a6', '#c62828'];
const ZNAME = ['Above upper', 'Upper half', 'At middle', 'Lower half', 'Below lower'];
const zoneOf = (z) => (z > 1 ? 0 : z > 0.2 ? 1 : z >= -0.2 ? 2 : z >= -1 ? 3 : 4);
const ARROW = { 1: '<span style="color:#4ade80">▲ rising</span>', 0: '<span style="color:#9aa4b2">▶ flat</span>', '-1': '<span style="color:#f87171">▼ falling</span>' };
const SLOPE = { 1: '↗ channel up', 0: '→ channel flat', '-1': '↘ channel down' };

// --- Eastern time ---------------------------------------------------------
const ET_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', year: 'numeric', month: 'numeric', day: 'numeric',
  hour: 'numeric', minute: 'numeric', hourCycle: 'h23',
});
function etParts(ts) {
  const o = {};
  for (const p of ET_FMT.formatToParts(new Date(ts * 1000))) o[p.type] = +p.value || p.value;
  return o;   // {year, month (1-12), day, hour, minute}
}
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
function fmtET(ts, withTime, withYear = true) {
  const p = etParts(ts);
  let s = `${MONTHS[p.month - 1]} ${p.day}${withYear ? `, ${p.year}` : ''}`;
  if (withTime) {
    const h = p.hour % 12 || 12;
    s += ` ${h}:${String(p.minute).padStart(2, '0')}${p.hour >= 12 ? 'pm' : 'am'}`;
  }
  return s;
}

/** Minutes after midnight Eastern. The UTC offset is looked up once per day. */
const etOffset = new Map();
function etMinute(ts) {
  const day = Math.floor(ts / DAY);
  if (!etOffset.has(day)) { const p = etParts(day * DAY + 43200); etOffset.set(day, (p.hour - 12) * 60); }
  return (((Math.floor(ts / 60) % 1440) + etOffset.get(day)) % 1440 + 1440) % 1440;
}
const RTH_OPEN = 570, RTH_CLOSE = 960;   // 9:30 and 4:00pm Eastern
//: Regular-hours hourly bars run 9am–5pm, keeping 9:00–9:30 and 4–5pm by choice.
const HOURLY_OPEN = 540, HOURLY_CLOSE = 1020;

/** When a bar is finished: hour buckets by length; D/W at the 4pm close; M at the next month. */
function endOf(tf, bar) {
  switch (tf) {
    case '5m': return bar.ts + 300;
    case '15m': return bar.ts + 900;
    case '30m': return bar.ts + 1800;
    case '1h': return bar.ts + 3600;
    case '2h': return bar.ts + 7200;
    case '4h': return bar.ts + 14400;
    case 'D': return bar.ts + 16 * 3600;
    case 'W': return bar.ts + 4 * DAY + 16 * 3600;
    default: { const p = etParts(bar.ts); return Date.UTC(p.year, p.month, 1, 5) / 1000; }
  }
}

/** Keltner (SMA 20 ± 1.5 × ATR 20, as on the dashboard) plus z, zone, direction, slope. */
function features(tf, rows, rth = false) {
  const bars = rows.map(([ts, o, h, l, c]) => ({ ts, o, h, l, c }));
  let cs = 0, ts = 0;
  const trs = [];
  bars.forEach((b, i) => {
    b.end = endOf(tf, b);
    // Regular hours only: minute bars are done by the 4pm close, hour-based
    // bars by 5pm (they keep the 4–5pm hour).
    if (rth && !['D', 'W', 'M'].includes(tf)) {
      const close = ['5m', '15m', '30m'].includes(tf) ? RTH_CLOSE : HOURLY_CLOSE;
      b.end = Math.min(b.end, b.ts + (close - etMinute(b.ts)) * 60);
    }
    const pc = i ? bars[i - 1].c : b.c;
    const tr = Math.max(b.h - b.l, Math.abs(b.h - pc), Math.abs(b.l - pc));
    trs.push(tr); cs += b.c; ts += tr;
    if (i >= 20) { cs -= bars[i - 20].c; ts -= trs[i - 20]; }
    if (i < 19) return;
    b.mid = cs / 20; b.atr = ts / 20; b.up = b.mid + 1.5 * b.atr; b.lo = b.mid - 1.5 * b.atr;
    b.z = b.atr > 0 ? (b.c - b.mid) / (b.up - b.mid) : 0;
    b.zone = zoneOf(b.z);
    const b3 = bars[i - 3], b5 = bars[i - 5];
    if (b3 && b3.z !== undefined) { const d = b.z - b3.z; b.dir = d > 0.3 ? 1 : d < -0.3 ? -1 : 0; }
    if (b5 && b5.mid !== undefined && b.atr > 0) { const s = (b.mid - b5.mid) / b.atr; b.slope = s > 0.5 ? 1 : s < -0.5 ? -1 : 0; }
  });
  return bars;
}

/** First index whose key(a[i]) >= v. */
function lowerBound(a, v, key = (b) => b.ts) {
  let lo = 0, hi = a.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (key(a[m]) < v) lo = m + 1; else hi = m; }
  return lo;
}

/** Regular hours: minute bars 9:30–4:00; hourly 9am–5pm, with 2h/4h rebuilt on the 1/5/9/13 ET clock. */
function rthRows(raw) {
  const out = { D: raw.D, W: raw.W, M: raw.M };
  for (const tf of ['5m', '15m', '30m']) {
    out[tf] = raw[tf].filter((r) => { const m = etMinute(r[0]); return m >= RTH_OPEN && m < RTH_CLOSE; });
  }
  out['1h'] = raw['1h'].filter((r) => { const m = etMinute(r[0]); return m >= HOURLY_OPEN && m < HOURLY_CLOSE; });
  for (const [tf, n] of [['2h', 2], ['4h', 4]]) {
    const rows = [];
    let key = null;
    for (const [ts, o, h, l, c, v] of out['1h']) {
      const hour = Math.floor(etMinute(ts) / 60);
      const start = ts - (((hour - 1) % n + n) % n) * 3600;   // buckets at 1, 5, 9, 13 … Eastern
      if (start !== key) { rows.push([start, o, h, l, c, v || 0]); key = start; } else {
        const last = rows[rows.length - 1];
        last[2] = Math.max(last[2], h); last[3] = Math.min(last[3], l); last[4] = c; last[5] += v || 0;
      }
    }
    out[tf] = rows;
  }
  return out;
}

let session = localStorage.getItem('study-session') === 'rth' ? 'rth' : 'ext';

const study = window.study = {
  TFS, ZCOL, ZNAME, ARROW, SLOPE, DAY, etParts, fmtET, lowerBound,
  symbol: null, series: {}, H: [],
  /** The last bar of `tf` already finished at time t, or null. */
  finishedAt(tf, t) {
    const a = this.series[tf];
    if (!a) return null;
    const i = lowerBound(a, t + 1e-9, (b) => b.end) - 1;
    return i >= 0 ? a[i] : null;
  },
  /** The bar of `tf` that contains time t (finished or not). */
  containing(tf, t) {
    const a = this.series[tf];
    const i = lowerBound(a, t + 1e-9) - 1;
    return i >= 0 ? a[i] : null;
  },
  };

// --- loading ---------------------------------------------------------------
/** Every timeframe's rows. 1h, 1d and 5min refresh first, since 2h/4h/W/M and 15m/30m are built
 *  from the same stored series. The minute series is otherwise only kept fresh by the dashboard's
 *  quote poll, and only for the traded symbols; the server bounds its refresh to the session window. */
async function fetchSeries(symbol, days) {
  const ask = async (t, fresh) => {
    const body = await api(`/api/candles?symbol=${encodeURIComponent(symbol)}&bar_size=${t.size}`
      + `&days=${days}&max_bars=200000&refresh=${fresh}`);
    return [t.tf, body.bars || []];
  };
  const sized = TFS.filter((t) => t.size);
  const source = (t) => t.size === '1h' || t.size === '1d' || t.size === '5min';
  const first = await Promise.all(sized.filter(source).map((t) => ask(t, true)));
  const rest = await Promise.all(sized.filter((t) => !source(t)).map((t) => ask(t, false)));
  return Object.fromEntries([...first, ...rest]);
}

const UPDATE_MS = 60000;   // pull the newest bars every minute so the page never goes stale
let updating = false;
/** Merge recent bars in; at the right edge the view follows the newest bar, otherwise it stays put. */
async function update() {
  if (updating || !study.raw || document.hidden) return;
  updating = true;
  const symbol = study.symbol;
  try {
    const fresh = await fetchSeries(symbol, 45);
    if (symbol !== study.symbol) return;
    for (const [tf, got] of Object.entries(fresh)) {
      const rows = got.slice(1);   // the oldest row may be a partial week/month/4h
      if (!rows.length) continue;
      const old = study.raw[tf] || [];
      study.raw[tf] = old.slice(0, lowerBound(old, rows[0][0], (r) => r[0])).concat(rows);
    }
    const atEnd = !base.length || +$('pan').value >= +$('pan').max;
    const keep = atEnd ? Infinity : clockOf(i1);
    buildSeries();
    setChart(chartTf, keep);
    renderSnapshot(pinned);
    if (window.onStudyData) window.onStudyData();
    $('updated').textContent = `· updated ${fmtET(now(), true)} ET`;
  } catch (e) {
    $('updated').textContent = `· update failed: ${e.message}`;
  } finally {
    updating = false;
  }
}
setInterval(update, UPDATE_MS);
document.addEventListener('visibilitychange', () => { if (!document.hidden) update(); });

async function load(symbol) {
  study.symbol = symbol;
  renderSymbols();
  $('status').textContent = `loading ${symbol} history…`;
  try {
    study.raw = await fetchSeries(symbol, 25000);
    buildSeries();
    if (study.H.length < 50) throw new Error(`not enough hourly history for ${symbol}`);
    const m5 = study.series['5m'];
    $('status').textContent = `${symbol}: daily from ${fmtET(study.series.D[0].ts)}, hourly from `
      + `${fmtET(study.H[0].ts)}, minute bars ${m5.length ? `from ${fmtET(m5[0].ts, true)}` : 'none yet'}`;
    pinned = null;
    setChart(chartTf, Infinity);
    renderSnapshot(null);
    if (window.onStudyData) window.onStudyData();
    renderSession();
  } catch (e) {
    $('status').textContent = `Could not load: ${e.message}`;
  }
}

function buildSeries() {
  const rth = session === 'rth';
  const rows = rth ? rthRows(study.raw) : study.raw;
  study.series = {};
  for (const [tf, r] of Object.entries(rows)) study.series[tf] = features(tf, r, rth);
  study.H = study.series['1h'];
}

function renderSession() {
  const opts = [['ext', 'Extended hours'], ['rth', 'Regular hours only']];
  $('session').innerHTML = opts.map(([v, l]) => `<button class="${v === session ? 'on' : ''}" data-v="${v}">${l}</button>`).join(' ');
  $('session-note').textContent = session === 'rth'
    ? 'Minute charts 9:30–4:00 ET; 1h/2h/4h 9am–5pm ET (includes 9:00–9:30 pre-market and 4–5pm after-hours). Keltner is recomputed on those bars.'
    : '';
  $('session').querySelectorAll('button').forEach((b) => b.onclick = () => {
    if (b.dataset.v === session || !study.raw) return;
    session = b.dataset.v;
    localStorage.setItem('study-session', session);
    const keep = base.length ? clockOf(i1) : Infinity;
    buildSeries();
    setChart(chartTf, keep);
    renderSnapshot(pinned);
    if (window.onStudyData) window.onStudyData();
    renderSession();
  });
}

let symbols = ['QQQ'];
function renderSymbols() {
  $('symbols').innerHTML = symbols.map((s) => `<button class="${s === study.symbol ? 'on' : ''}">${s}</button>`).join(' ');
  $('symbols').querySelectorAll('button').forEach((b) => b.onclick = () => load(b.textContent));
}
$('token-save').onclick = () => {
  TOKEN = $('token-input').value.trim();
  sessionStorage.setItem('api_token', TOKEN);
  $('token-box').style.display = 'none';
  start();
};

// --- zones over time ---------------------------------------------------------
// The x axis steps through a *base* series: the chart timeframe itself for
// minute charts, hourly bars for 1h/2h/4h, daily bars for D/W/M. So the
// slider reaches back exactly as far as the chosen timeframe has data.
const BASE = { '5m': '5m', '15m': '15m', '30m': '30m', '1h': '1h', '2h': '1h', '4h': '1h', D: 'D', W: 'D', M: 'D' };
const WINS = [['1 day', 1], ['1 week', 7], ['1 month', 30], ['3 months', 91],
  ['1 year', 365], ['3 years', 1095], ['10 years', 3650], ['All', 1e6]];
const MAX_CANDLES = 700;
let win = WINS[2], chartTf = '1h', pinned = null;   // pinned = a time, not an index
let base = [];
const W = 1280, LX = 60, RX = 1270, PW = RX - LX, PT = 26, PB = 250, ROW0 = 280, RH = 50, RGAP = 8;
const SVG_H = ROW0 + TFS.length * (RH + RGAP) + 30;
let i0 = 0, i1 = 0;
const now = () => Date.now() / 1000;
const clockOf = (i) => Math.min(base[i].end, now());
const pxIndex = (px) => i0 + Math.min(i1 - i0, Math.max(0, Math.floor(px / PW * (i1 - i0 + 1))));
const X = (i) => LX + (i - i0) / (i1 - i0 + 1) * PW;
const hasData = (tf) => (study.series[tf] || []).length > 0;

/** Switch the chart timeframe, keeping the window ending near time `endT`. */
function setChart(tf, endT) {
  chartTf = tf;
  base = study.series[BASE[tf]] || [];
  const pan = $('pan');
  pan.min = 0; pan.max = Math.max(0, base.length - 1);
  pan.value = base.length ? Math.min(base.length - 1, Math.max(0, lowerBound(base, endT) - 1)) : 0;
  if (endT === Infinity) pan.value = pan.max;
  renderWin();
  draw();
}

function renderWin() {
  $('win').innerHTML = WINS.map((w) => `<button class="${w === win ? 'on' : ''}">${w[0]}</button>`).join(' ');
  $('win').querySelectorAll('button').forEach((b, i) => b.onclick = () => { win = WINS[i]; renderWin(); draw(); });
  $('chart-tf').innerHTML = TFS.slice().reverse().map(({ tf }) => {
    const ok = hasData(tf);
    return `<button class="${tf === chartTf ? 'on' : ''}" ${ok ? '' : 'disabled title="no stored bars yet"'} data-tf="${tf}">${tf}</button>`;
  }).join(' ');
  $('chart-tf').querySelectorAll('button').forEach((b) => b.onclick = () => {
    setChart(b.dataset.tf, base.length ? clockOf(i1) : Infinity);
  });
}
$('pan').oninput = () => draw();
const step = (dir) => {
  const pan = $('pan'), half = Math.max(1, Math.floor((i1 - i0) / 2));
  pan.value = Math.max(+pan.min, Math.min(+pan.max, +pan.value + dir * half));
  draw();
};
$('back').onclick = () => step(-1);
$('fwd').onclick = () => step(1);

function draw() {
  const svg = $('zones');
  svg.setAttribute('viewBox', `0 0 ${W} ${SVG_H}`);
  if (!base.length) {
    svg.innerHTML = `<text x="${LX}" y="40" font-size="14" fill="#8b97a8">No ${chartTf} bars stored for ${study.symbol} yet.</text>`;
    return;
  }
  i1 = +$('pan').value;
  i0 = Math.min(Math.max(0, i1 - 5), lowerBound(base, base[i1].ts - win[1] * DAY));
  const first = base[0].ts, last = base[base.length - 1].ts;
  const intraday = BASE[chartTf] !== 'D';
  $('panlabel').textContent = `window ends ${fmtET(clockOf(i1), intraday)}${intraday ? ' ET' : ''} · ${chartTf} data runs ${fmtET(first)} – ${fmtET(last)}`;
  let s = '';
  // ----- price panel -----
  const series = study.series[chartTf];
  const tA = base[i0].ts, tB = base[i1].end;
  const bars = series.filter((b) => b.end > tA && b.ts < tB);
  const asLine = bars.length > MAX_CANDLES;
  let lo = Infinity, hi = -Infinity;
  for (let i = i0; i <= i1; i++) { lo = Math.min(lo, base[i].l); hi = Math.max(hi, base[i].h); }
  for (const b of bars) if (b.up !== undefined) { lo = Math.min(lo, b.lo); hi = Math.max(hi, b.up); }
  const Y = (v) => PB - (v - lo) / (hi - lo || 1) * (PB - PT);
  s += `<text x="${LX}" y="16" font-size="13" fill="#8b97a8">${study.symbol} · ${chartTf} ${asLine ? 'closes' : 'candles'} with the ${chartTf} Keltner channel (purple)</text>`;
  s += `<clipPath id="clip"><rect x="${LX}" y="0" width="${PW}" height="${SVG_H}"/></clipPath><g clip-path="url(#clip)">`;
  if (asLine) {
    const close = [], up = [], mid = [], low = [];
    for (let px = 0; px <= PW; px++) {
      const i = pxIndex(px), x = LX + px;
      close.push(`${x},${Y(base[i].c).toFixed(1)}`);
      const b = study.containing(chartTf, base[i].ts);
      if (b && b.up !== undefined) { up.push(`${x},${Y(b.up).toFixed(1)}`); mid.push(`${x},${Y(b.mid).toFixed(1)}`); low.push(`${x},${Y(b.lo).toFixed(1)}`); }
    }
    for (const [pts, dash, w] of [[up, '', 1.4], [mid, '4 3', 1], [low, '', 1.4]]) if (pts.length) s += `<path d="M${pts.join('L')}" fill="none" stroke="#a78bfa" stroke-width="${w}" stroke-dasharray="${dash}"/>`;
    s += `<path d="M${close.join('L')}" fill="none" stroke="#e6eaf0" stroke-width="1"/>`;
  } else {
    const span = (b) => {
      const a = lowerBound(base, b.ts), e = Math.max(a, lowerBound(base, b.end) - 1);
      return [X(a), X(e + 1)];
    };
    for (const [k, dash, w] of [['up', '', 1.4], ['mid', '4 3', 1], ['lo', '', 1.4]]) {
      const pts = bars.filter((b) => b[k] !== undefined).map((b) => { const [a, e] = span(b); return `${((a + e) / 2).toFixed(1)},${Y(b[k]).toFixed(1)}`; });
      if (pts.length) s += `<path d="M${pts.join('L')}" fill="none" stroke="#a78bfa" stroke-width="${w}" stroke-dasharray="${dash}"/>`;
    }
    for (const b of bars) {
      const [a, e] = span(b), x = (a + e) / 2, w = Math.max(1, (e - a) * 0.7), col = b.c >= b.o ? '#2ea36b' : '#d5453f';
      s += `<line x1="${x}" x2="${x}" y1="${Y(b.h)}" y2="${Y(b.l)}" stroke="${col}"/><rect x="${x - w / 2}" y="${Y(Math.max(b.o, b.c))}" width="${w}" height="${Math.max(1, Math.abs(Y(b.o) - Y(b.c)))}" fill="${col}"/>`;
    }
  }
  s += '</g>';
  // ----- one zone row per timeframe -----
  TFS.forEach(({ tf }, ri) => {
    const top = ROW0 + ri * (RH + RGAP), zh = RH - 8;
    const zy = (z) => top + zh / 2 - Math.max(-2, Math.min(2, z)) / 2 * zh / 2;
    const sel = tf === chartTf, ok = hasData(tf);
    s += `<text class="rowlabel" data-tf="${ok ? tf : ''}" x="${LX - 10}" y="${top + zh / 2 + 5}" font-size="15" font-weight="700" text-anchor="end" fill="${sel ? '#3b82c4' : ok ? '#e6eaf0' : '#5b6573'}" style="cursor:${ok ? 'pointer' : 'default'}">${tf}</text>`;
    // dark background = no data for this timeframe at that time
    s += `<rect x="${LX}" y="${top}" width="${PW}" height="${zh}" fill="#1b2027"/>`;
    let runZ, runD, zStart = 0, dStart = 0, any = false, d = '', pen = false;
    const flushZ = (px) => { if (runZ !== undefined && runZ >= 0) s += `<rect x="${LX + zStart}" y="${top}" width="${px - zStart}" height="${zh}" fill="${ZCOL[runZ]}" opacity="0.55"/>`; };
    const flushD = (px) => { if (runD !== undefined && runD !== null) s += `<rect x="${LX + dStart}" y="${top + zh + 1}" width="${px - dStart}" height="5" fill="${runD === 1 ? '#22c55e' : runD === -1 ? '#ef4444' : '#5b6573'}"/>`; };
    for (let px = 0; px <= PW; px++) {
      const t = clockOf(pxIndex(px));
      let b = study.finishedAt(tf, t);
      // a bar that finished long before this moment means a gap in that series
      if (b && t - b.end > staleAfter(tf)) b = null;
      const zc = b && b.zone !== undefined ? b.zone : -1, dc = b && b.dir !== undefined ? b.dir : null;
      if (zc >= 0) any = true;
      if (zc !== runZ || px === PW) { flushZ(px); runZ = zc; zStart = px; }
      if (dc !== runD || px === PW) { flushD(px); runD = dc; dStart = px; }
      if (b && b.z !== undefined) { d += `${pen ? 'L' : 'M'}${LX + px},${zy(b.z).toFixed(1)}`; pen = true; } else pen = false;
    }
    for (const v of [1, 0, -1]) s += `<line x1="${LX}" x2="${RX}" y1="${zy(v)}" y2="${zy(v)}" stroke="#e6eaf0" stroke-width="0.6" stroke-dasharray="3 3" opacity="0.35"/>`;
    if (d) s += `<path d="${d}" fill="none" stroke="#f8fafc" stroke-width="1.2"/>`;
    if (!any) s += `<text x="${LX + 12}" y="${top + zh / 2 + 4}" font-size="12" fill="#5b6573">no ${tf} bars stored for this period</text>`;
    s += `<rect x="${LX}" y="${top}" width="${PW}" height="${zh}" fill="none" stroke="${sel ? '#3b82c4' : '#2a323c'}" stroke-width="${sel ? 2 : 1}"/>`;
  });
  // ----- date axis, pin, cursor -----
  const span = base[i1].ts - base[i0].ts, withTime = intraday && span <= 8 * DAY, withYear = span > 91 * DAY;
  for (let k = 0; k <= 8; k++) {
    const px = Math.min(PW, k / 8 * PW), i = pxIndex(px);
    s += `<line x1="${LX + px}" x2="${LX + px}" y1="${PT}" y2="${SVG_H - 26}" stroke="#fff" opacity="0.05"/>`;
    s += `<text x="${LX + px}" y="${SVG_H - 10}" font-size="11" text-anchor="${k === 0 ? 'start' : k === 8 ? 'end' : 'middle'}" fill="#8b97a8">${fmtET(clockOf(i), withTime, withYear)}</text>`;
  }
  if (pinned !== null && pinned >= clockOf(i0) && pinned <= clockOf(i1)) {
    const pi = Math.min(i1, lowerBound(base, pinned, (b) => Math.min(b.end, now())));
    const x = (X(pi) + X(pi + 1)) / 2;
    s += `<line x1="${x}" x2="${x}" y1="${PT}" y2="${SVG_H - 26}" stroke="#d98a1f" stroke-width="1.5"/>`;
  }
  s += `<line id="cur" x1="0" x2="0" y1="${PT}" y2="${SVG_H - 26}" stroke="#3b82c4" stroke-width="1.5" opacity="0"/>`;
  svg.innerHTML = s;
  svg.querySelectorAll('.rowlabel').forEach((el) => {
    if (el.dataset.tf) el.onclick = (e) => { e.stopPropagation(); setChart(el.dataset.tf, clockOf(i1)); };
  });
}

/** How long after a bar's end its reading still counts (longer = a gap in the data). */
function staleAfter(tf) {
  return { '5m': 4, '15m': 4, '30m': 4, '1h': 4, '2h': 4, '4h': 4, D: 5, W: 10, M: 40 }[tf] * DAY;
}

function svgX(e) {
  const svg = $('zones'), pt = svg.createSVGPoint();
  pt.x = e.clientX; pt.y = e.clientY;
  return pt.matrixTransform(svg.getScreenCTM().inverse()).x;
}
$('zones').addEventListener('mousemove', (e) => {
  const x = svgX(e), tip = $('tip'), cur = $('cur');
  if (!base.length || x < LX || x > RX) { tip.style.display = 'none'; cur?.setAttribute('opacity', 0); return; }
  const i = pxIndex(x - LX), t = clockOf(i);
  cur.setAttribute('x1', x); cur.setAttribute('x2', x); cur.setAttribute('opacity', 0.8);
  let h = `<b>${fmtET(t, true)} ET</b> · ${study.symbol} ${base[i].c.toFixed(2)}<table>`;
  for (const { tf } of TFS) {
    let b = study.finishedAt(tf, t);
    if (b && t - b.end > staleAfter(tf)) b = null;
    h += b && b.zone !== undefined
      ? `<tr><td><b>${tf}</b></td><td><span class="sw" style="background:${ZCOL[b.zone]}"></span>${ZNAME[b.zone]}</td><td>z ${b.z.toFixed(2)}</td><td>${b.dir !== undefined ? ARROW[b.dir] : '–'}</td><td>${b.slope !== undefined ? SLOPE[b.slope] : ''}</td></tr>`
      : `<tr><td><b>${tf}</b></td><td colspan="4" style="color:#5b6573">no data at this time</td></tr>`;
  }
  const rect = $('zones-host').getBoundingClientRect();
  tip.innerHTML = h + '</table>';
  tip.style.display = 'block';
  let left = e.clientX - rect.left + 16;
  if (left > rect.width - 470) left = e.clientX - rect.left - 470;
  tip.style.left = `${left}px`;
  tip.style.top = `${Math.max(0, Math.min(e.clientY - rect.top + 10, rect.height - 270))}px`;
  renderSnapshot(t);
});
$('zones').addEventListener('mouseleave', () => {
  $('tip').style.display = 'none';
  $('cur')?.setAttribute('opacity', 0);
  renderSnapshot(pinned);
});
$('zones').addEventListener('click', (e) => {
  const x = svgX(e);
  if (!base.length || x < LX || x > RX) return;
  const t = clockOf(pxIndex(x - LX));
  pinned = pinned === t ? null : t;
  draw();
  renderSnapshot(pinned);
});

// --- snapshot: all timeframes at one moment (pinned, hovered, or latest) ----
function renderSnapshot(at) {
  if (!study.H.length) return;
  const latest = at === null || at === undefined;
  const t = latest ? now() : at;
  $('snap-when').textContent = `${fmtET(t, true)} ET${!latest && at === pinned ? ' (pinned: click again to unpin)' : latest ? ' (now)' : ''}`;
  const pos = (z) => (Math.max(-2, Math.min(2, z)) + 2) / 4 * 100;
  const bands = [[-2, -1, ZCOL[4]], [-1, -0.2, ZCOL[3]], [-0.2, 0.2, ZCOL[2]], [0.2, 1, ZCOL[1]], [1, 2, ZCOL[0]]]
    .map(([a, b, c]) => `<div class="z" style="left:${pos(a)}%;width:${pos(b) - pos(a)}%;background:${c}"></div>`).join('')
    + [-1, 0, 1].map((v) => `<div class="tick" style="left:${pos(v)}%"></div>`).join('');
  $('snapshot').innerHTML = TFS.map(({ tf, group }) => {
    let b = study.finishedAt(tf, t);
    if (b && t - b.end > staleAfter(tf)) b = null;
    const head = group ? `<div class="snap-group">${group}</div>` : '';
    if (!b || b.zone === undefined) {
      return `${head}<div class="snap-row nodata"><div class="snap-tf">${tf}</div><div class="gauge">${bands}</div><div></div><div></div><div></div><div>no ${tf} data at this time</div></div>`;
    }
    return `${head}<div class="snap-row"><div class="snap-tf">${tf}</div><div class="gauge">${bands}<div class="dot" style="left:${pos(b.z)}%"></div></div>`
      + `<div>z ${b.z.toFixed(2)}</div><div style="font-size:18px">${b.dir === undefined ? '–' : ARROW[b.dir].replace(/ \w+</, '<')}</div>`
      + `<div>${b.slope === undefined ? '' : SLOPE[b.slope]}</div><div><span class="sw" style="background:${ZCOL[b.zone]}"></span>${ZNAME[b.zone]} · bar of ${fmtET(b.ts, !['D', 'W', 'M'].includes(tf))}</div></div>`;
  }).join('');
}

async function start() {
  try {
    const cfg = await api('/api/config');
    if (cfg.chart_symbols && cfg.chart_symbols.length) symbols = cfg.chart_symbols.map((s) => s.toUpperCase());
  } catch (e) {
    $('status').textContent = `Could not load: ${e.message}`;
    return;
  }
  load(symbols.includes('QQQ') ? 'QQQ' : symbols[0]);
}
start();
