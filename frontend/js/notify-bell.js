/**
 * Notification bell.
 *
 * Dropped into any page with one script tag. It finds that page's own top bar
 * and sits in it — see HOST_SELECTORS and watchForHost below, which also cover
 * the pages that build their nav after this script has run. 61 pages were not
 * written to a single layout, so the bell adapts rather than requiring each of
 * them to change.
 *
 * Reads only the in-app channel. Email and WhatsApp are the worker's business;
 * this is the copy that lives inside the app.
 */
(function () {
  'use strict';

  const ORIGIN = window.location.origin;
  // Long enough not to be chatty, short enough that a badge is not stale when
  // someone is sitting on a page waiting for an approval.
  const POLL_MS = 120000;

  let items = [];
  let unread = 0;
  let open = false;
  let root = null;

  function esc(v) {
    if (v === null || v === undefined) return '';
    return String(v).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function when(value) {
    if (!value) return '';
    const then = new Date(value);
    if (Number.isNaN(then.getTime())) return '';
    const mins = Math.round((Date.now() - then.getTime()) / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.round(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.round(hours / 24);
    if (days < 8) return `${days}d ago`;
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(then.getDate())}/${pad(then.getMonth() + 1)}/${then.getFullYear()}`;
  }

  function styles() {
    if (document.getElementById('nb-styles')) return;
    const el = document.createElement('style');
    el.id = 'nb-styles';
    el.textContent = `
      .nb-wrap { position: relative; display: inline-flex; }
      .nb-fixed { position: fixed; top: 14px; right: 16px; z-index: 1200; }
      .nb-btn {
        position: relative; display: inline-flex; align-items: center; justify-content: center;
        width: 38px; height: 38px; border-radius: 10px; cursor: pointer;
        background: #fff; border: 1px solid rgba(148,163,184,0.35);
        font-size: 1rem; line-height: 1; padding: 0;
        transition: border-color 0.15s, box-shadow 0.15s;
      }
      .nb-btn:hover { border-color: #1a65f0; box-shadow: 0 2px 10px rgba(15,23,42,0.08); }
      .nb-count {
        position: absolute; top: -5px; right: -5px; min-width: 18px; height: 18px;
        padding: 0 5px; border-radius: 999px; background: #dc2626; color: #fff;
        font-size: 0.65rem; font-weight: 800; display: flex; align-items: center;
        justify-content: center; font-family: inherit;
      }
      .nb-count[hidden] { display: none; }
      .nb-panel {
        position: absolute; top: 46px; right: 0; width: min(390px, calc(100vw - 24px));
        max-height: 70vh; overflow-y: auto; z-index: 1300;
        background: #fff; border: 1px solid rgba(148,163,184,0.3); border-radius: 12px;
        box-shadow: 0 12px 40px rgba(15,23,42,0.16); display: none;
        font-family: 'Inter', system-ui, sans-serif;
      }
      .nb-panel.is-open { display: block; }
      .nb-fixed .nb-panel { position: fixed; top: 60px; right: 16px; }
      .nb-head {
        display: flex; align-items: center; justify-content: space-between;
        padding: 12px 14px; border-bottom: 1px solid rgba(226,232,240,0.9);
        position: sticky; top: 0; background: #fff; border-radius: 12px 12px 0 0;
      }
      .nb-title { font-size: 0.82rem; font-weight: 700; color: #0f172a; }
      .nb-actions { display: flex; gap: 6px; align-items: center; }
      .nb-link {
        background: none; border: 0; padding: 0; cursor: pointer;
        font-size: 0.72rem; font-weight: 600; color: #1a65f0; font-family: inherit;
      }
      .nb-link:hover { text-decoration: underline; }
      .nb-item {
        display: block; padding: 11px 14px; border-bottom: 1px solid rgba(226,232,240,0.7);
        text-decoration: none; color: inherit; cursor: pointer;
      }
      .nb-item:hover { background: rgba(26,101,240,0.035); }
      .nb-item.is-unread { background: rgba(26,101,240,0.05); }
      .nb-item.is-unread .nb-subj::before {
        content: ''; display: inline-block; width: 6px; height: 6px; border-radius: 50%;
        background: #1a65f0; margin-right: 7px; vertical-align: middle;
      }
      .nb-subj { font-size: 0.79rem; font-weight: 600; color: #0f172a; line-height: 1.35; }
      .nb-body { font-size: 0.72rem; color: #64748b; margin-top: 3px; line-height: 1.4;
                 white-space: pre-wrap; }
      .nb-when { font-size: 0.66rem; color: #94a3b8; margin-top: 4px; }
      .nb-empty { padding: 26px 14px; text-align: center; font-size: 0.76rem; color: #94a3b8; }
      .nb-foot {
        padding: 10px 14px; border-top: 1px solid rgba(226,232,240,0.9); text-align: center;
        position: sticky; bottom: 0; background: #fff;
      }
    `;
    document.head.appendChild(el);
  }

  async function call(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const fetcher = window.authFetch || window.fetch;
    const res = await fetcher(ORIGIN + path, opts);
    const json = await res.json().catch(() => null);
    if (!res.ok || (json && json.ok === false)) {
      throw new Error((json && json.error) || `HTTP ${res.status}`);
    }
    return json || {};
  }

  /**
   * Where to put the bell.
   *
   * The 61 pages here were not built to one layout: some ship a static
   * `.nav-right`, the homepage uses `.top-bar-actions`, and the Accounts-style
   * pages build their nav at runtime inside AccountsCommon.chrome() — which
   * runs *after* this script does. So the host is looked up in preference
   * order, and home() is retried as the page finishes building itself.
   */
  const HOST_SELECTORS = ['.nav-right', '.top-bar-actions', '.ac-header-actions'];

  function findHost() {
    for (const selector of HOST_SELECTORS) {
      const el = document.querySelector(selector);
      if (el) return el;
    }
    return null;
  }

  function home(wrap) {
    const host = findHost();
    if (!host) return false;
    if (wrap.parentElement === host) return true;
    // Left of the page's own buttons, so it never covers Logout.
    host.insertBefore(wrap, host.firstChild);
    wrap.classList.remove('nb-fixed');
    return true;
  }

  function watchForHost(wrap) {
    if (home(wrap)) return;
    // Floating is the interim state, not the destination.
    wrap.classList.add('nb-fixed');
    const observer = new MutationObserver(() => {
      if (home(wrap)) observer.disconnect();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    // Backstop for a page that never grows a nav at all.
    setTimeout(() => observer.disconnect(), 15000);
  }

  function mount() {
    styles();
    const wrap = document.createElement('div');
    wrap.className = 'nb-wrap';
    wrap.innerHTML = `
      <button type="button" class="nb-btn" id="nbBtn" title="Notifications" aria-label="Notifications">
        🔔<span class="nb-count" id="nbCount" hidden></span>
      </button>
      <div class="nb-panel" id="nbPanel">
        <div class="nb-head">
          <span class="nb-title">Notifications</span>
          <div class="nb-actions">
            <button type="button" class="nb-link" id="nbAllRead">Mark all read</button>
          </div>
        </div>
        <div id="nbList"></div>
        <div class="nb-foot">
          <a class="nb-link" href="notification-settings.html" style="text-decoration:none;">
            Notification settings
          </a>
        </div>
      </div>
    `;

    // Parked on the body first so it exists, then homed into the page's own nav
    // as soon as there is one to home it into.
    document.body.appendChild(wrap);
    root = wrap;
    watchForHost(wrap);

    wrap.querySelector('#nbBtn').addEventListener('click', (e) => {
      e.stopPropagation();
      open = !open;
      wrap.querySelector('#nbPanel').classList.toggle('is-open', open);
      if (open) refresh();
    });
    wrap.querySelector('#nbAllRead').addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await call('POST', '/api/notifications/read', {});
        await refresh();
      } catch (_) { /* a failed mark-read is not worth an alert */ }
    });
    document.addEventListener('click', (e) => {
      if (!open || wrap.contains(e.target)) return;
      open = false;
      wrap.querySelector('#nbPanel').classList.remove('is-open');
    });
  }

  function render() {
    if (!root) return;
    const count = root.querySelector('#nbCount');
    count.textContent = unread > 99 ? '99+' : String(unread);
    count.hidden = unread === 0;

    root.querySelector('#nbList').innerHTML = items.length ? items.map((n) => `
      <div class="nb-item ${n.read_at ? '' : 'is-unread'}" data-id="${n.id}"
           data-link="${esc(n.link_url || '')}">
        <div class="nb-subj">${esc(n.subject)}</div>
        ${n.body ? `<div class="nb-body">${esc(String(n.body).slice(0, 220))}</div>` : ''}
        <div class="nb-when">${esc(when(n.created_at))}</div>
      </div>
    `).join('') : '<div class="nb-empty">Nothing new.</div>';

    root.querySelectorAll('.nb-item').forEach((el) => {
      el.addEventListener('click', async () => {
        const id = Number(el.getAttribute('data-id'));
        const link = el.getAttribute('data-link');
        // Mark read before navigating, so the badge is right when they come back.
        try { await call('POST', '/api/notifications/read', { ids: [id] }); } catch (_) {}
        if (link) window.location.href = link;
        else { await refresh(); }
      });
    });
  }

  async function refresh() {
    try {
      const data = await call('GET', '/api/notifications');
      items = data.notifications || [];
      unread = Number(data.unread || 0);
      render();
    } catch (_) {
      // Silent: a bell that cannot load must not disrupt the page it sits on.
    }
  }

  async function boot() {
    // Never paint the bell on the login page or before auth has settled.
    if (/login\.html$/.test(window.location.pathname)) return;
    try { await window.__erpAuthReady; } catch (_) { return; }
    if (!localStorage.getItem('erp_token')) return;
    mount();
    await refresh();
    setInterval(refresh, POLL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
