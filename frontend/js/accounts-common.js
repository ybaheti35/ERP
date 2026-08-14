/**
 * Shared chrome and helpers for the Accounts Reports pages.
 *
 * These pages reuse css/tracker-page.css — the ERP's existing visual system for
 * table pages (nav, header, sticky-header tables, modal, form fields, footer) —
 * plus css/accounts-page.css for the few things it does not already cover.
 *
 * It deliberately does NOT reuse js/tracker-page.js. That renderer is a
 * session-only preview: no API, no edit, no delete, and it states in its own
 * modal that nothing is saved to a server. Twelve pages depend on it as-is.
 * These pages are database-backed, so they share the styling and bring their
 * own persistence rather than bending a preview widget into a CRUD one.
 */
(function () {
  'use strict';

  const ORIGIN = window.location.origin;

  function esc(v) {
    if (v === null || v === undefined) return '';
    return String(v).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  /**
   * Every API response is checked for BOTH transport and application failure —
   * the backend answers 4xx with {ok:false,error} and the message is written for
   * a person, so it is surfaced verbatim rather than replaced with "failed".
   */
  async function api(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const res = await authFetch(`${ORIGIN}${path}`, opts);
    let json = null;
    try { json = await res.json(); } catch (_) { /* empty or non-JSON body */ }
    if (!res.ok || (json && json.ok === false) || (json && json.error)) {
      throw new Error((json && json.error) || `HTTP ${res.status}`);
    }
    return json || {};
  }

  let toastTimer = null;
  function toast(message, kind) {
    let el = document.getElementById('ac-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'ac-toast';
      document.body.appendChild(el);
    }
    el.className = 'ac-toast is-open ' + (kind === 'error' ? 'is-error' : 'is-ok');
    el.textContent = message;
    clearTimeout(toastTimer);
    // Errors stay up long enough to read and copy; confirmations do not linger.
    toastTimer = setTimeout(() => { el.className = 'ac-toast'; }, kind === 'error' ? 7000 : 2600);
  }

  /** Page shell: nav, header, a slot for the page, footer. */
  function chrome(config) {
    const {
      title,
      subtitle = '',
      moduleTag = 'Accounts Module',
      backHref = 'owner-accounts.html',
      backLabel = 'Back to Accounts Reports',
      toolbarHtml = '',
      // This shell is module-neutral and is now used outside Accounts, so the
      // breadcrumb and footer name the owning module instead of always saying
      // "Accounts". Defaults keep every existing Accounts page identical.
      crumbLabel = 'Accounts',
      footerLabel = 'Accounts module',
    } = config;

    document.title = `${title} | Satyam PlastFab ERP`;
    const root = document.getElementById('ac-root');
    root.innerHTML = `
      <nav>
        <a class="nav-logo" href="index.html"><div class="nav-logo-mark">SP</div>Satyam PlastFab</a>
        <div class="nav-right">
          <a href="${esc(backHref)}"><button class="btn-ghost">← ${esc(backLabel)}</button></a>
          <button type="button" class="btn-ghost" onclick="logout()">Logout</button>
        </div>
      </nav>
      <div class="page-wrap">
        <div class="ac-breadcrumb">
          <a href="index.html">Home</a><span>›</span>
          <a href="${esc(backHref)}">${esc(crumbLabel)}</a><span>›</span>
          <span>${esc(title)}</span>
        </div>
        <div class="page-header">
          <div class="page-header-left">
            <div class="page-module-tag"><span class="page-module-dot"></span>${esc(moduleTag)}</div>
            <h1 class="page-title">${esc(title)}</h1>
            ${subtitle ? `<div class="page-subtitle">${esc(subtitle)}</div>` : ''}
          </div>
          <div class="page-header-right ac-header-actions">${toolbarHtml}</div>
        </div>
        <div id="ac-body"></div>
        <div class="page-footer">
          <div class="page-footer-left">${esc(footerLabel)} · <a href="${esc(backHref)}">← ${esc(backLabel)}</a></div>
          <div class="page-footer-right">Satyam PlastFab ERP · © 2026</div>
        </div>
      </div>
    `;
    return document.getElementById('ac-body');
  }

  /**
   * Retitle a page after chrome() has run.
   *
   * Some pages only learn their own title once data has loaded — a CRM sheet
   * is named after the buyer in scope, which is not known until the Buyer
   * Master answers. Updates the heading, the last breadcrumb and the tab title
   * together so they cannot disagree.
   */
  function setTitle(title) {
    document.title = `${title} | Satyam PlastFab ERP`;
    const heading = document.querySelector('.page-title');
    if (heading) heading.textContent = title;
    const crumbs = document.querySelectorAll('.ac-breadcrumb > span');
    const last = crumbs[crumbs.length - 1];
    if (last) last.textContent = title;
  }

  /* ── The three states every page has to be able to show ── */

  function loadingHtml(label) {
    return `<div class="ac-state"><div class="ac-spinner"></div><div>${esc(label || 'Loading…')}</div></div>`;
  }

  function emptyHtml(title, hint) {
    return `<div class="ac-state">
      <div class="ac-state-icon">🗒️</div>
      <div class="ac-state-title">${esc(title)}</div>
      ${hint ? `<div class="ac-state-hint">${esc(hint)}</div>` : ''}
    </div>`;
  }

  function errorHtml(message, retryFn) {
    return `<div class="ac-state is-error">
      <div class="ac-state-icon">⚠️</div>
      <div class="ac-state-title">Could not load this sheet</div>
      <div class="ac-state-hint">${esc(message)}</div>
      ${retryFn ? `<button type="button" class="btn-cancel ac-retry" onclick="${esc(retryFn)}()">Try again</button>` : ''}
    </div>`;
  }

  /* ── Formatting. Values arrive as STRINGS so stored precision survives the
       trip; these format for reading without ever becoming the edit value. ── */

  function fmtMoney(value, places) {
    if (value === null || value === undefined || value === '') return null;
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value);
    return n.toLocaleString('en-IN', {
      minimumFractionDigits: places === undefined ? 2 : places,
      maximumFractionDigits: places === undefined ? 2 : places,
    });
  }

  /** Rates keep their significant places rather than being padded to a fixed 8. */
  function fmtRate(value) {
    if (value === null || value === undefined || value === '') return null;
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value);
    const decimals = (String(value).split('.')[1] || '').replace(/0+$/, '').length;
    return n.toLocaleString('en-IN', {
      minimumFractionDigits: Math.min(Math.max(decimals, 2), 8),
      maximumFractionDigits: 8,
    });
  }

  /**
   * Dates are shown as DD/MM/YYYY throughout, deliberately numeric and
   * zero-padded. Built by hand rather than via toLocaleDateString so the output
   * cannot shift with the machine's locale — that is how a date silently becomes
   * MM/DD for one user and not another.
   */
  function fmtDate(value) {
    if (!value) return null;
    const parts = String(value).slice(0, 10).split('-');
    if (parts.length !== 3) return String(value);
    const [y, m, d] = parts.map(Number);
    if (!y || !m || !d) return String(value);
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d)}/${pad(m)}/${y}`;
  }

  const DASH = '<span class="tp-muted">—</span>';

  function todayISO() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }

  window.AccountsCommon = {
    ORIGIN, esc, api, toast, chrome, setTitle,
    loadingHtml, emptyHtml, errorHtml,
    fmtMoney, fmtRate, fmtDate, todayISO, DASH,
  };
})();
