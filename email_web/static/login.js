/* The backend remains the authority for every login. */
(() => {
  'use strict';
  const form = document.getElementById('login-form');
  if (!form) return;
  const username = document.getElementById('username');
  const password = document.getElementById('password');
  const wrap = document.getElementById('password-wrap');
  const hint = document.getElementById('account-hint');
  const allowsPasswordless = form.dataset.allowPasswordless === 'true';
  let timer = null, controller = null, generation = 0;

  function display(canSkip, required, message = '') {
    wrap.hidden = canSkip;
    wrap.classList.toggle('visible', !canSkip);
    password.disabled = canSkip;
    password.required = required;
    if (canSkip) password.value = '';
    hint.textContent = message;
    hint.style.display = message ? 'block' : 'none';
  }

  function check(immediate = false) {
    const current = ++generation;
    clearTimeout(timer);
    if (controller) controller.abort();
    controller = null;
    const account = username.value.trim();
    // Clear the previous account's UI decision as soon as the input changes.
    display(false, !allowsPasswordless);
    if (!account || !allowsPasswordless) return;
    timer = setTimeout(async () => {
      const requestController = new AbortController();
      controller = requestController;
      const timeout = setTimeout(() => requestController.abort(), 6000);
      const stillCurrent = () => current === generation && username.value.trim() === account;
      try {
        const response = await fetch(form.dataset.loginModeUrl + '?username=' + encodeURIComponent(account), {
          signal: requestController.signal, cache: 'no-store', credentials: 'same-origin'
        });
        if (!response.ok) throw new Error('Account lookup unavailable');
        const data = await response.json();
        if (typeof data.can_login_without_password !== 'boolean' || typeof data.password_required !== 'boolean') {
          throw new Error('Invalid account lookup');
        }
        if (!stillCurrent()) return;
        const skip = data.can_login_without_password === true && data.password_required === false;
        display(skip, !skip, skip ? '此账号未设置密码，可直接登录。' : '请输入密码。');
      } catch (_) {
        if (stillCurrent()) {
          display(false, !allowsPasswordless, '暂时无法检查账号。已设置密码请填写；未设置密码的普通用户可留空登录。');
        }
      } finally {
        clearTimeout(timeout);
        if (controller === requestController) controller = null;
      }
    }, immediate ? 0 : 300);
  }

  username.addEventListener('input', () => check());
  username.addEventListener('change', () => check(true));
  username.addEventListener('blur', () => check(true));
  window.addEventListener('pageshow', () => check(true));
  check(true);
})();
