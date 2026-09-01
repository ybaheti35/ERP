const _AUTH_KEY   = 'ims_logged_in';
const _TOKEN_KEY  = 'erp_token';
const _USER_KEY   = 'erp_user';
const API_ORIGIN  = window.location.origin;

const PERMS_ALL = ['view', 'add', 'edit', 'delete', 'export', 'confirm'];

const MARKETING_MATRIX = {
  production_pi: PERMS_ALL,
  // Tasks is held by every role — it is the shared assignment board. Which
  // tasks a user may assign or close is decided per row by the backend's
  // ROLE_RANK hierarchy, not by this matrix.
  tasks: PERMS_ALL,
  // Dashboard overview; each drill-down is gated on its own data module.
  dashboard: ['view'],
  // Personal inbox and delivery preferences.
  notifications: PERMS_ALL,
};

/**
 * Inventory: full Store+WIP IMS access except Grade Wise Stock and Month Wise
 * Consumption (omitted below), plus full Receiving & Processing access.
 * Mirrors backend INVENTORY_MATRIX. PO create/edit/delete/upload is hidden
 * separately via canWritePurchaseOrders() — this role's receiving_processing
 * grant intentionally stays coarse (same module covers invoices/palletization/
 * zone placement too), the finer PO-write split is backend-enforced.
 */
const INVENTORY_MATRIX = {
  ims_master: PERMS_ALL,
  // Tasks is held by every role — it is the shared assignment board. Which
  // tasks a user may assign or close is decided per row by the backend's
  // ROLE_RANK hierarchy, not by this matrix.
  tasks: PERMS_ALL,
  // Dashboard overview; each drill-down is gated on its own data module.
  dashboard: ['view'],
  // Personal inbox and delivery preferences.
  notifications: PERMS_ALL,
  ims_inventory: PERMS_ALL,
  ims_in: PERMS_ALL,
  ims_out: PERMS_ALL,
  ims_transfers: PERMS_ALL,
  ims_stock_history: PERMS_ALL,
  ims_rm: PERMS_ALL,
  ims_dropdown: PERMS_ALL,
  ims_finished_goods: PERMS_ALL,
  receiving_processing: PERMS_ALL,
};

/**
 * Production Manager: Inventory (view-only) + WIP In/Out + WIP transfer requests
 * + full Job Card access + read-only confirmed production orders (production_sheet,
 * distinct from production_pi/Order Sheet CRUD which stays ungranted).
 */
const PRODUCTION_MANAGER_MATRIX = {
  ims_inventory: ['view'],
  // Tasks is held by every role — it is the shared assignment board. Which
  // tasks a user may assign or close is decided per row by the backend's
  // ROLE_RANK hierarchy, not by this matrix.
  tasks: PERMS_ALL,
  // Dashboard overview; each drill-down is gated on its own data module.
  dashboard: ['view'],
  // Personal inbox and delivery preferences.
  notifications: PERMS_ALL,
  ims_in: ['view', 'add', 'edit'],
  ims_out: ['view', 'add', 'edit'],
  ims_transfers: ['view', 'add'],
  job_card: PERMS_ALL,
  production_sheet: ['view'],
};

/**
 * Inventory Manager: the whole of IMS SEZ (including Grade Wise and Month Wise,
 * which plain Inventory does not get), Receiving & Processing, the Electricity
 * meter readings and Job Card. Mirrors backend INVENTORY_MANAGER_MATRIX.
 * production_sheet view is what job-card.html reads to populate; Order Sheet
 * CRUD (production_pi) stays ungranted.
 */
const INVENTORY_MANAGER_MATRIX = {
  ims_master: PERMS_ALL,
  // Tasks is held by every role — it is the shared assignment board. Which
  // tasks a user may assign or close is decided per row by the backend's
  // ROLE_RANK hierarchy, not by this matrix.
  tasks: PERMS_ALL,
  // Dashboard overview; each drill-down is gated on its own data module.
  dashboard: ['view'],
  // Personal inbox and delivery preferences.
  notifications: PERMS_ALL,
  ims_inventory: PERMS_ALL,
  ims_in: PERMS_ALL,
  ims_out: PERMS_ALL,
  ims_transfers: PERMS_ALL,
  ims_grade_wise: PERMS_ALL,
  ims_month_wise_consumption: PERMS_ALL,
  ims_stock_history: PERMS_ALL,
  ims_rm: PERMS_ALL,
  ims_dropdown: PERMS_ALL,
  ims_finished_goods: PERMS_ALL,
  receiving_processing: PERMS_ALL,
  orders: PERMS_ALL,
  invoices: PERMS_ALL,
  palletization: PERMS_ALL,
  zone_placement: PERMS_ALL,
  electricity: PERMS_ALL,
  job_card: PERMS_ALL,
  production_sheet: ['view'],
};

/**
 * Export desk: the SPL export tracker plus the Order Sheet and PI Upload pages
 * its cards link to. Mirrors backend EXPORT_MATRIX. No IMS, no inbound
 * receiving, no user admin. PI approval stays owner-only.
 */
const EXPORT_MATRIX = {
  exports: PERMS_ALL,
  // Tasks is held by every role — it is the shared assignment board. Which
  // tasks a user may assign or close is decided per row by the backend's
  // ROLE_RANK hierarchy, not by this matrix.
  tasks: PERMS_ALL,
  // Dashboard overview; each drill-down is gated on its own data module.
  dashboard: ['view'],
  // Personal inbox and delivery preferences.
  notifications: PERMS_ALL,
  production_pi: PERMS_ALL,
  production_sheet: ['view'],
};

/** Production module nav tabs → permission module */
const PRODUCTION_TAB_MODULE = {
  'production-pi.html': 'production_pi',
  'production-sheet.html': 'production_sheet',
  'job-card.html': 'job_card',
};

/** IMS tab href basename → permission module */
const IMS_TAB_HREF_MODULE = {
  'ims-master.html': 'ims_master',
  'ims-inventory.html': 'ims_inventory',
  'ims-in.html': 'ims_in',
  'ims-out.html': 'ims_out',
  'ims-transfers.html': 'ims_transfers',
  'ims-grade-wise.html': 'ims_grade_wise',
  'ims-month-wise-consumption.html': 'ims_month_wise_consumption',
  'ims-stock-history.html': 'ims_stock_history',
  'ims-rm.html': 'ims_rm',
  'ims-dropdown.html': 'ims_dropdown',
  'ims-finished-goods.html': 'ims_finished_goods',
};

/** Direct URL blocking for pages staff cannot open */
const PAGE_GUARD_RULES = [
  { file: 'ims-master.html', module: 'ims_master', redirect: 'ims-inventory.html' },
  { file: 'ims-grade-wise.html', module: 'ims_grade_wise', redirect: 'ims-inventory.html' },
  { file: 'ims-rm.html', module: 'ims_rm', redirect: 'ims-inventory.html' },
  { file: 'ims-dropdown.html', module: 'ims_dropdown', redirect: 'ims-inventory.html' },
  { file: 'ims-transfers.html', module: 'ims_transfers', redirect: 'ims-inventory.html' },
  { file: 'ims-month-wise-consumption.html', module: 'ims_month_wise_consumption', redirect: 'ims-inventory.html' },
  { file: 'ims-stock-history.html', module: 'ims_stock_history', redirect: 'ims-inventory.html' },
  { file: 'ims-finished-goods.html', module: 'ims_finished_goods', redirect: 'ims-inventory.html' },
  { file: 'users.html', module: 'users', redirect: 'index.html' },
  // Reachable by every real role; the rule exists so an account whose role
  // normalises to none cannot open it by typing the URL.
  { file: 'tasks.html', module: 'tasks', redirect: 'index.html' },
  { file: 'task-scorecard.html', module: 'tasks', redirect: 'index.html' },
  { file: 'dashboard.html', module: 'dashboard', redirect: 'index.html' },
  { file: 'dashboard-inbound.html', module: 'receiving_processing', redirect: 'dashboard.html' },
  { file: 'dashboard-stock.html', module: 'ims_inventory', redirect: 'dashboard.html' },
  { file: 'dashboard-production.html', module: 'job_card', redirect: 'dashboard.html' },
  { file: 'dashboard-outbound.html', module: 'exports', redirect: 'dashboard.html' },
  // Personal notification settings — every real role has them.
  { file: 'notification-settings.html', module: 'notifications', redirect: 'index.html' },
  { file: 'approvals.html', module: 'po_approvals', redirect: 'index.html' },
  { file: 'pi-upload.html', module: 'production_pi', redirect: 'index.html' },
  // Create PI sits at the same desk as PI Upload and the Order Sheet.
  { file: 'pi-create.html', module: 'production_pi', redirect: 'index.html' },
  { file: 'exports.html', module: 'exports', redirect: 'index.html' },
  // The licences exist to be drawn on by export dispatches, so they share the
  // export desk's permission rather than getting one of their own.
  { file: 'advance-license-master.html', module: 'exports', redirect: 'index.html' },
  { file: 'production-pi.html', module: 'production_pi', redirect: 'index.html' },
  // Electricity & Maintenance is module-gated rather than owner-only, so
  // Inventory Manager can reach it. Backend agrees via the "electricity" module.
  { file: 'owner-electricity-maintenance.html', module: 'electricity', redirect: 'index.html' },
  { file: 'electricity-solar-supply.html', module: 'electricity', redirect: 'index.html' },
];

/** Owner homepage module hub pages — not for other roles. */
const OWNER_ONLY_PAGES = [
  'owner-group-home.html',
  // CRM, reached from the Group Owner Portal. Owner-only like the portal
  // itself; the API agrees via the "crm" permission module, which no role
  // matrix grants yet.
  'crm-home.html',
  'crm-rai-approved-products.html',
  'crm-rai-product-development.html',
  'crm-tracking.html',
  'owner-export.html',
  'owner-procurement-production.html',
  'owner-hr-mdo.html',
  'owner-checklists.html',
  'owner-accounts.html',
  // Accounts Reports sheets. Owner-only like the hub they hang off; the API
  // agrees via permissions.OWNER_ONLY_MODULES rather than relying on this.
  'accounts-checklist.html',
  'accounts-inward-sheet.html',
  'accounts-payment-due-dates.html',
  'accounts-forward-report.html',
  'accounts-insurance.html',
  'owner-directors-document.html',
  'owner-ea-to-director.html',
  // The deletion archive and the sign-in log. Owner-only here and, more to the
  // point, owner-only at the API via permissions.OWNER_ONLY_MODULES — this list
  // hides the link, the server is what actually refuses.
  'audit-log.html',
  'user-analytics.html',
];

function pageBasename() {
  const parts = location.pathname.split('/').filter(Boolean);
  return parts[parts.length - 1] || '';
}

/**
 * Set once we start navigating away (rejected session, or a page guard bouncing
 * this role elsewhere). The auth gate reads it to decide whether revealing the
 * page is correct — while a redirect is in flight the loading shell must STAY
 * up, otherwise the user sees a frame of the page they aren't allowed on.
 */
let _authRedirecting = false;

function navigateAway(href) {
  _authRedirecting = true;
  window.location.replace(href);
}

/** Live roles. Anything else — including a removed role still on an account —
 *  becomes 'none' and is granted nothing. Mirrors backend normalize_role. */
const ROLES = ['owner', 'marketing', 'production_manager', 'inventory', 'inventory_manager', 'export'];

function normalizeRole(role) {
  if (!role) return 'none';
  const r = String(role).trim().toLowerCase();
  return ROLES.includes(r) ? r : 'none';
}

function getCurrentUser() {
  try { return JSON.parse(localStorage.getItem(_USER_KEY)); } catch (_) { return null; }
}

function currentUserRole() {
  return normalizeRole(getCurrentUser()?.role);
}

function isOwner() {
  return currentUserRole() === 'owner';
}

/** User administration is owner-only now that manager has been removed. */
function isAdminRole() {
  return currentUserRole() === 'owner';
}

const ROLE_MATRICES = {
  marketing: MARKETING_MATRIX,
  production_manager: PRODUCTION_MANAGER_MATRIX,
  inventory: INVENTORY_MATRIX,
  inventory_manager: INVENTORY_MANAGER_MATRIX,
  export: EXPORT_MATRIX,
};

/** Empty matrix for anything unrecognised — deny by default. */
function matrixForRole(role) {
  return ROLE_MATRICES[role] || {};
}

function can(module, action) {
  const role = currentUserRole();
  if (module === 'po_approvals' || module === 'accounts') return role === 'owner';
  if (role === 'owner') return true;
  const matrix = matrixForRole(role);
  const allowed = matrix[module];
  if (!allowed || !allowed.length) return false;
  return allowed.includes(action);
}

/**
 * PO create/edit/delete/upload gating. The Inventory role gets full
 * receiving_processing access (invoices, remaining PO quantities,
 * palletization, zone placement) but must never write a Purchase Order
 * itself — only view/reference existing ones. Backend enforces this too
 * (see permissions._is_blocked_po_write); this just hides the buttons.
 */
function canWritePurchaseOrders() {
  if (currentUserRole() === 'inventory') return false;
  return can('receiving_processing', 'add');
}

function getAuthHeaders() {
  const token = localStorage.getItem(_TOKEN_KEY);
  const h = { 'Content-Type': 'application/json' };
  if (token) h['Authorization'] = 'Bearer ' + token;
  return h;
}

function clearAuthStorage() {
  localStorage.removeItem(_TOKEN_KEY);
  localStorage.removeItem(_USER_KEY);
  localStorage.removeItem(_AUTH_KEY);
}

/**
 * fetch() wrapper for protected API calls: merges Bearer token, preserves method/body.
 * On HTTP 401 clears auth and redirects to login.html.
 */
async function authFetch(url, options = {}) {
  const token = localStorage.getItem(_TOKEN_KEY);
  const opts = { ...options };
  const h = new Headers(options.headers != null ? options.headers : {});
  if (token) {
    h.set('Authorization', 'Bearer ' + token);
  }
  if (opts.body instanceof FormData) {
    h.delete('Content-Type');
  }
  opts.headers = h;
  const res = await fetch(url, opts);
  if (res.status === 401) {
    clearAuthStorage();
    navigateAway('login.html');
    throw new Error('Unauthorized');
  }
  return res;
}

async function login(username, password) {
  try {
    const res = await fetch(API_ORIGIN + '/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    const json = await res.json();
    if (!json.ok) return { ok: false, error: json.error || 'Login failed' };
    localStorage.setItem(_TOKEN_KEY, json.token);
    localStorage.setItem(_USER_KEY, JSON.stringify(json.user));
    localStorage.setItem(_AUTH_KEY, 'true');
    return { ok: true, user: json.user };
  } catch (err) {
    return { ok: false, error: 'Could not reach server' };
  }
}

function loginLandingHref(user) {
  const r = String(user && user.role != null ? user.role : '').trim().toLowerCase();
  // The demo tenant gets its own gateway. owner-group-home.html hardcodes a
  // real group's name, logo and subsidiaries, so the demo has a parallel page
  // with its own fictional group rather than a branching version of that one.
  if (r === 'owner') return (user && user.is_demo) ? 'demo-group-home.html' : 'owner-group-home.html';
  if (r === 'marketing') return 'production-pi.html';
  if (r === 'production_manager') return 'index.html';
  if (r === 'inventory' || r === 'inventory_manager') return 'index.html';
  if (r === 'export') return 'index.html';
  return 'index.html';
}

async function logout() {
  try {
    await fetch(API_ORIGIN + '/api/logout', {
      method: 'POST',
      headers: getAuthHeaders(),
    });
  } catch (_) {}
  localStorage.removeItem(_TOKEN_KEY);
  localStorage.removeItem(_USER_KEY);
  localStorage.removeItem(_AUTH_KEY);
  navigateAway('login.html');
}

async function checkAuth() {
  const token = localStorage.getItem(_TOKEN_KEY);
  if (!token) {
    clearAuthStorage();
    navigateAway('login.html');
    return null;
  }
  try {
    const res = await authFetch(API_ORIGIN + '/api/me', {});
    const json = await res.json();
    if (!json.ok) {
      clearAuthStorage();
      navigateAway('login.html');
      return null;
    }
    localStorage.setItem(_USER_KEY, JSON.stringify(json.user));
    return json.user;
  } catch (err) {
    if (err && err.message === 'Unauthorized') return null;
    return JSON.parse(localStorage.getItem(_USER_KEY) || 'null');
  }
}

function enforcePagePermission() {
  const base = pageBasename();
  const role = currentUserRole();

  if (role === 'marketing') {
    if (base !== 'production-pi.html') {
      navigateAway('production-pi.html');
    }
    return;
  }

  // The two group gateways are owner-only AND mutually exclusive by tenant.
  // Each carries a different group's identity, so a demo account must never
  // land on the real one and a real owner must never land on the fictional one.
  if (base === 'demo-group-home.html' || base === 'owner-group-home.html') {
    if (!isOwner()) { navigateAway('index.html'); return; }
    const demo = !!getCurrentUser()?.is_demo;
    const want = demo ? 'demo-group-home.html' : 'owner-group-home.html';
    if (base !== want) navigateAway(want);
    return;
  }

  if (OWNER_ONLY_PAGES.includes(base)) {
    if (!isOwner()) {
      navigateAway('index.html');
    }
    return;
  }

  if (base === 'production-sheet.html') {
    navigateAway('job-card.html');
    return;
  }

  if (base === 'job-card.html') {
    if (can('job_card', 'view') || can('production_sheet', 'view')) return;
    navigateAway('production-pi.html');
    return;
  }

  const rule = PAGE_GUARD_RULES.find((r) => r.file === base);
  if (!rule) return;
  if (can(rule.module, 'view')) return;
  navigateAway(rule.redirect);
}

function applyPermissionVisibility() {
  document.querySelectorAll('a.module-tab[href]').forEach((a) => {
    const href = a.getAttribute('href');
    if (!href) return;
    const base = href.split('/').pop();
    const imsMod = IMS_TAB_HREF_MODULE[base];
    if (imsMod) {
      if (!can(imsMod, 'view')) {
        a.style.display = 'none';
      }
      return;
    }
    const prodMod = PRODUCTION_TAB_MODULE[base];
    if (prodMod) {
      if (!can(prodMod, 'view')) {
        a.style.display = 'none';
      }
      return;
    }
  });

  document.querySelectorAll('[data-perm-module]').forEach((el) => {
    const mod = el.getAttribute('data-perm-module');
    const act = el.getAttribute('data-perm-action') || 'view';
    if (!can(mod, act)) {
      el.style.display = 'none';
    }
  });

  const base = pageBasename();

  if (base === 'ims-in.html' || base === 'ims-out.html') {
    const mod = base === 'ims-in.html' ? 'ims_in' : 'ims_out';
    if (!can(mod, 'delete')) {
      document.querySelectorAll('.btn-delete').forEach((b) => {
        b.style.display = 'none';
      });
    }
    if (!can(mod, 'export')) {
      const ex = document.getElementById('btnExport');
      if (ex) ex.style.display = 'none';
    }
  }

  if (base === 'ims-inventory.html' && !can('ims_inventory', 'export')) {
    const ex = document.getElementById('btnExport');
    if (ex) ex.style.display = 'none';
  }

  if (base === 'ims-month-wise-consumption.html' && !can('ims_month_wise_consumption', 'export')) {
    ['btnExport', 'btnExportMat'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.style.display = 'none';
    });
  }

  if (base === 'ims-stock-history.html' && !can('ims_stock_history', 'export')) {
    const ex = document.getElementById('btnExport');
    if (ex) ex.style.display = 'none';
  }

  if (base === 'ims-finished-goods.html' && !can('ims_finished_goods', 'export')) {
    document.querySelectorAll('button.btn-ghost').forEach((b) => {
      if ((b.textContent || '').includes('Export CSV')) b.style.display = 'none';
    });
  }

  const mu = document.getElementById('btnManageUsers');
  if (mu) {
    // Must set explicit display: clearing inline style leaves .btn-manage-users { display:none } in CSS.
    mu.style.display = isAdminRole() ? 'inline-flex' : 'none';
    mu.style.alignItems = 'center';
  }
}

function ensureDemoBanner(user) {
  const existing = document.getElementById('erp-demo-banner');
  if (!user || !user.is_demo) {
    if (existing) existing.remove();
    document.documentElement.classList.remove('erp-demo-mode');
    return;
  }
  document.documentElement.classList.add('erp-demo-mode');
  if (existing) return;
  const el = document.createElement('div');
  el.id = 'erp-demo-banner';
  el.setAttribute('role', 'status');
  el.textContent = 'Demo environment — all data is fictional';
  el.style.cssText = [
    'position:sticky',
    'top:0',
    'z-index:10000',
    'width:100%',
    'box-sizing:border-box',
    'padding:6px 14px',
    'text-align:center',
    'font:500 12px/1.4 ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif',
    'letter-spacing:0.01em',
    'color:#3f3a32',
    'background:#f3ead7',
    'border-bottom:1px solid #e2d3b5',
  ].join(';');
  document.body.insertBefore(el, document.body.firstChild);
}

function applyTenantBranding(user) {
  if (!user) return;
  const name = (user.company_name || '').trim();
  if (!name) return;

  // Homepage hero + footer
  document.querySelectorAll('.hero-brand').forEach((el) => {
    el.textContent = name;
  });
  document.querySelectorAll('.footer-minimal-inner > span').forEach((el) => {
    if (/Satyam/i.test(el.textContent || '')) {
      el.textContent = `© ${new Date().getFullYear()} ${name}. All rights reserved.`;
    }
  });

  // Shared nav brand text (keep mark/icon nodes)
  document.querySelectorAll('a.nav-logo').forEach((a) => {
    const mark = a.querySelector('.nav-logo-mark');
    const textNodes = [...a.childNodes].filter((n) => n.nodeType === Node.TEXT_NODE);
    if (textNodes.length) {
      textNodes[textNodes.length - 1].textContent = name;
    } else if (!mark) {
      a.textContent = name;
    } else {
      // mark + text sibling after mark
      let filled = false;
      a.childNodes.forEach((n) => {
        if (n.nodeType === Node.TEXT_NODE && (n.textContent || '').trim()) {
          n.textContent = ' ' + name;
          filled = true;
        }
      });
      if (!filled) {
        a.appendChild(document.createTextNode(name));
      }
    }
    if (mark && user.is_demo) mark.textContent = 'FO';
  });

  // Document titles that hardcode Satyam
  if (document.title && /Satyam/i.test(document.title)) {
    document.title = document.title.replace(/Satyam PlastFab Limited|Satyam PlastFab|Satyam Polyplast/gi, name);
  }

  // Login page logo name (if present while already authenticated redirect won't hit)
  document.querySelectorAll('.logo-name').forEach((el) => {
    if (/Satyam/i.test(el.textContent || '')) el.textContent = name;
  });
}

window.__erpAuthReady = (async () => {
  if (location.pathname.endsWith('login.html')) return null;
  const gate = window.erpAuthGate;
  try {
    const u = await checkAuth();
    if (!u) {
      // checkAuth bounces to login on a rejected session — keep the shell up so
      // no protected content flashes on the way out. It can also return null
      // WITHOUT redirecting (offline, no cached user); reveal in that case so
      // the shell never becomes a dead end.
      if (!_authRedirecting && gate) gate.forceReveal();
      return null;
    }
    enforcePagePermission();
    // Guard bounced this role elsewhere — leave the page hidden until the new
    // document takes over, rather than briefly painting data they can't see.
    if (_authRedirecting) return u;
    applyPermissionVisibility();
    ensureDemoBanner(u);
    applyTenantBranding(u);
    // Pages doing their own role-dependent rendering hold the gate (see
    // erpAuthGate.hold); the shell lifts once they release too.
    if (gate) gate.authResolved();
    return u;
  } catch (err) {
    // An unexpected failure must never strand the user behind the shell.
    if (gate) gate.forceReveal();
    return null;
  }
})();

window.ensureDemoBanner = ensureDemoBanner;
window.applyTenantBranding = applyTenantBranding;

window.getCurrentUser = getCurrentUser;
window.currentUserRole = currentUserRole;
window.isOwner = isOwner;
window.isAdminRole = isAdminRole;
window.can = can;
window.canWritePurchaseOrders = canWritePurchaseOrders;
window.loginLandingHref = loginLandingHref;
window.applyPermissionVisibility = applyPermissionVisibility;
window.enforcePagePermission = enforcePagePermission;
window.authFetch = authFetch;
window.getAuthHeaders = getAuthHeaders;
