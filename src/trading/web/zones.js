'use strict';
// Keltner zone math, shared by the Study page and the dashboard's Study tile so
// the two always read a bar the same way.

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
const ARROW = { 1: '<span style="color:var(--pos)">▲ rising</span>', 0: '<span style="color:var(--muted)">▶ flat</span>', '-1': '<span style="color:var(--neg)">▼ falling</span>' };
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

/** Monday to Friday, Eastern. */
function isWeekday(ts) {
  etMinute(ts);   // fills etOffset for this day
  const day = new Date((ts + etOffset.get(Math.floor(ts / DAY)) * 60) * 1000).getUTCDay();
  return day > 0 && day < 6;
}

/** Regular hours, weekdays: minute bars 9:30–4:00; hourly 9am–5pm, with 2h/4h rebuilt on the 1/5/9/13 ET clock. */
function rthRows(raw) {
  const out = { D: raw.D, W: raw.W, M: raw.M };
  for (const tf of ['5m', '15m', '30m']) {
    out[tf] = raw[tf].filter((r) => { const m = etMinute(r[0]); return m >= RTH_OPEN && m < RTH_CLOSE && isWeekday(r[0]); });
  }
  out['1h'] = raw['1h'].filter((r) => { const m = etMinute(r[0]); return m >= HOURLY_OPEN && m < HOURLY_CLOSE && isWeekday(r[0]); });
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

/** How long after a bar's end its reading still counts (longer = a gap in the data). */
function staleAfter(tf) {
  return { '5m': 4, '15m': 4, '30m': 4, '1h': 4, '2h': 4, '4h': 4, D: 5, W: 10, M: 40 }[tf] * DAY;
}
