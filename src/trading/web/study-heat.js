'use strict';
// "What followed each state": for one timeframe, every regular-session hour
// in the history is a sample. Its state is that timeframe's last finished bar
// (no peeking at a bar still forming); its outcome is the return over the
// chosen horizon. Each cell = mean return in that state minus the mean over
// all samples, so 0 means "nothing special".
(() => {
  const st = window.study;
  const $ = (id) => document.getElementById(id);
  const HZ = [['1 hour', 0], ['1 day', 1], ['1 week', 5]];
  const PERIODS = [['all', 'All'], ['recent', 'Last 5 years'], ['older', 'Before the last 5 years']];
  const DIRS = [[1, '▲ rising'], [0, '▶ flat'], [-1, '▼ falling']];
  const SLOPES = [[1, 'Channel tilted up'], [0, 'Channel flat'], [-1, 'Channel tilted down']];
  const MIN_DAYS = 30;
  let tf = 'D', hz = 1, period = 'all', samples = null;
  const cache = new Map();

  /** Regular-session hourly closes with their forward returns, built once per symbol. */
  function buildSamples() {
    const H = st.H, D = st.series.D, out = [];
    const etHour = new Map();   // ET offset per UTC day, so formatToParts runs per day, not per bar
    const hourOf = (ts) => {
      const k = Math.floor(ts / st.DAY);
      if (!etHour.has(k)) { const p = st.etParts(k * st.DAY + 43200); etHour.set(k, (p.hour - 12 + 24) % 24); }
      const h = (Math.floor((ts % st.DAY) / 3600) + etHour.get(k) + 24) % 24;
      return h;
    };
    for (let i = 0; i < H.length - 1; i++) {
      const h = hourOf(H[i].ts);          // the bar's starting hour, Eastern
      if (h < 9 || h > 15) continue;      // bars ending 10:00–4:00 ET
      if (H[i].ts + 3600 > Date.now() / 1000) continue;
      const d = st.lowerBound(D, H[i].ts + 1) - 1;
      if (d < 0 || H[i].ts - D[d].ts >= st.DAY) continue;   // no daily bar that day
      const fwd = [];
      // next hour
      fwd.push(H[i + 1].ts - H[i].ts <= 4 * st.DAY ? H[i + 1].c / H[i].c - 1 : null);
      // same time 1 and 5 trading days later
      for (const k of [1, 5]) {
        let r = null;
        if (D[d + k]) {
          const target = D[d + k].ts + (H[i].ts - D[d].ts);
          const j = st.lowerBound(H, target);
          if (H[j] && H[j].ts - target < 7200) r = H[j].c / H[i].c - 1;
        }
        fwd.push(r);
      }
      out.push({ t: H[i].ts + 3600, day: d, fwd });
    }
    return out;
  }

  function compute() {
    const key = `${tf}|${hz}|${period}`;
    if (cache.has(key)) return cache.get(key);
    samples = samples || buildSamples();
    const hi = hz;   // fwd[] is in HZ order
    const cutoff = st.H[st.H.length - 1].ts - 5 * 365 * st.DAY;
    const cells = {};
    let sum = 0, n = 0, ups = 0;
    for (const s of samples) {
      if (period === 'recent' && s.t < cutoff) continue;
      if (period === 'older' && s.t >= cutoff) continue;
      const r = s.fwd[hi];
      if (r === null) continue;
      const b = st.finishedAt(tf, s.t);
      if (!b || b.zone === undefined || b.dir === undefined || b.slope === undefined) continue;
      sum += r; n++; if (r > 0) ups++;
      const k = `${b.slope}|${b.zone}|${b.dir}`;
      const c = cells[k] || (cells[k] = { sum: 0, n: 0, up: 0, days: new Set() });
      c.sum += r; c.n++; if (r > 0) c.up++; c.days.add(s.day);
    }
    const out = { cells, base: n ? sum / n : 0, baseUp: n ? ups / n : 0, n };
    cache.set(key, out);
    return out;
  }

  function buttons(id, list, isOn, set) {
    $(id).innerHTML = list.map(([v, label]) => `<button class="${isOn(v) ? 'on' : ''}" data-v="${v}">${label ?? v}</button>`).join(' ');
    $(id).querySelectorAll('button').forEach((b) => b.onclick = () => { set(b.dataset.v); render(); });
  }

  function color(v, max) {
    const t = Math.max(-1, Math.min(1, v / max));
    const mix = (a, b, k) => a.map((x, i) => Math.round(x + (b[i] - x) * k));
    const c = t >= 0 ? mix([238, 241, 244], [122, 200, 150], t) : mix([238, 241, 244], [238, 140, 134], -t);
    return `rgb(${c})`;
  }

  const pct = (v, d = 2) => `${v >= 0 ? '+' : ''}${(v * 100).toFixed(d)}%`;

  function render() {
    if (!st.H.length) return;
    const tfs = st.TFS.filter((x) => x.size).map((x) => [x.tf]);
    buttons('h-tf', tfs, (v) => v === tf, (v) => { tf = v; });
    buttons('h-hz', HZ.map(([l], i) => [i, l]), (v) => +v === hz, (v) => { hz = +v; });
    buttons('h-period', PERIODS, (v) => v === period, (v) => { period = v; });
    const res = compute();
    if (!res.n) { $('grids').innerHTML = '<div class="muted-note">no samples in this period</div>'; return; }
    $('h-base').textContent = `· average over all ${res.n.toLocaleString()} samples: ${pct(res.base, 3)}, up ${(res.baseUp * 100).toFixed(0)}% of the time`;
    const ex = Object.values(res.cells).filter((c) => c.days.size >= MIN_DAYS)
      .map((c) => Math.abs(c.sum / c.n - res.base)).sort((a, b) => a - b);
    const max = ex.length ? ex[Math.floor(ex.length * 0.9)] || ex[ex.length - 1] : 0.001;
    $('grids').innerHTML = SLOPES.map(([sv, sl]) => {
      let h = `<div><h3>${sl}</h3><table><tr><th></th>${DIRS.map(([, d]) => `<th>${d}</th>`).join('')}</tr>`;
      st.ZNAME.forEach((zn, zi) => {
        h += `<tr><th class="row">${zn}</th>`;
        for (const [dv, dl] of DIRS) {
          const c = res.cells[`${sv}|${zi}|${dv}`];
          const days = c ? c.days.size : 0;
          if (!c || days < MIN_DAYS) { h += `<td class="thin">${days} days</td>`; continue; }
          const e = c.sum / c.n - res.base;
          const tip = `${st.symbol} ${tf} · ${zn} · ${dl} · ${sl}\nnext ${HZ[hz][0]}: average ${pct(c.sum / c.n, 3)} `
            + `(${pct(e, 3)} vs all), up ${(c.up / c.n * 100).toFixed(0)}% of the time\n${c.n.toLocaleString()} samples on ${days} trading days`;
          h += `<td style="background:${color(e, max)}" title="${tip}"><div class="ret">${pct(e)}</div>`
            + `<div class="n">up ${(c.up / c.n * 100).toFixed(0)}% · ${days}d</div></td>`;
        }
        h += '</tr>';
      });
      return `${h}</table></div>`;
    }).join('');
  }

  window.onStudyData = () => { cache.clear(); samples = null; render(); };
})();
