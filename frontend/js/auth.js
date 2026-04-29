const _AUTH_KEY   = 'ims_logged_in';
const _TOKEN_KEY  = 'erp_token';
const _USER_KEY   = 'erp_user';
const API_ORIGIN  = 'https://erp-satyam-1.onrender.com';

function getAuthHeaders() {
  const token = localStorage.getItem(_TOKEN_KEY);
  const h = { 'Content-Type': 'application/json' };
  if (token) h['Authorization'] = 'Bearer ' + token;
  return h;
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
  window.location.replace('login.html');
}

async function checkAuth() {
  const token = localStorage.getItem(_TOKEN_KEY);
  if (!token) {
    localStorage.removeItem(_AUTH_KEY);
    window.location.replace('login.html');
    return null;
  }
  try {
    const res = await fetch(API_ORIGIN + '/api/me', {
      headers: { 'Authorization': 'Bearer ' + token },
    });
    const json = await res.json();
    if (!json.ok) {
      localStorage.removeItem(_TOKEN_KEY);
      localStorage.removeItem(_USER_KEY);
      localStorage.removeItem(_AUTH_KEY);
      window.location.replace('login.html');
      return null;
    }
    localStorage.setItem(_USER_KEY, JSON.stringify(json.user));
    return json.user;
  } catch (_) {
    return JSON.parse(localStorage.getItem(_USER_KEY) || 'null');
  }
}

function getCurrentUser() {
  try { return JSON.parse(localStorage.getItem(_USER_KEY)); } catch(_) { return null; }
}

if (!location.pathname.endsWith('login.html')) {
  checkAuth();
}
