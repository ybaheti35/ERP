/**
 * Synchronous pre-paint auth gate.
 *
 * Load this as a classic (parser-blocking) script in <head> on every
 * authenticated page, before any content renders. It replaces the inline
 * `if(!localStorage.getItem('erp_token')) …` one-liner that used to be
 * duplicated across every page, and adds the loading shell.
 *
 * Two jobs:
 *   1. Bounce to login immediately when there is no token.
 *   2. Hide the page behind a neutral white shell until authentication AND
 *      role-dependent rendering have finished — so nobody ever sees the
 *      northern-lights hero, the owner module cards, Approvals, the wrong
 *      tenant branding, or nav links they lack permission for, before the
 *      correct role view is in the DOM.
 *
 * The shell is pure CSS (visibility on <body> plus two pseudo-elements that
 * opt back in) precisely so it works from <head>, where <body> does not exist
 * yet and no overlay element could be appended.
 *
 * Release protocol — no timeouts anywhere, reveal is driven purely by
 * completion:
 *   - auth.js calls authResolved() once /api/me, the page guard, permission
 *     visibility and tenant branding have all run.
 *   - Pages that additionally rewrite role-dependent DOM (index.html swapping
 *     module grids) call hold() synchronously at parse time and release() once
 *     their render is committed, so the shell lifts only after the right view
 *     exists.
 *   - forceReveal() is the escape hatch: an unexpected failure must never
 *     leave a user staring at a permanently blank page.
 */
(function () {
  if (!localStorage.getItem('erp_token')) {
    window.location.replace('login.html');
    return;
  }

  var root = document.documentElement;
  root.classList.add('erp-auth-pending');

  var style = document.createElement('style');
  style.id = 'erp-auth-gate-style';
  style.textContent = [
    'html.erp-auth-pending body { visibility: hidden !important; }',
    'html.erp-auth-pending body::before {',
    '  content: ""; position: fixed; inset: 0; background: #ffffff;',
    '  visibility: visible; z-index: 2147483647;',
    '}',
    'html.erp-auth-pending body::after {',
    '  content: ""; position: fixed; top: 50%; left: 50%;',
    '  width: 26px; height: 26px; margin: -13px 0 0 -13px;',
    '  border: 2.5px solid rgba(26,101,240,0.18); border-top-color: #1a65f0;',
    '  border-radius: 50%; visibility: visible; z-index: 2147483647;',
    '  animation: erp-auth-gate-spin 0.7s linear infinite;',
    '}',
    '@keyframes erp-auth-gate-spin { to { transform: rotate(360deg); } }',
    '@media (prefers-reduced-motion: reduce) {',
    '  html.erp-auth-pending body::after { animation: none; }',
    '}',
  ].join('\n');
  (document.head || root).appendChild(style);

  var holds = 0;
  var authDone = false;

  function reveal() {
    if (!authDone || holds > 0) return;
    root.classList.remove('erp-auth-pending');
  }

  window.erpAuthGate = {
    hold: function () {
      holds++;
    },
    release: function () {
      if (holds > 0) holds--;
      reveal();
    },
    authResolved: function () {
      authDone = true;
      reveal();
    },
    forceReveal: function () {
      holds = 0;
      authDone = true;
      reveal();
    },
  };
})();
