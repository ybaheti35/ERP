/**
 * Buyer scope for the CRM module.
 *
 * Every CRM sheet — approved products, product development, tracking — belongs
 * to one buyer. This is the single place that decides which buyer is in scope,
 * how their name is written into a heading, and how that choice travels between
 * pages.
 *
 * The choice lives in the URL (?buyer_id=) and nowhere else. No storage, so
 * there is no stale selection to reconcile, two tabs can sit on two different
 * buyers, and a pasted link always opens on the buyer it names.
 *
 * The buyer list itself is never duplicated here: it comes from the Buyer
 * Master through the CRM API, the same list the export module reads.
 */
(function () {
  'use strict';

  const UNASSIGNED = 'unassigned';

  /* Heading names. A buyer's legal name is often far too long for a page
     title — "RAI INDUSTRIAL COLOURS PRIVATE LIMITED" would swamp it — so a
     long name is cut to its first word, which is the name people actually use.
     A name that already fits is left alone. */
  const MAX_HEADING_NAME = 18;

  function shortName(name) {
    const full = String(name == null ? '' : name).trim().replace(/\s+/g, ' ');
    if (!full) return '';
    if (full.length <= MAX_HEADING_NAME) return full;
    return full.split(' ')[0];
  }

  /** "RAI Approved Product", or plain "Approved Product" with no buyer. */
  function heading(buyerName, suffix) {
    const short = shortName(buyerName);
    return short ? `${short} ${suffix}` : suffix;
  }

  function fromUrl() {
    return new URLSearchParams(window.location.search).get('buyer_id') || '';
  }

  /** Rewrite the address bar in place so a refresh keeps the same buyer. */
  function putInUrl(id) {
    const url = new URL(window.location.href);
    if (id) url.searchParams.set('buyer_id', id);
    else url.searchParams.delete('buyer_id');
    window.history.replaceState({}, '', url);
  }

  /** A link to another CRM page that carries the current buyer with it. */
  function hrefWith(page, id) {
    return id ? `${page}?buyer_id=${encodeURIComponent(id)}` : page;
  }

  function isUnassigned(id) {
    return String(id || '').trim().toLowerCase() === UNASSIGNED;
  }

  function idOf(buyer) {
    return String(buyer.buyer_id != null ? buyer.buyer_id : buyer.id);
  }

  function nameOf(buyer) {
    return buyer ? String(buyer.value || buyer.buyer_name || '') : '';
  }

  function find(buyers, id) {
    return (buyers || []).find((b) => idOf(b) === String(id)) || null;
  }

  /**
   * <option> markup for a buyer picker.
   *
   * The Unassigned entry only appears when rows actually need it, so the
   * dropdown does not offer a scope that would always be empty.
   */
  function optionsHtml(buyers, selectedId, opts) {
    const config = opts || {};
    const placeholder = config.placeholder || 'Select a buyer…';
    const parts = [`<option value="">${escapeHtml(placeholder)}</option>`];
    (buyers || []).forEach((b) => {
      const id = idOf(b);
      const label = b.country ? `${nameOf(b)} — ${b.country}` : nameOf(b);
      parts.push(
        `<option value="${escapeHtml(id)}"${id === String(selectedId) ? ' selected' : ''}>${escapeHtml(label)}</option>`
      );
    });
    if (config.unassignedCount > 0) {
      parts.push(
        `<option value="${UNASSIGNED}"${isUnassigned(selectedId) ? ' selected' : ''}>` +
        `Not assigned to a buyer (${config.unassignedCount})</option>`
      );
    }
    return parts.join('');
  }

  function escapeHtml(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  /** The Buyer Master list, fetched once per page load. */
  let cached = null;
  async function load() {
    if (cached) return cached;
    const res = await window.AccountsCommon.api('GET', '/api/crm/tracking/buyers');
    cached = res.buyers || [];
    return cached;
  }

  window.CrmBuyer = {
    UNASSIGNED, shortName, heading, fromUrl, putInUrl, hrefWith,
    isUnassigned, idOf, nameOf, find, optionsHtml, load,
  };
})();
