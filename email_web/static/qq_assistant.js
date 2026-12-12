(() => {
  'use strict';
  const root = document.getElementById('qq-assistant-admin');
  if (!root) return;
  const status = document.getElementById('qq-admin-status');
  const bindingForm = document.getElementById('qq-binding-form');
  const contactForm = document.getElementById('qq-contact-form');
  let contacts = new Map();
  let refreshing = false;
  let pageClosing = false;
  const pageControllers = new Set();
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') window.addEventListener('pagehide', () => { pageClosing = true; for (const c of pageControllers) c.abort(); pageControllers.clear(); });
  const statusLabels = {active:'已授权', pending:'等待处理', revoked:'已撤销', sent:'发送成功', retry:'等待重试', failed:'发送失败', sending:'发送中', delivery_unknown:'结果待核实', superseded:'已作废', cancelled:'已取消', fallback:'已转邮件', email_fallback:'已转邮件'};
  const eventLabels = {booking_confirmed:'预约成功', booking_changed:'会议变更', booking_cancelled:'会议取消', meeting_reminder:'会前提醒'};

  function notify(message, kind='') {
    status.textContent = message;
    status.dataset.kind = kind;
  }
  function textCell(row, value) {
    const cell = document.createElement('td');
    cell.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
    row.appendChild(cell);
    return cell;
  }
  function button(label, handler, danger=false) {
    const result = document.createElement('button');
    result.type = 'button';
    result.className = 'btn btn-xs' + (danger ? ' btn-danger' : '');
    result.textContent = label;
    result.addEventListener('click', handler);
    return result;
  }
  function emptyRow(target, columns, message) {
    target.replaceChildren();
    const row = document.createElement('tr');
    const cell = textCell(row, message); cell.colSpan = columns;
    target.appendChild(row);
  }
  function dateLabel(raw) {
    if (!raw) return '—';
    // The website stores naive UTC; do not let the browser interpret it as local.
    const value = /(?:Z|[+-]\d\d:\d\d)$/.test(raw) ? raw : raw + 'Z';
    const parsed = new Date(value);
    if (!Number.isFinite(parsed.getTime())) return raw;
    return new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(parsed);
  }
  async function api(path, body) {
    if (pageClosing) throw new Error('页面已关闭');
    const controller = new AbortController();
    pageControllers.add(controller);
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
    const options = body === undefined ? {headers:{'Accept':'application/json'}} : {
      method:'POST', headers:{'Content-Type':'application/json', 'X-CSRFToken':document.querySelector('meta[name="csrf-token"]')?.content || ''}, body:JSON.stringify(body)
    };
    const response = await fetch(path, {...options, signal:controller.signal});
    let value;
    try { value = await response.json(); } catch { throw new Error('服务器未返回可读数据，请重新登录或稍后重试。'); }
    if (!response.ok) throw new Error(value.message || value.error || '操作失败，请稍后重试。');
    return value;
    } catch(error) {
      if (error.name === 'AbortError') throw new Error(body === undefined ? '读取超时，请稍后刷新。' : '提交响应超时，请先刷新核对保存结果，再决定是否重试。');
      throw error;
    } finally { clearTimeout(timer); pageControllers.delete(controller); }
  }
  function formPayload(form) {
    return Object.fromEntries(new FormData(form).entries());
  }
  async function submitOnce(form, operation) {
    if (form.dataset.busy) return;
    form.dataset.busy = 'true';
    const buttons = [...form.querySelectorAll('button')];
    buttons.forEach(item => { item.disabled = true; });
    try { await operation(); }
    finally { delete form.dataset.busy; buttons.forEach(item => { item.disabled = false; }); }
  }
  function syncMessage(value) {
    return value.contact_sync === 'kept_inactive' ? '绑定已保存；原联系人仍为停用状态，如需接收通知请在通讯录启用。' :
      value.contact_sync ? '绑定和通讯录已一起保存。' : '绑定已保存。';
  }
  function renderBindings(rows) {
    const target = document.getElementById('qq-binding-rows');
    emptyRow(target, 6, '暂无 QQ 绑定。');
    if (!Array.isArray(rows) || rows.length === 0) return;
    target.replaceChildren();
    for (const item of rows) {
      const row = document.createElement('tr');
      textCell(row, item.username || item.user_id);
      textCell(row, item.account_id);
      textCell(row, item.qq_openid);
      textCell(row, item.status === 'pending' ? '等待审核' : statusLabels[item.status] || item.status);
      textCell(row, dateLabel(item.last_seen_at));
      const actions = textCell(row, ''); actions.replaceChildren(); actions.className='qq-row-actions';
      if (item.status !== 'active') actions.appendChild(button('批准并同步通讯录', event => saveBinding(item, event.currentTarget)));
      if (item.status !== 'revoked') actions.appendChild(button('撤销授权', () => revokeBinding(item), true));
      target.appendChild(row);
    }
  }
  function editContact(item) {
    const values = {id:item.id, name:item.name, email:item.email, account_id:item.account_id || 'default', qq_openid:item.qq_openid, tmeet_openid:item.tmeet_openid, user_id:item.user_id, scope_admin_id:item.scope_admin_id, is_active:String(item.is_active !== false)};
    for (const [key, value] of Object.entries(values)) if (contactForm.elements.namedItem(key)) contactForm.elements.namedItem(key).value = value ?? '';
    document.getElementById('qq-contact-submit').textContent='保存联系人';
    document.getElementById('qq-contact-reset').hidden=false;
    contactForm.elements.namedItem('name').focus();
    contactForm.scrollIntoView({block:'center',behavior:'smooth'});
  }
  function resetContact() {
    contactForm.reset(); contactForm.elements.namedItem('id').value='';
    document.getElementById('qq-contact-submit').textContent='添加联系人';
    document.getElementById('qq-contact-reset').hidden=true;
  }
  function renderContacts(rows) {
    const target = document.getElementById('qq-contact-rows');
    contacts = new Map();
    emptyRow(target, 6, '暂无通讯录联系人。');
    if (!Array.isArray(rows) || rows.length === 0) return;
    target.replaceChildren();
    for (const item of rows) {
      contacts.set(String(item.id), item);
      const row = document.createElement('tr');
      textCell(row, item.name); textCell(row, item.email); textCell(row, item.qq_openid ? `${item.account_id || 'default'} / ${item.qq_openid}` : '—');
      textCell(row, `${item.user_id ? '网站用户 ' + item.user_id : '外部联系人'}${item.scope_admin_id ? ' / 团队 ' + item.scope_admin_id : ''}`);
      textCell(row, item.is_active ? '可用' : '已停用');
      const actions=textCell(row, ''); actions.replaceChildren(); actions.className='qq-row-actions';
      actions.appendChild(button('编辑', () => editContact(item)));
      if (item.is_active) actions.appendChild(button('停用', () => disableContact(item), true));
      target.appendChild(row);
    }
  }
  function renderNotifications(rows) {
    const target=document.getElementById('qq-notification-rows');
    emptyRow(target, 7, '暂无通知发送记录。');
    if (!Array.isArray(rows) || rows.length === 0) return;
    target.replaceChildren();
    for (const item of rows) {
      const row=document.createElement('tr');
      textCell(row, `${item.title || '会议 ' + item.booking_id} / v${item.revision}`);
      textCell(row, item.label || item.target || '—');
      textCell(row, eventLabels[item.event] || item.event);
      textCell(row, statusLabels[item.status] || item.status);
      textCell(row, dateLabel(item.scheduled_at));
      textCell(row, `${item.attempts ?? 0} 次${item.error_code ? ' / ' + item.error_code : ''}`);
      textCell(row, item.fallback_queued_at ? '已排队：' + dateLabel(item.fallback_queued_at) : '—');
      target.appendChild(row);
    }
  }
  async function refresh(quiet=false) {
    if (refreshing) return;
    refreshing=true; document.getElementById('qq-refresh').disabled=true;
    try {
    if (!quiet) notify('正在读取 QQ 授权、通讯录和通知记录…');
    const results = await Promise.allSettled([
      api('/admin/qq-assistant/bindings'), api('/admin/qq-assistant/contacts'), api('/admin/qq-assistant/notifications'), api('/admin/qq-assistant/health')
    ]);
    const renderers = [value => renderBindings(value.bindings), value => renderContacts(value.contacts), value => renderNotifications(value.deliveries)];
    const tables = [['qq-binding-rows',6],['qq-contact-rows',6],['qq-notification-rows',7]];
    const errors=[];
    results.forEach((result, index) => {
      if (index === 3) return;
      if (result.status === 'fulfilled') renderers[index](result.value);
      else {
        errors.push(result.reason.message);
        emptyRow(document.getElementById(tables[index][0]), tables[index][1], '暂时无法读取，请刷新重试。');
      }
    });
    const bindings = results[0].value?.bindings || [];
    const deliveries = results[2].value?.deliveries || [];
    const pending = results[0].status === 'fulfilled' ? bindings.filter(item => item.status === 'pending').length : '未知';
    const attention = results[2].status === 'fulfilled' ? deliveries.filter(item => ['failed','delivery_unknown','fallback','email_fallback'].includes(item.status)).length : '未知';
    document.getElementById('qq-admin-summary').textContent = `待审核 ${pending} 人；最近 200 条通知中需关注 ${attention} 条。`;
    const health = results[3].value?.worker?.state;
    document.getElementById('qq-worker-status').textContent = ({healthy:'后台任务正常，卡住的业务通道会自动触发进程恢复。',recovering:'后台任务进度异常或正在恢复，请稍后刷新；持续异常时联系维护人员。',unconfigured:'后台进度监测尚未配置。'})[health] || '暂时无法读取后台任务状态。';
    if (errors.length) notify([...new Set(errors)].join(' '), 'error');
    else if (!quiet) notify('记录已刷新。', 'success');
    } finally { refreshing=false; document.getElementById('qq-refresh').disabled=false; }
  }
  async function saveBinding(item, trigger) {
    if (trigger.disabled) return;
    trigger.disabled=true;
    try { const value=await api('/admin/qq-assistant/bindings', {user_id:item.user_id, account_id:item.account_id, qq_openid:item.qq_openid, status:'active', sync_contact:true}); notify(syncMessage(value), 'success'); await refresh(true); }
    catch(error) { notify(error.message, 'error'); }
    finally { trigger.disabled=false; }
  }
  async function revokeBinding(item) {
    if (!window.confirm(`确定撤销 ${item.username || '该用户'} 的 QQ 授权？`)) return;
    try { await api(`/admin/qq-assistant/bindings/${item.id}/revoke`, {}); notify('QQ 授权已撤销。', 'success'); await refresh(true); }
    catch(error) { notify(error.message, 'error'); }
  }
  async function disableContact(item) {
    if (!window.confirm(`确定停用联系人“${item.name}”？`)) return;
    try { await api(`/admin/qq-assistant/contacts/${item.id}`, {...item,is_active:false}); notify('联系人已停用。', 'success'); await refresh(true); }
    catch(error) { notify(error.message, 'error'); }
  }
  bindingForm.addEventListener('submit', async event => {
    event.preventDefault(); const payload=formPayload(bindingForm);
    payload.sync_contact = bindingForm.elements.namedItem('sync_contact')?.checked === true;
    await submitOnce(bindingForm, async () => {
    try { const value=await api('/admin/qq-assistant/bindings', payload); notify(syncMessage(value), 'success'); await refresh(true); }
    catch(error) { notify(error.message, 'error'); }
    });
  });
  contactForm.addEventListener('submit', async event => {
    event.preventDefault(); const payload=formPayload(contactForm); const id=payload.id; delete payload.id;
    payload.is_active=payload.is_active === 'true';
    await submitOnce(contactForm, async () => {
    try { await api(id ? `/admin/qq-assistant/contacts/${encodeURIComponent(id)}` : '/admin/qq-assistant/contacts', payload); notify('通讯录已保存。', 'success'); resetContact(); await refresh(true); }
    catch(error) { notify(error.message, 'error'); }
    });
  });
  document.getElementById('qq-contact-reset').addEventListener('click', resetContact);
  document.getElementById('qq-binding-account').addEventListener('input', event => {
    bindingForm.elements.namedItem('account_id').value = event.currentTarget.value;
  });
  document.getElementById('qq-refresh').addEventListener('click', () => refresh());
  refresh();
})();
