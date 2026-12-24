// Charts, the detail pages every design shares, and the mouse-over behavior.
const dark = () => !document.body.classList.contains('light');
const seriesColors = () => (dark() ? ['#3987e5', '#d95926', '#199e70'] : ['#2a78d6', '#c8501f', '#178a62']);
const zoneRow = (tf, p, d) => `<div class="zone"><b>${tf}</b><span class="gauge">
  <i style="left:${8 + p * 78}%;background:${zoneColor(p)}"></i></span><span>${zoneName(p)}</span><span class="muted">${d}</span></div>`;
const eventRow = ([t, n, d]) => `<div class="event"><span class="muted">${t}</span><b>${n}</b><span>${d}</span></div>`;

function returnsTable() {
  return `<table class="returns"><thead><tr><th></th>${PERIODS.map((p) => `<th>${p[0]}</th>`).join('')}</tr></thead><tbody>${
    SERIES.map((s) => `<tr><td>${s.name}</td>${PERIODS.map(([, d]) => `<td class="${tone(ret(s, d))}">${pct(ret(s, d))}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
}

function candles(sym, { w = 800, h = 260, n = 100, axis = true } = {}) {
  const all = BARS[sym]; const from = all.length - n; const right = axis ? 64 : 4;
  const band = all.map((_, i) => {
    if (i < 20) return null;
    const win = all.slice(i - 19, i + 1);
    const mid = win.reduce((t, b) => t + b[3], 0) / 20;
    const atr = win.reduce((t, b) => t + b[1] - b[2], 0) / 20;
    return [mid + 1.5 * atr, mid, mid - 1.5 * atr];
  });
  const vis = all.slice(from); const vb = band.slice(from);
  const lo = Math.min(...vis.map((b) => b[2]), ...vb.map((b) => b[2]));
  const hi = Math.max(...vis.map((b) => b[1]), ...vb.map((b) => b[0]));
  const step = (w - right) / n; const y = (p) => 8 + ((hi - p) / (hi - lo)) * (h - 16);
  const dp = sym === 'PSQ' ? 3 : 2;
  const line = (k) => `<path class="kelt ${k === 1 ? 'mid' : ''}" d="${vb.map((b, i) => `${i ? 'L' : 'M'}${((i + 0.5) * step).toFixed(1)},${y(b[k]).toFixed(1)}`).join('')}"/>`;
  const bars = vis.map(([o, hh, l, c], i) => {
    const x = (i + 0.5) * step; const cls = c >= o ? 'up' : 'dn';
    return `<g class="${cls}"><line x1="${x}" x2="${x}" y1="${y(hh)}" y2="${y(l)}"/><rect x="${x - step * 0.32}" width="${step * 0.64}" y="${y(Math.max(o, c))}" height="${Math.max(1, Math.abs(y(o) - y(c)))}"/></g>`;
  }).join('');
  const ticks = axis ? [0, 1, 2, 3].map((i) => { const p = hi - ((hi - lo) * i) / 3; return `<line class="grid" x1="0" x2="${w - right}" y1="${y(p)}" y2="${y(p)}"/><text x="${w - 58}" y="${y(p) + 4}">${p.toFixed(dp)}</text>`; }).join('') : '';
  return `<div class="plot" data-kind="candles" data-sym="${sym}" data-n="${n}" data-frac="${(w - right) / w}"><svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${sym} example candles">${ticks}${line(0)}${line(1)}${line(2)}${bars}</svg></div>`;
}

function perfChart({ w = 800, h = 250 } = {}) {
  const col = seriesColors(); const all = SERIES.flatMap((s) => s.v);
  const lo = Math.min(...all) - 1; const hi = Math.max(...all) + 1;
  const x = (i) => 40 + (i / 252) * (w - 120); const y = (v) => 10 + ((hi - v) / (hi - lo)) * (h - 24);
  const ends = SERIES.map((s, i) => ({ i, y: y(s.v[252]) })).sort((a, b) => a.y - b.y);
  for (let k = 1; k < ends.length; k++) ends[k].y = Math.max(ends[k].y, ends[k - 1].y + 14);
  return `<div class="legend">${SERIES.map((s, i) => `<span><i style="background:${col[i]}"></i>${s.name}</span>`).join('')}</div>
  <div class="plot" data-kind="perf" data-n="253" data-left="${40 / w}" data-frac="${(w - 80) / w}"><svg viewBox="0 0 ${w} ${h}" role="img" aria-label="Example growth of 100">${
    [0, 1, 2, 3].map((k) => { const v = hi - ((hi - lo) * k) / 3; return `<line class="grid" x1="40" x2="${w - 80}" y1="${y(v)}" y2="${y(v)}"/><text x="0" y="${y(v) + 4}">${v.toFixed(0)}</text>`; }).join('')}${
    SERIES.map((s, i) => `<path fill="none" stroke-width="2" stroke="${col[i]}" d="${s.v.map((v, j) => `${j ? 'L' : 'M'}${x(j).toFixed(1)},${y(v).toFixed(1)}`).join('')}"/>`).join('')}${
    ends.map((e) => `<text x="${w - 72}" y="${e.y + 4}">${SERIES[e.i].name}</text>`).join('')}</svg></div>`;
}

const goButtons = () => `<div class="go"><button class="long"><b>GO LONG</b><span>QQQ</span></button><button class="short"><b>GO SHORT</b><span>PSQ</span></button><button class="flat"><b>GO FLAT</b><span>CASH</span></button></div>`;
const orderButtons = () => `<div class="row"><button disabled>Change working orders</button><button class="danger" disabled>Cancel working orders</button><span class="muted">no working orders</span></div>`;
const panel = (title, body, extra = '') => `<section class="panel"><header><h2>${title}</h2>${extra}</header>${body}</section>`;

function ladder(sym, last, step, dp) {
  return `<div class="box"><h3>${sym} <span class="muted">last ${last.toFixed(dp)}</span></h3>
    <div class="row"><button>−</button><input value="${last.toFixed(dp)}" aria-label="${sym} price"><button>+</button><button>Buy</button><button>Bid</button></div>
    ${[1, 2, 3, 4, 5].map((i) => `<button class="rung">$${(last - i * step).toFixed(dp)}</button>`).join('')}</div>`;
}
const stopBox = (name, now, val, note) => `<div class="box"><h3>${name} <span class="muted">now ${now}</span></h3><p class="muted">${note}</p>
  <div class="row"><label>Stop $ <input value="${val}"></label><label>Keltner <select><option>off</option><option>1h</option><option>4h</option></select></label></div>
  <div class="row"><button>Place</button><button>Move</button><button class="danger">Cancel stop</button></div></div>`;
const slider = (sym, max, val) => `<label class="slider"><b>${sym}</b><input type="range" min="1" max="${max}" value="${val}" oninput="this.nextElementSibling.textContent=this.value+'¢'"><output>${val}¢</output></label>`;

/** One full page per menu item. */
const PAGES = {
  trading: () => panel('QQQ / PSQ', goButtons() + orderButtons())
    + panel('Price ladder', `<div class="grid2">${ladder('QQQ', 600, 0.1, 2)}${ladder('PSQ', 30, 0.005, 3)}</div>`)
    + panel('Stops', `<div class="grid2">${stopBox('Exit QQQ', '600.00', '591.20', 'Working in 4 accounts')}${stopBox('Enter QQQ', '600.00', '', 'No entry stop working')}${stopBox('Exit PSQ', '30.000', '', 'Not holding PSQ')}${stopBox('Enter PSQ', '30.000', '', 'No entry stop working')}</div>`, '<span class="muted">stop-limit · today only · 9:30–4:00</span>')
    + panel('Mutual-fund accounts', '<div class="go small-go"><button class="long"><b>FUND LONG</b><span>OTPIX</span></button><button class="short"><b>FUND SHORT</b><span>SOPIX</span></button><button class="flat"><b>FUND FLAT</b><span>CASH</span></button></div>'),
  charts: () => `<div class="row pick">${['1H', '4H', 'D', 'W', 'M'].map((t, i) => `<button class="${i ? '' : 'on'}">${t}</button>`).join('')}<span class="gap"></span>${['1D', '5D', '1M', '3M', '1Y', 'MAX'].map((t, i) => `<button class="${i === 2 ? 'on' : ''}">${t}</button>`).join('')}</div>`
    + ['QQQ', 'PSQ', 'NDX', 'NQ'].map((s) => panel(s, candles(s), '<span class="muted">1-hour bars · Keltner 20, 1.5 ATR</span>')).join(''),
  study: () => panel('All timeframes now', ZONES.map(([tf, p, d]) => zoneRow(tf, p, d)).join(''), '<span class="muted">QQQ</span>')
    + panel('Zones over time, and what followed each state', '<p>Your existing Study page moves here as it is, with this same menu around it.</p>'),
  accounts: () => `<div class="grid-cards">${ACCOUNTS.map((a) => panel(`<i class="dot"></i>${a.name}`, kv([
    ['Account', `…${a.id}`], ['Trading', pill('AVAILABLE', 'ok')], ['Buttons', a.kind === 'etf' ? 'QQQ / PSQ' : 'FUND (OTPIX / SOPIX)'],
    ['Cash available', money(a.cash)], [`${a.symbol} held`, num(a.shares)], ['Account value', money(a.value + a.cash)], ['Working orders', '0']]), pill('LONG', 'ok'))).join('')}</div>`,
  holdings: () => panel('Combined', PEEKS.holdings()) + panel('All holdings', `<div class="scroll"><table><thead><tr><th>Account</th><th>Symbol</th><th>Qty</th><th>Avg price</th><th>Value</th><th>Cash</th></tr></thead><tbody>${
    ACCOUNTS.map((a) => `<tr><td>${a.name}</td><td>${a.symbol}</td><td>${num(a.shares)}</td><td>${money(a.avg)}</td><td>${money(a.value)}</td><td>${money(a.cash)}</td></tr>`).join('')}</tbody></table></div>`),
  performance: () => panel('Growth of 100', perfChart(), '<span class="muted">deposits and withdrawals taken out</span>') + panel('Returns', returnsTable()),
  activity: () => panel('Today', EVENTS.map(eventRow).join(''), '<button>Refresh</button>'),
  logins: () => panel('Logins', LOGINS.map(([n, c, t, d, b]) => `<div class="login"><b>${n}</b><span>${pill(t, c)} <span class="muted">${d}</span></span><button>${b}</button></div>`).join('')),
  settings: () => panel('Max spread', slider('QQQ', 50, 10) + slider('PSQ', 10, 3), '<button>Defaults</button>'),
};

/** A dashboard card: name, key detail. Mouse-over behavior is set per design. */
const card = (id, extra = '') => `<a class="card" href="#${id}" data-peek="${id}"><span class="card-name">${section(id).icon}${section(id).name}</span>
  <strong class="${FACTS[id].cls || ''}">${FACTS[id].big}</strong><span class="muted">${FACTS[id].sub}</span>${extra}</a>`;
const peekHtml = (id) => `<h3>${section(id).name}</h3>${PEEKS[id]()}<a class="open" href="#${id}">Open ${section(id).name} →</a>`;
const marketPill = '<span class="live">LIVE · REAL MONEY</span><span class="muted market">Market open, regular session</span>';
const menuLinks = (withFact) => SECTIONS.map((s) => `<a href="#${s.id}" data-nav="${s.id}">${s.icon}<span>${s.name}</span>${withFact?.(s.id) || ''}${s.id === 'logins' ? '<em class="badge" title="A login expires in 1.4 days">1</em>' : ''}</a>`).join('');

let touching = false;
/** Start a design. mode: 'pop' floats beside the item, or a function(id, el) that shows the peek itself. */
function startDesign({ number, home, mode, onRoute }) {
  const bar = document.createElement('div');
  bar.className = 'sample-bar';
  bar.innerHTML = `<a href="./">All designs</a>${[1, 2, 3, 4, 5].map((n) => `<a class="${n === number ? 'on' : ''}" href="${n}.html">${n}</a>`).join('')}<span>Example numbers. Buttons do nothing.</span>`;
  document.body.prepend(bar);
  const pop = document.createElement('div'); pop.className = 'pop'; document.body.append(pop);
  let timer; let shown = null;
  const hide = () => { pop.classList.remove('show'); shown = null; };
  const show = (el) => {
    shown = el.dataset.peek;
    if (mode !== 'pop' && !el.dataset.pop) { mode(shown, el); return; }
    pop.innerHTML = peekHtml(shown); pop.classList.add('show'); pop.classList.toggle('tap', touching);
    const r = el.getBoundingClientRect(); const gap = 6;
    let x; let y;
    if (el.dataset.pop === 'below') { x = r.left; y = r.bottom; } else if (r.right + gap + pop.offsetWidth < innerWidth) { x = r.right + gap; y = r.top; } else if (r.left - gap - pop.offsetWidth > 0) { x = r.left - gap - pop.offsetWidth; y = r.top; } else { x = r.left; y = r.bottom + gap; }
    if (y + pop.offsetHeight > innerHeight - 8) y = el.dataset.pop === 'below' || r.top - pop.offsetHeight - gap < 40 || x !== r.left ? innerHeight - pop.offsetHeight - 8 : r.top - pop.offsetHeight - gap;
    pop.style.left = `${Math.max(8, Math.min(x, innerWidth - pop.offsetWidth - 8))}px`; pop.style.top = `${Math.max(40, y)}px`;
  };
  const later = (fn, ms) => { clearTimeout(timer); timer = setTimeout(fn, ms); };
  document.addEventListener('pointerdown', (e) => { touching = e.pointerType !== 'mouse'; }, true);
  document.addEventListener('pointerover', (e) => {
    if (e.pointerType !== 'mouse') return;
    const el = e.target.closest('[data-peek]');
    if (el) { if (el.dataset.peek !== shown) later(() => show(el), 120); else clearTimeout(timer); } else if (shown && pop.classList.contains('show')) later(hide, 250); else clearTimeout(timer);
  });
  document.addEventListener('focusin', (e) => { const el = e.target.closest('[data-peek]'); if (el && !touching) show(el); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hide(); });
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-peek]');
    // No mouse-over on a phone: the first tap shows the detail, the second opens the page.
    if (el && touching && shown !== el.dataset.peek) { e.preventDefault(); show(el); return; }
    if (e.target.closest('button:not([data-ui])')) toast('Design sample. Nothing was sent.');
    if (!el && !e.target.closest('.pop')) hide();
  });
  const route = () => {
    const id = section(location.hash.slice(1))?.id || 'home';
    clearTimeout(timer); hide();
    document.getElementById('view').innerHTML = id === 'home' ? home() : `<h1>${section(id).name}</h1>${PAGES[id]()}`;
    document.body.dataset.page = id;
    for (const a of document.querySelectorAll('[data-nav]')) a.toggleAttribute('data-on', a.dataset.nav === id);
    onRoute?.(id); scrollTo(0, 0);
  };
  addEventListener('hashchange', route); route(); chartHover();
}

function toast(msg) {
  document.querySelector('.toast')?.remove();
  const t = document.createElement('div'); t.className = 'toast'; t.setAttribute('role', 'status'); t.textContent = msg;
  document.body.append(t); setTimeout(() => t.remove(), 2200);
}

function chartHover() {
  const tip = document.createElement('div'); tip.className = 'tip'; document.body.append(tip);
  document.addEventListener('pointermove', (e) => {
    const p = e.target.closest('.plot'); if (!p) { tip.style.display = 'none'; return; }
    const r = p.getBoundingClientRect(); const left = Number(p.dataset.left || 0); const n = Number(p.dataset.n);
    const f = ((e.clientX - r.left) / r.width - left) / (p.dataset.frac - left);
    if (f < 0 || f > 1) { tip.style.display = 'none'; return; }
    if (p.dataset.kind === 'perf') {
      const i = Math.round(f * (n - 1)); const col = seriesColors();
      tip.innerHTML = `${252 - i} trading days ago<br>${SERIES.map((s, k) => `<i style="background:${col[k]}"></i>${s.name} ${s.v[i].toFixed(1)}`).join('<br>')}`;
    } else {
      const b = BARS[p.dataset.sym].slice(-n)[Math.min(n - 1, Math.floor(f * n))]; const dp = p.dataset.sym === 'PSQ' ? 3 : 2;
      tip.innerHTML = `${p.dataset.sym}<br>${['Open', 'High', 'Low', 'Close'].map((k, j) => `${k} ${b[j].toFixed(dp)}`).join('<br>')}`;
    }
    tip.style.display = 'block';
    tip.style.left = `${Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8)}px`; tip.style.top = `${Math.min(e.clientY + 14, innerHeight - tip.offsetHeight - 8)}px`;
  });
}
