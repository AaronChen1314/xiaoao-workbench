(() => {
  const hub = document.getElementById('batch-hub');
  if (!hub) return;

  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  const accountKey = 'xiaoaosite.batchTemplates.' + (hub.dataset.account || 'anon');
  const controllers = new Set();

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('pagehide', () => {
      for (const c of controllers) c.abort();
      controllers.clear();
    });
  }

  // 1. Shared Member Selector <-> Hidden Form Sync
  const memberChecks = () => [...document.querySelectorAll('.batch-user-check')];
  const hiddenContainer = document.getElementById('template-hidden-users');
  const selectedCountEl = document.getElementById('batch-selected-count');
  const searchInput = document.getElementById('batch-member-search');

  const selectedUserIds = () => memberChecks().filter(c => c.checked).map(c => Number(c.value));

  function clearSavedSelection() {
    memberChecks().forEach(box => { box.checked = false; });
    try { sessionStorage.setItem('member-batch-saved', '1'); } catch {}
    document.getElementById('batch-member-pool').dispatchEvent(new Event('change'));
    syncSelectionUI();
  }

  function syncSelectionUI() {
    const ids = new Set(selectedUserIds().map(String));
    if (selectedCountEl) selectedCountEl.textContent = `已选 ${ids.size} 人`;
    if (hiddenContainer) {
      hiddenContainer.querySelectorAll('input[name="user_ids"]').forEach(inp => {
        inp.checked = ids.has(inp.value);
      });
    }
  }

  document.getElementById('batch-member-pool')?.addEventListener('change', event => {
    if (event.target.classList?.contains('batch-user-check')) syncSelectionUI();
  });

  searchInput?.addEventListener('input', () => {
    const term = searchInput.value.trim().toLowerCase();
    document.querySelectorAll('.batch-member-item').forEach(item => {
      item.hidden = Boolean(term && !(item.dataset.searchText || '').includes(term));
    });
  });

  document.getElementById('batch-select-visible')?.addEventListener('click', () => {
    document.querySelectorAll('.batch-member-item:not([hidden]) .batch-user-check').forEach(c => { c.checked = true; });
    syncSelectionUI();
  });

  document.getElementById('batch-clear-all')?.addEventListener('click', () => {
    memberChecks().forEach(c => { c.checked = false; });
    syncSelectionUI();
  });

  // 2. Unified Tabs
  function switchTab(tabName) {
    hub.dataset.activeTab = tabName;
    document.querySelectorAll('[data-batch-tab]').forEach(btn => {
      const active = btn.dataset.batchTab === tabName;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    document.querySelectorAll('[data-batch-panel]').forEach(panel => {
      panel.hidden = panel.dataset.batchPanel !== tabName;
    });
  }

  document.querySelectorAll('[data-batch-tab]').forEach(btn => {
    btn.addEventListener('click', () => switchTab(btn.dataset.batchTab));
  });

  // 3. Custom Templates (localStorage per admin)
  const templateForm = document.getElementById('template-hub-form');
  const templateSelect = document.getElementById('permission-template');
  const customList = document.getElementById('custom-template-list');
  const customNameInput = document.getElementById('custom-template-name');

  function loadCustomTemplates() {
    try {
      const parsed = JSON.parse(localStorage.getItem(accountKey) || '[]');
      return Array.isArray(parsed) ? parsed.slice(0, 12) : [];
    } catch (_) {
      return [];
    }
  }

  function saveCustomTemplates(items) {
    try {
      localStorage.setItem(accountKey, JSON.stringify(items.slice(0, 12)));
    } catch (_) {}
  }

  function renderCustomTemplates() {
    if (!customList) return;
    const items = loadCustomTemplates();
    if (!items.length) {
      customList.innerHTML = '<span class="hint">暂无自定义模板：先选好下方的模板类型和邮箱，输入名称即可保存以便一键复用。</span>';
      return;
    }
    customList.replaceChildren();
    items.forEach((tpl, idx) => {
      const wrap = document.createElement('span');
      wrap.className = 'status-chip';
      const applyBtn = document.createElement('button');
      applyBtn.type = 'button';
      applyBtn.className = 'custom-tpl-apply';
      applyBtn.textContent = `套用「${tpl.name}」`;
      applyBtn.addEventListener('click', () => {
        if (templateSelect && tpl.template) templateSelect.value = tpl.template;
        const wanted = new Set((tpl.email_ids || []).map(String));
        templateForm?.querySelectorAll('input[name="email_ids"]').forEach(cb => {
          cb.checked = wanted.has(cb.value);
        });
        document.querySelectorAll('.batch-mail-check').forEach(cb => {
          cb.checked = wanted.has(cb.value);
        });
        if (typeof showToast === 'function') showToast(`已套用模板「${tpl.name}」`, 'success');
      });
      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'custom-tpl-del';
      delBtn.setAttribute('aria-label', `删除模板 ${tpl.name}`);
      delBtn.textContent = '×';
      delBtn.addEventListener('click', () => {
        const next = loadCustomTemplates().filter((_, i) => i !== idx);
        saveCustomTemplates(next);
        renderCustomTemplates();
      });
      wrap.append(applyBtn, delBtn);
      customList.append(wrap);
    });
  }

  document.getElementById('save-custom-template')?.addEventListener('click', () => {
    const name = (customNameInput?.value || '').trim();
    if (!name) {
      if (typeof showToast === 'function') showToast('请先输入自定义模板名称', 'danger');
      return;
    }
    const emailIds = [...(templateForm?.querySelectorAll('input[name="email_ids"]:checked') || [])].map(c => Number(c.value));
    const items = loadCustomTemplates().filter(item => item.name !== name);
    items.unshift({ name, template: templateSelect?.value || 'mail_meeting', email_ids: emailIds });
    saveCustomTemplates(items);
    if (customNameInput) customNameInput.value = '';
    renderCustomTemplates();
    if (typeof showToast === 'function') showToast(`已保存模板「${name}」`, 'success');
  });

  renderCustomTemplates();
  if (new URLSearchParams(location.search).get('batch_saved') === '1') {
    try { sessionStorage.setItem('member-batch-saved', '1'); } catch {}
  }

  // Shared JSON fetch helper
  async function postJson(url, body) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    controllers.add(controller);
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      const data = await resp.json().catch(() => null);
      if (resp.redirected || resp.status === 401) throw new Error('登录已过期，请重新登录。');
      if (!resp.ok || !data) throw new Error(data?.error || data?.message || '操作失败，请刷新核对权限后再试。');
      return data;
    } finally {
      clearTimeout(timer);
      controllers.delete(controller);
    }
  }

  // 4. Bulk Mail Panel
  const mailPanel = document.getElementById('batch-mail-panel');
  const mailResult = document.getElementById('batch-mail-result');
  const mailPlanBox = document.getElementById('batch-mail-plan');
  const mailRowsEl = document.getElementById('batch-mail-rows');
  const mailSummaryEl = document.getElementById('batch-mail-summary');
  const mailConfirmBtn = document.getElementById('batch-mail-confirm');
  let mailDraft = null;
  let mailSaving = false;
  let mailRevision = 0;
  function clearMailPlan() {
    mailRevision += 1;
    mailDraft = null;
    mailPlanBox.hidden = true;
  }
  document.getElementById('batch-member-pool').addEventListener('change', clearMailPlan);
  document.getElementById('batch-select-visible').addEventListener('click', clearMailPlan);
  document.getElementById('batch-clear-all').addEventListener('click', clearMailPlan);
  mailPanel.addEventListener('change', clearMailPlan);

  document.getElementById('batch-mail-all')?.addEventListener('click', () => {
    clearMailPlan();
    document.querySelectorAll('.batch-mail-check').forEach(c => { c.checked = true; });
  });
  document.getElementById('batch-mail-clear')?.addEventListener('click', () => {
    clearMailPlan();
    document.querySelectorAll('.batch-mail-check').forEach(c => { c.checked = false; });
  });

  document.querySelectorAll('[data-batch-mail-op]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const userIds = selectedUserIds();
      if (mailSaving) return;
      const emailIds = [...document.querySelectorAll('.batch-mail-check:checked')].map(c => Number(c.value));
      const operation = btn.dataset.batchMailOp;
      if (!userIds.length || !emailIds.length) {
        mailResult.textContent = '请先在上方勾选成员，并选择至少一个邮箱。';
        return;
      }
      clearMailPlan();
      const revision = mailRevision;
      mailResult.textContent = '正在生成邮箱授权预览…';
      try {
        const data = await postJson(mailPanel.dataset.endpoint, {
          user_ids: userIds, email_ids: emailIds, operation, preview: true,
        });
        if (revision !== mailRevision) return;
        const label = operation === 'grant' ? '授予' : '取消';
        mailRowsEl.replaceChildren();
        (data.results || []).forEach(row => {
          const li = document.createElement('li');
          li.textContent = `${row.username}：${row.changed.length ? label + ' ' + row.changed.join('、') : '权限无需变化'}`;
          mailRowsEl.append(li);
        });
        (data.failures || []).forEach(f => {
          const li = document.createElement('li');
          li.textContent = `无法处理 #${f.id}：${f.reason}`;
          mailRowsEl.append(li);
        });
        mailSummaryEl.textContent = `${label} ${data.changed_count} 项，保持 ${data.unchanged_count} 项，无法处理 ${(data.failures || []).length} 项。`;
        mailDraft = data.preview_token ? { user_ids: userIds, email_ids: emailIds, operation, preview_token: data.preview_token } : null;
        mailConfirmBtn.hidden = !mailDraft;
        mailPlanBox.hidden = false;
        mailResult.textContent = '';
      } catch (err) {
        mailResult.textContent = err.name === 'AbortError' ? '请求超时，请重试。' : err.message;
      }
    });
  });

  mailConfirmBtn?.addEventListener('click', async () => {
    if (mailSaving || !mailDraft) return;
    const payload = mailDraft;
    clearMailPlan();
    mailSaving = true;
    mailResult.textContent = '正在保存邮箱权限…';
    try {
      const data = await postJson(mailPanel.dataset.endpoint, payload);
      clearSavedSelection();
      const rows = data.results || [];
      mailRowsEl.replaceChildren();
      for (const row of rows) {
        const item = document.createElement('li');
        item.textContent = `${row.username}：${row.changed.length ? '已保存 ' + row.changed.join('、') : '权限不变'}`;
        mailRowsEl.append(item);
      }
      for (const failure of data.failures || []) {
        const item = document.createElement('li');
        item.textContent = `无法处理 #${failure.id}：${failure.reason}`;
        mailRowsEl.append(item);
      }
      mailSummaryEl.textContent = data.message || '邮箱权限已保存。';
      mailConfirmBtn.hidden = true;
      mailPlanBox.hidden = false;
      mailResult.textContent = '';
    } catch (err) {
      mailResult.textContent = err.name === 'AbortError' ? '请求超时，请刷新确认。' : err.message;
    } finally {
      mailSaving = false;
    }
  });

  // 5. Bulk Meeting Access Panel
  const meetingPanel = document.getElementById('batch-meeting-panel');
  const meetingResult = document.getElementById('batch-meeting-result');
  const meetingPlan = document.getElementById('batch-meeting-plan');
  const meetingRows = document.getElementById('batch-meeting-rows');
  const meetingConfirm = document.getElementById('batch-meeting-confirm');
  let meetingDraft = null;
  let meetingBusy = false;
  let meetingRevision = 0;

  function clearMeetingPlan() {
    meetingRevision += 1;
    meetingDraft = null;
    meetingPlan.hidden = true;
  }

  document.getElementById('batch-member-pool').addEventListener('change', clearMeetingPlan);
  document.getElementById('batch-select-visible').addEventListener('click', clearMeetingPlan);
  document.getElementById('batch-clear-all').addEventListener('click', clearMeetingPlan);
  document.getElementById('batch-meeting-cancel').addEventListener('click', clearMeetingPlan);

  function renderMeetingRows(rows) {
    meetingRows.replaceChildren();
    for (const row of rows) {
      const item = document.createElement('li');
      const booking = row.before.booking === row.after.booking ? '预约权限不变'
        : row.after.booking ? '允许预约' : '关闭预约';
      const series = row.before.series && !row.after.series ? '、关闭周期会议权限' : '';
      item.textContent = `${row.name}（${row.account}）：${booking}${series}`;
      meetingRows.append(item);
    }
  }

  document.querySelectorAll('[data-batch-meeting-enabled]').forEach(button => {
    button.addEventListener('click', async () => {
      if (meetingBusy) return;
      clearMeetingPlan();
      const userIds = selectedUserIds();
      if (!userIds.length) {
        meetingResult.textContent = '请先在上方选择成员。';
        return;
      }
      const enabled = button.dataset.batchMeetingEnabled === '1';
      const revision = meetingRevision;
      meetingBusy = true;
      meetingResult.textContent = '正在生成会议权限预览…';
      try {
        const data = await postJson(meetingPanel.dataset.endpoint, {
          user_ids: userIds, enabled, preview: true,
        });
        if (revision !== meetingRevision) {
          meetingResult.textContent = '已更改所选成员，请重新预览。';
          return;
        }
        renderMeetingRows(data.results);
        meetingDraft = data.preview_token ? { user_ids: userIds, enabled, preview_token: data.preview_token } : null;
        meetingConfirm.hidden = !meetingDraft;
        meetingPlan.hidden = false;
        meetingResult.textContent = meetingDraft ? '确认后将保存以上变更。' : '所选成员无需修改权限。';
      } catch (error) {
        meetingResult.textContent = error.name === 'AbortError' ? '预览超时，请重新预览。' : error.message;
      } finally {
        meetingBusy = false;
      }
    });
  });

  meetingConfirm.addEventListener('click', async () => {
    if (meetingBusy || !meetingDraft) return;
    const draft = meetingDraft;
    clearMeetingPlan();
    meetingBusy = true;
    meetingResult.textContent = '正在保存会议权限…';
    try {
      const data = await postJson(meetingPanel.dataset.endpoint, draft);
      clearSavedSelection();
      for (const id of data.updated) {
        const badge = document.querySelector(`[data-member-booking-badge="${id}"]`);
        if (!badge) continue;
        badge.textContent = data.enabled ? '会议：允许' : '会议：关闭';
        badge.className = `perm-badge ${data.enabled ? 'is-on' : 'is-off'}`;
      }
      renderMeetingRows(data.results);
      meetingConfirm.hidden = true;
      meetingPlan.hidden = false;
      meetingResult.textContent = `成功 ${data.updated.length} 人，权限不变 ${data.results.length - data.updated.length} 人。`;
    } catch (error) {
      meetingResult.textContent = error.name === 'AbortError' ? '保存结果未确认，请刷新核对。' : error.message;
    } finally {
      meetingBusy = false;
    }
  });

  // 6. Bulk Account Maintenance Panel
  const accPanel = document.getElementById('batch-account-panel');
  const accOp = document.getElementById('batch-account-op');
  const accNoteWrap = document.getElementById('batch-account-note-wrap');
  const accNote = document.getElementById('batch-account-note');
  const accResult = document.getElementById('batch-account-result');
  const accPlanBox = document.getElementById('batch-account-plan');
  const accRows = document.getElementById('batch-account-rows');
  const accConfirm = document.getElementById('batch-account-confirm');
  let accDraft = null;

  function clearAccountPlan() {
    accDraft = null;
    accPlanBox.hidden = true;
  }
  document.getElementById('batch-member-pool').addEventListener('change', clearAccountPlan);
  document.getElementById('batch-select-visible').addEventListener('click', clearAccountPlan);
  document.getElementById('batch-clear-all').addEventListener('click', clearAccountPlan);

  accOp?.addEventListener('change', () => {
    if (accNoteWrap) accNoteWrap.hidden = accOp.value !== 'note';
    if (accPlanBox) accPlanBox.hidden = true;
    accDraft = null;
  });

  document.getElementById('batch-account-preview')?.addEventListener('click', async () => {
    const userIds = selectedUserIds();
    if (!userIds.length) {
      accResult.textContent = '请先在上方选择成员。';
      return;
    }
    const operation = accOp?.value || 'disable';
    const note = operation === 'note' ? (accNote?.value || '') : '';
    accPlanBox.hidden = true;
    accDraft = null;
    accResult.textContent = '正在生成账号维护预览…';
    try {
      const data = await postJson(accPanel.dataset.endpoint, {
        user_ids: userIds, operation, note, preview: true,
      });
      accRows.replaceChildren();
      const summary = document.createElement('p');
      summary.textContent = `待修改 ${data.changed_count ?? 0} 项，无法处理 ${(data.failures || []).length} 项。`;
      accRows.append(summary);
      const ul = document.createElement('ul');
      (data.results || []).forEach(item => {
        const li = document.createElement('li');
        const label = item.name || item.account || item.id;
        let desc = '无需变化';
        if (item.changed) {
          desc = operation === 'note' ? `说明改为：${item.after || '（空）'}` : (item.after ? '改为正常启用' : '改为停用');
        }
        li.textContent = `${label}（${item.account || item.id}）：${desc}`;
        ul.append(li);
      });
      (data.failures || []).forEach(item => {
        const li = document.createElement('li');
        li.textContent = `无法修改 #${item.id}：${item.reason}`;
        ul.append(li);
      });
      if (ul.childElementCount) accRows.append(ul);
      accDraft = (data.preview_token && data.changed_count > 0)
        ? { user_ids: userIds, operation, note, preview: false, preview_token: data.preview_token }
        : null;
      accConfirm.hidden = !accDraft;
      accPlanBox.hidden = false;
      accResult.textContent = '';
    } catch (err) {
      accResult.textContent = err.name === 'AbortError' ? '请求超时，请重试。' : err.message;
    }
  });

  accConfirm?.addEventListener('click', async () => {
    if (!accDraft) return;
    const payload = accDraft;
    accDraft = null;
    accPlanBox.hidden = true;
    accResult.textContent = '正在保存账号变更…';
    try {
      const data = await postJson(accPanel.dataset.endpoint, payload);
      clearSavedSelection();
      if (payload.operation === 'enable' || payload.operation === 'disable') {
        const isActive = payload.operation === 'enable';
        (data.results || []).forEach(item => {
          const badge = document.querySelector(`[data-member-active-badge="${item.id}"]`);
          if (badge) {
            badge.textContent = isActive ? '正常' : '已停用';
            badge.className = `perm-badge ${isActive ? 'is-on' : 'is-off'}`;
          }
        });
      }
      accResult.textContent = data.message || `已更新 ${data.changed_count ?? payload.user_ids.length} 项设置。`;
    } catch (err) {
      accResult.textContent = err.name === 'AbortError' ? '请求超时，请刷新确认。' : err.message;
    }
  });
})();
