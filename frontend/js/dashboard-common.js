/**
 * Dashboard renderer.
 *
 * The backend returns one envelope for every page — kpis, then sections that are
 * either charts or tables — so there is a single renderer here and the five page
 * files are thin shells. Adding a panel is a backend change and nothing else.
 *
 * Charts are hand-drawn SVG rather than a charting library. Four shapes are
 * needed (donut, vertical bars, horizontal bars, grouped bars) and they come to
 * less code than the loader for a dependency, with nothing to break if a CDN is
 * unreachable and no third-party script running inside an authenticated page.
 */
(function () {
  'use strict';

  const C = window.AccountsCommon;
  const esc = C.esc;

  const PALETTE = ['#1a65f0', '#0891b2', '#f59e0b', '#7c3aed', '#0f766e',
                   '#dc2626', '#64748b', '#c026d3', '#65a30d', '#e11d48'];

  /* ── Formatting ───────────────────────────────────────────────────────── */

  /** Indian grouping, and short forms so a crore does not overflow a tile. */
  function compact(n) {
    if (n === null || n === undefined || !Number.isFinite(Number(n))) return '—';
    const v = Number(n);
    const abs = Math.abs(v);
    if (abs >= 1e7) return (v / 1e7).toFixed(abs >= 1e8 ? 0 : 2) + ' Cr';
    if (abs >= 1e5) return (v / 1e5).toFixed(abs >= 1e6 ? 0 : 2) + ' L';
    if (abs >= 1000) return v.toLocaleString('en-IN', { maximumFractionDigits: 0 });
    if (Number.isInteger(v)) return String(v);
    return v.toLocaleString('en-IN', { maximumFractionDigits: 2 });
  }

  function full(n) {
    if (n === null || n === undefined || !Number.isFinite(Number(n))) return '—';
    return Number(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
  }

  function cell(v) {
    if (v === null || v === undefined || v === '') return C.DASH;
    if (typeof v === 'number') return `<span class="db-num">${full(v)}</span>`;
    return esc(v);
  }

  /* ── KPI tiles ────────────────────────────────────────────────────────── */

  function kpisHtml(kpis) {
    if (!kpis || !kpis.length) return '';
    return `<div class="db-kpis">${kpis.map((k) => {
      const unit = k.unit || '';
      const prefix = unit === '₹' ? '₹' : '';
      const suffix = (unit && unit !== '₹') ? ` <span class="db-kpi-unit">${esc(unit)}</span>` : '';
      return `<div class="db-kpi ${k.tone ? 'is-' + esc(k.tone) : ''}">
        <div class="db-kpi-label">${esc(k.label)}</div>
        <div class="db-kpi-value" title="${esc(full(k.value))}">${
          prefix}${esc(compact(k.value))}${suffix}</div>
        ${k.hint ? `<div class="db-kpi-hint">${esc(k.hint)}</div>` : ''}
      </div>`;
    }).join('')}</div>`;
  }

  /* ── Charts ───────────────────────────────────────────────────────────── */

  function donut(series, unit) {
    const total = series.reduce((s, d) => s + (Number(d.value) || 0), 0);
    if (!total) return emptyChart();
    const R = 62, r = 38, cx = 74, cy = 74;
    let angle = -Math.PI / 2;
    const arcs = series.map((d, i) => {
      const share = (Number(d.value) || 0) / total;
      const sweep = share * Math.PI * 2;
      const a0 = angle, a1 = angle + sweep;
      angle = a1;
      // A single 100% slice cannot be drawn as an arc — the start and end points
      // coincide and the path collapses. Draw it as a ring instead.
      if (share > 0.999) {
        return `<circle cx="${cx}" cy="${cy}" r="${(R + r) / 2}" fill="none"
                 stroke="${PALETTE[i % PALETTE.length]}" stroke-width="${R - r}" />`;
      }
      const p = (rad, a) => `${cx + rad * Math.cos(a)} ${cy + rad * Math.sin(a)}`;
      const large = sweep > Math.PI ? 1 : 0;
      return `<path d="M ${p(R, a0)} A ${R} ${R} 0 ${large} 1 ${p(R, a1)}
                       L ${p(r, a1)} A ${r} ${r} 0 ${large} 0 ${p(r, a0)} Z"
                    fill="${PALETTE[i % PALETTE.length]}" />`;
    }).join('');
    return `<div class="db-donut-wrap">
      <svg viewBox="0 0 148 148" class="db-donut" role="img">${arcs}</svg>
      <div class="db-legend">${series.map((d, i) => `
        <div class="db-legend-row">
          <span class="db-swatch" style="background:${PALETTE[i % PALETTE.length]}"></span>
          <span class="db-legend-label">${esc(d.label)}</span>
          <span class="db-legend-value">${esc(compact(d.value))}${
            unit && unit !== '₹' ? ' ' + esc(unit) : ''}</span>
          <span class="db-legend-pct">${((Number(d.value) || 0) / total * 100).toFixed(0)}%</span>
        </div>`).join('')}</div>
    </div>`;
  }

  function bars(series, unit) {
    const max = Math.max(...series.map((d) => Number(d.value) || 0), 0);
    if (!max) return emptyChart();
    return `<div class="db-bars">${series.map((d) => `
      <div class="db-bar-col" title="${esc(d.label)}: ${esc(full(d.value))}">
        <div class="db-bar-val">${esc(compact(d.value))}</div>
        <div class="db-bar-track">
          <div class="db-bar-fill" style="height:${
            Math.max(2, (Number(d.value) || 0) / max * 100)}%"></div>
        </div>
        <div class="db-bar-label">${esc(shortMonth(d.label))}</div>
      </div>`).join('')}</div>`;
  }

  /** Two bars per slot — planned against actual, or received against issued. */
  function grouped(series, unit, hint) {
    const max = Math.max(...series.flatMap((d) => (d.values || []).map(Number)), 0);
    if (!max) return emptyChart();
    const names = (hint || '').split('/').map((s) => s.trim()).filter(Boolean);
    return `<div class="db-bars is-grouped">${series.map((d) => `
      <div class="db-bar-col">
        <div class="db-bar-track is-pair">
          ${(d.values || []).map((v, i) => `
            <div class="db-bar-fill" title="${esc(names[i] || '')} ${esc(full(v))}"
                 style="height:${Math.max(2, (Number(v) || 0) / max * 100)}%;
                        background:${PALETTE[i % PALETTE.length]}"></div>`).join('')}
        </div>
        <div class="db-bar-label">${esc(shortMonth(d.label))}</div>
      </div>`).join('')}</div>
      ${names.length ? `<div class="db-legend is-inline">${names.map((n, i) => `
        <div class="db-legend-row"><span class="db-swatch"
          style="background:${PALETTE[i % PALETTE.length]}"></span>
          <span class="db-legend-label">${esc(n)}</span></div>`).join('')}</div>` : ''}`;
  }

  function hbars(series, unit) {
    const max = Math.max(...series.map((d) => Number(d.value) || 0), 0);
    if (!max) return emptyChart();
    return `<div class="db-hbars">${series.map((d, i) => `
      <div class="db-hbar-row" title="${esc(d.label)}: ${esc(full(d.value))}">
        <div class="db-hbar-label">${esc(d.label)}</div>
        <div class="db-hbar-track">
          <div class="db-hbar-fill" style="width:${
            Math.max(1, (Number(d.value) || 0) / max * 100)}%;
            background:${PALETTE[i % PALETTE.length]}"></div>
        </div>
        <div class="db-hbar-value">${esc(compact(d.value))}</div>
      </div>`).join('')}</div>`;
  }

  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  /** "2026-08" reads better as "Aug 26" on a cramped axis. */
  function shortMonth(label) {
    const m = /^(\d{4})-(\d{2})$/.exec(String(label || ''));
    if (!m) return label;
    return `${MONTHS[Number(m[2]) - 1]} ${m[1].slice(2)}`;
  }

  function emptyChart() {
    return '<div class="db-chart-empty">No data for this period.</div>';
  }

  function chartHtml(item) {
    let body;
    if (item.type === 'donut') body = donut(item.series || [], item.unit);
    else if (item.type === 'hbars') body = hbars(item.series || [], item.unit);
    else if (item.type === 'group') body = grouped(item.series || [], item.unit, item.hint);
    else body = bars(item.series || [], item.unit);
    return `<div class="db-card">
      <div class="db-card-title">${esc(item.title)}${
        item.unit ? `<span class="db-card-unit">${esc(item.unit)}</span>` : ''}</div>
      ${body}
    </div>`;
  }

  /* ── Tables ───────────────────────────────────────────────────────────── */

  function tableHtml(section) {
    const rows = section.rows || [];
    return `<div class="db-card is-table">
      <div class="db-card-title">${esc(section.title)}
        ${rows.length ? `<span class="db-card-unit">${rows.length}</span>` : ''}</div>
      ${section.hint ? `<div class="db-card-hint">${esc(section.hint)}</div>` : ''}
      ${rows.length ? `<div class="tp-table-scroll"><table class="tp-table">
          <thead><tr>${(section.columns || []).map((c) =>
            `<th>${esc(c)}</th>`).join('')}</tr></thead>
          <tbody>${rows.map((r) => `<tr>${r.map((v) =>
            `<td>${cell(v)}</td>`).join('')}</tr>`).join('')}</tbody>
        </table></div>`
        : `<div class="db-chart-empty">${esc(section.empty || 'Nothing to show.')}</div>`}
    </div>`;
  }

  /* ── Page ─────────────────────────────────────────────────────────────── */

  const PAGE_FILE = {
    overview: 'dashboard.html',
    inbound: 'dashboard-inbound.html',
    stock: 'dashboard-stock.html',
    production: 'dashboard-production.html',
    outbound: 'dashboard-outbound.html',
  };

  function tabsHtml(pages, current) {
    if (!pages || pages.length < 2) return '';
    return `<div class="db-tabs">${pages.map((p) => `
      <a class="db-tab ${p.page === current ? 'is-active' : ''}"
         href="${esc(PAGE_FILE[p.page] || 'dashboard.html')}">${esc(p.title)}</a>`).join('')}</div>`;
  }

  function render(host, data, page) {
    const sections = (data.sections || []).map((s) => {
      if (s.kind === 'table') return tableHtml(s);
      if (s.kind === 'charts') {
        return `<div class="db-grid">${(s.items || []).map(chartHtml).join('')}</div>`;
      }
      return '';
    }).join('');

    const hasAnything = (data.kpis || []).length || (data.sections || []).length;

    host.innerHTML = `
      ${tabsHtml(data.pages, page)}
      ${(data.notes || []).length ? `<div class="db-notes">
        ${data.notes.map((n) => `<div class="db-note">${esc(n)}</div>`).join('')}
      </div>` : ''}
      ${kpisHtml(data.kpis)}
      ${sections}
      ${!hasAnything ? C.emptyHtml('Nothing to show yet',
          'This page fills in as the underlying records are entered.') : ''}
      <div class="db-foot">
        ${data.cached ? `Figures cached ${data.age_seconds}s ago.` : 'Figures are current.'}
        <button type="button" class="db-refresh" id="dbRefresh">Refresh now</button>
      </div>
    `;
    const btn = host.querySelector('#dbRefresh');
    if (btn) btn.addEventListener('click', () => window.DashboardPage.load(page, true));
  }

  const state = { host: null, page: null };

  async function load(page, fresh) {
    const host = state.host;
    if (!host) return;
    try {
      if (!fresh) host.innerHTML = C.loadingHtml('Loading figures…');
      const data = await C.api('GET', `/api/dashboards/${page}${fresh ? '?fresh=1' : ''}`);
      render(host, data.dashboard || {}, page);
    } catch (err) {
      host.innerHTML = C.errorHtml(err.message);
    }
  }

  /** Each page file calls this and nothing else. */
  async function start(page) {
    const title = { overview: 'Dashboard', inbound: 'Inbound', stock: 'Stock',
                    production: 'Production', outbound: 'Outbound' }[page] || 'Dashboard';
    const host = C.chrome({
      title: page === 'overview' ? 'Dashboard' : `Dashboard — ${title}`,
      subtitle: '',
      moduleTag: 'Dashboard',
      backHref: 'index.html',
      backLabel: 'Back to Home',
      footerLabel: 'Dashboard',
    });
    const crumb = document.querySelector('.ac-breadcrumb');
    if (crumb) {
      crumb.innerHTML = page === 'overview'
        ? '<a href="index.html">Home</a><span>›</span><span>Dashboard</span>'
        : `<a href="index.html">Home</a><span>›</span>`
          + `<a href="dashboard.html">Dashboard</a><span>›</span><span>${esc(title)}</span>`;
    }
    state.host = host;
    state.page = page;
    await load(page, false);
    if (window.erpAuthGate) window.erpAuthGate.release();
  }

  window.DashboardPage = { start, load, compact, full };
})();
