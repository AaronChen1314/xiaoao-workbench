(() => {
  'use strict';

  const root = document.getElementById('assistant-admin-hub');
  if (!root) return;

  const statusEl = document.getElementById('ah-status');
  const generatedAtEl = document.getElementById('ah-generated-at');
  const refreshBtn = document.getElementById('ah-refresh-all');
  const botForm = document.getElementById('ah-bot-form');
  const botResetBtn = document.getElementById('ah-bot-reset');
  const filterForm = document.getElementById('ah-binding-filter-form');
  const filterResetBtn = document.getElementById('ah-filter-reset');

  let activeUsageWindow = 'last_7d';
  let latestUsageData = null;
  let refreshing = false;
  let pageClosing = false;
  const pageControllers = new Set();

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('pagehide', () => {
      pageClosing = true;
      for (const ctrl of pageControllers) ctrl.abort();
      pageControllers.clear();
    });
  }

  const CHANNEL_LABELS = {
    web: '网页小奥 (web)',
    qqbot: 'QQ 机器人 (qqbot)',
    wecom: '企业微信 (wecom)',
    feishu: '飞书 (feishu)',
    dingtalk: '钉钉 (dingtalk)',
    telegram: 'Telegram (telegram)',
    custom: '自定义 (custom)',
  };

  const STATUS_LABELS = {
    active: '正常 / 已绑定',
    degraded: '降级运行',
    disabled: '已停用',
    pending: '待审核',
    revoked: '已撤销',
  };

  const QUOTA_LEVEL_LABELS = {
    normal: '水位正常 (<75%)',
    warning: '接近上限 (75%~89%)',
    critical: '紧急告警 (>=90%)',
  };

  const BIND_SOURCE_LABELS = {
    self_code: '自助绑定码',
    admin: '管理员授权',
    legacy_qq: '历史 QQ 绑定',
    self_unbind: '用户自助解绑',
  };

  function notify(message, kind = '') {
    if (!statusEl) return;
    statusEl.textContent = message;
    statusEl.dataset.kind = kind;
  }

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  function formatDate(raw) {
    if (!raw) return '—';
    const normalized = /(?:Z|[+-]\d\d:\d\d)$/.test(raw) ? raw : `${raw}Z`;
    const parsed = new Date(normalized);
    if (!Number.isFinite(parsed.getTime())) return String(raw);
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(parsed);
  }

  function formatPercent(rate) {
    const num = Number(rate);
    if (!Number.isFinite(num)) return '0.0%';
    return `${(num * 100).toFixed(1)}%`;
  }

  function textCell(row, value) {
    const td = document.createElement('td');
    td.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
    row.appendChild(td);
    return td;
  }

  function badgeEl(text, tone = 'muted') {
    const span = document.createElement('span');
    span.className = 'ah-badge';
    span.dataset.tone = tone;
    span.textContent = text;
    return span;
  }

  function actionButton(label, handler, danger = false) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-xs' + (danger ? ' btn-danger' : '');
    btn.textContent = label;
    btn.addEventListener('click', handler);
    return btn;
  }

  function setEmptyRow(tbody, colspan, message) {
    tbody.replaceChildren();
    const tr = document.createElement('tr');
    const td = textCell(tr, message);
    td.colSpan = colspan;
    tbody.appendChild(tr);
  }

  async function apiRequest(path, body) {
    if (pageClosing) throw new Error('页面已关闭');
    const controller = new AbortController();
    pageControllers.add(controller);
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const options = body === undefined
        ? { method: 'GET', headers: { Accept: 'application/json' } }
        : {
            method: 'POST',
            headers: {
              Accept: 'application/json',
              'Content-Type': 'application/json',
              'X-CSRFToken': csrfToken(),
            },
            body: JSON.stringify(body),
          };
      const resp = await fetch(path, { ...options, signal: controller.signal });
      let data;
      try {
        data = await resp.json();
      } catch {
        throw new Error('服务器未返回可读 JSON 数据，请检查登录状态或稍后重试。');
      }
      if (!resp.ok || data.ok === false) {
        throw new Error(data.message || data.error || `请求失败 (${resp.status})`);
      }
      return data;
    } catch (err) {
      if (err && err.name === 'AbortError') {
        throw new Error(body === undefined ? '加载超时，请点击刷新重试。' : '提交响应超时，请先刷新核对保存结果。');
      }
      throw err;
    } finally {
      clearTimeout(timer);
      pageControllers.delete(controller);
    }
  }

  async function runWithBusy(form, task) {
    if (form.dataset.busy) return;
    form.dataset.busy = 'true';
    const buttons = [...form.querySelectorAll('button')];
    buttons.forEach(b => { b.disabled = true; });
    try {
      await task();
    } finally {
      delete form.dataset.busy;
      buttons.forEach(b => { b.disabled = false; });
    }
  }

  function renderOverview(data) {
    const users = data.users || {};
    const quota = data.qq_quota || {};
    const el = id => document.getElementById(id);

    el('kpi-users-total').textContent = String(users.total ?? 0);
    el('kpi-users-new').textContent = `近7日新增 ${users.new_7d ?? 0} / 近30日 ${users.new_30d ?? 0}`;
    el('kpi-active-7d').textContent = String(users.active_7d ?? 0);
    el('kpi-active-30d').textContent = `近30天活跃 ${users.active_30d ?? 0}`;
    el('kpi-web-users').textContent = String(users.web_assistant_users ?? 0);
    el('kpi-push-subs').textContent = String(users.web_push_subscribers ?? 0);
    el('kpi-qq-quota').textContent = `${quota.total_active ?? 0} / ${quota.total_quota ?? 20}`;
    el('kpi-qq-level').textContent = `最高水位：${QUOTA_LEVEL_LABELS[quota.highest_alert_level] || quota.highest_alert_level || '正常'}`;

    if (generatedAtEl && data.generated_at) {
      generatedAtEl.textContent = `更新于 ${formatDate(data.generated_at)}`;
    }

    renderQuotaBars(quota.items || []);
    renderBotsTable(data.channels || []);
    latestUsageData = data.usage || {};
    renderUsageTables();
    renderAnomalyUsers(latestUsageData.anomaly_users || []);
  }

  function renderQuotaBars(items) {
    const container = document.getElementById('ah-quota-list');
    container.replaceChildren();
    if (!Array.isArray(items) || items.length === 0) {
      const p = document.createElement('p');
      p.className = 'hint';
      p.textContent = '暂无 QQ 机器人配额记录。';
      container.appendChild(p);
      return;
    }

    for (const item of items) {
      const card = document.createElement('div');
      card.className = 'ah-quota-card';

      const head = document.createElement('div');
      head.className = 'ah-quota-head';
      const title = document.createElement('span');
      title.className = 'ah-quota-title';
      title.textContent = `${item.display_name || item.bot_id} (${item.bot_id})`;
      const level = item.alert_level || 'normal';
      head.appendChild(title);
      head.appendChild(badgeEl(QUOTA_LEVEL_LABELS[level] || level, level));

      const track = document.createElement('div');
      track.className = 'ah-quota-track';
      const fill = document.createElement('div');
      fill.className = 'ah-quota-fill';
      fill.dataset.level = level;
      const pct = Math.max(0, Math.min(100, Number(item.usage_percent || 0)));
      fill.style.width = `${pct}%`;
      track.appendChild(fill);

      const meta = document.createElement('div');
      meta.className = 'ah-quota-meta';
      const left = document.createElement('span');
      left.textContent = `已绑定 ${item.active_bindings ?? item.active_count ?? 0} / 上限 ${item.max_user_quota ?? 20} 人（${pct.toFixed(1)}%）`;
      const right = document.createElement('span');
      right.textContent = `剩余名额：${item.remaining ?? 0}`;
      meta.appendChild(left);
      meta.appendChild(right);

      card.appendChild(head);
      card.appendChild(track);
      card.appendChild(meta);
      container.appendChild(card);
    }
  }

  function fillBotForm(bot) {
    if (!botForm) return;
    const setVal = (name, val) => {
      const field = botForm.elements.namedItem(name);
      if (field) field.value = val ?? '';
    };
    setVal('bot_id', bot.bot_id || '');
    setVal('display_name', bot.display_name || '');
    setVal('channel_type', bot.channel_type || 'qqbot');
    setVal('max_user_quota', String(bot.max_user_quota ?? 20));
    setVal('status', bot.status || 'active');
    setVal('credentials', '');
    botForm.elements.namedItem('display_name')?.focus();
    notify(`正在编辑机器人 ${bot.bot_id}（留空密钥则保留原有加密凭证）。`);
  }

  function renderBotsTable(bots) {
    const tbody = document.getElementById('ah-bots-rows');
    if (!Array.isArray(bots) || bots.length === 0) {
      setEmptyRow(tbody, 7, '暂无渠道机器人配置。');
      return;
    }
    tbody.replaceChildren();
    for (const bot of bots) {
      const tr = document.createElement('tr');
      const nameTd = document.createElement('td');
      const strong = document.createElement('strong');
      strong.textContent = bot.display_name || bot.bot_id;
      const small = document.createElement('div');
      small.className = 'hint';
      small.textContent = bot.readonly ? `${bot.bot_id} · 内置只读视图` : bot.bot_id;
      nameTd.appendChild(strong);
      nameTd.appendChild(small);
      tr.appendChild(nameTd);

      textCell(tr, CHANNEL_LABELS[bot.channel_type] || bot.channel_type);
      textCell(tr, `${bot.active_bindings ?? 0} / ${bot.max_user_quota ?? 20}`);

      const credTd = document.createElement('td');
      credTd.appendChild(badgeEl(bot.has_credentials ? '已加密存储' : '未配置', bot.has_credentials ? 'active' : 'muted'));
      tr.appendChild(credTd);

      const statusTd = document.createElement('td');
      statusTd.appendChild(badgeEl(STATUS_LABELS[bot.status] || bot.status, bot.status || 'muted'));
      tr.appendChild(statusTd);

      textCell(tr, formatDate(bot.last_health_at));

      const opsTd = document.createElement('td');
      opsTd.className = 'ah-row-actions';
      opsTd.appendChild(actionButton(bot.readonly ? '导入并编辑' : '编辑', () => fillBotForm(bot)));
      if (!bot.readonly && bot.id !== null && bot.id !== undefined) {
        if (bot.status !== 'active') {
          opsTd.appendChild(actionButton('启用', e => toggleBotStatus(bot, 'active', e.currentTarget)));
        }
        if (bot.status !== 'degraded') {
          opsTd.appendChild(actionButton('降级', e => toggleBotStatus(bot, 'degraded', e.currentTarget)));
        }
        if (bot.status !== 'disabled') {
          opsTd.appendChild(actionButton('停用', e => toggleBotStatus(bot, 'disabled', e.currentTarget), true));
        }
      }
      tr.appendChild(opsTd);
      tbody.appendChild(tr);
    }
  }

  function renderBindingsTable(bindings) {
    const tbody = document.getElementById('ah-bindings-rows');
    if (!Array.isArray(bindings) || bindings.length === 0) {
      setEmptyRow(tbody, 7, '没有符合条件的渠道绑定记录。');
      return;
    }
    tbody.replaceChildren();
    for (const item of bindings) {
      const tr = document.createElement('tr');
      const userTd = document.createElement('td');
      const nameEl = document.createElement('strong');
      nameEl.textContent = item.display_name || item.username || `用户#${item.user_id}`;
      const subEl = document.createElement('div');
      subEl.className = 'hint';
      subEl.textContent = `${item.username || '—'} (#${item.user_id})`;
      userTd.appendChild(nameEl);
      userTd.appendChild(subEl);
      tr.appendChild(userTd);

      textCell(tr, `${CHANNEL_LABELS[item.channel_type] || item.channel_type} / ${item.bot_id}`);
      textCell(tr, item.external_user_id || '—');
      textCell(tr, BIND_SOURCE_LABELS[item.bind_source] || item.bind_source || '—');

      const stTd = document.createElement('td');
      stTd.appendChild(badgeEl(STATUS_LABELS[item.status] || item.status, item.status || 'muted'));
      tr.appendChild(stTd);

      textCell(tr, formatDate(item.last_seen_at || item.bound_at));

      const opsTd = document.createElement('td');
      opsTd.className = 'ah-row-actions';
      if (item.status !== 'revoked') {
        opsTd.appendChild(actionButton('一键解绑', e => revokeBinding(item, e.currentTarget), true));
      } else {
        opsTd.textContent = '已撤销';
      }
      tr.appendChild(opsTd);
      tbody.appendChild(tr);
    }
  }

  function renderUsageTables() {
    const tbody = document.getElementById('ah-usage-rows');
    const summaryEl = document.getElementById('ah-usage-summary');
    const winData = latestUsageData?.[activeUsageWindow];
    if (!winData) {
      setEmptyRow(tbody, 8, '暂无调用量统计数据。');
      if (summaryEl) summaryEl.textContent = '';
      return;
    }
    const totals = winData.totals || {};
    if (summaryEl) {
      summaryEl.textContent = `统计起始日 ${winData.since_date || '—'}：总请求 ${totals.request_count ?? 0} 次，LLM ${totals.llm_calls ?? 0} 次，STT ${totals.stt_calls ?? 0} 次，错误 ${totals.error_count ?? 0} 次（失败率 ${formatPercent(totals.error_rate)}），限流 ${totals.rate_limited_count ?? 0} 次，平均延迟 ${totals.avg_latency_ms ?? 0} ms。`;
    }
    const rows = winData.by_channel || [];
    if (!Array.isArray(rows) || rows.length === 0) {
      setEmptyRow(tbody, 8, '该时间窗口内暂无助理调用记录。');
      return;
    }
    tbody.replaceChildren();
    for (const row of rows) {
      const tr = document.createElement('tr');
      textCell(tr, CHANNEL_LABELS[row.channel_type] || row.channel_type);
      textCell(tr, row.request_count ?? 0);
      textCell(tr, row.llm_calls ?? 0);
      textCell(tr, row.stt_calls ?? 0);
      textCell(tr, row.error_count ?? 0);
      textCell(tr, formatPercent(row.error_rate));
      textCell(tr, row.rate_limited_count ?? 0);
      textCell(tr, row.avg_latency_ms ?? 0);
      tbody.appendChild(tr);
    }
  }

  function renderAnomalyUsers(users) {
    const tbody = document.getElementById('ah-anomaly-rows');
    if (!Array.isArray(users) || users.length === 0) {
      setEmptyRow(tbody, 5, '近 7 天暂无异常错误或限流关注用户。');
      return;
    }
    tbody.replaceChildren();
    for (const item of users) {
      const tr = document.createElement('tr');
      textCell(tr, `${item.display_name || item.username} (${item.username})`);
      textCell(tr, item.request_count ?? 0);
      textCell(tr, item.error_count ?? 0);
      textCell(tr, item.rate_limited_count ?? 0);
      textCell(tr, formatPercent(item.error_rate));
      tbody.appendChild(tr);
    }
  }

  function currentBindingsUrl() {
    const params = new URLSearchParams();
    const q = (document.getElementById('ah-filter-q')?.value || '').trim();
    const channel = (document.getElementById('ah-filter-channel')?.value || '').trim();
    const status = (document.getElementById('ah-filter-status')?.value || '').trim();
    if (q) params.set('q', q);
    if (channel) params.set('channel', channel);
    if (status) params.set('status', status);
    const qs = params.toString();
    return qs ? `/api/admin/assistant/bindings?${qs}` : '/api/admin/assistant/bindings';
  }

  async function refreshBindingsOnly(quiet = false) {
    try {
      if (!quiet) notify('正在筛选绑定记录…');
      const data = await apiRequest(currentBindingsUrl());
      renderBindingsTable(data.bindings || []);
      if (!quiet) notify(`已加载 ${data.total ?? 0} 条绑定记录。`, 'success');
    } catch (err) {
      notify(err.message || '加载绑定记录失败。', 'error');
    }
  }

  async function refreshAll(quiet = false) {
    if (refreshing) return;
    refreshing = true;
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      if (!quiet) notify('正在刷新小奥助理统一管理数据…');
      const [overviewRes, bindingsRes] = await Promise.allSettled([
        apiRequest('/api/admin/assistant/overview'),
        apiRequest(currentBindingsUrl()),
      ]);
      const errors = [];
      if (overviewRes.status === 'fulfilled') {
        renderOverview(overviewRes.value);
      } else {
        errors.push(overviewRes.reason?.message || '总览读取失败');
      }
      if (bindingsRes.status === 'fulfilled') {
        renderBindingsTable(bindingsRes.value.bindings || []);
      } else {
        errors.push(bindingsRes.reason?.message || '绑定列表读取失败');
      }
      if (errors.length) {
        notify([...new Set(errors)].join(' '), 'error');
      } else if (!quiet) {
        notify('看板数据已刷新。', 'success');
      }
    } finally {
      refreshing = false;
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }

  async function toggleBotStatus(bot, newStatus, trigger) {
    if (trigger && trigger.disabled) return;
    if (trigger) trigger.disabled = true;
    try {
      const res = await apiRequest(`/api/admin/assistant/bots/${encodeURIComponent(bot.id)}/status`, {
        status: newStatus,
      });
      notify(res.message || '机器人状态已更新。', 'success');
      await refreshAll(true);
    } catch (err) {
      notify(err.message || '状态切换失败。', 'error');
    } finally {
      if (trigger) trigger.disabled = false;
    }
  }

  async function revokeBinding(item, trigger) {
    const label = item.display_name || item.username || `用户#${item.user_id}`;
    if (!window.confirm(`确定撤销 ${label} 在 ${item.channel_type}/${item.bot_id} 的绑定关系？撤销后该渠道将无法继续调用小奥助理。`)) {
      return;
    }
    if (trigger && trigger.disabled) return;
    if (trigger) trigger.disabled = true;
    try {
      const res = await apiRequest(`/api/admin/assistant/bindings/${encodeURIComponent(item.id)}/revoke`, {
        source: item.source,
      });
      notify(res.message || '绑定已撤销。', 'success');
      await refreshAll(true);
    } catch (err) {
      notify(err.message || '撤销绑定失败。', 'error');
    } finally {
      if (trigger) trigger.disabled = false;
    }
  }

  if (botForm) {
    botForm.addEventListener('submit', async event => {
      event.preventDefault();
      const raw = Object.fromEntries(new FormData(botForm).entries());
      const payload = {
        bot_id: (raw.bot_id || '').trim(),
        display_name: (raw.display_name || '').trim(),
        channel_type: (raw.channel_type || 'qqbot').trim(),
        max_user_quota: Number(raw.max_user_quota || 20),
        status: (raw.status || 'active').trim(),
      };
      const creds = (raw.credentials || '').trim();
      if (creds) {
        if (creds.startsWith('{') && creds.endsWith('}')) {
          try {
            payload.credentials = JSON.parse(creds);
          } catch {
            payload.credentials = creds;
          }
        } else {
          payload.credentials = creds;
        }
      }
      await runWithBusy(botForm, async () => {
        try {
          const res = await apiRequest('/api/admin/assistant/bots', payload);
          notify(res.message || '机器人配置已保存。', 'success');
          const credInput = botForm.elements.namedItem('credentials');
          if (credInput) credInput.value = '';
          await refreshAll(true);
        } catch (err) {
          notify(err.message || '保存机器人配置失败。', 'error');
        }
      });
    });
  }

  if (botResetBtn && botForm) {
    botResetBtn.addEventListener('click', () => {
      botForm.reset();
      notify('机器人配置表单已重置。');
    });
  }

  if (filterForm) {
    filterForm.addEventListener('submit', event => {
      event.preventDefault();
      refreshBindingsOnly(false);
    });
  }

  if (filterResetBtn && filterForm) {
    filterResetBtn.addEventListener('click', () => {
      filterForm.reset();
      refreshBindingsOnly(false);
    });
  }

  for (const tab of document.querySelectorAll('.ah-tab')) {
    tab.addEventListener('click', () => {
      const nextWindow = tab.dataset.window;
      if (!nextWindow || nextWindow === activeUsageWindow) return;
      activeUsageWindow = nextWindow;
      for (const item of document.querySelectorAll('.ah-tab')) {
        const active = item.dataset.window === activeUsageWindow;
        item.classList.toggle('is-active', active);
        item.setAttribute('aria-selected', active ? 'true' : 'false');
      }
      renderUsageTables();
    });
  }

  if (refreshBtn) {
    refreshBtn.addEventListener('click', () => refreshAll(false));
  }

  refreshAll(false);
})();
