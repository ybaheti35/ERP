const _AUTH_KEY = 'ims_logged_in';
const _CREDS = { username: 'Satyam', password: 'Satyam_1' };

function login(username, password) {
  if (username === _CREDS.username && password === _CREDS.password) {
    localStorage.setItem(_AUTH_KEY, 'true');
    window.location.replace('index.html');
    return true;
  }
  return false;
}

function logout() {
  localStorage.removeItem(_AUTH_KEY);
  window.location.replace('login.html');
}
