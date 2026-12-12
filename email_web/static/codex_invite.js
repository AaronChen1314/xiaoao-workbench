(() => {
  'use strict';
  let csrf = '';
  const stateLabels = {
    WAITING_SEND: '待发送邀请', MONITORING: '监测中', AWAITING_OFFICIAL: '待确认接受',
    ACCEPTED_WAITING_REWARD: '已接受待奖励', CONFIRMED: '已确认到账', FAILED: '失败',
    CANCELLED: '已取消', EXPIRED: '已超时'
  };
  let snapshot = { tasks: [], accounts: [] };
  let previewIndexes = [];
  let pollTimer = null;

  async function refreshCsrf() {
    const response = await fetch('/api/codex-invite/csrf', {
      credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' }
    });
    const payload = await response.json();
    if (!response.ok || !payload.ok || !payload.data?.csrfToken) {
      throw new Error(payload.error?.message || '登录状态已失效，请重新登录。');
    }
    csrf = payload.data.csrfToken;
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) meta.content = csrf;
  }

  async function api(path, options = {}, csrfRetried = false) {
    const isWrite = Boolean(options.method && options.method !== 'GET');
    if (isWrite && !csrf) await refreshCsrf();
    const headers = { Accept: 'application/json', ...(options.headers || {}) };
    if (isWrite) headers['X-CSRFToken'] = csrf;
    if (options.body && typeof options.body !== 'string') {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(options.body);
    }
    const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store', ...options, headers });
    let payload;
    try { payload = await response.json(); } catch (_) { throw new Error(`服务返回异常（${response.status}）`); }
    if (!response.ok || !payload.ok) {
      if (!csrfRetried && payload.error?.code === 'CSRF_INVALID' && options.method && options.method !== 'GET') {
        await refreshCsrf();
        return api(path, options, true);
      }
      const error = new Error(payload.error?.message || '操作失败');
      error.code = payload.error?.code;
      error.suggestion = payload.error?.suggestion;
      throw error;
    }
    return payload.data;
  }

  function notice(message, error = false) {
    const node = document.getElementById('invite-notice');
    node.textContent = message;
    node.classList.toggle('error', error);
  }
  function h(value) { return String(value ?? '').replace(/[&<>'"]/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[ch])); }
  function time(value) { if (!value) return '—'; const date = new Date(value); return Number.isNaN(date.valueOf()) ? '—' : date.toLocaleString('zh-CN', { hour12:false }); }
  function button(action, id, label, kind = '') { return `<button type="button" class="task-button ${kind}" data-action="${action}" data-id="${h(id)}">${h(label)}</button>`; }

  function taskActions(task) {
    const actions = [button('copy-email', task.id, '复制邮箱')];
    if (task.state === 'WAITING_SEND') actions.push(button('check', task.id, '已发送 · 开始监测', 'primary'));
    if (task.state === 'MONITORING') actions.push(button('check', task.id, '立即检查', 'primary'));
    if (task.verificationCode) actions.push(button('copy-code', task.id, '复制验证码'));
    if (task.inviteUrl) actions.push(button('open-link', task.id, '打开官方链接', 'primary'));
    if (task.state === 'AWAITING_OFFICIAL') {
      actions.push(button('accepted', task.id, '已接受 · 等待奖励', 'primary'));
      actions.push(button('rejected', task.id, '官方未通过', 'danger'));
    }
    if (task.state === 'ACCEPTED_WAITING_REWARD') actions.push(button('confirmed', task.id, '确认奖励到账', 'primary'));
    if (['WAITING_SEND','MONITORING','AWAITING_OFFICIAL'].includes(task.state)) actions.push(button('cancel', task.id, '取消并释放', 'danger'));
    return actions.join('');
  }

  function taskCard(task) {
    const details = [task.emailMasked, `创建 ${time(task.createdAt)}`];
    if (task.nextCheckAt) details.push(`下次检查 ${time(task.nextCheckAt)}`);
    if (task.verificationCode) details.push('已提取验证码');
    if (task.inviteUrl) details.push('已校验官方 HTTPS 链接');
    return `<article class="task-card"><div><div class="task-title"><strong>${h(task.note || `任务 ${task.id.slice(0,8)}`)}</strong><span class="state-pill">${h(stateLabels[task.state] || task.state)}</span></div><div class="task-meta">${details.map(h).join(' · ')}</div></div><div class="task-meta ${task.lastErrorCode ? 'task-warning' : ''}">${h(task.lastErrorSummary || (task.state === 'AWAITING_OFFICIAL' ? '请到 Codex/ChatGPT 官方界面完成并核对接受状态。' : '系统不会自动登录、接受邀请或确认奖励。'))}</div><div class="task-actions">${taskActions(task)}</div></article>`;
  }

  function renderTasks() {
    const tasks = snapshot.tasks || [];
    const groups = {
      'tasks-action': tasks.filter(t => ['FAILED','EXPIRED'].includes(t.state)),
      'tasks-monitoring': tasks.filter(t => ['WAITING_SEND','MONITORING'].includes(t.state)),
      'tasks-official': tasks.filter(t => ['AWAITING_OFFICIAL','ACCEPTED_WAITING_REWARD'].includes(t.state)),
      'tasks-history': tasks.filter(t => ['CONFIRMED','CANCELLED'].includes(t.state))
    };
    Object.entries(groups).forEach(([id, rows]) => {
      document.getElementById(id).innerHTML = rows.length ? rows.map(taskCard).join('') : '<div class="empty-state">当前没有项目</div>';
    });
  }

  function accountCard(account) {
    let actions = button('test-account', account.id, '检查健康');
    if (account.status === 'quarantined') actions += `<a class="task-button primary" href="/codex-invite/outlook/connect">重新授权</a>`;
    if (account.status === 'available') actions += button('set-disabled', account.id, '停用');
    if (account.status === 'disabled') actions += button('set-available', account.id, '启用');
    return `<article class="account-card"><header><strong>${h(account.email)}</strong><span class="status-${h(account.status)}">${h(account.status)}</span></header><p>最近成功：${h(time(account.lastSuccessAt))} · 连续失败：${h(account.failureCount)}${account.lastErrorCode ? ` · ${h(account.lastErrorCode)}` : ''}</p><div class="account-actions">${actions}</div></article>`;
  }
  function renderAccounts() {
    const node = document.getElementById('account-list');
    node.innerHTML = snapshot.accounts?.length ? snapshot.accounts.map(accountCard).join('') : '<div class="empty-state">暂无 Outlook 账号，请先 OAuth 接入。</div>';
  }

  function render() {
    const counts = snapshot.counts || {};
    document.getElementById('metric-action').textContent = counts.actionRequired ?? 0;
    document.getElementById('metric-monitoring').textContent = counts.monitoring ?? 0;
    document.getElementById('metric-available').textContent = counts.availableAccounts ?? 0;
    document.getElementById('metric-quarantined').textContent = counts.quarantinedAccounts ?? 0;
    renderTasks(); renderAccounts();
  }

  async function load(showNotice = true) {
    try {
      snapshot = await api('/api/codex-invite/summary');
      csrf = snapshot.csrfToken || csrf;
      render();
      if (showNotice) {
        const priority = snapshot.priorities?.[0];
        if (priority) notice(priority.message, priority.level === 'critical');
        else notice(snapshot.oauthConfigured ? '当前没有待处理异常。所有敏感数据均禁止缓存。' : 'Microsoft Graph 尚未配置；可先浏览工作台，但无法授权或查信。', !snapshot.oauthConfigured);
      }
      schedulePoll();
    } catch (error) { notice(`${error.message}${error.suggestion ? `；${error.suggestion}` : ''}`, true); }
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    const active = snapshot.tasks?.filter(t => t.state === 'MONITORING') || [];
    if (!active.length || document.hidden) return;
    const delays = [5,10,20,30,60];
    const seconds = Math.min(...active.map(t => delays[Math.min(Math.max((t.checkAttempts || 1)-1, 0), delays.length-1)]));
    pollTimer = setTimeout(async () => {
      for (const task of active) {
        try { await api(`/api/codex-invite/tasks/${task.id}/check`, { method:'POST', body:{} }); }
        catch (error) { if (error.code !== 'CHECK_TOO_EARLY') notice(error.message, true); }
      }
      await load(false);
    }, seconds * 1000);
  }
  window.addEventListener('pagehide', () => clearTimeout(pollTimer));

  async function copy(value, label) {
    await navigator.clipboard.writeText(value);
    notice(`${label}已复制。`);
  }

  async function taskAction(action, id) {
    const task = snapshot.tasks.find(item => item.id === id);
    if (!task) return;
    if (action === 'copy-email') return copy(task.email, '邮箱');
    if (action === 'copy-code') return copy(task.verificationCode, '验证码');
    if (action === 'open-link') { window.open(task.inviteUrl, '_blank', 'noopener,noreferrer'); notice('已打开官方链接；任务状态未改变。'); return; }
    const confirmText = { accepted:'请确认：你已在 Codex/ChatGPT 官方界面看到邀请接受成功？', confirmed:'请确认：你已在官方界面看到奖励到账？', rejected:'确认官方状态未通过？', cancel:'确认取消任务并释放未使用邮箱？' }[action];
    if (confirmText && !window.confirm(confirmText)) return;
    if (action === 'check') await api(`/api/codex-invite/tasks/${id}/check`, { method:'POST', body:{} });
    if (['accepted','confirmed','rejected'].includes(action)) await api(`/api/codex-invite/tasks/${id}/official-status`, { method:'POST', body:{ status:{accepted:'accepted_waiting_reward',confirmed:'confirmed',rejected:'rejected'}[action] } });
    if (action === 'cancel') await api(`/api/codex-invite/tasks/${id}/cancel`, { method:'POST', body:{} });
    await load();
  }

  async function accountAction(action, id) {
    if (action === 'test-account') await api(`/api/codex-invite/accounts/${id}/test`, { method:'POST', body:{} });
    if (action === 'set-disabled') await api(`/api/codex-invite/accounts/${id}`, { method:'PATCH', body:{status:'disabled'} });
    if (action === 'set-available') await api(`/api/codex-invite/accounts/${id}`, { method:'PATCH', body:{status:'available'} });
    await load();
  }

  document.addEventListener('click', async event => {
    const target = event.target.closest('[data-action]'); if (!target) return;
    target.disabled = true;
    try {
      if (target.closest('.account-card')) await accountAction(target.dataset.action, Number(target.dataset.id));
      else await taskAction(target.dataset.action, target.dataset.id);
    } catch (error) { notice(`${error.message}${error.suggestion ? `；${error.suggestion}` : ''}`, true); }
    finally { target.disabled = false; }
  });
  document.getElementById('create-task').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try { await api('/api/codex-invite/tasks', { method:'POST', body:{} }); await load(); }
    catch (error) { notice(`${error.message}${error.suggestion ? `；${error.suggestion}` : ''}`, true); }
    finally { button.disabled = false; }
  });
  document.getElementById('test-all').addEventListener('click', async event => {
    const button = event.currentTarget;
    button.disabled = true; notice('正在以并发度 2 检查账号…');
    const queue = [...(snapshot.accounts || [])];
    const worker = async () => { while (queue.length) { const account = queue.shift(); try { await api(`/api/codex-invite/accounts/${account.id}/test`, {method:'POST',body:{}}); } catch (_) {} } };
    await Promise.all([worker(), worker()]); button.disabled = false; await load();
  });
  document.getElementById('preview-import').addEventListener('click', async () => {
    try {
      const data = await api('/api/codex-invite/accounts/import/preview', {method:'POST',body:{text:document.getElementById('import-text').value}});
      previewIndexes = data.rows.filter(row => row.valid).map(row => row.index);
      document.getElementById('import-preview').innerHTML = data.rows.map(row => `<label class="preview-row"><input type="checkbox" data-import-index="${h(row.index)}" ${row.valid ? 'checked' : 'disabled'}> ${h(row.emailMasked || '格式无法识别')} · ${h(row.valid ? row.action : row.errorCode)}</label>`).join('') || '<p class="empty-state">没有可预览记录</p>';
      document.getElementById('commit-import').disabled = !previewIndexes.length;
      notice('预览完成，尚未写入任何凭据。');
    } catch (error) { notice(error.message, true); }
  });
  document.getElementById('commit-import').addEventListener('click', async () => {
    const selected = [...document.querySelectorAll('[data-import-index]:checked')].map(node => Number(node.dataset.importIndex));
    if (!selected.length) return notice('请选择至少一条有效记录。', true);
    try { await api('/api/codex-invite/accounts/import', {method:'POST',body:{text:document.getElementById('import-text').value,selected}}); document.getElementById('import-text').value=''; document.getElementById('import-preview').innerHTML=''; await load(); }
    catch (error) { notice(error.message, true); }
  });
  document.addEventListener('visibilitychange', schedulePoll);
  load();
})();
