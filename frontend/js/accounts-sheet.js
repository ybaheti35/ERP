/**
 * AccountsSheet — database-backed CRUD table for the flat Accounts sheets
 * (Plastfab Inward Sheet, Accounts Forward Report).
 *
 * Add / Edit / Delete / Search / sort, against /api/accounts/<key>. One
 * renderer rather than one per sheet: the two differ only in their column
 * spec, so only the column spec differs.
 *
 * The backend validates every field independently of anything here — these
 * input types are an affordance, not the enforcement.
 */
(function () {
  'use strict';

  const C = window.AccountsCommon;
  const esc = C.esc;

  function init(config) {
    const {
      apiKey, title, subtitle, columns,
      addLabel = 'Add Row',
      searchPlaceholder = 'Search…',
      emptyTitle = 'No rows yet',
      emptyHint = '',
      stickyFirstColumn = false,
    } = config;

    let rows = [];
    let search = '';
    let sortKey = null;
    let sortDir = 1;
    let editingId = null;
    let busy = false;
    let SERVER_OPTIONS = {};

    const body = C.chrome({
      title,
      subtitle,
      toolbarHtml: `
        <input type="search" id="acSearch" class="ac-search" placeholder="${esc(searchPlaceholder)}" />
        <button type="button" class="btn-add-entry" id="acAddBtn">+ ${esc(addLabel)}</button>
      `,
    });

    body.innerHTML = `
      <div class="tp-table-card">
        <div class="tp-table-scroll" id="acScroll"></div>
      </div>
      <div class="ac-rowcount" id="acRowCount"></div>
      <div class="modal-overlay" id="acModal">
        <div class="modal-box modal-wide">
          <div class="modal-head">
            <div class="modal-title" id="acModalTitle">${esc(addLabel)}</div>
            <div class="modal-sub">${esc(title)}</div>
          </div>
          <div class="modal-body">
            <div class="ac-form-error" id="acFormError"></div>
            <div class="tp-field-grid" id="acFields"></div>
          </div>
          <div class="modal-foot">
            <button class="btn-cancel" id="acCancelBtn">Cancel</button>
            <button class="btn-save" id="acSaveBtn">Save</button>
          </div>
        </div>
      </div>
    `;

    /* ── Rendering ── */

    /** A select's stored value mapped to the label the user picked it by. */
    function labelFor(col, value) {
      const found = (optionsFor(col) || []).find(
        (o) => String(typeof o === 'object' ? o.value : o) === String(value));
      if (!found) return value;
      return typeof found === 'object' ? found.label : found;
    }

    /** Options come either inline on the column or from /api/accounts/options. */
    function optionsFor(col) {
      if (Array.isArray(col.options)) return col.options;
      if (col.optionsKey) return SERVER_OPTIONS[col.optionsKey] || [];
      return [];
    }

    function cellHtml(col, row) {
      const raw = row[col.key];
      // A derived field that is deliberately empty reads as NA, not as a gap —
      // e.g. USD credited to the USD account has no rupee value to state.
      if ((raw === null || raw === undefined || raw === '') && col.naWhen && col.naWhen(row)) {
        return `<span class="ac-na">NA</span>`;
      }
      if (raw === null || raw === undefined || raw === '') return C.DASH;
      if (col.type === 'money') return `<span class="ac-num">${esc(C.fmtMoney(raw))}</span>`;
      if (col.type === 'rate') return `<span class="ac-num">${esc(C.fmtRate(raw))}</span>`;
      if (col.type === 'number') return `<span class="ac-num">${esc(C.fmtMoney(raw, 4).replace(/\.?0+$/, ''))}</span>`;
      if (col.type === 'date') return `<span class="ac-date">${esc(C.fmtDate(raw))}</span>`;
      if (col.type === 'status') return `<span class="ac-pill">${esc(raw)}</span>`;
      if (col.type === 'select') return `<span class="ac-pill">${esc(labelFor(col, raw))}</span>`;
      return esc(raw);
    }

    function sorted(list) {
      if (!sortKey) return list;
      const col = columns.find((c) => c.key === sortKey);
      const numeric = col && ['money', 'rate', 'number'].includes(col.type);
      return list.slice().sort((a, b) => {
        const av = a[sortKey], bv = b[sortKey];
        // Blanks sort last in both directions — an empty cell is not "smallest".
        const aEmpty = av === null || av === undefined || av === '';
        const bEmpty = bv === null || bv === undefined || bv === '';
        if (aEmpty && bEmpty) return 0;
        if (aEmpty) return 1;
        if (bEmpty) return -1;
        if (numeric) return (Number(av) - Number(bv)) * sortDir;
        return String(av).localeCompare(String(bv), undefined, { numeric: true }) * sortDir;
      });
    }

    function render() {
      const scroll = document.getElementById('acScroll');
      const view = sorted(rows);
      const count = document.getElementById('acRowCount');

      if (!view.length) {
        scroll.innerHTML = search
          ? C.emptyHtml('No matches', `Nothing matches “${search}”. Clear the search to see all rows.`)
          : C.emptyHtml(emptyTitle, emptyHint);
        count.textContent = '';
        return;
      }

      const head = columns.map((col, i) => {
        const active = sortKey === col.key;
        const cls = [
          stickyFirstColumn && i === 0 ? 'tp-sticky-col' : '',
          'ac-sortable', active ? 'is-sorted' : '',
        ].filter(Boolean).join(' ');
        const arrow = active ? (sortDir === 1 ? ' ▲' : ' ▼') : '';
        return `<th class="${cls}" data-sort="${esc(col.key)}">${esc(col.label)}${arrow}</th>`;
      }).join('');

      const bodyRows = view.map((row) => {
        const cells = columns.map((col, i) => {
          const cls = [
            stickyFirstColumn && i === 0 ? 'tp-sticky-col' : '',
            ['money', 'rate', 'number'].includes(col.type) ? 'ac-td-num' : '',
          ].filter(Boolean).join(' ');
          return `<td class="${cls}">${cellHtml(col, row)}</td>`;
        }).join('');
        return `<tr>${cells}
          <td class="ac-td-actions">
            <div class="ac-actions">
              <button type="button" class="ac-btn-icon ac-edit" title="Edit row" data-edit="${Number(row.id)}">✏️</button>
              <button type="button" class="ac-btn-icon ac-delete" title="Delete row" data-delete="${Number(row.id)}">🗑️</button>
            </div>
          </td></tr>`;
      }).join('');

      scroll.innerHTML = `<table class="tp-table">
        <thead><tr>${head}<th class="ac-th-actions">Actions</th></tr></thead>
        <tbody>${bodyRows}</tbody>
      </table>`;
      count.textContent = `${view.length} row${view.length === 1 ? '' : 's'}${search ? ` matching “${search}”` : ''}`;

      scroll.querySelectorAll('th[data-sort]').forEach((th) => {
        th.addEventListener('click', () => {
          const key = th.getAttribute('data-sort');
          if (sortKey === key) sortDir = -sortDir; else { sortKey = key; sortDir = 1; }
          render();
        });
      });
      scroll.querySelectorAll('[data-edit]').forEach((b) => {
        b.addEventListener('click', () => openModal(Number(b.getAttribute('data-edit'))));
      });
      scroll.querySelectorAll('[data-delete]').forEach((b) => {
        b.addEventListener('click', () => removeRow(Number(b.getAttribute('data-delete'))));
      });
    }

    /* ── Data ── */

    async function loadOptions() {
      if (!columns.some((c) => c.optionsKey)) return;
      try {
        const res = await C.api('GET', '/api/accounts/options');
        SERVER_OPTIONS = res.options || {};
      } catch (_) {
        // Selects fall back to empty; the backend still validates on save.
      }
    }

    async function load() {
      const scroll = document.getElementById('acScroll');
      scroll.innerHTML = C.loadingHtml('Loading rows…');
      try {
        const qs = search ? `?q=${encodeURIComponent(search)}` : '';
        const data = await C.api('GET', `/api/accounts/${apiKey}${qs}`);
        rows = data.rows || [];
        render();
      } catch (err) {
        rows = [];
        scroll.innerHTML = C.errorHtml(err.message, 'acReload');
        document.getElementById('acRowCount').textContent = '';
      }
    }
    window.acReload = load;

    async function removeRow(id) {
      const row = rows.find((r) => Number(r.id) === id);
      const label = row ? (row[columns[0].key] || row[columns[1] && columns[1].key] || `row #${id}`) : `row #${id}`;
      if (!window.confirm(`Delete ${label}? This cannot be undone.`)) return;
      try {
        await C.api('DELETE', `/api/accounts/${apiKey}/${id}`);
        C.toast('Row deleted.');
        await load();
      } catch (err) {
        C.toast(`Could not delete: ${err.message}`, 'error');
      }
    }

    /* ── Add / Edit modal ── */

    const INPUT_TYPE = { date: 'date', money: 'text', rate: 'text', number: 'text' };

    function fieldHtml(col) {
      const id = 'acf_' + col.key;
      if (col.type === 'select') {
        const opts = optionsFor(col).map((o) => {
          const v = typeof o === 'object' ? o.value : o;
          const l = typeof o === 'object' ? o.label : o;
          return `<option value="${esc(v)}">${esc(l)}</option>`;
        }).join('');
        return `<div class="tp-field${col.wide ? ' ac-field-wide' : ''}">
          <label class="field-label" for="${id}">${esc(col.label)}${col.required ? ' <span class="ac-req">*</span>' : ''}</label>
          <select id="${id}" data-key="${esc(col.key)}" class="field-select"><option value="">—</option>${opts}</select>
        </div>`;
      }
      const type = INPUT_TYPE[col.type] || 'text';
      // Money and rates use a text input with a numeric pattern rather than
      // <input type=number>: a number input hands back a JS float, which is
      // exactly what must not happen to a currency value.
      const extra = ['money', 'rate', 'number'].includes(col.type)
        ? ' inputmode="decimal" class="field-input ac-num-input"' : ' class="field-input"';
      const hint = col.derivedHint
        ? `<div class="ac-derived-hint">${esc(col.derivedHint)}</div>` : '';
      return `<div class="tp-field${col.wide ? ' ac-field-wide' : ''}">
        <label class="field-label" for="${id}">${esc(col.label)}${col.required ? ' <span class="ac-req">*</span>' : ''}</label>
        <input type="${type}" id="${id}" data-key="${esc(col.key)}"${extra} placeholder="${esc(col.placeholder || '')}" />
        ${hint}
      </div>`;
    }

    function openModal(id) {
      editingId = id || null;
      const row = editingId ? rows.find((r) => Number(r.id) === editingId) : null;
      document.getElementById('acModalTitle').textContent = editingId ? `Edit — ${title}` : addLabel;
      document.getElementById('acFormError').className = 'ac-form-error';
      document.getElementById('acFields').innerHTML = columns.map(fieldHtml).join('');
      columns.forEach((col) => {
        const el = document.getElementById('acf_' + col.key);
        // The raw stored string goes back into the field, never the formatted
        // display value — round-tripping "1,234.50" would be a parse problem.
        if (el) el.value = row && row[col.key] != null ? row[col.key] : '';
      });
      // Recompute derived fields as the inputs they depend on change. Editing a
      // derived field itself marks it as the user's, so it stops being
      // recomputed — auto-fill must never fight a deliberate correction.
      if (typeof config.derive === 'function') {
        const touched = new Set();
        const readForm = () => {
          const out = {};
          columns.forEach((c) => {
            const el = document.getElementById('acf_' + c.key);
            if (el) out[c.key] = el.value.trim();
          });
          return out;
        };
        const recompute = async () => {
          const patch = await config.derive(readForm(), { api: C.api }) || {};
          Object.entries(patch).forEach(([k, v]) => {
            if (touched.has(k)) return;
            const el = document.getElementById('acf_' + k);
            if (el && String(el.value) !== String(v ?? '')) el.value = v ?? '';
          });
        };
        columns.forEach((c) => {
          const el = document.getElementById('acf_' + c.key);
          if (!el) return;
          if (c.derived) {
            el.addEventListener('input', () => touched.add(c.key));
          } else {
            el.addEventListener(c.type === 'select' ? 'change' : 'input', recompute);
            if (c.type === 'select') el.addEventListener('input', recompute);
          }
        });
        recompute();
      }

      document.getElementById('acModal').classList.add('is-open');
      const first = document.querySelector('#acFields input, #acFields select');
      if (first) first.focus();
    }

    function closeModal() {
      document.getElementById('acModal').classList.remove('is-open');
      editingId = null;
    }

    function showFormError(message) {
      const el = document.getElementById('acFormError');
      el.textContent = message;
      el.className = 'ac-form-error is-open';
    }

    async function save() {
      if (busy) return;
      const payload = {};
      columns.forEach((col) => {
        const el = document.getElementById('acf_' + col.key);
        if (el) payload[col.key] = String(el.value).trim();
      });
      const missing = columns.find((c) => c.required && !payload[c.key]);
      if (missing) { showFormError(`${missing.label} is required.`); return; }

      busy = true;
      const btn = document.getElementById('acSaveBtn');
      btn.disabled = true;
      btn.textContent = 'Saving…';
      try {
        if (editingId) await C.api('PUT', `/api/accounts/${apiKey}/${editingId}`, payload);
        else await C.api('POST', `/api/accounts/${apiKey}`, payload);
        closeModal();
        C.toast(editingId ? 'Row updated.' : 'Row added.');
        await load();
      } catch (err) {
        // Backend validation messages are written for a person — show them in
        // the form, where the field they refer to is, not in a toast.
        showFormError(err.message);
      } finally {
        busy = false;
        btn.disabled = false;
        btn.textContent = 'Save';
      }
    }

    document.getElementById('acAddBtn').addEventListener('click', () => openModal(null));
    document.getElementById('acCancelBtn').addEventListener('click', closeModal);
    document.getElementById('acSaveBtn').addEventListener('click', save);
    document.getElementById('acModal').addEventListener('click', (e) => {
      if (e.target.id === 'acModal') closeModal();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') closeModal();
    });

    let searchTimer = null;
    document.getElementById('acSearch').addEventListener('input', (e) => {
      search = e.target.value.trim();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(load, 250);
    });

    loadOptions().then(load);
  }

  window.AccountsSheet = { init };
})();
