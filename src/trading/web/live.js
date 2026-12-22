'use strict';
// One connection to the server that everything on the page is pushed through.
// Nothing here polls: the server reads the brokers and sends what changed.
// The server is never silent for long, so silence means the connection died,
// however it died, and a new one is opened.
const Live = (() => {
  const SILENCE_MS = 12000;
  const feeds = new Map();   // key -> {last, callbacks}
  let token = '';
  let socket = null;
  let heard = 0;
  let retry = null;
  let delay = 500;
  let up = false;
  let onBadToken = () => {};
  let onUp = () => {};

  const badge = document.createElement('div');
  badge.id = 'live-badge';
  badge.setAttribute('role', 'status');
  badge.style.cssText = 'display:none;position:fixed;left:12px;bottom:12px;z-index:9999;padding:8px 12px;'
    + 'border-radius:8px;background:#7f1d1d;color:#fff;font:600 13px system-ui,sans-serif';
  document.body.appendChild(badge);
  function setUp(now) {
    up = now;
    badge.style.display = now ? 'none' : '';
    badge.textContent = 'Not connected — prices are not live. Reconnecting…';
  }

  const send = (message) => {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
  };

  function drop() {
    const old = socket;
    socket = null;
    if (old) {
      old.onopen = old.onmessage = old.onclose = old.onerror = null;
      try { old.close(); } catch { /* already gone */ }
    }
  }

  function connect() {
    clearTimeout(retry);
    drop();
    if (!token) return;
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
    socket = ws;
    heard = Date.now();
    ws.onopen = () => {
      heard = Date.now();
      send({ token });
      for (const key of feeds.keys()) send({ watch: key });
    };
    ws.onmessage = (event) => {
      heard = Date.now();
      delay = 500;
      if (!up) { setUp(true); onUp(); }
      const message = JSON.parse(event.data);
      const feed = message.feed && feeds.get(message.feed);
      if (!feed) return;
      feed.last = message.data;
      for (const callback of [...feed.callbacks]) run(callback, feed.last);
    };
    ws.onclose = (event) => {
      if (event.code === 4401) { drop(); token = ''; onBadToken(); return; }
      again();
    };
  }

  function again() {
    drop();
    setUp(false);
    clearTimeout(retry);
    retry = setTimeout(connect, delay);
    delay = Math.min(delay * 2, 5000);
  }

  // One panel failing to draw must not stop the others.
  function run(callback, data) {
    try { callback(data); } catch (err) { console.error(err); }
  }

  const check = () => { if (socket && Date.now() - heard > SILENCE_MS) again(); };
  setInterval(check, 2000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
  window.addEventListener('online', () => { delay = 500; if (token) connect(); });

  return {
    start(newToken, { badToken, connected } = {}) {
      token = newToken || '';
      if (badToken) onBadToken = badToken;
      if (connected) onUp = connected;
      connect();
    },
    /** Call back with the feed now, if known, and on every change. Returns stop(). */
    watch(key, callback) {
      let feed = feeds.get(key);
      if (!feed) {
        feed = { last: undefined, callbacks: new Set() };
        feeds.set(key, feed);
        send({ watch: key });
      }
      feed.callbacks.add(callback);
      if (feed.last !== undefined) queueMicrotask(() => {
        if (feed.callbacks.has(callback)) run(callback, feed.last);
      });
      return () => {
        feed.callbacks.delete(callback);
        if (!feed.callbacks.size && feeds.get(key) === feed) {
          feeds.delete(key);
          send({ unwatch: key });
        }
      };
    },
    last: (key) => feeds.get(key)?.last,
    /** Something changed here: read the accounts again now. */
    kick() { send({ kick: true }); },
  };
})();
