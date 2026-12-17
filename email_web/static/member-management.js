(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const filters=$('member-filters');
  if(filters){
    const names=['team','role','status','perm','sort'];
    const controls=names.map(name=>filters.elements.namedItem(name)).filter(Boolean);
    for (const control of controls) {
      control.addEventListener('change', () => filters.requestSubmit());
    }
    const qInput = filters.elements.namedItem('q');
    const chipRow = document.createElement('div');
    chipRow.className = 'active-filter-chips';
    chipRow.setAttribute('aria-label', '已生效筛选');
    filters.after(chipRow);
    const renderFilterChips = () => {
      chipRow.replaceChildren();
      const chips = [];
      if (qInput?.value?.trim()) {
        chips.push({ label: `关键词：${qInput.value.trim()}`, clear: () => { qInput.value = ''; } });
      }
      const labelMap = { team: '团队', role: '身份', status: '状态', perm: '权限', sort: '排序' };
      const defaults = { team: '', role: 'user', status: 'all', perm: 'all', sort: 'name' };
      for (const control of controls) {
        const def = defaults[control.name] ?? '';
        if (control.value && control.value !== def) {
          const optText = control.selectedOptions?.[0]?.textContent?.trim() || control.value;
          chips.push({ label: `${labelMap[control.name]}：${optText}`, clear: () => { control.value = def; } });
        }
      }
      chipRow.hidden = !chips.length;
      for (const c of chips) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'active-filter-chip';
        btn.textContent = `${c.label} ×`;
        btn.title = '点击清除此筛选';
        btn.addEventListener('click', () => { c.clear(); filters.requestSubmit(); });
        chipRow.append(btn);
      }
    };
    renderFilterChips();
  }
  const segTabs = [...document.querySelectorAll('[data-member-tab]')];
  const segPanels = [...document.querySelectorAll('[data-member-panel]')];
  if (segTabs.length && segPanels.length) {
    const activateTab = (name, updateHash = false) => {
      const target = segPanels.some(p => p.dataset.memberPanel === name) ? name : 'directory';
      segTabs.forEach(btn => {
        const active = btn.dataset.memberTab === target;
        btn.setAttribute('aria-selected', String(active));
        btn.classList.toggle('is-active', active);
        if (active) btn.setAttribute('aria-current', 'page');
        else btn.removeAttribute('aria-current');
      });
      segPanels.forEach(panel => {
        panel.hidden = panel.dataset.memberPanel !== target;
      });
      if (updateHash && typeof history !== 'undefined' && history.replaceState) {
        history.replaceState(history.state, '', '#' + target);
      }
    };
    segTabs.forEach(btn => {
      btn.addEventListener('click', () => activateTab(btn.dataset.memberTab, true));
    });
    const resolveHash = () => {
      const h = (location.hash || '').replace(/^#/, '');
      if (h === 'invites' || h === 'team-invite-card' || h === 'team-join-requests-card' || h === 'team-settings') {
        return 'invites';
      }
      return 'directory';
    };
    activateTab(resolveHash(), false);
    window.addEventListener('hashchange', () => activateTab(resolveHash(), false));
  }
  const form = $('member-batch-form');
  if (!form || !$('member-operation')) return;
  const dialog=$('member-preview'),output=$('member-preview-output'),status=$('member-preview-status'),feedback=$('member-batch-result');
  let busy=false,pending=null;
  const pageControllers=new Set();
  if(typeof window!=='undefined'&&typeof window.addEventListener==='function')window.addEventListener('pagehide',()=>{for(const c of pageControllers)c.abort();pageControllers.clear();});
  const boxes=()=>[...form.querySelectorAll('[name=member_ids]')];
  const payload=()=>({user_ids:boxes().filter(el=>el.checked).map(el=>el.value),operation:$('member-operation').value,note:$('member-note').value});
  const fingerprint=()=>JSON.stringify(payload());
  const links = ['member-selected-mail', 'member-selected-meetings']
    .map($).filter(Boolean).map(link => [link, link.href]);
  const floatingBatch = $('member-floating-batch');
  const selection = () => {
    const ids = payload().user_ids;
    const countEl = $('member-selected');
    if (countEl) countEl.textContent = `已选 ${ids.length} 人`;
    if (floatingBatch) {
      floatingBatch.hidden = !ids.length;
      floatingBatch.classList.toggle('is-visible', ids.length > 0);
    }
    for (const [link, destination] of links) {
      const url = new URL(destination);
      ids.forEach(id => url.searchParams.append('user_ids', id));
      if (ids.length) url.searchParams.set('members_anchor', ids[0]);
      link.href = url.href;
      link.hidden = !ids.length;
    }
  };
  selection();
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('pageshow', () => {
      try {
        if (sessionStorage.getItem('member-batch-saved') === '1') {
          sessionStorage.removeItem('member-batch-saved');
          boxes().forEach(box => { box.checked = false; });
        }
      } catch {}
      selection();
    });
  }
  const invalidate=()=>{pending=null;$('member-confirm').disabled=true;selection();if(dialog.open)status.textContent='选择或操作已变更，请返回重新预览。';$('member-note-wrap').hidden=$('member-operation').value!=='note';};
  form.addEventListener('change',invalidate);form.addEventListener('input',invalidate);
  $('member-select-page').onclick=()=>{boxes().forEach(el=>{el.checked=true;});invalidate();};
  $('member-clear-page').onclick=()=>{boxes().forEach(el=>{el.checked=false;});invalidate();};
  async function send(data){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);
    pageControllers.add(controller);
    try{
      const response=await fetch(form.dataset.endpoint,{method:'POST',credentials:'same-origin',signal:controller.signal,
        headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify(data)});
      if(response.redirected||response.status===401)throw Error('登录已过期，请重新登录后核对。');
      if(response.status===403)throw Error('当前账号无权管理这些成员，请核对账号和团队。');
      if(response.status===429)throw Error('操作较频繁，请稍后重新预览。');
      const value=await response.json().catch(()=>null);
      if(!response.ok||!value||!Array.isArray(value.results)||!Array.isArray(value.failures))throw Error(value?.message||'尚未取得有效结果，请刷新核对。');
      if(data.preview?value.status!=='preview':!['success','partial'].includes(value.status))throw Error('尚未取得有效结果，请刷新核对。');
      return value;
    }finally{clearTimeout(timer);pageControllers.delete(controller);}
  }
  function render(value) {
    const preview = value.status === 'preview';
    const changed = value.results.filter(row => row.changed);
    const skipped = value.results.filter(row => !row.changed);
    const resultLabel = preview ? '预计变更' : '成功';
    output.replaceChildren();
    const counts = document.createElement('p');
    counts.className = 'member-result-summary';
    counts.textContent = `${resultLabel} ${changed.length} 人 · 跳过 ${skipped.length} 人 · 失败 ${value.failures.length} 人`;
    output.append(counts);
    const format = value => typeof value === 'boolean' ? (value ? '启用' : '停用') : value || '（空）';
    const describe = row => `${row.name}（${row.account}）`;
    const groups = [
      [resultLabel, changed, row => `${describe(row)}：${format(row.before)} → ${format(row.after)}`],
      ['跳过', skipped, row => `${describe(row)}：已是目标状态`],
      ['失败', value.failures, row => `编号 ${row.id}：${row.reason}`],
    ];
    for (const [label, rows, describeRow] of groups) {
      if (!rows.length) continue;
      const heading = document.createElement('h3');
      heading.textContent = label;
      const list = document.createElement('ul');
      for (const row of rows) {
        const item = document.createElement('li');
        item.textContent = describeRow(row);
        list.append(item);
      }
      output.append(heading, list);
    }
    $('member-cancel').textContent = preview && changed.length ? '返回调整' : '关闭';
    return counts.textContent;
  }
  function lock(value){busy=value;form.querySelectorAll('button').forEach(el=>{el.disabled=value;});$('member-confirm').disabled=value||!pending;$('member-cancel').disabled=value;}
  async function openPreview(data, stamp=fingerprint()){
    if(busy)return;pending=null;
    if(!data.user_ids.length){feedback.textContent='请先选择本页普通成员。';return;}
    lock(true);feedback.textContent='正在生成预览…';
    try{
      const result=await send({...data,preview:true});
      if(stamp!==null&&stamp!==fingerprint()){feedback.textContent='选择或操作已变更，请重新预览。';return;}
      if(typeof result.preview_token!=='string')throw Error('预览无效，请重新预览。');
      render(result);status.textContent=result.failures.length?'部分目标无法管理，请核对下方说明。':'预览尚未保存。';
      pending=result.changed_count?{...data,preview:false,preview_token:result.preview_token,stamp}:null;
      feedback.textContent=result.changed_count?'请核对预览后确认保存。':'当前选择无需修改。';dialog.showModal();
    }catch(error){feedback.textContent=error.name==='AbortError'?'预览超时，尚未提交变更，请重试。':error.name==='TypeError'?'连接失败，尚未提交变更，请稍后重新预览。':error.message;}
    finally{lock(false);}
  }
  async function applyQuickAction(data, row) {
    if (busy) return;
    lock(true);
    feedback.textContent = '正在保存…';
    try {
      const preview = await send({ ...data, preview: true });
      if (!preview.changed_count) {
        feedback.textContent = '当前已是目标状态，无需修改。';
        return;
      }
      if (typeof preview.preview_token !== 'string') throw Error('保存凭证无效，请刷新重试。');
      const saved = await send({ ...data, preview: false, preview_token: preview.preview_token });
      for (const item of saved.results) {
        const target = form.querySelector(`[data-member-row="${item.id}"]`) || row;
        if (!target) continue;
        if (data.operation === 'note') {
          const cell = target.querySelector('[data-member-note]');
          if (cell) cell.textContent = item.after || '—';
          const input = target.querySelector('[data-quick-note]');
          if (input && 'value' in input) input.value = item.after || '';
        } else {
          const stateCell = target.querySelector('[data-member-state]');
          if (stateCell) stateCell.textContent = item.after ? '正常' : '已停用';
          const btn = target.querySelector('[data-member-toggle]');
          if (btn?.dataset) {
            btn.dataset.memberQuick = item.after ? 'disable' : 'enable';
            btn.textContent = item.after ? '停用账号' : '启用账号';
          }
        }
      }
      feedback.textContent = saved.message || '已保存。';
    } catch (error) {
      feedback.textContent = error.name === 'AbortError' ? '保存超时，请刷新核对。' : error.name === 'TypeError' ? '连接失败，请稍后重试。' : error.message;
    } finally {
      lock(false);
    }
  }
  form.onsubmit=event=>{event.preventDefault();return openPreview(payload());};
  form.addEventListener('keydown',event=>{
    if(event.key!=='Enter'||!event.target.matches('[data-quick-note]'))return;
    event.preventDefault();
    event.target.closest('[data-member-row]').querySelector('[data-member-quick=note]').click();
  });
  form.addEventListener('click',event=>{
    const button=event.target.closest('[data-member-quick]');
    if(!button||busy)return;
    const row=button.closest('[data-member-row]');
    const operation=button.dataset.memberQuick;
    const input=operation==='note'?row.querySelector('[data-quick-note]'):null;
    if(input&&!input.reportValidity())return;
    return applyQuickAction({user_ids:[row.dataset.memberRow],operation,note:input?.value||''}, row);
  });
  $('member-confirm').onclick=async()=>{
    if(busy||!pending)return;if(pending.stamp!==null&&pending.stamp!==fingerprint()){invalidate();return;}
    const {stamp,...data}=pending;lock(true);status.textContent='正在保存…';
    try{
      const result=await send(data);const summary=render(result);
      for(const row of result.results){
        const target=form.querySelector(`[data-member-row="${row.id}"]`);
        if(!target)continue;
        if(data.operation==='note'){
          target.querySelector('[data-member-note]').textContent=row.after||'—';
          const input=target.querySelector('[data-quick-note]');
          if(input&&'value' in input)input.value=row.after||'';
        }else{
          target.querySelector('[data-member-state]').textContent=row.after?'正常':'已停用';
          const button=target.querySelector('[data-member-toggle]');
          if(button?.dataset){
            button.dataset.memberQuick=row.after?'disable':'enable';
            button.textContent=row.after?'停用账号':'启用账号';
          }
        }
      }
      pending=null;status.textContent='处理完成。再次查找可重新应用筛选。';feedback.textContent=summary;
    }catch(error){pending=null;status.textContent=['AbortError','TypeError'].includes(error.name)?'保存结果尚未确认，请刷新列表核对；不要反复提交。':error.message+' 请返回核对后重新预览。';}
    finally{lock(false);}
  };
  $('member-cancel').onclick=()=>{if(busy)return;pending=null;dialog.close();};
  dialog.addEventListener('cancel',event=>{if(busy)event.preventDefault();else pending=null;});

})();
