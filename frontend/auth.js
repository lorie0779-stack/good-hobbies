// 登入狀態只放在這個分頁的 sessionStorage，並以 Authorization: Bearer 送給 Fly。
// 不使用 cookie：GitHub Pages 與 Fly 是不同網站，第三方 cookie 會被瀏覽器擋下。
// 這個檔案不得寫入任何密碼或長期 token。
(function (global) {
  'use strict';

  var SESSION_KEY = 'gh_session';

  function purgeLegacy() {
    try {
      sessionStorage.removeItem('gh_authed');
    } catch (e) {}
  }

  function resolveApiBase() {
    try {
      var override = localStorage.getItem('api_base_override');
      if (override && override.trim()) return override.trim().replace(/\/+$/, '');
    } catch (e) {}
    var host = (location && location.hostname) || '';
    if (host === 'localhost' || host === '127.0.0.1') return 'http://127.0.0.1:8001/api';
    if (host.endsWith('github.io')) return 'https://good-hobbies-api.fly.dev/api';
    if (location && location.origin && location.origin !== 'null') return location.origin + '/api';
    return 'https://good-hobbies-api.fly.dev/api';
  }

  function readSession() {
    purgeLegacy();
    try {
      var raw = sessionStorage.getItem(SESSION_KEY);
      if (!raw) return null;
      var data = JSON.parse(raw);
      if (!data || typeof data.token !== 'string' || !data.token) return null;
      if (data.role !== 'admin' && data.role !== 'player') return null;
      if (typeof data.exp === 'number' && (Date.now() / 1000) >= data.exp - 10) {
        sessionStorage.removeItem(SESSION_KEY);
        return null;
      }
      return data;
    } catch (e) {
      return null;
    }
  }

  function writeSession(payload) {
    purgeLegacy();
    if (!payload || typeof payload.token !== 'string') {
      throw new Error('登入失敗');
    }
    try {
      sessionStorage.setItem(SESSION_KEY, JSON.stringify({
        token: payload.token,
        role: payload.role,
        exp: payload.expires_at
      }));
    } catch (e) {
      throw new Error('無法儲存登入狀態，請關閉瀏覽器的隱私阻擋後再試');
    }
  }

  function clearSession() {
    try {
      sessionStorage.removeItem(SESSION_KEY);
    } catch (e) {}
    purgeLegacy();
  }

  function authHeaders() {
    var session = readSession();
    if (!session) return {};
    return { Authorization: 'Bearer ' + session.token };
  }

  function errorMessage(payload, fallback) {
    var detail = payload && payload.detail;
    if (typeof detail === 'string' && detail) return detail;
    return fallback;
  }

  async function requestLogin(password) {
    var res;
    try {
      res = await fetch(resolveApiBase() + '/auth/login', {
        method: 'POST',
        credentials: 'omit',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: password })
      });
    } catch (e) {
      throw new Error('無法連線到伺服器');
    }
    var payload = await res.json().catch(function () { return {}; });
    if (!res.ok) {
      var err = new Error(errorMessage(payload, '登入失敗'));
      err.status = res.status;
      throw err;
    }
    if (!payload || typeof payload.token !== 'string' ||
        (payload.role !== 'admin' && payload.role !== 'player')) {
      throw new Error('登入失敗');
    }
    return payload;
  }

  async function logout() {
    var session = readSession();
    clearSession();
    if (!session) return;
    try {
      await fetch(resolveApiBase() + '/auth/logout', {
        method: 'POST',
        credentials: 'omit',
        headers: { Authorization: 'Bearer ' + session.token }
      });
    } catch (e) {}
  }

  purgeLegacy();

  global.GHAuth = {
    resolveApiBase: resolveApiBase,
    readSession: readSession,
    writeSession: writeSession,
    clearSession: clearSession,
    authHeaders: authHeaders,
    requestLogin: requestLogin,
    logout: logout
  };
})(window);
