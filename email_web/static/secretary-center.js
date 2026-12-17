(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const root = $('secretary-workbench');
  if (!root) return;

  let wb = null;        // Latest GET /api/secretary/workbench response
  let memoState = null; // Latest GET /api/secretary/center response (for Tab 2)
  let currentTab = 'upcoming';
  let currentView = 'upcoming';
  let busy = false;
  let editingMemo = null;
  let deletingMemo = null;
  let editingMeeting = null;
  let memoAttempt = null;
  let testId = null;
  let savedMemoStatus = null;
  const pageControllers = new Set();

  const csrfToken = () => document.querySelector('meta[name="csrf-token"]')?.content || '';

  const notice = (message, error = false) => {
    const el = $('secretary-feedback');
    if (!el) return;
    el.textContent = message || '';
    el.dataset.error = String(Boolean(error));
  };

  function node(tag, text, cls) {
    const n = document.createElement(tag);
    if (text !== null && text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }

  function formatTime(iso, tz) {
    if (!iso) return '未设时间';
    try {
      return new Intl.DateTimeFormat('zh-CN', {
        timeZone: tz || wb?.timezone || 'Asia/Shanghai',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(new Date(iso));
    } catch {
      return new Date(iso).toLocaleString('zh-CN', { hour12: false });
    }
  }

  function formatFullTime(iso, tz) {
    if (!iso) return '—';
    try {
      return new Intl.DateTimeFormat('zh-CN', {
        timeZone: tz || wb?.timezone || 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(new Date(iso));
    } catch {
      return new Date(iso).toLocaleString('zh-CN', { hour12: false });
    }
  }

  const localInput = value => {
    if (!value) return '';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return '';
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  };

  async function req(url, { method = 'GET', data = undefined, signal = undefined } = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    pageControllers.add(controller);
    try {
      const headers = {};
      if (method !== 'GET') {
        headers['X-CSRFToken'] = csrfToken();
        if (data !== undefined) headers['Content-Type'] = 'application/json';
      }
      const res = await fetch(url, {
        method,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: signal ? AbortSignal.any([signal, controller.signal]) : controller.signal,
        headers,
        body: data !== undefined ? JSON.stringify(data) : undefined,
      });
      if (res.status === 401 || res.redirected) {
        throw new Error('登录已过期，请先重新登录。');
      }
      let payload;
      try {
        payload = await res.json();
      } catch {
        throw new Error('服务暂未返回有效结果，请刷新核对，避免重复提交。');
      }
      if (!res.ok) {
        throw new Error(payload.error || payload.message || '操作未完成，请重试。');
      }
      return payload;
    } finally {
      clearTimeout(timer);
      pageControllers.delete(controller);
    }
  }

  const secApi = (path, data, method) =>
    req('/api/secretary/' + path, { method: method || (data !== undefined ? 'POST' : 'GET'), data });

  async function reminderAction(body) {
    const version = wb?.reminder_center?.version;
    return req('/api/secretary/reminders', {
      method: 'POST',
      data: { ...body, version },
    });
  }

  async function perform(action) {
    if (busy) return;
    busy = true;
    root.querySelectorAll('button').forEach(b => { b.disabled = true; });
    try {
      await action();
    } catch (e) {
      notice(e.name === 'AbortError' ? '请求超时，请刷新核实结果，避免重复提交。' : e.message, true);
    } finally {
      busy = false;
      root.querySelectorAll('button').forEach(b => { b.disabled = false; });
      if ($('memo-status') && $('memo-view')?.value === 'focus') {
        $('memo-status').disabled = true;
      }
    }
  }

  // --- Tab Routing ---
  const VALID_TABS = new Set(['upcoming', 'memos', 'reminders', 'logs']);

  function activateTab(tabName, updateHash = true) {
    const target = VALID_TABS.has(tabName) ? tabName : 'upcoming';
    currentTab = target;
    document.querySelectorAll('#sec-tabs .sec-tab').forEach(btn => {
      const active = btn.dataset.tab === target;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    for (const name of VALID_TABS) {
      const panel = $('panel-' + name);
      if (panel) panel.hidden = name !== target;
    }
    if (updateHash && window.location.hash !== '#' + target) {
      history.replaceState(null, '', '#' + target);
    }
    if (target === 'memos' && !memoState) {
      void perform(() => loadMemos());
    }
    if (target === 'reminders' && $('districts') && $('location') && typeof window.mountRegions === 'function') {
      if (!$('districts').dataset.mounted) {
        $('districts').dataset.mounted = '1';
        window.mountRegions($('districts'), $('location'));
      }
    }
  }

  $('sec-tabs')?.addEventListener('click', e => {
    const btn = e.target.closest('[data-tab]');
    if (!btn) return;
    activateTab(btn.dataset.tab, true);
  });

  window.addEventListener('hashchange', () => {
    const hash = window.location.hash.replace('#', '');
    if (VALID_TABS.has(hash) && hash !== currentTab) {
      activateTab(hash, false);
    }
  });

  window.addEventListener('pagehide', () => {
    for (const c of pageControllers) c.abort();
    pageControllers.clear();
  });

  // --- Render Workbench ("接下来") ---
  const REPEAT_LABELS = {
    daily: '每天重复',
    weekly: '每周重复',
    weekdays: '工作日重复',
    monthly: '每月重复',
  };

  function createMemoRow(m) {
    const li = node('li', null, 'sec-item sec-item-memo');
    const head = node('div', null, 'sec-item-head');
    const badges = node('div', null, 'sec-badges');
    badges.append(node('span', '备忘提醒', 'sec-badge sec-badge-memo'));
    if (m.priority === 'high') badges.append(node('span', '重要', 'sec-badge sec-badge-high'));
    if (m.is_recurring) {
      badges.append(node('span', REPEAT_LABELS[m.repeat] || '重复', 'sec-badge sec-badge-repeat'));
    }
    if (m.channel) badges.append(node('span', m.channel, 'sec-badge sec-badge-muted'));
    head.append(badges);

    const timeParts = [];
    if (m.due_at) timeParts.push('提醒 ' + formatTime(m.due_at));
    if (m.deadline_at) timeParts.push('截止 ' + formatTime(m.deadline_at));
    if (!timeParts.length) timeParts.push('未设时间');
    head.append(node('span', timeParts.join(' · '), 'sec-item-time'));
    li.append(head);

    li.append(node('div', m.text, 'sec-item-title'));

    const actions = node('div', null, 'sec-item-actions');
    const doneBtn = node('button', m.status === 'done' ? '重新打开' : '完成', 'btn btn-sm btn-primary');
    doneBtn.type = 'button';
    doneBtn.onclick = () => perform(async () => {
      const nextStatus = m.status === 'done' ? 'open' : 'done';
      const payload = { status: nextStatus, expected_revision: m.revision };
      if (m.is_recurring) payload.edit_scope = 'this';
      const r = await secApi('memos/' + m.id, payload);
      await refreshAll(r.message || '事项状态已更新。');
    });
    actions.append(doneBtn);

    if (m.status === 'open') {
      const plus30 = node('button', '+30分钟', 'btn btn-sm btn-outline');
      plus30.type = 'button';
      plus30.onclick = () => perform(async () => {
        const base = m.due_at ? Math.max(Date.now(), new Date(m.due_at).getTime()) : Date.now();
        const nextDue = new Date(base + 30 * 60000).toISOString();
        const payload = { due_at: nextDue, expected_revision: m.revision };
        if (m.is_recurring) payload.edit_scope = 'this';
        const r = await secApi('memos/' + m.id, payload);
        await refreshAll(r.message || '已延后 30 分钟提醒。');
      });
      actions.append(plus30);

      const tomorrowBtn = node('button', '明天 09:00', 'btn btn-sm btn-outline');
      tomorrowBtn.type = 'button';
      tomorrowBtn.onclick = () => perform(async () => {
        const d = new Date();
        d.setDate(d.getDate() + 1);
        d.setHours(9, 0, 0, 0);
        const payload = { due_at: d.toISOString(), expected_revision: m.revision };
        if (m.is_recurring) payload.edit_scope = 'this';
        const r = await secApi('memos/' + m.id, payload);
        await refreshAll(r.message || '已调整至明天 09:00 提醒。');
      });
      actions.append(tomorrowBtn);
    }

    const editBtn = node('button', '编辑', 'btn btn-sm btn-outline');
    editBtn.type = 'button';
    editBtn.onclick = () => openMemoEditor(m);
    actions.append(editBtn);

    const delBtn = node('button', '删除', 'btn btn-sm btn-outline sec-btn-danger');
    delBtn.type = 'button';
    delBtn.onclick = () => {
      if (m.is_recurring) {
        openMemoDeleteDialog(m);
      } else {
        if (!window.confirm('确认删除这条备忘提醒？')) return;
        void perform(async () => {
          const r = await secApi('memos/' + m.id, { expected_revision: m.revision }, 'DELETE');
          await refreshAll(r.message || '已移入回收站。');
        });
      }
    };
    actions.append(delBtn);

    li.append(actions);
    return li;
  }

  function createMeetingRow(item) {
    const li = node('li', null, 'sec-item sec-item-meeting');
    const head = node('div', null, 'sec-item-head');
    const badges = node('div', null, 'sec-badges');
    badges.append(node('span', '腾讯会议', 'sec-badge sec-badge-meeting'));
    if (item.team_name) badges.append(node('span', item.team_name, 'sec-badge sec-badge-muted'));
    if (item.status === 'update_pending') badges.append(node('span', '同步修改中', 'sec-badge sec-badge-warn'));
    else if (item.status === 'pending') badges.append(node('span', '创建中', 'sec-badge sec-badge-warn'));
    if (item.channel) badges.append(node('span', '提醒: ' + item.channel, 'sec-badge sec-badge-muted'));
    head.append(badges);

    const range = `${formatTime(item.start_time)} – ${formatTime(item.end_time)}（${item.duration_minutes || 60}分钟）`;
    head.append(node('span', range, 'sec-item-time'));
    li.append(head);

    li.append(node('div', item.title, 'sec-item-title'));

    const metaParts = [];
    if (item.provider_meeting_code) metaParts.push('会议号：' + item.provider_meeting_code);
    if (item.reminder_at) metaParts.push('会前提醒：' + formatTime(item.reminder_at));
    if (metaParts.length) {
      li.append(node('div', metaParts.join(' · '), 'sec-item-meta muted'));
    }

    const actions = node('div', null, 'sec-item-actions');
    if (item.join_url) {
      try {
        const u = new URL(item.join_url);
        if (u.protocol === 'https:' && !u.username && !u.password) {
          const join = node('a', '一键入会', 'btn btn-sm btn-primary');
          join.href = u.href;
          join.target = '_blank';
          join.rel = 'noopener noreferrer';
          actions.append(join);
        }
      } catch {}
    }

    if (item.provider_meeting_code && navigator.clipboard) {
      const copyBtn = node('button', '复制会议号', 'btn btn-sm btn-outline');
      copyBtn.type = 'button';
      copyBtn.onclick = () => {
        navigator.clipboard.writeText(item.provider_meeting_code).then(
          () => notice('已复制会议号：' + item.provider_meeting_code),
          () => notice('复制失败，请手动选择会议号。', true)
        );
      };
      actions.append(copyBtn);
    }

    if (item.can_edit) {
      const editBtn = node('button', '修改会议', 'btn btn-sm btn-outline');
      editBtn.type = 'button';
      editBtn.onclick = () => openMeetingEditor(item);
      actions.append(editBtn);
    }

    if (item.can_cancel) {
      const cancelBtn = node('button', '取消会议', 'btn btn-sm btn-outline sec-btn-danger');
      cancelBtn.type = 'button';
      cancelBtn.onclick = () => {
        if (!window.confirm(`确认取消腾讯会议「${item.title}」？取消后将同步撤销远端会议并停止会前提醒。`)) return;
        void perform(async () => {
          await req('/api/meeting/bookings/' + item.id + '/cancel', { method: 'POST', data: {} });
          await refreshAll('已提交取消腾讯会议请求。');
        });
      };
      actions.append(cancelBtn);
    }

    li.append(actions);
    return li;
  }

  function createDigestRow(item) {
    const li = node('li', null, 'sec-item sec-item-digest');
    const head = node('div', null, 'sec-item-head');
    const badges = node('div', null, 'sec-badges');
    badges.append(node('span', '定时简报', 'sec-badge sec-badge-digest'));
    if (item.channel) badges.append(node('span', item.channel, 'sec-badge sec-badge-muted'));
    head.append(badges);
    head.append(node('span', formatTime(item.at), 'sec-item-time'));
    li.append(head);

    li.append(node('div', item.label, 'sec-item-title'));

    if (item.token) {
      const actions = node('div', null, 'sec-item-actions');
      const laterBtn = node('button', '延后 30 分钟', 'btn btn-sm btn-outline');
      laterBtn.type = 'button';
      laterBtn.onclick = () => perform(async () => {
        await reminderAction({ action: 'slot', token: item.token, value: 'later' });
        await refreshAll('已延后本次简报 30 分钟。');
      });
      actions.append(laterBtn);

      const skipBtn = node('button', '跳过本次', 'btn btn-sm btn-outline');
      skipBtn.type = 'button';
      skipBtn.onclick = () => perform(async () => {
        await reminderAction({ action: 'slot', token: item.token, value: 'skip' });
        await refreshAll('已跳过本次简报。');
      });
      actions.append(skipBtn);
      li.append(actions);
    }
    return li;
  }

  function renderWorkbench() {
    if (!wb) return;
    const list = $('workbench-list');
    list.replaceChildren();
    for (const item of wb.items || []) {
      if (item.kind === 'meeting') list.append(createMeetingRow(item));
      else if (item.kind === 'memo') list.append(createMemoRow(item));
      else if (item.kind === 'digest') list.append(createDigestRow(item));
    }
    if (!list.children.length) {
      const empty = node('li', '当前时间范围内暂无待办提醒、会议或定时简报。你可以在上方快速添加一条新事项。', 'sec-empty');
      list.append(empty);
    }

    $('workbench-status').textContent = `更新于 ${formatTime(wb.generated_at)} · 共 ${(wb.items || []).length} 项`;

    // Overdue & Unscheduled buckets
    const overdueList = $('workbench-overdue');
    const overdueBox = $('bucket-overdue');
    overdueList.replaceChildren();
    for (const m of wb.overdue_memos || []) overdueList.append(createMemoRow(m));
    $('bucket-overdue-count').textContent = String((wb.overdue_memos || []).length);
    overdueBox.hidden = !(wb.overdue_memos || []).length;
    if (currentView === 'overdue' && !overdueBox.hidden) overdueBox.open = true;

    const unschList = $('workbench-unscheduled');
    const unschBox = $('bucket-unscheduled');
    unschList.replaceChildren();
    for (const m of wb.unscheduled_memos || []) unschList.append(createMemoRow(m));
    $('bucket-unscheduled-count').textContent = String((wb.unscheduled_memos || []).length);
    unschBox.hidden = !(wb.unscheduled_memos || []).length;
  }

  // --- Render Preferences ("提醒与偏好") ---
  function renderPreferences() {
    if (!wb) return;
    const pref = wb.preferences || {};
    const rc = wb.reminder_center || {};
    const vals = rc.values || {};
    const policy = wb.notification_policy || {};
    const emailState = policy.email_state || {};

    const paused = rc.until && new Date(rc.until + 'Z') > new Date(rc.now || Date.now());
    const stateEl = $('secretary-state');
    if (stateEl) {
      stateEl.textContent = !pref.enabled ? '智能秘书已停用' : paused ? '提醒暂停中' : '智能秘书已启用';
      stateEl.dataset.state = !pref.enabled ? 'off' : paused ? 'paused' : 'on';
    }

    const pauseBtn = $('secretary-pause-btn');
    if (pauseBtn) {
      pauseBtn.hidden = !pref.enabled;
      pauseBtn.textContent = paused ? '恢复提醒' : '暂停提醒';
    }

    if ($('secretary-toggle')) {
      $('secretary-toggle').textContent = pref.enabled ? '停用' : '启用';
    }

    // Modes
    document.querySelectorAll('#pref-mode-bar [data-mode]').forEach(btn => {
      btn.classList.toggle('is-active', btn.dataset.mode === rc.mode);
    });

    // Per-event controls
    const eventsEl = $('pref-events-list');
    if (eventsEl && rc.events && rc.order) {
      eventsEl.replaceChildren();
      for (const eventKey of rc.order) {
        const meta = rc.events[eventKey];
        if (!meta) continue;
        const [name, toggleKey, timeKey, desc] = meta;
        const locked = Boolean(rc.locks?.[toggleKey]);
        const enabled = Boolean(vals[toggleKey]);

        const row = node('div', null, 'sec-event-row');
        const info = node('div', null, 'sec-event-info');
        info.append(node('strong', name));
        info.append(node('small', locked ? rc.locks[toggleKey] : desc, 'muted'));
        row.append(info);

        const ctrl = node('div', null, 'sec-event-ctrl');
        if (enabled && timeKey) {
          if (timeKey.endsWith('_time')) {
            const input = document.createElement('input');
            input.type = 'time';
            input.value = vals[timeKey] || '';
            input.disabled = Boolean(rc.locks?.[timeKey]);
            input.setAttribute('aria-label', name + '时间');
            input.onchange = () => {
              if (!input.value) return;
              void perform(async () => {
                await reminderAction({ action: 'patch', patch: { [timeKey]: input.value } });
                await refreshAll(`已更新「${name}」时间。`);
              });
            };
            ctrl.append(input);
          } else if (timeKey.endsWith('_minutes')) {
            const input = document.createElement('input');
            input.type = 'number';
            input.min = '1';
            input.max = timeKey === 'meeting_reminder_minutes' ? '120' : '10080';
            input.value = String(vals[timeKey] ?? 10);
            input.disabled = Boolean(rc.locks?.[timeKey]);
            input.className = 'sec-minutes-input';
            input.setAttribute('aria-label', name + '提前分钟');
            input.onchange = () => {
              const num = Number(input.value);
              if (!Number.isFinite(num) || num < 1) return;
              void perform(async () => {
                await reminderAction({ action: 'patch', patch: { [timeKey]: Math.round(num) } });
                await refreshAll(`已更新「${name}」提前时间。`);
              });
            };
            ctrl.append(input, node('small', '分钟前', 'muted'));
          }
        }

        const sw = document.createElement('button');
        sw.type = 'button';
        sw.role = 'switch';
        sw.className = 'sec-switch';
        sw.setAttribute('aria-checked', String(enabled));
        sw.setAttribute('aria-label', name);
        sw.disabled = locked;
        sw.onclick = () => perform(async () => {
          await reminderAction({ action: 'patch', patch: { [toggleKey]: !enabled } });
          await refreshAll(`${name}已${enabled ? '关闭' : '开启'}。`);
        });
        ctrl.append(sw);
        row.append(ctrl);
        eventsEl.append(row);
      }
    }

    // Unified Notification Policy (2-state QQ / Email)
    if ($('policy-strategy-badge')) {
      $('policy-strategy-badge').textContent = policy.strategy_label || '通知策略';
    }
    if ($('policy-summary')) {
      $('policy-summary').textContent = policy.summary || '';
    }
    if ($('policy-qq-label')) {
      $('policy-qq-label').textContent = policy.qq_label || (rc.qq ? '已绑定 QQ 机器人' : '未绑定 QQ 机器人');
    }
    if ($('policy-email-display')) {
      $('policy-email-display').textContent = emailState.email || '—';
    }
    if ($('policy-email-status')) {
      const statusLabel = emailState.status_label || (emailState.configured ? '已配置可用' : '未配置');
      $('policy-email-status').textContent = statusLabel;
      const badgeCls = emailState.status === 'ready'
        ? 'sec-badge-ok'
        : emailState.status === 'error' || emailState.status === 'smtp_unconfigured'
          ? 'sec-badge-high'
          : 'sec-badge-warn';
      $('policy-email-status').className = 'sec-badge ' + badgeCls;
    }
    if ($('policy-email-error')) {
      const errText = (emailState.last_error || '').trim();
      const statusLabel = (emailState.status_label || '').trim();
      const showErr = Boolean(errText && errText !== statusLabel);
      $('policy-email-error').hidden = !showErr;
      $('policy-email-error').textContent = showErr ? errText : '';
    }
    if ($('inline-notify-email') && document.activeElement !== $('inline-notify-email')) {
      $('inline-notify-email').value = emailState.email || '';
    }

    // Clean 2-state channel switches (NO dual spam mode)
    const chBox = $('pref-channel-switches');
    if (chBox) {
      chBox.replaceChildren();
      if (policy.qq_bound) {
        const qqRow = node('div', null, 'sec-event-row');
        qqRow.append(node('span', 'QQ 优先通知'));
        const qqSw = document.createElement('button');
        qqSw.type = 'button';
        qqSw.role = 'switch';
        qqSw.className = 'sec-switch';
        qqSw.setAttribute('aria-checked', String(Boolean(vals.qq_enabled)));
        qqSw.disabled = Boolean(rc.locks?.qq_enabled);
        qqSw.onclick = () => perform(async () => {
          await reminderAction({ action: 'patch', patch: { qq_enabled: !vals.qq_enabled, dual: false } });
          await refreshAll('已更新 QQ 通道设置。');
        });
        qqRow.append(qqSw);
        chBox.append(qqRow);
      }
      const mailRow = node('div', null, 'sec-event-row');
      mailRow.append(node('span', policy.qq_bound ? '邮件备用兜底' : '邮件通知'));
      const mailSw = document.createElement('button');
      mailSw.type = 'button';
      mailSw.role = 'switch';
      mailSw.className = 'sec-switch';
      mailSw.setAttribute('aria-checked', String(Boolean(vals.email_enabled)));
      mailSw.disabled = Boolean(rc.locks?.email_enabled);
      mailSw.onclick = () => perform(async () => {
        await reminderAction({ action: 'patch', patch: { email_enabled: !vals.email_enabled, dual: false } });
        await refreshAll('已更新邮件通道设置。');
      });
      mailRow.append(mailSw);
      chBox.append(mailRow);
    }

    // Weather location & forecast state
    if ($('location') && document.activeElement !== $('location')) {
      $('location').value = pref.location || '';
      $('location').dispatchEvent(new Event('regionloaded'));
    }
    const forecast = $('secretary-forecast-state');
    const weather = wb.weather_status;
    if (forecast) {
      forecast.textContent = !weather || weather.state === 'unverified'
        ? ''
        : `天气预报：${({ fresh: '已有有效预报', cached: '使用有效缓存', retry: '暂时失败，等待自动重试', failed: '今日自动重试已结束，预报未生成' })[weather.state] || '待核实'}${weather.last_success_at ? '；上次获取：' + formatTime(new Date(weather.last_success_at * 1000).toISOString()) : ''}`;
    }

    // Quiet hours & work hours form
    const settingsForm = $('secretary-settings');
    if (settingsForm) {
      for (const [key, value] of Object.entries(pref)) {
        if (key === 'work_days') {
          settingsForm.querySelectorAll('[name=work_days]').forEach(el => {
            el.checked = String(value || '').split(',').includes(el.value);
          });
          continue;
        }
        const ctrl = settingsForm.elements.namedItem(key);
        if (!ctrl) continue;
        if (ctrl.type === 'checkbox') ctrl.checked = Boolean(value);
        else ctrl.value = value ?? '';
      }
    }
  }

  // --- Render Logs ("发送记录") ---
  const LOG_STATUS = {
    pending: '待执行', email_pending: '待发邮件', retry: '等待重试', email_retry: '邮件重试',
    sending: '发送中', email_sending: '发送中', sent: '已发送', email_sent: '已发送',
    accepted: '平台已接收', delivered: '已确认送达', failed: '失败', superseded: '已跳过/替换',
    delivery_unknown: '结果未知', email_unknown: '结果未知', email_fallback: '邮件兜底',
    paused: '已暂停', unknown: '结果未知', skipped: '已跳过', dead: '失败', cancelled: '已取消',
  };

  function filteredLogs() {
    const logs = wb?.reminder_center?.logs || [];
    const g = $('log-filter-group')?.value || '';
    const ch = $('log-filter-channel')?.value || '';
    return logs.filter(x => (!g || x.group === g) && (!ch || x.channel === ch));
  }

  function renderLogs() {
    const list = $('secretary-deliveries');
    if (!list) return;
    list.replaceChildren();
    const rows = filteredLogs();
    for (const d of rows) {
      const li = node('li', null, 'sec-item sec-item-log');
      const head = node('div', null, 'sec-item-head');
      const badges = node('div', null, 'sec-badges');
      badges.append(node('span', d.event || '通知', 'sec-badge sec-badge-muted'));
      badges.append(node('span', d.channel || '—', 'sec-badge sec-badge-muted'));
      badges.append(node('span', LOG_STATUS[d.status] || d.status || '待核实', 'sec-badge ' + (d.group === 'ok' ? 'sec-badge-ok' : d.group === 'bad' ? 'sec-badge-high' : 'sec-badge-warn')));
      head.append(badges);
      head.append(node('span', formatFullTime(d.sent || d.at), 'sec-item-time'));
      li.append(head);
      if (d.error) {
        li.append(node('div', '说明：' + d.error, 'sec-item-meta muted'));
      }
      list.append(li);
    }
    if (!list.children.length) {
      list.append(node('li', '暂无符合条件的发送记录。', 'sec-empty'));
    }
  }

  // --- Render All Memos Tab ("全部备忘") ---
  function syncMemoFilters() {
    if (!$('memo-filters')) return;
    const control = $('memo-status');
    const isFocus = $('memo-view').value === 'focus';
    if (isFocus) {
      if (savedMemoStatus === null) savedMemoStatus = control.value;
      control.value = 'open';
    } else if (savedMemoStatus !== null) {
      control.value = savedMemoStatus;
      savedMemoStatus = null;
    }
    control.disabled = isFocus;
  }

  function renderMemosTab() {
    if (!memoState) return;
    const list = $('memo-list');
    if (!list) return;
    list.replaceChildren();
    if ($('memo-scope')) {
      $('memo-scope').hidden = memoState.view !== 'focus';
      $('memo-scope').textContent = memoState.view === 'focus'
        ? `${memoState.focus.date} · ${memoState.focus.selection_rule}`
        : '';
    }
    const statusFilter = $('memo-status')?.value;
    const rows = (memoState.memos || []).filter(m =>
      statusFilter
        ? (statusFilter === 'all' || statusFilter === m.status)
        : (['open', 'done'].includes(m.status) && ($('show-done')?.checked || m.status === 'open'))
    );

    const statusLabels = { open: '未完成', done: '已完成', archived: '已归档', deleted: '回收站' };
    for (const m of rows) {
      const li = node('li', null, 'sec-item sec-item-memo');
      const head = node('div', null, 'sec-item-head');
      const badges = node('div', null, 'sec-badges');
      badges.append(node('span', statusLabels[m.status] || m.status, 'sec-badge ' + (m.status === 'done' ? 'sec-badge-ok' : 'sec-badge-memo')));
      if (m.priority === 'high') badges.append(node('span', '重要', 'sec-badge sec-badge-high'));
      if (m.is_recurring || m.repeat_parent_id || (m.repeat && m.repeat !== 'none')) {
        badges.append(node('span', REPEAT_LABELS[m.repeat] || '重复', 'sec-badge sec-badge-repeat'));
      }
      head.append(badges);
      const tparts = [];
      if (m.due_at) tparts.push('提醒 ' + formatTime(m.due_at));
      if (m.deadline_at) tparts.push('截止 ' + formatTime(m.deadline_at));
      head.append(node('span', tparts.join(' · ') || '未设时间', 'sec-item-time'));
      li.append(head);
      li.append(node('div', m.text, 'sec-item-title'));

      const actions = node('div', null, 'sec-item-actions');
      if (['archived', 'deleted'].includes(m.status)) {
        const restore = node('button', '恢复', 'btn btn-sm btn-primary');
        restore.type = 'button';
        restore.onclick = () => perform(async () => {
          const r = await secApi('memos/' + m.id, { status: 'restore', expected_revision: m.revision });
          await refreshAll(r.message || '已恢复。');
        });
        actions.append(restore);
      } else {
        const toggleDone = node('button', m.status === 'done' ? '重新打开' : '完成', 'btn btn-sm btn-primary');
        toggleDone.type = 'button';
        toggleDone.onclick = () => perform(async () => {
          const r = await secApi('memos/' + m.id, { status: m.status === 'done' ? 'open' : 'done', expected_revision: m.revision });
          await refreshAll(r.message || '已更新状态。');
        });
        actions.append(toggleDone);

        const edit = node('button', '编辑', 'btn btn-sm btn-outline');
        edit.type = 'button';
        edit.onclick = () => openMemoEditor(m);
        actions.append(edit);

        const arch = node('button', '归档', 'btn btn-sm btn-outline');
        arch.type = 'button';
        arch.onclick = () => perform(async () => {
          const r = await secApi('memos/' + m.id, { status: 'archived', expected_revision: m.revision });
          await refreshAll(r.message || '已归档。');
        });
        actions.append(arch);

        const del = node('button', '删除', 'btn btn-sm btn-outline sec-btn-danger');
        del.type = 'button';
        del.onclick = () => {
          const recurring = Boolean(m.is_recurring || m.repeat_parent_id || (m.repeat && m.repeat !== 'none'));
          if (recurring) {
            openMemoDeleteDialog(m);
          } else {
            void perform(async () => {
              const r = await secApi('memos/' + m.id, { expected_revision: m.revision }, 'DELETE');
              await refreshAll(r.message || '已移入回收站。');
            });
          }
        };
        actions.append(del);
      }
      li.append(actions);
      list.append(li);
    }
    if (!list.children.length) {
      list.append(node('li', '暂时没有符合条件的备忘记录。', 'sec-empty'));
    }
  }

  // --- Data Loaders ---
  async function loadWorkbench() {
    wb = await secApi('workbench?' + new URLSearchParams({ view: currentView }).toString());
    renderWorkbench();
    renderPreferences();
    renderLogs();
  }

  async function loadMemos() {
    syncMemoFilters();
    const filters = $('memo-filters');
    const suffix = filters
      ? '?' + new URLSearchParams({
          view: $('memo-view').value,
          status_filter: $('memo-status').value,
          q: $('memo-search').value,
        }).toString()
      : '';
    memoState = await secApi('center' + suffix);
    renderMemosTab();
  }

  async function refreshAll(message) {
    await loadWorkbench();
    if (currentTab === 'memos' || memoState) {
      await loadMemos();
    }
    if (message) notice(message);
  }

  // --- Modals: Memo Edit / Recurring Delete / Meeting Edit / Pause ---
  function openMemoEditor(memo) {
    const dlg = $('memo-editor');
    if (!dlg) return;
    const isRecurring = Boolean(memo.is_recurring || memo.repeat_parent_id || (memo.repeat && memo.repeat !== 'none'));
    editingMemo = {
      ...memo,
      is_recurring: isRecurring,
      originalDue: localInput(memo.due_at),
      originalDeadline: localInput(memo.deadline_at),
    };
    $('memo-edit-text').value = memo.text || '';
    $('memo-edit-due').value = editingMemo.originalDue;
    $('memo-edit-deadline').value = editingMemo.originalDeadline;
    $('memo-edit-priority').value = memo.priority || 'normal';
    if ($('memo-edit-repeat')) {
      $('memo-edit-repeat').value = memo.repeat || 'none';
      $('memo-edit-repeat-until').value = memo.repeat_until || '';
    }
    const scopeBox = $('memo-edit-scope-box');
    if (scopeBox) {
      scopeBox.hidden = !isRecurring;
      const firstRadio = scopeBox.querySelector('input[value="this"]');
      if (firstRadio) firstRadio.checked = true;
    }
    $('memo-edit-result').textContent = '';
    dlg.showModal();
  }

  function openMemoDeleteDialog(memo) {
    const dlg = $('memo-delete-dialog');
    if (!dlg) return;
    deletingMemo = memo;
    $('memo-delete-summary').textContent = `事项：「${memo.text}」`;
    const firstRadio = dlg.querySelector('input[name="memo_delete_scope"][value="this"]');
    if (firstRadio) firstRadio.checked = true;
    $('memo-delete-result').textContent = '';
    dlg.showModal();
  }

  function openMeetingEditor(item) {
    const dlg = $('meeting-editor');
    if (!dlg) return;
    editingMeeting = item;
    $('meeting-edit-title').value = item.title || '';
    $('meeting-edit-start').value = localInput(item.start_time);
    const dur = String(item.duration_minutes || 60);
    const durSel = $('meeting-edit-duration');
    durSel.value = [...durSel.options].some(o => o.value === dur) ? dur : '60';
    $('meeting-edit-result').textContent = '';
    dlg.showModal();
  }

  // --- Event Listeners ---
  $('workbench-view-pills')?.addEventListener('click', e => {
    const btn = e.target.closest('[data-view]');
    if (!btn) return;
    currentView = btn.dataset.view;
    document.querySelectorAll('#workbench-view-pills .sec-pill').forEach(p => {
      p.classList.toggle('is-active', p.dataset.view === currentView);
    });
    void perform(() => loadWorkbench());
  });

  $('memo-reminder-shortcuts')?.addEventListener('click', e => {
    const choice = e.target.closest('[data-remind-in]')?.dataset.remindIn;
    if (!choice) return;
    const now = new Date();
    if (choice === 'tomorrow') {
      now.setDate(now.getDate() + 1);
      now.setHours(9, 0, 0, 0);
    } else if (choice === '30') {
      now.setMinutes(now.getMinutes() + 30);
    }
    $('memo-due').value = choice === 'none' ? '' : localInput(now);
  });

  $('memo-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      const due = $('memo-due')?.value;
      const data = {
        text: $('memo-text').value,
        due_at: due ? new Date(due).toISOString() : null,
      };
      if ($('memo-priority')) {
        data.priority = $('memo-priority').value;
        const dl = $('memo-deadline')?.value;
        data.deadline_at = dl ? new Date(dl).toISOString() : null;
      }
      if ($('memo-repeat') && $('memo-repeat').value !== 'none') {
        data.repeat = $('memo-repeat').value;
        data.repeat_until = $('memo-repeat-until')?.value || null;
      }
      const payload = JSON.stringify(data);
      if (!memoAttempt || memoAttempt.payload !== payload) {
        memoAttempt = { payload, id: crypto.randomUUID() };
      }
      const result = await secApi('memos', { ...data, request_id: memoAttempt.id });
      memoAttempt = null;
      $('memo-form').reset();
      await refreshAll(result.idempotent ? result.message : '已添加事项。');
    });
  });

  $('memo-edit-cancel')?.addEventListener('click', () => {
    $('memo-editor').close();
    editingMemo = null;
  });

  $('memo-edit-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      if (!editingMemo) return;
      const data = {
        text: $('memo-edit-text').value,
        priority: $('memo-edit-priority').value,
        expected_revision: editingMemo.revision,
      };
      for (const [field, id, orig] of [
        ['due_at', 'memo-edit-due', 'originalDue'],
        ['deadline_at', 'memo-edit-deadline', 'originalDeadline'],
      ]) {
        const val = $(id).value;
        if (val !== editingMemo[orig]) {
          data[field] = val ? new Date(val).toISOString() : null;
        }
      }
      const repeatChanged =
        $('memo-edit-repeat') &&
        ($('memo-edit-repeat').value !== (editingMemo.repeat || 'none') ||
          $('memo-edit-repeat-until').value !== (editingMemo.repeat_until || ''));
      if (repeatChanged) {
        data.repeat = $('memo-edit-repeat').value;
        data.repeat_until = $('memo-edit-repeat-until').value || null;
      }
      if (editingMemo.is_recurring) {
        const chosen = document.querySelector('input[name="memo_edit_scope"]:checked')?.value || 'this';
        data.edit_scope = chosen;
      }
      try {
        const r = await secApi('memos/' + editingMemo.id, data);
        $('memo-editor').close();
        editingMemo = null;
        await refreshAll(r.message || '已保存修改。');
      } catch (err) {
        $('memo-edit-result').textContent = err.message;
        throw err;
      }
    });
  });

  $('memo-delete-cancel')?.addEventListener('click', () => {
    $('memo-delete-dialog').close();
    deletingMemo = null;
  });

  $('memo-delete-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      if (!deletingMemo) return;
      const scope = document.querySelector('input[name="memo_delete_scope"]:checked')?.value || 'this';
      try {
        const r = await secApi(
          'memos/' + deletingMemo.id,
          { edit_scope: scope, expected_revision: deletingMemo.revision },
          'DELETE'
        );
        $('memo-delete-dialog').close();
        deletingMemo = null;
        await refreshAll(r.message || '已删除重复提醒。');
      } catch (err) {
        $('memo-delete-result').textContent = err.message;
        throw err;
      }
    });
  });

  $('meeting-edit-cancel')?.addEventListener('click', () => {
    $('meeting-editor').close();
    editingMeeting = null;
  });

  $('meeting-edit-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      if (!editingMeeting) return;
      const startVal = $('meeting-edit-start').value;
      if (!startVal) throw new Error('请选择会议开始时间。');
      const payload = {
        title: $('meeting-edit-title').value.trim(),
        start_time: new Date(startVal).toISOString(),
        duration_minutes: Number($('meeting-edit-duration').value),
        revision: editingMeeting.revision,
        request_id: crypto.randomUUID(),
      };
      try {
        await req('/api/meeting/bookings/' + editingMeeting.id + '/update', {
          method: 'POST',
          data: payload,
        });
        $('meeting-editor').close();
        editingMeeting = null;
        await refreshAll('已提交修改，正在同步腾讯会议并更新会前提醒。');
      } catch (err) {
        $('meeting-edit-result').textContent = err.message;
        throw err;
      }
    });
  });

  // Preferences & Reminder actions
  $('pref-mode-bar')?.addEventListener('click', e => {
    const btn = e.target.closest('[data-mode]');
    if (!btn) return;
    const mode = btn.dataset.mode;
    void perform(async () => {
      await reminderAction({ action: 'mode', mode });
      await refreshAll(`已切换至「${mode}」提醒模式。`);
    });
  });

  $('inline-email-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      const input = $('inline-notify-email');
      const email = input.value.trim();
      input.blur();
      const r = await req('/api/account/notification-email', {
        method: 'POST',
        data: { email, email_enabled: Boolean(email) },
      });
      await refreshAll(r.message || '个人通知邮箱已保存并同步生效。');
    });
  });

  $('weather-location-form')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      const loc = $('location').value.trim();
      const r = await secApi('settings', { location: loc });
      await refreshAll(r.message || '天气地区已保存。');
      if (loc) {
        try {
          $('secretary-weather-result').textContent = (await secApi('weather')).message;
        } catch {
          $('secretary-weather-result').textContent = '地区已保存，当前暂无法获取实时天气。';
        }
      }
    });
  });

  $('secretary-weather')?.addEventListener('click', () => {
    void perform(async () => {
      $('secretary-weather-result').textContent = '正在查询已保存地区的实时天气…';
      try {
        const r = await secApi('weather');
        $('secretary-weather-result').textContent = r.message;
      } catch (err) {
        $('secretary-weather-result').textContent = '本次天气查询未完成。';
        throw err;
      }
    });
  });

  $('secretary-settings')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      const form = $('secretary-settings');
      const data = Object.fromEntries(new FormData(form));
      for (const f of ['quiet_enabled', 'work_hours_only']) {
        const ctrl = form.elements.namedItem(f);
        if (ctrl) data[f] = ctrl.checked;
      }
      if (form.querySelectorAll('[name=work_days]').length) {
        data.work_days = [...form.querySelectorAll('[name=work_days]:checked')].map(el => el.value).join(',');
      }
      if ('notification_interval_minutes' in data) {
        data.notification_interval_minutes = Number(data.notification_interval_minutes);
      }
      const r = await secApi('settings', data);
      await refreshAll(r.message || '偏好设置已保存。');
    });
  });

  $('secretary-toggle')?.addEventListener('click', () => {
    void perform(async () => {
      const enabled = !wb?.preferences?.enabled;
      const r = await secApi('settings', { enabled });
      await refreshAll(enabled ? '智能秘书已启用。' : '智能秘书已停用。');
    });
  });

  $('secretary-pause-btn')?.addEventListener('click', () => {
    const rc = wb?.reminder_center;
    const paused = rc?.until && new Date(rc.until + 'Z') > new Date(rc.now || Date.now());
    if (paused) {
      void perform(async () => {
        await reminderAction({ action: 'pause' });
        await refreshAll('已恢复提醒。');
      });
    } else {
      $('pause-dialog')?.showModal();
    }
  });

  $('pause-cancel')?.addEventListener('click', () => $('pause-dialog')?.close());

  $('pause-dialog')?.addEventListener('click', e => {
    const preset = e.target.closest('[data-pause-preset]')?.dataset.pausePreset;
    if (!preset) return;
    let until;
    if (preset === 'hour') {
      until = new Date(Date.now() + 3600000).toISOString();
    } else {
      const d = new Date();
      d.setDate(d.getDate() + 1);
      d.setHours(8, 0, 0, 0);
      until = d.toISOString();
    }
    void perform(async () => {
      await reminderAction({ action: 'pause', until });
      $('pause-dialog').close();
      await refreshAll('已暂停提醒。');
    });
  });

  $('pause-form')?.addEventListener('submit', e => {
    e.preventDefault();
    const val = $('pause-until-input').value;
    if (!val) {
      notice('请选择恢复时间。', true);
      return;
    }
    void perform(async () => {
      await reminderAction({ action: 'pause', until: new Date(val).toISOString() });
      $('pause-dialog').close();
      await refreshAll('已暂停提醒。');
    });
  });

  $('secretary-test')?.addEventListener('click', () => {
    void perform(async () => {
      testId ||= crypto.randomUUID();
      const r = await secApi('test', { request_id: testId });
      testId = null;
      await refreshAll(r.message || '测试通知已排队。');
    });
  });

  $('secretary-reset')?.addEventListener('click', () => {
    if (!window.confirm('恢复默认提醒设置、通知渠道和武汉市洪山区天气？备忘与历史记录将保留。')) return;
    void perform(async () => {
      const r = await secApi('reset', {});
      await refreshAll(r.message || '已恢复默认设置。');
    });
  });

  $('secretary-refresh')?.addEventListener('click', () => {
    void perform(() => refreshAll('已刷新最新数据。'));
  });

  // Memo tab filters
  $('memo-view')?.addEventListener('change', syncMemoFilters);
  $('memo-filters')?.addEventListener('submit', e => {
    e.preventDefault();
    void perform(async () => {
      await loadMemos();
      notice('备忘列表已刷新。');
    });
  });
  $('show-done')?.addEventListener('change', () => renderMemosTab());

  // Logs filters & CSV export
  $('log-filter-group')?.addEventListener('change', renderLogs);
  $('log-filter-channel')?.addEventListener('change', renderLogs);
  $('logs-export-csv')?.addEventListener('click', () => {
    const rows = filteredLogs();
    const csv = [
      ['编号', '类型', '渠道', '计划时间', '发送时间', '状态', '说明'],
      ...rows.map(r => [r.id, r.event, r.channel, r.at, r.sent, LOG_STATUS[r.status] || r.status, r.error]),
    ]
      .map(r => r.map(v => '"' + String(v ?? '').replace(/^[=+@-]/, "'$&").replaceAll('"', '""') + '"').join(','))
      .join('\r\n');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob(['\uFEFF', csv], { type: 'text/csv' }));
    link.download = '智能秘书发送记录.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });

  // Initial Boot
  const initialHash = window.location.hash.replace('#', '');
  activateTab(VALID_TABS.has(initialHash) ? initialHash : 'upcoming', false);
  void perform(() => loadWorkbench());
})();
