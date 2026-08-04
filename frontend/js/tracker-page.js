/**
 * TrackerPage — shared renderer for the owner Export proof-of-concept pages.
 *
 * Frontend-only: rows live in a plain in-memory array for the current
 * session (no localStorage, no API calls, nothing persisted). Each page
 * just supplies a column/section config and calls TrackerPage.init(config).
 *
 * config = {
 *   title, subtitle?, backHref?, backLabel?, addLabel?, moduleTag?,
 *   columns: [{ key, label, type: 'text'|'number'|'date'|'url'|'email'|'select'|'file', options?, placeholder? }],
 *   sections?: [{ title, keys: [columnKey, ...] }],  // omit for a flat form
 *   wideModal?: boolean,
 *   stickyFirstColumn?: boolean,
 * }
 */
(function () {
  function esc(v) {
    if (v === null || v === undefined) return '';
    return String(v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  const INPUT_TYPE_MAP = { number: 'number', date: 'date', url: 'url', email: 'email', 'datetime-local': 'datetime-local' };

  function fieldInputHtml(col) {
    const id = 'tpf_' + col.key;
    if (col.type === 'select') {
      const opts = (col.options || []).map((o) => `<option value="${esc(o)}">${esc(o)}</option>`).join('');
      return `<select class="field-select" id="${id}" data-key="${esc(col.key)}"><option value="">—</option>${opts}</select>`;
    }
    if (col.type === 'file') {
      return `<input type="file" class="field-input" id="${id}" data-key="${esc(col.key)}" data-type="file" />`;
    }
    const inputType = INPUT_TYPE_MAP[col.type] || 'text';
    return `<input type="${inputType}" class="field-input" id="${id}" data-key="${esc(col.key)}" placeholder="${esc(col.placeholder || col.label)}" />`;
  }

  function fieldBlock(col) {
    return `
      <div class="tp-field">
        <label class="field-label" for="tpf_${esc(col.key)}">${esc(col.label)}</label>
        ${fieldInputHtml(col)}
      </div>
    `;
  }

  function renderModalBody(columns, sections) {
    if (sections && sections.length) {
      return sections
        .map((sec) => {
          const cols = sec.keys.map((k) => columns.find((c) => c.key === k)).filter(Boolean);
          return `
            <div class="tp-section">
              <div class="tp-section-title">${esc(sec.title)}</div>
              <div class="tp-field-grid">${cols.map(fieldBlock).join('')}</div>
            </div>
          `;
        })
        .join('');
    }
    return `<div class="tp-field-grid">${columns.map(fieldBlock).join('')}</div>`;
  }

  function formatCell(col, val) {
    if (val === undefined || val === null || val === '') return '<span class="tp-muted">—</span>';
    if (col.type === 'url') return `<a href="${esc(val)}" target="_blank" rel="noopener" class="tp-link">${esc(val)}</a>`;
    return esc(val);
  }

  function init(config) {
    const {
      title,
      subtitle = 'Preview build — sample data only. Entries you add exist for this browser session only and are not saved anywhere.',
      backHref = 'owner-export.html',
      backLabel = 'Back to Export',
      addLabel = 'Add Entry',
      moduleTag = 'Export Module',
      columns,
      sections = null,
      wideModal = false,
      fullscreenModal = false,
      stickyFirstColumn = false,
    } = config;

    const rows = [];
    document.title = `${title} | Satyam PlastFab ERP`;

    const root = document.getElementById('tp-root');
    root.innerHTML = `
      <nav>
        <div class="nav-logo"><div class="nav-logo-mark">SP</div>Satyam PlastFab</div>
        <div class="nav-right">
          <a href="${esc(backHref)}"><button class="btn-ghost">← ${esc(backLabel)}</button></a>
        </div>
      </nav>
      <div class="page-wrap">
        <div class="page-header">
          <div class="page-header-left">
            <div class="page-module-tag"><span class="page-module-dot"></span>${esc(moduleTag)}</div>
            <h1 class="page-title">${esc(title)}</h1>
            <div class="page-subtitle">${esc(subtitle)}</div>
          </div>
          <div class="page-header-right">
            <button class="btn-add-entry" id="tpAddBtn">+ ${esc(addLabel)}</button>
          </div>
        </div>
        <div class="tp-table-card">
          <div class="tp-table-scroll">
            <table class="tp-table">
              <thead><tr>${columns.map((c, i) => `<th class="${stickyFirstColumn && i === 0 ? 'tp-sticky-col' : ''}">${esc(c.label)}</th>`).join('')}</tr></thead>
              <tbody id="tpTbody"></tbody>
            </table>
          </div>
        </div>
        <div class="page-footer">
          <div class="page-footer-left">Export module (preview) · <a href="${esc(backHref)}">← Return to Export</a></div>
          <div class="page-footer-right">Satyam PlastFab ERP · © 2026</div>
        </div>
      </div>
      <div class="modal-overlay" id="tpModal">
        <div class="modal-box ${wideModal ? 'modal-wide' : ''} ${fullscreenModal ? 'modal-fullscreen' : ''}">
          <div class="modal-head">
            <div class="modal-title">${esc(addLabel)}</div>
            <div class="modal-sub">${esc(title)} — session preview only, nothing is saved to a server</div>
          </div>
          <div class="modal-body">${renderModalBody(columns, sections)}</div>
          <div class="modal-foot">
            <button class="btn-cancel" id="tpCancelBtn">Cancel</button>
            <button class="btn-save" id="tpSaveBtn">Save Entry</button>
          </div>
        </div>
      </div>
    `;

    function renderRows() {
      const tbody = document.getElementById('tpTbody');
      if (!rows.length) {
        tbody.innerHTML = `<tr class="tp-empty-row"><td colspan="${columns.length}">No entries yet. Click "${esc(addLabel)}" above to add the first row for this session.</td></tr>`;
        return;
      }
      tbody.innerHTML = rows
        .map(
          (r) => `<tr>${columns.map((c, i) => `<td class="${stickyFirstColumn && i === 0 ? 'tp-sticky-col' : ''}">${formatCell(c, r[c.key])}</td>`).join('')}</tr>`
        )
        .join('');
    }

    function resetFields() {
      columns.forEach((c) => {
        const el = document.getElementById('tpf_' + c.key);
        if (el) el.value = '';
      });
    }

    function openModal() {
      document.getElementById('tpModal').classList.add('is-open');
    }
    function closeModal() {
      document.getElementById('tpModal').classList.remove('is-open');
      resetFields();
    }

    document.getElementById('tpAddBtn').addEventListener('click', openModal);
    document.getElementById('tpCancelBtn').addEventListener('click', closeModal);
    document.getElementById('tpModal').addEventListener('click', (e) => {
      if (e.target.id === 'tpModal') closeModal();
    });
    document.getElementById('tpSaveBtn').addEventListener('click', () => {
      const row = {};
      columns.forEach((c) => {
        const el = document.getElementById('tpf_' + c.key);
        if (!el) return;
        if (c.type === 'file') {
          row[c.key] = el.files && el.files[0] ? el.files[0].name : '';
        } else {
          row[c.key] = el.value;
        }
      });
      rows.push(row);
      closeModal();
      renderRows();
    });

    renderRows();
  }

  window.TrackerPage = { init };
})();
