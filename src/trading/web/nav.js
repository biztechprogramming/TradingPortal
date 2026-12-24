'use strict';
// The menu along the bottom, on the dashboard and on the Study page. The
// dashboard's pages are parts of one document: opening one only shows it, so
// nothing reloads and an order in progress is never interrupted.
const PAGES = [
  ['home', 'Dashboard', 'M3 11l9-8 9 8v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z'],
  ['trading', 'Trading', 'M7 4v16M7 4L3 8M7 4l4 4M17 20V4M17 20l-4-4M17 20l4-4'],
  ['charts', 'Charts', 'M6 3v4M6 15v4M4 7h4v8H4zM17 5v3M17 16v4M15 8h4v8h-4z'],
  ['accounts', 'Accounts', 'M3 4h7v7H3zM14 4h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'],
  ['study', 'Study', 'M3 6h18M3 12h18M3 18h18M8 4v4M15 10v4M11 16v4'],
  ['holdings', 'Holdings', 'M4 5h16M4 10h16M4 15h16M4 20h10'],
  ['performance', 'Performance', 'M3 20h18M4 16l5-6 4 3 7-9'],
  ['activity', 'Activity', 'M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z'],
  ['logins', 'Logins', 'M8 11V7a4 4 0 0 1 8 0v4M5 11h14v10H5z'],
  ['settings', 'Settings', 'M4 7h10M18 7h2M4 17h2M10 17h10M16 5v4M8 15v4'],
].map(([id, name, path]) => ({ id, name, icon: menuIcon(path) }));
const IN_ROW = 4;   // on a phone the rest sit behind More

function menuIcon(path) {
  return `<svg class="menu-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
}

(() => {
  const onStudy = window.location.pathname === '/study';
  const href = (id) => (id === 'study' ? '/study' : `${onStudy ? '/' : ''}#${id}`);
  const dock = document.createElement('nav');
  dock.id = 'dock';
  dock.className = 'dock';
  dock.setAttribute('aria-label', 'Main menu');
  const link = (p) => `<a href="${href(p.id)}" data-nav="${p.id}">${p.icon}<span>${p.name}</span></a>`;
  dock.innerHTML = PAGES.slice(0, IN_ROW).map(link).join('')
    + `<div id="dock-more" class="dock-more">${PAGES.slice(IN_ROW).map(link).join('')}</div>`
    + `<button id="dock-more-btn" type="button" aria-expanded="false" aria-controls="dock-more">${
      menuIcon('M5 12h.01M12 12h.01M19 12h.01')}<span>More</span></button>`;
  document.body.append(dock);

  const more = document.getElementById('dock-more');
  const moreBtn = document.getElementById('dock-more-btn');
  const openMore = (open) => {
    more.classList.toggle('open', open);
    moreBtn.setAttribute('aria-expanded', String(open));
  };
  moreBtn.addEventListener('click', () => openMore(!more.classList.contains('open')));
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#dock-more-btn')) openMore(false);
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') openMore(false); });

  function show(id) {
    document.body.dataset.page = id;
    for (const a of dock.querySelectorAll('[data-nav]')) {
      if (a.dataset.nav === id) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    moreBtn.classList.toggle('on', PAGES.findIndex((p) => p.id === id) >= IN_ROW);
  }

  function route() {
    const page = PAGES.find((p) => p.id === window.location.hash.slice(1) && p.id !== 'study') || PAGES[0];
    for (const el of document.querySelectorAll('main [data-page]')) {
      el.hidden = !el.dataset.page.split(' ').includes(page.id);
    }
    const title = document.getElementById('page-title');
    title.textContent = page.name;
    title.hidden = page.id === 'home';
    show(page.id);
    window.scrollTo(0, 0);
    document.dispatchEvent(new CustomEvent('pagechange', { detail: page.id }));
  }

  if (onStudy) show('study');
  else { window.addEventListener('hashchange', route); route(); }

  /** Schwab logins that need doing now or within two days. */
  Live.watch('logins', (data) => {
    const due = ((data.schwab?.enabled && data.schwab.logins) || [])
      .filter((l) => !['ok', 'unknown'].includes(l.state)).length;
    for (const el of [dock.querySelector('[data-nav="logins"]'), moreBtn]) {
      el.querySelector('.dock-badge')?.remove();
      if (due) el.insertAdjacentHTML('beforeend', `<em class="dock-badge" title="${due} Schwab login${due === 1 ? '' : 's'} to renew">${due}</em>`);
    }
  });
})();
