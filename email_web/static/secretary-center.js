(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const form = $('secretary-settings'); let state = null, busy = false;
  const flags = ['enabled','morning_enabled','evening_enabled','qq_enabled','email_enabled','meeting_reminders_enabled','quiet_enabled','work_hours_only'];
  const dates = value => value ? new Date(value).toLocaleString('zh-CN', {hour12:false,...(state?.view==='focus'?{timeZone:state.focus.timezone}:{})}) : '不设提醒时间';
  const notice = (message,error=false) => { $('secretary-feedback').textContent=message; $('secretary-feedback').dataset.error=String(error); };
  async function api(path, data, signal) {
    const controller = new AbortController(), timer=setTimeout(()=>controller.abort(),20000);
    pageControllers.add(controller);
    try {
      const response=await fetch('/api/secretary/'+path,{method:data?'POST':'GET',credentials:'same-origin',signal:signal?AbortSignal.any([signal,controller.signal]):controller.signal,
        headers:data?{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content}:{},
        body:data?JSON.stringify(data):undefined});
      if(response.status===401 || response.redirected) throw new Error('登录已过期，请先重新登录。');
      let result;
      try{result=await response.json();}catch{throw new Error('服务暂未返回有效结果，请刷新核对，避免重复提交。');}
      if(!response.ok)throw new Error(result.error||'操作未完成，请重试。');return result;
    } finally {clearTimeout(timer);pageControllers.delete(controller);}
  }
  function node(tag,text,cls) {const n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;}
  function item(list,text,detail) {const li=node('li');li.append(node('div',text));if(detail)li.append(node('small',detail,'muted'));list.append(li);return li;}
  let agendaSequence=0,agendaController;
  const pageControllers = new Set();
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') window.addEventListener('pagehide', () => {
    agendaController?.abort();
    for (const c of pageControllers) c.abort();
    pageControllers.clear();
  });
  async function loadAgenda(){
    if(!$('agenda-filters'))return;
    const sequence=++agendaSequence;agendaController?.abort();agendaController=new AbortController();
    const status=$('agenda-status');status.textContent='正在读取日程…';
    try{
      const value=await api('agenda?'+new URLSearchParams({view:$('agenda-view').value}),undefined,agendaController.signal);
      if(sequence!==agendaSequence)return;
      if(!value || !Array.isArray(value.events) || typeof value.timezone!=='string' || !value.has_more)throw Error('日程数据暂不可用，请重试。');
      const time=at=>new Date(at).toLocaleString('zh-CN',{hour12:false,timeZone:value.timezone});
      const events=$('agenda-events'),other=$('agenda-other');events.replaceChildren();other.replaceChildren();
      const labels={meeting:'会议',reminder:'提醒时间',deadline:'截止时间'};
      for(const event of value.events){
        const li=item(events,`${event.types.map(type=>labels[type]).join(' / ')}｜${event.title}`,
          `${time(event.at)}${event.end_time?' 至 '+time(event.end_time):''}${event.priority==='high'?' · 重要':''}${event.meeting_code?' · 会议号 '+event.meeting_code:''}`);
        if(event.join_url){try{const url=new URL(event.join_url);if(url.protocol==='https:'&&!url.username&&!url.password){const link=node('a','进入会议');link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';li.append(link);}}catch{}}
      }
      if(!events.children.length)item(events,value.view==='overdue'?'逾期事项见下方“其他未完成事项”。':'所选时间没有已记录的会议、提醒或截止事项。');
      for(const [key,label] of [['overdue','已超过截止时间'],['unscheduled','未定时间'],['past_reminders','提醒时间已过，仍未完成']])for(const memo of value[key]||[])
        item(other,`${label}｜${memo.text}`,memo.deadline_at?'截止 '+time(memo.deadline_at):memo.due_at?'提醒时间 '+time(memo.due_at):'未设置截止或提醒');
      if(!other.children.length)item(other,'没有其他未完成事项。');
      if(value.view==='overdue' && $('agenda-other-section'))$('agenda-other-section').open=true;
      status.textContent=`更新于 ${time(value.generated_at)}${Object.values(value.has_more).some(Boolean)?'；记录较多，请用下方备忘搜索或会议页面继续查看。':''}`;
    }catch(error){if(sequence!==agendaSequence)return;status.textContent=error.name==='AbortError'?'日程读取超时，请点击“刷新日程”重试。':/^[\u4e00-\u9fff]/u.test(error.message)?error.message:'暂时无法读取日程，请点击“刷新日程”重试。';$('agenda-events').replaceChildren();$('agenda-other').replaceChildren();}
  }
  if($('agenda-filters'))$('agenda-filters').onsubmit=event=>{event.preventDefault();void loadAgenda();};
  function renderLists() {
    const memos=$('memo-list');memos.replaceChildren();
    if($('memo-scope')){
      $('memo-scope').hidden=state.view!=='focus';
      $('memo-scope').textContent=state.view==='focus'?`${state.focus.date} · ${state.focus.selection_rule} 最多显示3项；会议见下方。`:'';
    }
    if($('memo-time-rule'))$('memo-time-rule').hidden=state.view==='focus';
    const filter=$('memo-status')?.value;
    for(const m of state.memos.filter(m=>filter?(filter==='all'||filter===m.status):(['open','done'].includes(m.status) && ($('show-done').checked || m.status==='open')))) {
      const labels={open:'未完成',done:'已完成',archived:'已归档',deleted:'回收站'};
      const repeatLabels={daily:'每天重复',weekly:'每周重复',weekdays:'工作日重复',monthly:'每月重复'};
      const focusLabels={overdue:'已逾期',deadline_today:'今天截止',reminder_today:'今天提醒',important_unscheduled:'未定时间'};
      const detail=`${m.status==='done'?(m.completion_source==='automatic'?'到时自动完成':'手动完成'):(labels[m.status]||m.status)}${m.repeat_parent_id?' · 重复事项':repeatLabels[m.repeat]?' · '+repeatLabels[m.repeat]:''}${m.priority==='high'?' · 重要':m.priority==='low'?' · 较低':''}${state.view==='focus'?' · '+(m.focus_reasons||[]).map(reason=>focusLabels[reason]).filter(Boolean).join(' / '):''}${m.deadline_at?' · 截止 '+dates(m.deadline_at):''} · ${m.due_at?'提醒 '+dates(m.due_at):'未设提醒时间'}`;
      const li=item(memos,m.text,detail),actions=node('div',null,'secretary-actions');
      const options=filter?(['archived','deleted'].includes(m.status)?[['恢复','restore']]:[[m.status==='done'?'重新打开':'完成',m.status==='done'?'open':'done'],['归档','archived'],['移入回收站','deleted']]):[[m.status==='done'?'重新打开':'完成',m.status==='done'?'open':'done'],['删除','deleted']];
      if(filter && !['archived','deleted'].includes(m.status)){
        const edit=node('button','编辑 / 延期','btn');edit.type='button';edit.onclick=()=>openEditor(m);actions.append(edit);
      }
      for(const [label,status] of options) {
        const button=node('button',label,'btn');button.type='button';button.onclick=()=>perform(async()=>{const r=await api('memos/'+m.id,{status,...(m.revision?{expected_revision:m.revision}:{})});acceptMemo(r);await refreshAfterWrite(r.message||'备忘已更新。',false);});actions.append(button);
      }li.append(actions);
    }
    if(!memos.children.length)item(memos,'暂时没有符合条件的记录。');
    if(state.has_more)item(memos,state.view==='focus'?'还有其他符合条件的待办，可切换“全部时间”查看。':'还有更多记录，请按内容或时间范围搜索。');
    const meetings=$('secretary-meetings');meetings.replaceChildren();
    for(const m of state.meetings)item(meetings,m.title,dates(m.start_time));
    if(!meetings.children.length)item(meetings,'暂时没有即将开始的会议。');
    const events={memo_reminder:'备忘提醒',morning_brief:'每日安排',weather_brief:'晚间天气',self_test:'通知测试'};
    const statuses={pending:'等待发送',retry:'等待重试',sending:'发送中',sent:'QQ 平台已接收',email_pending:'等待邮件',email_retry:'邮件等待重试',email_sending:'邮件发送中',email_sent:'邮件服务已接收',email_unknown:'邮件结果未知，请核实后再发送',failed:'发送失败',superseded:'已失效'};
    const deliveries=$('secretary-deliveries');deliveries.replaceChildren();
    for(const d of state.deliveries)item(deliveries,`${events[d.event]||'通知'} · ${statuses[d.status]||'待核实'}${d.weather?.state==='unavailable'?' · 预报未生成':d.weather?.state==='cached'?' · 缓存预报':''}`,`${dates(d.sent_at||d.scheduled_at)}${d.error_code?' · '+d.error_code:''}${d.weather?.error_code?' · '+d.weather.error_code:''}`);
    if(!deliveries.children.length)item(deliveries,'还没有发送记录。');
    const forecast=$('secretary-forecast-state'),weather=state.weather_status;
    if(forecast)forecast.textContent=!weather||weather.state==='unverified'?'':
      `天气获取：${({fresh:'已有有效预报',cached:'使用有效缓存',retry:'暂时失败，等待自动重试',failed:'今日自动重试已结束，预报未生成'})[weather.state]||'待核实'}${weather.last_success_at?'；上次获取：'+dates(new Date(weather.last_success_at*1000).toISOString()):''}${weather.error_code?'（'+weather.error_code+'）':''}。通知发送状态见下方记录。`;
  }
  function renderPreferences(settings=true) {
    $('secretary-state').textContent=state.preferences.enabled?'个人秘书已启用':'个人秘书已停用';
    $('secretary-toggle').textContent=state.preferences.enabled?'停用':'启用';
    if(settings)for(const [key,value] of Object.entries(state.preferences)){if(key==='work_days' && form.querySelectorAll){form.querySelectorAll('[name=work_days]').forEach(el=>{el.checked=String(value).split(',').includes(el.value);});continue;}const control=form.elements.namedItem(key);if(control){if(flags.includes(key))control.checked=value;else control.value=value??'';}}
  }
  async function load(settings=true) {
    syncMemoFilters();
    const filters=$('memo-filters');
    const suffix=filters?'?'+new URLSearchParams({view:$('memo-view').value,status_filter:$('memo-status').value,q:$('memo-search').value}).toString():'';
    state=await api('center'+suffix);renderLists();renderPreferences(settings);
    void loadAgenda();
    if($('secretary-meetings-title'))$('secretary-meetings-title').textContent=filters && $('memo-view').value==='focus'?'今天的会议':filters && $('memo-view').value!=='all'?'所选日期的会议':'即将到来的会议';
    $('secretary-channels').textContent=`QQ：${state.channels.qq_bound?'已绑定':'未绑定'}；邮箱：${state.channels.email_ready?'已配置':'未配置或已停用'}。`;
  }
  function requirePreferences() {
    if(!state)throw new Error('设置尚未加载，请先刷新页面。');
  }
  function acceptPreferences(result) {
    // A successful write is authoritative even if the next read is unavailable.
    state.preferences=result.preferences;renderPreferences();
  }
  async function refreshAfterWrite(message,settings=true) {
    try{await load(settings);notice(message);}
    catch{notice(`${message} 最新状态暂未刷新，请刷新页面核对，避免重复提交。`,true);}
  }
  async function perform(action) {
    if(busy)return;busy=true;
    document.querySelectorAll('.secretary-center button').forEach(b=>b.disabled=true);
    try{await action();}catch(e){notice(e.name==='AbortError'?'请求超时。请刷新记录核实结果，避免重复提交。':e.message,true);}
    finally{busy=false;document.querySelectorAll('.secretary-center button').forEach(b=>b.disabled=false);}
  }
  let memoAttempt=null;
  $('memo-form').onsubmit=e=>{e.preventDefault();perform(async()=>{
    const due=$('memo-due').value,data={text:$('memo-text').value,due_at:due?new Date(due).toISOString():null};
    if($('memo-priority')){data.priority=$('memo-priority').value;const deadline=$('memo-deadline').value;data.deadline_at=deadline?new Date(deadline).toISOString():null;}
    if($('memo-repeat') && $('memo-repeat').value!=='none'){data.repeat=$('memo-repeat').value;data.repeat_until=$('memo-repeat-until').value||null;}
    const payload=JSON.stringify(data);
    if(!memoAttempt || memoAttempt.payload!==payload)memoAttempt={payload,id:crypto.randomUUID()};
    const result=await api('memos',{...data,request_id:memoAttempt.id});
    memoAttempt=null;$('memo-form').reset();await refreshAfterWrite(result.idempotent?result.message:'已记下。',false);
  });};
  function acceptMemo(result) {
    if(state && result.memo){state.memos=state.memos.map(m=>m.id===result.memo.id?result.memo:m);renderLists();}
  }
  let editing=null;
  const localInput=value=>{if(!value)return '';const date=new Date(value);return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,16);};
  $('memo-reminder-shortcuts')?.addEventListener('click', event => {
    const choice = event.target.closest('[data-remind-in]')?.dataset.remindIn;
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
  function openEditor(memo){
    editing={...memo,originalDue:localInput(memo.due_at),originalDeadline:localInput(memo.deadline_at)};
    $('memo-edit-text').value=memo.text;$('memo-edit-due').value=editing.originalDue;$('memo-edit-deadline').value=editing.originalDeadline;
    $('memo-edit-priority').value=memo.priority||'normal';if($('memo-edit-repeat')){$('memo-edit-repeat-controls').hidden=Boolean(memo.repeat_parent_id);$('memo-edit-repeat').value=memo.repeat||'none';$('memo-edit-repeat-until').value=memo.repeat_until||'';}$('memo-edit-result').textContent='';$('memo-editor').showModal();
  }
  let savedMemoStatus=null;
  function syncMemoFilters(){
    if(!$('memo-filters'))return;
    const control=$('memo-status'),focus=$('memo-view').value==='focus';
    if(focus){if(savedMemoStatus===null)savedMemoStatus=control.value;control.value='open';}
    else if(savedMemoStatus!==null){control.value=savedMemoStatus;savedMemoStatus=null;}
    control.disabled=focus;
  }
  if($('memo-view'))$('memo-view').onchange=syncMemoFilters;
  if($('memo-filters'))$('memo-filters').onsubmit=e=>{e.preventDefault();perform(async()=>{await load(false);notice('记录已刷新。');});};
  if($('memo-edit-cancel'))$('memo-edit-cancel').onclick=()=>{$('memo-editor').close();editing=null;};
  if($('memo-edit-form'))$('memo-edit-form').onsubmit=e=>{e.preventDefault();perform(async()=>{
    if(!editing)return;
    const data={text:$('memo-edit-text').value,priority:$('memo-edit-priority').value,expected_revision:editing.revision};
    for(const [field,id,original] of [['due_at','memo-edit-due','originalDue'],['deadline_at','memo-edit-deadline','originalDeadline']]){
      const value=$(id).value;if(value!==editing[original])data[field]=value?new Date(value).toISOString():null;
    }
    if($('memo-edit-repeat') && !editing.repeat_parent_id && ($('memo-edit-repeat').value!==(editing.repeat||'none') || $('memo-edit-repeat-until').value!==(editing.repeat_until||''))){data.repeat=$('memo-edit-repeat').value;data.repeat_until=$('memo-edit-repeat-until').value||null;}
    try{const result=await api('memos/'+editing.id,data);acceptMemo(result);$('memo-editor').close();editing=null;await refreshAfterWrite(result.message,false);}
    catch(error){$('memo-edit-result').textContent=error.name==='AbortError'?'结果尚未确认，请刷新核对；输入已保留。':error.message;throw error;}
  });};
  form.onsubmit=e=>{e.preventDefault();perform(async()=>{
    requirePreferences();
    const data=Object.fromEntries(new FormData(form));for(const f of flags){const control=form.elements.namedItem(f);if(control)data[f]=control.checked;}
    if(form.querySelectorAll && form.querySelectorAll('[name=work_days]').length)data.work_days=[...form.querySelectorAll('[name=work_days]:checked')].map(el=>el.value).join(',');
    if('notification_interval_minutes' in data)data.notification_interval_minutes=Number(data.notification_interval_minutes);
    data.meeting_reminder_minutes=Number(data.meeting_reminder_minutes);
    if(data.location===state.preferences.location)delete data.location;
    const result=await api('settings',data);acceptPreferences(result);await refreshAfterWrite(result.message);
  });};
  $('secretary-toggle').onclick=()=>perform(async()=>{requirePreferences();const r=await api('settings',{enabled:!state.preferences.enabled});acceptPreferences(r);await refreshAfterWrite(state.preferences.enabled?'已启用。':'已停用个人秘书通知。');});
  $('secretary-reset').onclick=()=>perform(async()=>{requirePreferences();if(!window.confirm('恢复默认提醒、通知渠道和武汉市洪山区天气？备忘和记录会保留。'))return;const r=await api('reset',{});acceptPreferences(r);await refreshAfterWrite(r.message);});
  let testId=null;
  $('secretary-test').onclick=()=>perform(async()=>{testId ||= crypto.randomUUID();const r=await api('test',{request_id:testId});testId=null;await refreshAfterWrite(r.message,false);});
  $('show-done').onchange=()=>state&&renderLists();$('secretary-refresh').onclick=()=>perform(async()=>{await load(false);notice('记录已刷新。');});
  $('secretary-weather').onclick=()=>perform(async()=>{$('secretary-weather-result').textContent='正在查询已保存地区的天气…';try{const r=await api('weather');$('secretary-weather-result').textContent=r.message;}catch(e){$('secretary-weather-result').textContent='本次天气查询未完成。';throw e;}});
  perform(()=>load());
})();
