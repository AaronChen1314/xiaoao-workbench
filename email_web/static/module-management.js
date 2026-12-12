(() => {
  const form = document.getElementById('module-permissions');
  if (!form) return;
  const users = () => [...form.querySelectorAll('input[name="user_ids"]')];
  const selected = name => [...form.querySelectorAll(`input[name="${name}"]:checked`)].map(el => Number(el.value));
  const selectedEmails = () => form.dataset.mailboxId ? [Number(form.dataset.mailboxId)] : selected('email_ids');
  const result = document.getElementById('module-result');
  const previewBox = document.getElementById('mail-plan');
  const confirmPlan = document.getElementById('confirm-mail-plan');
  const retryPlan = document.getElementById('retry-mail-plan');
  const failedRows = document.getElementById('mail-failed-rows');
  let draft = null;
  let retry = null;
  function resetPreview() {
    draft = null;
    if (previewBox) previewBox.hidden = true;
  }
  function showFailures(data, operation) {
    if (!retryPlan) return;
    retry = data.retry_token ? {operation, retry_token:data.retry_token} : null;
    retryPlan.hidden = !retry;
    const failures = data.failures || [];
    const rows = failures.map(failure => {
      const row = document.createElement('li');
      row.textContent = (failure.type === 'user' ? '成员 ' : '邮箱 ') + failure.id + '　' + failure.reason;
      return row;
    });
    failedRows.replaceChildren(...rows);
    failedRows.hidden = !rows.length;
  }
  const count = () => { const el=document.getElementById('module-selected');if(el)el.textContent=`已选 ${selected('user_ids').length} 人`; };
  form.addEventListener('change', () => {count();resetPreview();});
  for (const [id, checked] of [['module-select-page',true],['module-clear-page',false]]) {
    document.getElementById(id)?.addEventListener('click', () => {users().forEach(el => {el.checked=checked;});count();resetPreview();});
  }
  let busy = false;
  const pageControllers = new Set();
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') window.addEventListener('pagehide', () => { for (const c of pageControllers) c.abort(); pageControllers.clear(); });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (busy) return;
    const operation = event.submitter?.value;
    if (!['grant','revoke'].includes(operation)) return;
    const ids = selected('user_ids'), emails = selectedEmails();
    const meeting = form.dataset.module === 'meetings';
    if (!ids.length || (!meeting && !emails.length)) {result.textContent=meeting?'请先选择成员。':'请先选择成员和邮箱。';return;}
    if (meeting && !previewBox && operation === 'revoke' && !window.confirm('关闭所选 ' + ids.length + ' 名成员的预约权限？')) return;
    resetPreview();
    showFailures({}, operation);
    const body = meeting ? {user_ids:ids, enabled:operation==='grant'} : {user_ids:ids, email_ids:emails, operation};
    return send(body, Boolean(previewBox));
  });
  confirmPlan?.addEventListener('click', () => {
    if (!draft || busy) return;
    const body = draft;
    resetPreview();
    return send(body, false);
  });
  retryPlan?.addEventListener('click', () => {
    if (!retry || busy) return;
    resetPreview();
    return send(retry, true);
  });
  async function send(body, preview) {
    if (busy) return;
    const meeting = form.dataset.module === 'meetings';
    busy = true;
    const buttons=[...form.querySelectorAll('button')];buttons.forEach(el => {el.disabled=true;});
    result.textContent=preview?'正在读取授权预览…':'正在保存…';
    const controller=new AbortController(), timer=setTimeout(() => controller.abort(),20000);
    pageControllers.add(controller);
    try {
      const response = await fetch(form.dataset.endpoint, {
        method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content},
        body:JSON.stringify(preview ? {...body, preview:true} : body), signal:controller.signal
      });
      const data=await response.json().catch(() => null);
      if (response.redirected || response.status === 401) throw new Error('登录已过期，请重新登录后核对权限。');
      if (response.status === 429) throw new Error('操作过于频繁，请稍后重试。');
      if (!response.ok) throw new Error(data?.error || data?.message ||
        (response.status === 403 ? '当前账号无权管理所选成员或资源。' : '操作未获确认，请刷新核对权限后再试。'));
      if (preview) {
        if (!Array.isArray(data?.results) || (!meeting && data.status !== 'preview')) {
          throw new Error('未收到有效的授权预览。');
        }
        if (!body.retry_token && (JSON.stringify(body.user_ids) !== JSON.stringify(selected('user_ids')) ||
            (!meeting && JSON.stringify(body.email_ids) !== JSON.stringify(selectedEmails())))) {
          result.textContent='选择已变化，请重新预览。';
          return;
        }
        const list = document.getElementById('mail-plan-rows');
        const summary = document.getElementById('mail-plan-summary');
        const label = body.operation === 'grant' ? '增加' : '移除';
        list.replaceChildren();
        const addLine = value => {
          const li = document.createElement('li');
          li.textContent = value;
          list.append(li);
        };
        if (meeting) {
          const changed = data.results.filter(row => row.changed).length;
          for (const row of data.results) {
            const booking = row.before.booking === row.after.booking ? '预约权限不变'
              : row.after.booking ? '允许预约' : '撤销预约';
            const series = row.before.series && !row.after.series ? '、撤销周期会议权限' : '';
            addLine(row.name + '（' + row.account + '）　' + booking + series);
          }
          summary.textContent = '变更 ' + changed + ' 人，保持 ' + (data.results.length - changed) + ' 人。';
        } else {
          data.results.forEach(row => addLine(row.username + '　' +
            (row.changed.length ? label + '：' + row.changed.join('、') : '权限无需变化')));
          data.failures.forEach(row => addLine((row.type === 'user' ? '成员 ' : '邮箱 ') + row.id + '　' + row.reason));
          summary.textContent =
            label + ' ' + data.changed_count + ' 项，保持 ' + data.unchanged_count + ' 项，无法处理 ' + data.failures.length + ' 项。';
        }
        draft = data.preview_token ? {...body, preview_token:data.preview_token} : null;
        confirmPlan.hidden = !draft;
        showFailures(draft ? {} : data, body.operation);
        previewBox.hidden = false;
        document.getElementById('mail-plan-title').focus();
        result.textContent='';
        return;
      }
      if (!data || (meeting && !Array.isArray(data.updated)) || (!meeting && !['success','partial'].includes(data.status))) throw new Error('保存结果无法核实，请刷新核对权限后再试。');
      if (meeting) {
        for(const id of data.updated) {
          const row=form.querySelector(`[data-user-row="${id}"]`),cell=row?.querySelector('[data-booking-state]');
          if(cell && cell.textContent !== '管理员默认允许') cell.textContent=data.enabled?'允许':'未允许';
        }
        result.textContent=`已为 ${data.updated.length} 人${body.enabled?'允许':'关闭'}预约会议。管理员仍可预约。`;
      } else {
        if (form.dataset.mailboxId) {
          for (const {user_id: id} of data.results || []) {
            const cell = form.querySelector(`[data-user-row="${id}"]`)?.querySelector('[data-mail-access]');
            if (cell && cell.textContent.trim() !== '邮箱归属人') {
              cell.textContent = body.operation === 'grant' ? '已授权' : '未授权';
            }
          }
        }
        result.textContent=(data.message || '邮箱权限已保存。')+
          (form.dataset.mailboxId ? '' : ' 重新筛选可查看更新后的邮箱名单。');
        showFailures(data, body.operation);
        if (data.failure_count) result.textContent+=' 部分项目未保存，请核对成员和邮箱是否仍在管理范围内。';
      }
    } catch (error) {result.textContent=error.name==='AbortError'?'等待超时，保存结果尚未确认；请刷新核对后再试。':error.message;}
    finally {clearTimeout(timer);pageControllers.delete(controller);busy=false;buttons.forEach(el => {el.disabled=false;});}
  }
})();
