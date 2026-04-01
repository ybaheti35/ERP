/**
 * ims-export.js — shared CSV export utility for all IMS pages
 *
 * Usage:
 *   exportToCSV('ims-master', ['Col A', 'Col B'], [[val1, val2], ...])
 *
 * Filename gets a YYYYMMDD datestamp appended automatically.
 */
function exportToCSV(basename, headers, rows) {
  const dt    = new Date();
  const stamp = dt.getFullYear().toString()
    + String(dt.getMonth() + 1).padStart(2, '0')
    + String(dt.getDate()).padStart(2, '0');
  const filename = `${basename}_${stamp}.csv`;

  function cell(v) {
    const s = (v === null || v === undefined) ? '' : String(v);
    return (s.includes(',') || s.includes('"') || s.includes('\n'))
      ? '"' + s.replace(/"/g, '""') + '"'
      : s;
  }

  const lines = [headers, ...rows].map(row => row.map(cell).join(','));
  const csv   = lines.join('\r\n');
  const blob  = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
  const url   = URL.createObjectURL(blob);
  const a     = document.createElement('a');
  a.href      = url;
  a.download  = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}
