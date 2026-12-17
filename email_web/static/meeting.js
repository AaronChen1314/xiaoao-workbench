const recoveryForm = document.getElementById('meeting-oauth-recovery');
recoveryForm?.addEventListener('submit', async event => {
  event.preventDefault();
  const feedback = document.getElementById('meeting-oauth-recovery-result');
  const button = recoveryForm.querySelector('button');
  button.disabled = true;
  try {
    const response = await fetch('/admin/meeting-auth', {
      method: 'POST', cache: 'no-store',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || ''},
      body: JSON.stringify({recovery_code: document.getElementById('meeting-oauth-recovery-code').value.trim()})
    });
    const result = await response.json();
    if (response.ok && result.verified) location.reload();
    else feedback.textContent = result.error || '恢复码验证失败，请稍后重试。';
  } catch {
    feedback.textContent = '暂时无法验证恢复码，请稍后重试。';
  } finally {
    button.disabled = false;
  }
});
const authStart=document.getElementById('meeting-auth-start'),authLink=document.getElementById('meeting-auth-link'),authMsg=document.getElementById('meeting-auth-message'),authStatus=document.getElementById('meeting-auth-status');let authTimer,authStartedAt=0;const pageControllers=new Set();let pageClosing=false;
async function timedFetch(url,options={},timeoutMs=15000){const c=new AbortController();pageControllers.add(c);const t=setTimeout(()=>c.abort(),timeoutMs);try{return await fetch(url,{...options,signal:c.signal});}finally{clearTimeout(t);pageControllers.delete(c);}}
if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
  window.addEventListener('pagehide',()=>{pageClosing=true;clearTimeout(authTimer);clearTimeout(activeWatch?.timer);activeWatch=null;for(const c of pageControllers)c.abort();pageControllers.clear();});
  window.addEventListener('hashchange',()=>jumpToSection(location.hash));
}
if(typeof document!=='undefined'&&typeof document.addEventListener==='function'){
  document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!pageClosing&&authStatus&&['starting','awaiting_authorization'].includes(authStatus.dataset?.state||''))refreshAuth();});
}
function jumpToSection(hash){if(!hash||!hash.startsWith('#'))return;const target=document.getElementById(decodeURIComponent(hash.slice(1)));if(!target)return;target.scrollIntoView({behavior:'smooth',block:'start'});target.focus?.({preventScroll:true});}
document.querySelectorAll('.meeting-shortcuts a[href^="#"]').forEach(link=>link.addEventListener('click',event=>{event.preventDefault();const href=link.getAttribute('href');if(href){history.replaceState?.(null,'',href);jumpToSection(href);}}));
if(location.hash==='#my-meetings')setTimeout(()=>jumpToSection('#my-meetings'),60);
async function refreshAuth(method='GET'){if(!authStatus||pageClosing)return;clearTimeout(authTimer);if(method!=='POST'&&document.hidden){authTimer=setTimeout(()=>refreshAuth(),5000);return;}if(method==='POST'){authStartedAt=Date.now();authLink?.classList.add('hidden');}try{const r=await timedFetch('/admin/meeting-auth',{method,cache:'no-store',headers:{'X-CSRFToken':document.querySelector('meta[name="csrf-token"]')?.content||'','Content-Type':'application/json'},...(method==='POST'?{body:JSON.stringify({reauthorize:true})}:{})});const j=await r.json();authStatus.textContent=({authenticated:'已授权',idle:'未授权',starting:'正在准备授权',awaiting_authorization:'等待授权',failed:'授权失败',error:'检查失败'})[j.status]||'检查中';authMsg.textContent=j.error||(j.account ? '当前账号：'+j.account : '');if(j.url&&['starting','awaiting_authorization'].includes(j.status)){authLink.href=j.url;authLink.classList.remove('hidden');}else{authLink?.classList.add('hidden');}if(['starting','awaiting_authorization'].includes(j.status)&&(!authStartedAt||Date.now()-authStartedAt<5*60*1000))authTimer=setTimeout(()=>refreshAuth(),2000);else if(['starting','awaiting_authorization'].includes(j.status)){authStatus.textContent='授权已超时';authMsg.textContent='授权链接已失效，请重新生成。';}}catch(_e){if(pageClosing)return;authStatus.textContent='检查失败';authMsg.textContent='暂时无法读取授权状态，请稍后刷新重试。';}}
authStart?.addEventListener('click',()=>refreshAuth('POST'));refreshAuth();
const csrf=document.querySelector('meta[name="csrf-token"]')?.content||document.querySelector('[name=csrf_token]')?.value; const form=document.getElementById('meeting-form'),msg=document.getElementById('meeting-message');
const startInput=form?.querySelector('[name=start_time]'), endInput=form?.querySelector('[name=end_time]');
const durationInput=document.getElementById('duration-minutes');
const canBook = form?.dataset.canBook === 'true';
const canReadCalendar = form?.dataset.canReadCalendar === 'true';
function syncEnd(){if(startInput?.value&&durationInput){const d=new Date(startInput.value);d.setMinutes(d.getMinutes()+Number(durationInput.value));const p=n=>String(n).padStart(2,'0');endInput.value=`${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;}}
if(startInput && endInput && !startInput.value && !startInput.disabled){
  const now=new Date(Date.now()+8*60*60*1000); now.setUTCSeconds(0,0); now.setUTCMinutes((Math.floor(now.getUTCMinutes()/30)+1)*30);
  const end=new Date(now.getTime()+30*60*1000);
  const local=d=>{const p=n=>String(n).padStart(2,'0');return `${d.getUTCFullYear()}-${p(d.getUTCMonth()+1)}-${p(d.getUTCDate())}T${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`};
  startInput.value=local(now); endInput.value=local(end);
}
startInput?.addEventListener('change',syncEnd); durationInput?.addEventListener('change',syncEnd); syncEnd();
const mode=document.getElementById('meeting-mode');
const recipients=()=>Array.from(form.querySelectorAll('[name=recipient_user_ids]:checked')).map(x=>Number(x.value));
const titleSelect=document.getElementById('meeting-title'),customTitle=document.getElementById('custom-title'),customGroup=document.getElementById('custom-title-group');
const topicPillsBox=document.getElementById('meeting-topic-pills');
function syncTopicPills(){const val=titleSelect?.value;topicPillsBox?.querySelectorAll('.quick-title-pill').forEach(btn=>{const active=btn.dataset.title===val;btn.classList.toggle('is-active',active);btn.setAttribute('aria-pressed',active?'true':'false');});}
function syncCustomTitle(){const active=titleSelect?.value==='其他';if(customGroup)customGroup.hidden=!active;if(customTitle)customTitle.required=active;syncTopicPills();}titleSelect?.addEventListener('change',syncCustomTitle);syncCustomTitle();
topicPillsBox?.addEventListener('click',event=>{const pill=event.target.closest('.quick-title-pill');if(!pill||titleSelect?.disabled)return;titleSelect.value=pill.dataset.title;syncCustomTitle();saveMeetingDraft();if(titleSelect.value==='其他')customTitle?.focus();});
const effectiveTitle=()=>titleSelect.value==='其他'?(customTitle.value.trim()||'其他'):titleSelect.value;
const draftAccount = form?.dataset.draftAccount;
const draftTeamId = form?.dataset.teamId || '';
const draftCredId = form?.dataset.credentialId || '';
const draftScope = [draftAccount || '', draftTeamId, draftCredId].join(':');
const draftKey = 'workbench-meeting-draft:' + draftScope;
const prefsKey = draftAccount ? 'workbench-meeting-prefs:' + draftScope : '';
function saveMeetingPrefs() {
  if (!prefsKey || !canBook) return;
  try {
    localStorage.setItem(prefsKey, JSON.stringify({
      title: titleSelect.value === '其他' ? (customTitle?.value.trim() || '') : titleSelect.value,
      isCustom: titleSelect.value === '其他',
      duration: durationInput.value,
    }));
  } catch (_error) {}
}
function restoreMeetingPrefs() {
  if (!prefsKey || !canBook) return false;
  try {
    const prefs = JSON.parse(localStorage.getItem(prefsKey) || 'null');
    if (!prefs) return false;
    if (prefs.isCustom && prefs.title) {
      titleSelect.value = '其他';
      if (customTitle) customTitle.value = prefs.title;
    } else if ([...titleSelect.options].some(option => option.value === prefs.title)) {
      titleSelect.value = prefs.title;
    }
    if ([...durationInput.options].some(option => option.value === prefs.duration)) durationInput.value = prefs.duration;
    syncCustomTitle();
    syncEnd();
    return true;
  } catch (_error) { return false; }
}
function saveMeetingDraft() {
  if (!draftAccount || !canBook) return;
  try {
    sessionStorage.setItem(draftKey, JSON.stringify({
      account: draftScope,
      savedAt: Date.now(),
      title: titleSelect.value === '其他' ? '' : titleSelect.value,
      custom: titleSelect.value === '其他' ? customTitle?.value : '',
      description: document.getElementById('meeting-description')?.value,
      start: startInput.value,
      duration: durationInput.value,
    }));
  } catch (_error) {}
}
function restoreMeetingDraft() {
  if (!draftAccount || !canBook) return false;
  try {
    const draft = JSON.parse(sessionStorage.getItem(draftKey) || 'null');
    if (!draft) return false;
    if (draft.account !== draftScope || !(Date.now() - draft.savedAt < 8 * 60 * 60 * 1000)) {
      sessionStorage.removeItem(draftKey);
      return false;
    }
    if ([...titleSelect.options].some(option => option.value === draft.title)) titleSelect.value = draft.title;
    if (draft.custom && customTitle) {
      titleSelect.value = '其他';
      customTitle.value = draft.custom;
    }
    const description = document.getElementById('meeting-description');
    if (draft.description && description) {
      description.value = draft.description;
      description.closest('details').open = true;
    }
    if (new Date(draft.start + '+08:00').getTime() > Date.now()) startInput.value = draft.start;
    if ([...durationInput.options].some(option => option.value === draft.duration)) durationInput.value = draft.duration;
    syncCustomTitle();
    syncEnd();
    const notice = document.getElementById('meeting-draft-notice');
    notice.hidden = false;
    return true;
  } catch (_error) { return false; }
}
if (!restoreMeetingDraft()) restoreMeetingPrefs();
// One explicit preset per account. Keep private notes and recipients out of persistent storage.
function initMeetingPreset() {
  const save = document.getElementById('save-preset');
  if (!save || !canBook) return;
  const use = document.getElementById('use-preset');
  const remove = document.getElementById('remove-preset');
  const status = document.getElementById('preset-status');
  const key = 'meeting-preset:' + draftScope;
  const refresh = () => { use.hidden = remove.hidden = !localStorage.getItem(key); };
  const run = fn => {
    try { fn(); refresh(); } catch { status.textContent = '浏览器存储不可用'; }
  };
  run(refresh);
  save.onclick = () => run(() => {
    if (titleSelect.value === '其他' && !customTitle.reportValidity()) return;
    localStorage.setItem(key, JSON.stringify({title:effectiveTitle(), duration:durationInput.value}));
    status.textContent = '已在本机保存主题和时长';
  });
  use.onclick = () => run(() => {
    const preset = JSON.parse(localStorage.getItem(key));
    if (!preset || typeof preset.title !== 'string' || ![...durationInput.options].some(o=>!o.hidden && o.value===preset.duration)) {
      status.textContent = '此设置不适用于当前预约方式'; return;
    }
    titleSelect.value = [...titleSelect.options].some(o=>o.value===preset.title) ? preset.title : '其他';
    customTitle.value = titleSelect.value==='其他' ? preset.title : '';
    durationInput.value = preset.duration;
    for (const field of [titleSelect,durationInput]) field.dispatchEvent(new Event('change',{bubbles:true}));
    status.textContent = '已套用主题和时长，时间与通知不变';
  });
  remove.onclick = () => run(() => { localStorage.removeItem(key); status.textContent = '已删除常用设置'; });
}
initMeetingPreset();
form?.addEventListener('change', saveMeetingDraft);
document.getElementById('meeting-description')?.addEventListener('input', saveMeetingDraft);
const adminPicker=document.getElementById('recipient-admin');adminPicker?.addEventListener('change',()=>{document.querySelectorAll('.recipient-option').forEach(row=>{const visible=!adminPicker.value||row.dataset.adminId===adminPicker.value;row.hidden=!visible;row.style.display=visible?'block':'none';if(!visible)row.querySelector('input').checked=false;});});
mode.addEventListener('change',()=>{const instant=mode.value==='instant',series=mode.value==='series';const seriesPanel=document.getElementById('series-panel');document.getElementById('start-group').hidden=instant;startInput.required=!instant;if(seriesPanel){seriesPanel.hidden=instant;seriesPanel.open=series;}document.getElementById('meeting-calendar').hidden=instant;document.getElementById('submit-meeting').hidden=series;document.getElementById('submit-meeting').textContent=instant?'立即创建会议':'预约一次';const seriesButton=document.getElementById('series-meeting');if(seriesButton)seriesButton.textContent='创建周期会议';document.getElementById('mode-hint').textContent=instant?'从现在开始，无需选择时间。':series?'选择频率和结束方式，系统一次性检查全部场次。':'在指定时间开始一次会议。';Array.from(durationInput.options).forEach(x=>x.hidden=instant&&Number(x.value)>120);if(instant&&Number(durationInput.value)>120)durationInput.value='120';});mode.dispatchEvent(new Event('change'));
const progressBox=document.getElementById('meeting-progress'),progressTitle=document.getElementById('meeting-progress-title'),progressDetail=document.getElementById('meeting-progress-detail'),progressBar=document.getElementById('meeting-progress-bar'),progressElapsed=document.getElementById('meeting-progress-elapsed'),progressRefresh=document.getElementById('meeting-progress-refresh');let activeWatch=null,submitting=false;
const progressStates={pending:[20,'已提交，等待处理','单次预约目标约 5–20 秒；排队、网络波动或服务刚唤醒时可能更久。'],creating:[62,'正在联系腾讯会议','正在调用腾讯会议，单次处理目标约 5–20 秒，实际取决于网络。进度条表示处理阶段，不是时间百分比。'],cancel_pending:[20,'已提交取消','正在等待取消任务处理。'],cancelling:[62,'正在取消远端会议','正在向腾讯会议提交取消请求。'],confirmed:[100,'预约成功','会议已创建，可以复制会议号或分享入会链接。'],cancelled:[100,'已取消','会议已成功取消。'],failed:[100,'预约失败','腾讯会议未创建成功，请根据错误提示重试。'],cancel_failed:[100,'取消结果待核实','请稍后刷新，查看腾讯会议确认的状态。'],remote_unknown:[85,'远端状态待核实','尚不能确认腾讯会议结果，请联系管理员核实，请勿重复提交。']};
function showProgress(status,startedAt){const s=progressStates[status]||[25,'正在处理','系统正在处理请求，请稍候。'];progressBox.classList.remove('hidden');if(!finalStates.includes(status)){progressRefresh.textContent='立即刷新';document.getElementById('meeting-created-results')?.remove();}progressTitle.textContent=s[1];progressDetail.textContent=s[2];progressBar.style.width=s[0]+'%';const seconds=Math.max(0,Math.floor((Date.now()-startedAt)/1000));progressElapsed.textContent='已等待 '+seconds+' 秒';}
progressStates.update_pending=[20,'等待修改','系统将串行修改远端会议，避免重复调用。'];progressStates.updating=[62,'正在修改','正在向腾讯会议提交时间和主题修改。'];progressStates.update_failed=[100,'修改待处理','修改未确认，请联系管理员核实。'];
const finalStates=['confirmed','failed','cancelled','cancel_failed','remote_unknown','update_failed'];
async function watchBooking(ids, button) {
  ids = Array.isArray(ids) ? ids : [ids];
  const watch = {ids, startedAt: Date.now(), button};
  activeWatch = watch;
  showProgress('pending', watch.startedAt);
  let errors = 0;
  while (activeWatch === watch && !(typeof pageClosing !== 'undefined' && pageClosing)) {
    await new Promise(resolve => { if (typeof clearTimeout === 'function' && watch.timer) clearTimeout(watch.timer); watch.timer = setTimeout(resolve, document.hidden ? 15000 : (Date.now() - watch.startedAt > 20000 ? 5000 : 2000)); });
    if (activeWatch !== watch || (typeof pageClosing !== 'undefined' && pageClosing)) break;
    if (activeWatch !== watch) return;
    try {
      const response = await (typeof timedFetch === 'function' ? timedFetch : fetch)('/api/meeting/bookings?ids=' + ids.join(','), {cache:'no-store'});
      if (!response.ok) throw new Error('读取失败');
      const value = await response.json();
      if (activeWatch !== watch || (typeof pageClosing !== 'undefined' && pageClosing)) return;
      const rows = (value.bookings || []).filter(row => ids.includes(row.id));
      if (rows.length !== ids.length) throw new Error('预约记录暂不可见');
      errors = 0;
      const done = rows.filter(row => finalStates.includes(row.status));
      const working = rows.find(row => !finalStates.includes(row.status));
      showProgress(working?.status || done[0].status, watch.startedAt);
      if (ids.length > 1) progressTitle.textContent = '批量预约：已处理 ' + done.length + ' / ' + ids.length + ' 场';
      if (done.length === ids.length) {
        watch.finishing = true;
        progressRefresh.textContent = '更新我的会议';
        button.disabled = false;
        const confirmed = rows.filter(row => row.status === 'confirmed');
        if (confirmed.length) await showCreatedMeetings(confirmed);
        if (rows.some(row => !['confirmed', 'cancelled'].includes(row.status))) {
          progressDetail.textContent = '请在我的会议查看结果。原预约内容已保留；远端结果待核实时请勿重复提交。';
          if (confirmed.length) progressTitle.textContent = '部分预约待处理';
        }
        await refreshMeetingList().catch(() => {
          progressDetail.textContent += ' 列表暂未更新，请点击「更新我的会议」。';
        });
        if (activeWatch === watch) activeWatch = null;
        return;
      }
      if (Date.now() - watch.startedAt > 20000) progressDetail.textContent = '仍在处理，可以稍后查看，请勿重复提交。';
    } catch (_error) {
      if ((typeof pageClosing !== 'undefined' && pageClosing) || activeWatch !== watch) return;
      errors++;
      progressElapsed.textContent = '已等待 ' + Math.floor((Date.now() - watch.startedAt) / 1000) + ' 秒';
      progressDetail.textContent = errors >= 5 ? '连接暂时中断，请点击「立即刷新」核对结果。' : '暂时无法读取状态，正在重试，请勿重复提交。';
      if (errors >= 5) return;
    }
  }
}
async function refreshMeetingList() {
  const response = await (typeof timedFetch === 'function' ? timedFetch : fetch)('/api/meeting/my-list?include_next=1&view=recent', {cache:'no-store'});
  if (!response.ok || response.redirected) throw new Error('读取失败');
  const value = await response.json();
  document.getElementById('meeting-list').innerHTML = value.history_html;
  document.getElementById('meeting-next').innerHTML = value.next_html;
  document.querySelectorAll('[data-meeting-code]').forEach(el => el.textContent = formatMeetingCode(el.dataset.meetingCode));
  await loadCalendar();
}
progressRefresh?.addEventListener('click', async () => {
  if (activeWatch) {
    if (!activeWatch.finishing) watchBooking(activeWatch.ids, activeWatch.button);
    return;
  }
  try {
    await refreshMeetingList();
    document.getElementById('my-meetings').focus();
    document.getElementById('my-meetings').scrollIntoView();
  } catch (_error) {
    progressDetail.textContent = '暂未读取到更新，请稍后再试。';
  }
});
async function submitMeeting(url, payload, button) {
    if (form.dataset?.teamId) payload.team_id = form.dataset.teamId;
    if (form.dataset?.credentialId) payload.credential_id = form.dataset.credentialId;
  if (document.getElementById('team-picker')) {
    if (!window.meetingNoticePayload) {msg.textContent='通知名单加载失败或尚未就绪，请刷新后重试';msg.className='alert alert-warning';return;}
    try {Object.assign(payload,window.meetingNoticePayload());}
    catch(e){msg.textContent=e.message;msg.className='alert alert-warning';return;}
  }
  if (activeWatch || submitting) {
    msg.textContent = '当前请求仍在处理中，请先查看处理结果。';
    msg.className = 'alert alert-warning';
    return;
  }
  if (mode.value === 'scheduled' && startInput.value && startInput.value.slice(0, 10) === calendarLoadedDate) {
    const localStart = Date.parse(startInput.value + '+08:00');
    const localConflict = findCalendarConflict(localStart, Number(durationInput.value) * 60000);
    if (localConflict) {
      updateTimeConflict();
      document.getElementById('meeting-time-conflict')?.focus();
      return;
    }
  }
  let warning = '';
  if (payload.notice && payload.end_time && window.meetingOverlap) {
    submitting = true;
    button.disabled = true;
    try {
      warning = await window.meetingOverlap(payload);
    } catch {
      warning = '暂时无法核对团队日程，提交时仍会检查账号冲突。';
    } finally {
      submitting = false;
      button.disabled = false;
    }
  }
  const summary = payload.title + '\n' + (url.includes('instant') ? '立即开始' : new Date(payload.start_time).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai'})) +
      '（北京时间）\n时长：' + payload.duration_minutes + ' 分钟\n通知已选 ' + (payload.recipient_user_ids?.length || 0) + ' 人 ' +
      (payload.notice ? '· 可通知 ' + document.getElementById('team-picker').dataset.reachable + ' 人 ' : '') + (payload.notice?.channels||[]).map(c=>c==='qq'?'QQ':'邮件').join(' + ') +
    (url.includes('series') ? '\n周期：' + payload.frequency + '，' + (payload.count ? payload.count + ' 次' : '截至 ' + payload.until) : '');
  if (!confirm('确认会议安排：\n' + summary + (warning ? '\n\n' + warning : ''))) return;
  saveMeetingDraft();
  submitting = true;
  button.disabled = true;
  showProgress('pending', Date.now());
  progressTitle.textContent = '正在提交预约';
  const attemptedStart = startInput.value;
  const attemptedMode = mode.value;
  try {
    try {
      const content = JSON.stringify({...payload, request_id:undefined});
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(content));
      const signature = [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
      const previous = JSON.parse(sessionStorage.getItem('meeting-submit') || 'null');
      if (previous?.url === url && (
        (previous.account === draftScope && previous.signature === signature) ||
        (!previous.account && previous.signature === content)
      )) payload.request_id = previous.request_id;
      sessionStorage.setItem('meeting-submit', JSON.stringify({account:draftScope, url, signature, request_id:payload.request_id}));
    } catch (_error) {}
    const response = await fetch(url, {
      method:'POST',
      headers:{'Content-Type':'application/json', 'X-CSRFToken':csrf},
      body:JSON.stringify(payload),
    });
    const value = await response.json().catch(() => null);
    if (response.status === 409 && value?.conflict_start && value?.conflict_end &&
        startInput.value === attemptedStart && mode.value === attemptedMode) {
      if (attemptedMode === 'scheduled') await loadCalendar();
      if (startInput.value === attemptedStart && mode.value === attemptedMode) {
        showTimeConflict(value.error);
        const warning = document.getElementById('meeting-time-conflict');
        if (warning && !warning.hidden) warning.focus();
      }
    }
    if (!response.ok || !value || response.redirected) throw new Error(
      response.redirected || response.status === 401 ? '登录已过期。' : value?.error || '暂未确认预约结果，请先核对我的会议。'
    );
    try {
      sessionStorage.removeItem('meeting-submit');
      window.clearNoticeDraft?.();
      sessionStorage.removeItem(draftKey);
    } catch (_error) {}
    saveMeetingPrefs();
    const notice = document.getElementById('meeting-draft-notice');
    if (notice) notice.hidden = true;
    msg.textContent = '请求已提交，下面会显示实时进度。';
    msg.className = 'alert alert-success';
    watchBooking(value.booking ? value.booking.id : value.bookings.map(row => row.id), button);
  } catch (error) {
    progressBox.classList.add('hidden');
    const detail = error.name === 'TypeError' ? '连接中断，请先核对我的会议。' : error.message || '暂未确认预约结果。';
    msg.textContent = detail + ' 已保留填写内容。';
    msg.className = 'alert alert-danger';
    if (detail === '登录已过期。') {
      const login = document.createElement('a');
      login.href = '/login?next=%2Fmeeting';
      login.textContent = '重新登录并返回预约';
      msg.append(' ', login);
    }
    button.disabled = false;
  } finally {
    submitting = false;
  }
}
form.addEventListener('submit',e=>{e.preventDefault();if(!canBook)return;const instant=mode.value==='instant';const payload={title:effectiveTitle(),custom_title:customTitle?.value.trim()||'',duration_minutes:Number(durationInput.value),recipient_user_ids:recipients(),request_id:crypto.randomUUID()};if(!instant){payload.start_time=new Date(startInput.value+'+08:00').toISOString();payload.end_time=new Date(new Date(payload.start_time).getTime()+payload.duration_minutes*60000).toISOString();}submitMeeting(instant?'/api/meeting/instant':'/api/meeting/bookings',payload,document.getElementById('submit-meeting'));});
document.getElementById('series-meeting')?.addEventListener('click',e=>{if(!form.reportValidity())return;const endMode=document.getElementById('series-end-mode').value;const count=Number(document.getElementById('series-count').value);const until=document.getElementById('series-until').value;if(endMode==='count'&&(!Number.isInteger(count)||count<1||count>50)){msg.textContent='请输入 1–50 次的周期数量。';msg.className='alert alert-danger';return;}if(endMode==='until'&&!until){msg.textContent='请选择周期结束日期。';msg.className='alert alert-danger';return;}submitMeeting('/api/meeting/series',{title:effectiveTitle(),custom_title:customTitle?.value.trim()||'',start_time:new Date(startInput.value+'+08:00').toISOString(),duration_minutes:Number(durationInput.value),recipient_user_ids:recipients(),frequency:document.getElementById('series-frequency').value,...(endMode==='until'?{until}:{count}),request_id:crypto.randomUUID()},e.currentTarget);});
document.querySelector('.meeting-wide')?.addEventListener('click',async e=>{
const b=e.target.closest('button');
if(!b || !b.closest('#meeting-list, #meeting-next'))return;
const localFeedback=b.closest('#meeting-next')?.querySelector('.meeting-copy-feedback');
if(localFeedback)localFeedback.hidden=true;
try{
if(b.classList.contains('cancel-btn')){
 if(activeWatch||submitting){msg.textContent='当前请求仍在处理中，请先查看处理结果。';msg.className='alert alert-warning';return;}
 if(!confirm('确认取消会议？\n' + b.dataset.title + '\n' + b.dataset.start + '（北京时间）'))return;
 b.disabled=true;const r=await fetch('/api/meeting/bookings/'+b.dataset.id+'/cancel',{method:'POST',headers:{'X-CSRFToken':csrf}}),j=await r.json();if(!r.ok)throw new Error(j.error||'取消失败');watchBooking(Number(b.dataset.id),b);
}else if(b.classList.contains('copy-meeting')){await copyMeetingCode(b.dataset.code);if(b.classList.contains('btn-link'))showToast?.('会议号已复制','success');else b.textContent='已复制';}
else if(b.classList.contains('copy-meeting-all')){await copyMeetingText(b.dataset.details);b.textContent='邀请已复制';}
else if(b.classList.contains('export-ics')){downloadIcs({title:b.dataset.title,startIso:b.dataset.start,endIso:b.dataset.end,code:b.dataset.code,joinUrl:b.dataset.url});showToast?.('日程文件已下载','success');}
else if(b.classList.contains('rebook-meeting')){
  const rebookTitle=b.dataset.title||'';
  const rebookDur=String(b.dataset.duration||'30');
  if([...titleSelect.options].some(o=>o.value===rebookTitle)){titleSelect.value=rebookTitle;}
  else{titleSelect.value='其他';if(customTitle)customTitle.value=rebookTitle;}
  syncCustomTitle();
  if([...durationInput.options].some(o=>o.value===rebookDur))durationInput.value=rebookDur;
  syncEnd();updateTimeConflict();syncSelectedSlots();saveMeetingDraft();
  if(mode.value==='instant'){mode.value='scheduled';mode.dispatchEvent(new Event('change'));}
  form.scrollIntoView({behavior:'smooth',block:'start'});
  showToast?.('已带入主题与时长，请在右侧选时间','success');
}
else if(b.classList.contains('share-meeting')){if(navigator.share){try{await navigator.share({title:b.dataset.title,url:b.dataset.url});}catch(error){if(error.name==='AbortError')throw error;throw new Error('分享未完成，请尝试复制会议号或长按入会链接。');}}else{await copyMeetingText(b.dataset.url);msg.textContent='入会链接已复制';msg.className='alert alert-success';}}
else if(b.classList.contains('verify-remote')){b.disabled=true;const r=await fetch('/admin/meeting/bookings/'+b.dataset.id+'/verify',{method:'POST',headers:{'X-CSRFToken':csrf}}),j=await r.json();msg.textContent=j.message||j.error;msg.className='alert alert-warning';if(r.ok)location.reload();b.disabled=false;}
}catch(error){if(error.name!=='AbortError'){const target=localFeedback||msg;target.textContent=error.message||'操作未完成，请刷新核对状态';if(localFeedback)target.hidden=false;else target.className='alert alert-warning';}b.disabled=false;}
});
document.querySelectorAll('[data-meeting-code]').forEach(el=>el.textContent=formatMeetingCode(el.dataset.meetingCode));
const unfinished=Array.from(document.querySelectorAll('[data-booking-id]')).filter(el=>['pending','creating','cancel_pending','cancelling','reconciling','update_pending','updating'].includes(el.dataset.bookingStatus)).map(el=>Number(el.dataset.bookingId));if(unfinished.length)watchBooking(unfinished,progressRefresh);


function downloadIcs({title,startIso,endIso,code,joinUrl}){
  const fmt=iso=>new Date(iso).toISOString().replace(/[-:]/g,'').replace(/\.\d{3}Z$/,'Z');
  const esc=s=>String(s||'').replace(/\\/g,'\\\\').replace(/;/g,'\\;').replace(/,/g,'\\,').replace(/\r?\n/g,'\\n');
  const lines=[
    'BEGIN:VCALENDAR',
    'VERSION:2.0',
    'PRODID:-//XiaoAo Workbench//Meeting//ZH',
    'BEGIN:VEVENT',
    `UID:${crypto.randomUUID?.()||Date.now()}@xiaoao.local`,
    `DTSTAMP:${fmt(new Date().toISOString())}`,
    `DTSTART:${fmt(startIso)}`,
    `DTEND:${fmt(endIso)}`,
    `SUMMARY:${esc(title||'腾讯会议')}`,
    `LOCATION:${esc(joinUrl||formatMeetingCode(code))}`,
    `DESCRIPTION:${esc('会议号：'+formatMeetingCode(code)+(joinUrl?'\n入会链接：'+joinUrl:''))}`,
    'BEGIN:VALARM',
    'ACTION:DISPLAY',
    'DESCRIPTION:会议提醒',
    'TRIGGER:-PT15M',
    'END:VALARM',
    'END:VEVENT',
    'END:VCALENDAR',
  ].join('\r\n');
  const blob=new Blob([lines],{type:'text/calendar;charset=utf-8'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download=(title||'meeting').replace(/[\\/:*?"<>|]/g,'_')+'.ics';
  document.body.appendChild(a);a.click();a.remove();
  setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
function formatMeetingCode(code){const digits=String(code||'').replace(/[^0-9]/g,'');return '#腾讯会议：'+(digits.length===9?digits.match(/.{3}/g).join('-'):digits);}
async function copyMeetingText(text){
  if(typeof text!=='string'||!text.trim())throw new Error('没有可复制的会议资料，请刷新后重试。');
  const hint='浏览器暂未允许自动复制，请长按会议号或入会链接手动复制。';
  if(!navigator.clipboard?.writeText)throw new Error(hint);
  try{await navigator.clipboard.writeText(String(text||''));}catch(_error){throw new Error(hint);}
}
async function copyMeetingCode(code){
  const text=formatMeetingCode(code);
  await copyMeetingText(text);
}
async function showCreatedMeetings(rows){
  let copied=false;
  try{await copyMeetingCode(rows[0].meeting_code);copied=true;}catch(_e){}
  progressTitle.textContent='预约成功';
  progressDetail.textContent=copied?'腾讯会议号已自动复制：'+formatMeetingCode(rows[0].meeting_code):'预约成功。浏览器未允许自动复制，请点击下方复制按钮。';
  let box=document.getElementById('meeting-created-results');
  if(!box){box=document.createElement('div');box.id='meeting-created-results';progressBox.appendChild(box);}
  box.replaceChildren();
  rows.forEach(row=>{
    const card=document.createElement('div');card.className='section-box';card.style.margin='10px 0';
    const code=document.createElement('button');code.type='button';code.className='btn-link';code.title='点击复制会议号';code.textContent=formatMeetingCode(row.meeting_code);
    code.onclick=async()=>{try{await copyMeetingCode(row.meeting_code);code.textContent=formatMeetingCode(row.meeting_code)+'（已复制）';}catch(e){progressDetail.textContent=e.message;}};
    card.appendChild(code);
    const time=document.createElement('p');time.className='hint';time.textContent=row.title+' · '+new Date(row.start_time+'Z').toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})+'（北京时间）';card.appendChild(time);
    if(row.join_url){const a=document.createElement('a');a.className='btn btn-xs';a.href=row.join_url;a.target='_blank';a.rel='noopener';a.textContent='进入会议';card.appendChild(a);}
    if(row.join_url){
      const invite=document.createElement('button');
      invite.type='button';
      invite.className='btn btn-xs btn-outline';
      invite.textContent='复制邀请';
      invite.onclick=async()=>{
        try {
          const endClock = row.end_time ? new Date(row.end_time + 'Z').toLocaleTimeString('zh-CN', {timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit', hour12:false}) : '';
          const timeRange = new Date(row.start_time + 'Z').toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit', hour12:false})
            + (endClock ? '–' + endClock : '') + '（北京时间）';
          const inviteText = [
            '【会议邀请】' + row.title,
            '时间：' + timeRange,
            '会议号：' + formatMeetingCode(row.meeting_code),
            '入会链接：' + row.join_url,
          ].join('\n');
          await copyMeetingText(inviteText);
          invite.textContent='邀请已复制';
        } catch(e) {progressDetail.textContent=e.message;}
      };
      card.appendChild(invite);
      const icsBtn=document.createElement('button');
      icsBtn.type='button';
      icsBtn.className='btn btn-xs btn-outline';
      icsBtn.textContent='日历(.ics)';
      icsBtn.onclick=()=>downloadIcs({title:row.title,startIso:row.start_time+'Z',endIso:row.end_time+'Z',code:row.meeting_code,joinUrl:row.join_url});
      card.appendChild(icsBtn);
    }
    box.appendChild(card);
  });

}

// Calendar displays shared occupancy without exposing other users' identities.
const calendarDays=document.getElementById('calendar-days'),calendarSlots=document.getElementById('calendar-slots'),calendarStatus=document.getElementById('calendar-status');
const selectionBannerSummary=document.getElementById('calendar-selection-summary');
const durationPillsBox=document.getElementById('calendar-duration-pills');
const availabilityNotice=document.getElementById('calendar-availability');
const busyLegend=document.getElementById('calendar-busy-legend');
const bufferLegend=document.getElementById('calendar-buffer-legend');
const nextFree=document.getElementById('calendar-next-free');
let calendarDate=(startInput.value||'').slice(0,10),calendarMonth=calendarDate.slice(0,7),calendarBusy=[],calendarMeetings=[],calendarBuffers=[],calendarBuffer=0,calendarRequest=0,calendarLoadedDate='';
let slotDragState=null,touchAnchorSlot=null,showEarlySlots=false;
const timeConflict=document.getElementById('meeting-time-conflict');
const timeAlternatives=document.getElementById('meeting-time-alternatives');
const beijingTime=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
function slotTime(index){return String(Math.floor(index/2)).padStart(2,'0')+':'+(index%2?'30':'00');}
function formatDurationLabel(minutes){return minutes<60?minutes+' 分钟':(minutes/60)+' 小时';}
function syncSelectionBannerAndPills(){
  const dur=Number(durationInput?.value||30);
  durationPillsBox?.querySelectorAll('.cal-dur-pill').forEach(btn=>{
    const match=Number(btn.dataset.duration)===dur;
    btn.classList.toggle('is-active',match);
    btn.setAttribute('aria-pressed',match?'true':'false');
  });
  if(!selectionBannerSummary)return;
  if(!startInput?.value){selectionBannerSummary.textContent='请选择时段';return;}
  const datePart=startInput.value.slice(0,10);
  const startClock=startInput.value.slice(11,16);
  const endClock=endInput?.value?endInput.value.slice(11,16):'';
  const endDate=endInput?.value?endInput.value.slice(0,10):'';
  const [,m,d]=datePart.split('-');
  const dayLabel=(m&&d)?`${Number(m)}月${Number(d)}日`:datePart;
  const crossDay=(endDate&&endDate!==datePart)?'次日 ':'';
  selectionBannerSummary.textContent=`${dayLabel} ${startClock}${endClock?' – '+crossDay+endClock:''} · ${formatDurationLabel(dur)}`;
}
durationPillsBox?.addEventListener('click',event=>{
  const pill=event.target.closest('.cal-dur-pill');
  if(!pill||startInput?.disabled)return;
  durationInput.value=pill.dataset.duration;
  syncEnd();
  updateTimeConflict();
  syncSelectedSlots();
  saveMeetingDraft();
});
function showTimeConflict(message){
  if(!timeConflict)return;
  timeConflict.textContent=message;
  timeConflict.hidden=!message || mode.value==='instant';
  if (!timeAlternatives) return;
  timeAlternatives.replaceChildren();
  timeAlternatives.hidden = true;
  if (!message || mode.value !== 'scheduled' || calendarDate !== calendarLoadedDate ||
      startInput.value.slice(0,10) !== calendarLoadedDate) return;
  const selectedStart = Date.parse(startInput.value + '+08:00');
  const available = freeCalendarSlots();
  const chosen = available.filter(index => calendarSlotStart(index) > selectedStart)
    .concat(available.filter(index => calendarSlotStart(index) < selectedStart).reverse()).slice(0, 3);
  for (const index of chosen) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-xs btn-outline';
    button.textContent = '改约 ' + slotTime(index);
    button.addEventListener('click', () => {
      chooseFreeCalendarSlot(index);
      startInput.focus();
    });
    timeAlternatives.appendChild(button);
  }
  timeAlternatives.hidden = !timeAlternatives.childElementCount;
}
function findCalendarConflict(start,duration){
  return calendarBusy.find(b=>Date.parse(b.start)<start+duration+calendarBuffer*60000&&Date.parse(b.end)>start);
}
function findCalendarMeeting(start,duration){
  return (calendarMeetings.length?calendarMeetings:calendarBusy).find(b=>Date.parse(b.start)<start+duration&&Date.parse(b.end)>start);
}
function updateTimeConflict(){
  syncSelectionBannerAndPills();
  if(!startInput.value || startInput.value.slice(0,10)!==calendarLoadedDate){showTimeConflict('');return;}
  const start=Date.parse(startInput.value+'+08:00');
  const busy=findCalendarConflict(start,Number(durationInput.value)*60000);
  showTimeConflict(busy?'该时段已有其他会议或处于会后缓冲，请选择空闲时段。占用时间：'
    +beijingTime.format(new Date(busy.start))+' 至 '+beijingTime.format(new Date(busy.end))+'（北京时间，含会后缓冲）。':'');
}
function syncSelectedSlots(){
  syncSelectionBannerAndPills();
  if(!calendarSlots)return;
  const active=Boolean(startInput.value)&&startInput.value.slice(0,10)===calendarDate;
  const startMs=active?Date.parse(startInput.value+'+08:00'):NaN;
  const durationMs=Math.max(30,Number(durationInput.value||30))*60000;
  const endMs=startMs+durationMs;
  calendarSlots.querySelectorAll('button[data-slot-start]').forEach(button=>{
    const slotMs=Number(button.dataset.slotStart);
    const selected=active&&(slotMs===startMs||(slotMs>startMs&&slotMs<endMs));
    button.classList.toggle('selected',selected);
    button.setAttribute('aria-pressed',selected?'true':'false');
  });
}
function clearSlotDragPreview(){
  calendarSlots?.querySelectorAll('button.drag-preview').forEach(button=>button.classList.remove('drag-preview'));
}
function updateSlotDragPreview(){
  if(!slotDragState||!calendarSlots)return;
  const minIdx=Math.min(slotDragState.anchorIdx,slotDragState.currentIdx);
  const maxIdx=Math.max(slotDragState.anchorIdx,slotDragState.currentIdx);
  calendarSlots.querySelectorAll('button[data-slot-index]').forEach(button=>{
    const idx=Number(button.dataset.slotIndex);
    button.classList.toggle('drag-preview',idx>=minIdx&&idx<=maxIdx);
  });
  if(maxIdx>minIdx){
    const spanSlots=Math.min(8,maxIdx-minIdx);
    const endIdx=Math.min(48,minIdx+spanSlots);
    const endLabel=endIdx===48?'次日 00:00':slotTime(endIdx);
    calendarStatus.textContent='正在选择：'+calendarDate+' '+slotTime(minIdx)+'–'+endLabel+'（'+formatDurationLabel(spanSlots*30)+'）';
  }else{
    calendarStatus.textContent='已按下 '+calendarDate+' '+slotTime(minIdx)+'，拖动可选择连续时段';
  }
}
function finishSlotDrag(){
  if(!slotDragState)return;
  const {anchorIdx,currentIdx,date}=slotDragState;
  slotDragState=null;
  clearSlotDragPreview();
  if(date!==calendarDate)return;
  const minIdx=Math.min(anchorIdx,currentIdx);
  const maxIdx=Math.max(anchorIdx,currentIdx);
  const startTime=slotTime(minIdx);
  startInput.value=calendarDate+'T'+startTime;
  if(maxIdx>minIdx){
    const spanSlots=Math.min(8,maxIdx-minIdx);
    const durationMinutes=spanSlots*30;
    durationInput.value=String(durationMinutes);
    syncEnd();
    updateTimeConflict();
    syncSelectedSlots();
    saveMeetingDraft();
    const endText=endInput?.value?endInput.value.slice(11,16):slotTime(Math.min(47,minIdx+spanSlots));
    calendarStatus.textContent='已选择 '+calendarDate+' '+startTime+'–'+endText+'（'+formatDurationLabel(durationMinutes)+'，北京时间）';
  }else{
    syncEnd();
    updateTimeConflict();
    syncSelectedSlots();
    saveMeetingDraft();
    calendarStatus.textContent='已选择 '+calendarDate+' '+startTime+'（北京时间）';
  }
}
window.addEventListener('pointerup',finishSlotDrag);
window.addEventListener('pointercancel',()=>{if(slotDragState){slotDragState=null;clearSlotDragPreview();}});
function renderCalendarMonth(){
  const [year,month]=calendarMonth.split('-').map(Number);calendarDays.replaceChildren();
  const todayDate=new Date(Date.now()+8*60*60*1000).toISOString().slice(0,10);
  document.getElementById('calendar-today-label').textContent='今天是北京时间 '+todayDate+'；灰色日期已过，不能预约。';
  document.getElementById('calendar-month').textContent=year+'年'+month+'月';
  ['日','一','二','三','四','五','六'].forEach(day=>{const span=document.createElement('span');span.textContent=day;calendarDays.appendChild(span);});
  const first=new Date(Date.UTC(year,month-1,1)).getUTCDay(),count=new Date(Date.UTC(year,month,0)).getUTCDate();
  for(let i=0;i<first;i++)calendarDays.appendChild(document.createElement('span'));
  for(let d=1;d<=count;d++){const date=calendarMonth+'-'+String(d).padStart(2,'0');const button=document.createElement('button');button.type='button';button.textContent=date===todayDate?'今天 '+d:d;button.className=(date===calendarDate?'selected ':'')+(date===todayDate?'today':'');button.disabled=date<todayDate;button.title=button.disabled?'过去日期不能预约':(date===todayDate?'今天（北京时间）':'选择 '+date);button.onclick=()=>{calendarDate=date;calendarMonth=date.slice(0,7);startInput.value=date+'T'+(startInput.value.slice(11)||'09:00');syncEnd();renderCalendarMonth();loadCalendar();};calendarDays.appendChild(button);}
}
function renderCalendarSlots(){
  updateTimeConflict();
  calendarSlots.replaceChildren();
  if(!calendarDate)return;
  const slotButtons=[];
  const earlySelected=Boolean(startInput.value)&&startInput.value.slice(0,10)===calendarDate&&startInput.value.slice(11,16)<'08:00';
  const sections=[
    {label:'凌晨 00:00–07:30',startIdx:0,endIdx:15,collapsible:true,open:showEarlySlots||earlySelected},
    {label:'上午 08:00–11:30',startIdx:16,endIdx:23,collapsible:false,open:true},
    {label:'下午 12:00–17:30',startIdx:24,endIdx:35,collapsible:false,open:true},
    {label:'晚间 18:00–23:30',startIdx:36,endIdx:47,collapsible:false,open:true},
  ];
  for(let i=0;i<48;i++){
    const time=slotTime(i),value=calendarDate+'T'+time;
    const start=new Date(value+'+08:00').getTime();
    const conflict=calendarLoadedDate===calendarDate && findCalendarConflict(start,30*60000);
    const occupiedMeeting=conflict && findCalendarMeeting(start,30*60000);
    const past=start<=Date.now();
    const button=document.createElement('button');
    button.type='button';
    button.textContent=time;
    button.dataset.slotIndex=String(i);
    button.dataset.slotTime=time;
    button.dataset.slotStart=String(start);
    button.className=past?'past':(occupiedMeeting?'busy':(conflict?'buffer':''));
    button.disabled=!!conflict||past||startInput.disabled;
    if(conflict)button.title=(occupiedMeeting?'会议已占用：':'会后缓冲保护：')+new Date(conflict.start).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})+' 至 '+new Date(conflict.end).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'});
    button.addEventListener('pointerdown',event=>{
      if(button.disabled)return;
      if(event.pointerType==='touch'){
        event.preventDefault();
        if(touchAnchorSlot && touchAnchorSlot.date===calendarDate && i>touchAnchorSlot.index){
          const step=1;
          let allOk=true;
          for(let k=touchAnchorSlot.index;k<=i;k+=step){
            if(!slotButtons[k]||slotButtons[k].disabled){allOk=false;break;}
          }
          if(allOk){
            const spanSlots=Math.min(8,i-touchAnchorSlot.index);
            const startTime=slotTime(touchAnchorSlot.index);
            const durationMinutes=spanSlots*30;
            startInput.value=calendarDate+'T'+startTime;
            durationInput.value=String(durationMinutes);
            syncEnd();updateTimeConflict();syncSelectedSlots();saveMeetingDraft();
            const endText=endInput?.value?endInput.value.slice(11,16):slotTime(Math.min(47,touchAnchorSlot.index+spanSlots));
            calendarStatus.textContent='已选择 '+calendarDate+' '+startTime+'–'+endText+'（'+formatDurationLabel(durationMinutes)+'，北京时间）';
            touchAnchorSlot=null;
            return;
          }
        }
        touchAnchorSlot={index:i,date:calendarDate};
        startInput.value=value;
        syncEnd();updateTimeConflict();syncSelectedSlots();saveMeetingDraft();
        calendarStatus.textContent='已选开始时间 '+calendarDate+' '+time+'；再轻点稍晚时段可快捷设为结束时间';
        return;
      }
      if(event.button!==0)return;
      touchAnchorSlot=null;
      event.preventDefault();
      slotDragState={anchorIdx:i,currentIdx:i,date:calendarDate,x:event.clientX,y:event.clientY};
      updateSlotDragPreview();
    });
    button.addEventListener('pointerenter',event=>{
      if(!slotDragState||slotDragState.date!==calendarDate)return;
      // A wrapping status message can move the grid under a stationary pointer.
      if(event.clientX===slotDragState.x&&event.clientY===slotDragState.y)return;
      slotDragState.x=event.clientX;
      slotDragState.y=event.clientY;
      const step=i>=slotDragState.anchorIdx?1:-1;
      let validEnd=slotDragState.anchorIdx;
      for(let idx=slotDragState.anchorIdx;idx!==i+step;idx+=step){
        if(!slotButtons[idx]||slotButtons[idx].disabled)break;
        if(Math.abs(idx-slotDragState.anchorIdx)>8)break;
        validEnd=idx;
      }
      if(slotDragState.currentIdx!==validEnd){
        slotDragState.currentIdx=validEnd;
        updateSlotDragPreview();
      }
    });
    button.addEventListener('keydown',event=>{
      if(event.key==='Enter'||event.key===' '){
        event.preventDefault();
        if(button.disabled)return;
        startInput.value=value;
        syncEnd();
        updateTimeConflict();
        syncSelectedSlots();
        saveMeetingDraft();
        calendarStatus.textContent='已选择 '+calendarDate+' '+time+'（北京时间）';
      }
    });
    slotButtons.push(button);
  }
  for(const sec of sections){
    const wrapper=document.createElement('div');
    wrapper.className='slot-section';
    const head=document.createElement('div');
    head.className='slot-section-head';
    const titleSpan=document.createElement('span');
    titleSpan.textContent=sec.label;
    head.appendChild(titleSpan);
    const grid=document.createElement('div');
    grid.className='slot-section-grid calendar-slots';
    grid.hidden=!sec.open;
    if(sec.collapsible){
      const toggleBtn=document.createElement('button');
      toggleBtn.type='button';
      toggleBtn.className='slot-early-toggle';
      toggleBtn.textContent=sec.open?'收起凌晨时段':'展开凌晨时段';
      toggleBtn.onclick=()=>{
        showEarlySlots=!grid.hidden?false:true;
        grid.hidden=!showEarlySlots;
        toggleBtn.textContent=showEarlySlots?'收起凌晨时段':'展开凌晨时段';
      };
      head.appendChild(toggleBtn);
    }
    for(let i=sec.startIdx;i<=sec.endIdx;i++)grid.appendChild(slotButtons[i]);
    wrapper.append(head,grid);
    calendarSlots.appendChild(wrapper);
  }
  syncSelectedSlots();
}
function showCalendarAvailability(available, message = '') {
  if (availabilityNotice) {
    availabilityNotice.textContent = message;
    availabilityNotice.hidden = !message;
  }
  if (busyLegend) busyLegend.hidden = !available;
  if (bufferLegend) bufferLegend.hidden = !available || !(calendarBuffer > 0);
  if (nextFree) nextFree.hidden = !available || !canBook;
}
async function loadCalendar(){
  const request=++calendarRequest;
  calendarSlots.replaceChildren();
  calendarLoadedDate='';
  updateTimeConflict();
  calendarStatus.textContent='';
  if(!calendarDate){calendarStatus.textContent='请选择预约日期。';return;}
  if (!canReadCalendar) {
    showCalendarAvailability(false, '当前无法查看占用情况。可先选择日期和时间。');
    renderCalendarSlots();
    return;
  }
  showCalendarAvailability(false);
  calendarStatus.textContent='正在加载占用时段…';
  try{
    const params=new URLSearchParams({date:calendarDate});
    if(form?.dataset?.teamId)params.set('team_id',form.dataset.teamId);
    if(form?.dataset?.credentialId)params.set('credential_id',form.dataset.credentialId);
    const r=await timedFetch('/api/meeting/calendar?'+params.toString(),{cache:'no-store'});
    if(r.status===409){
      const errData=await r.json().catch(()=>({}));
      if(errData?.code==='scope_changed'){
        showCalendarAvailability(false,'当前团队或会议账号已变更，正在刷新页面…');
        setTimeout(()=>location.reload(),400);
        return;
      }
    }
    if(!r.ok)throw new Error();
    const data=await r.json();
    if(request!==calendarRequest)return;
    if (data.date !== calendarDate || !Array.isArray(data.busy)) throw new Error();
    calendarBusy=data.busy;
    calendarMeetings=Array.isArray(data.meetings)?data.meetings:data.busy;
    calendarBuffers=Array.isArray(data.buffers)?data.buffers:[];
    calendarBuffer=data.buffer_minutes;
    calendarLoadedDate=data.date;
    showCalendarAvailability(true);
    const nextDay=Date.parse(calendarDate+'T00:00:00+08:00')+86400000;
    const dailyBusy=calendarBusy.filter(b=>Date.parse(b.start)<nextDay);
    calendarStatus.textContent=calendarDate+' · '+dailyBusy.length+' 个占用时段（含会后缓冲 '+calendarBuffer+' 分钟）'
      +(dailyBusy.length?'：'+dailyBusy.map(b=>beijingTime.format(new Date(b.start))+'–'+beijingTime.format(new Date(b.end))).join('、'):'');
    renderCalendarSlots();
  }catch(_e){
    if(request!==calendarRequest)return;
    calendarLoadedDate='';
    calendarStatus.textContent='';
    showCalendarAvailability(false, canBook
      ? '本站暂无占用记录，提交时会再次检查账号冲突。'
      : '暂无占用数据，可继续选时间。');
    renderCalendarSlots();
  }
}
function moveMonth(delta){const [y,m]=calendarMonth.split('-').map(Number);const d=new Date(Date.UTC(y,m-1+delta,1));calendarMonth=d.toISOString().slice(0,7);renderCalendarMonth();}
document.getElementById('calendar-today')?.addEventListener('click',()=>{const t=new Date(Date.now()+8*60*60*1000).toISOString().slice(0,10);calendarDate=t;calendarMonth=t.slice(0,7);renderCalendarMonth();loadCalendar();});
function freeCalendarSlots() {
  const durMs=Math.max(30,Number(durationInput?.value||30))*60000;
  const earliest = Date.now();
  const available = [];
  for(let i=0;i<48;i++){
    const start=calendarSlotStart(i);
    if(start>earliest && !findCalendarConflict(start,durMs)) available.push(i);
  }
  return available;
}
function calendarSlotStart(index) {
  return Date.parse(calendarDate+'T'+slotTime(index)+'+08:00');
}
function chooseFreeCalendarSlot(index) {
  const time = slotTime(index);
  if(index<16)showEarlySlots=true;
  startInput.value=calendarDate+'T'+time;
  syncEnd();
  renderCalendarSlots();
  saveMeetingDraft();
  calendarStatus.textContent='已选中空闲时段：'+calendarDate+' '+time+'（'+formatDurationLabel(Number(durationInput.value))+'）';
}
nextFree?.addEventListener('click',()=>{
  if(!canBook||!calendarDate||calendarLoadedDate!==calendarDate||startInput.disabled)return;
  const [index] = freeCalendarSlots();
  if (index !== undefined) {
    chooseFreeCalendarSlot(index);
  } else {
    calendarStatus.textContent='当天剩余时段暂无连续空闲，可切换到明天或其它日期。';
  }
});
document.getElementById('calendar-prev')?.addEventListener('click',()=>moveMonth(-1));document.getElementById('calendar-next')?.addEventListener('click',()=>moveMonth(1));
startInput.addEventListener('change',()=>{
  calendarDate=startInput.value.slice(0,10);
  if(calendarDate){calendarMonth=calendarDate.slice(0,7);renderCalendarMonth();}
  if(calendarDate&&calendarDate===calendarLoadedDate){
    updateTimeConflict();
    syncSelectedSlots();
  }else{
    loadCalendar();
  }
});
durationInput.addEventListener('change',()=>{updateTimeConflict();syncSelectedSlots();});
mode.addEventListener('change',()=>{updateTimeConflict();syncSelectedSlots();});
if(calendarDate){renderCalendarMonth();loadCalendar();}
document.getElementById('clear-meeting-history-form')?.addEventListener('submit',async e=>{e.preventDefault();const button=document.getElementById('clear-meeting-history');button.disabled=true;try{const r=await fetch('/api/meeting/history/clear',{method:'POST',headers:{'X-CSRFToken':csrf,'X-Requested-With':'XMLHttpRequest'}});if(!r.ok)throw new Error();const j=await r.json();sessionStorage.setItem('meeting-cleared','已清除 '+j.hidden_count+' 条历史，管理员仍可查看。');location.reload();}catch(_e){msg.className='alert alert-danger';msg.textContent='历史清除未完成，请稍后重试。';button.disabled=false;}});
const cleared=sessionStorage.getItem('meeting-cleared');if(cleared){sessionStorage.removeItem('meeting-cleared');msg.className='alert alert-success';msg.textContent=cleared;}

const riskHealth=document.getElementById('meeting-risk-health');
if(riskHealth)timedFetch('/admin/meeting-health',{cache:'no-store'}).then(r=>{if(!r.ok)throw new Error();return r.json();}).then(j=>{
  const acct=j.active_account;
  const acctInfo=acct?` · 账号 ${acct.account_label||'未命名'}（今日 ${acct.today_created_count||0}/${j.limits.daily_create_limit} 场`+(acct.last_error_code?` · 最近异常：${acct.last_error_message||acct.last_error_code}`:'')+'）':'';
  riskHealth.textContent='账号保护：'+(j.protection_enabled?'已启用':'未启用')+' · 待处理 '+j.active_tasks+' 条 · 最近24小时异常 '+j.last_24h_risk_events+' 条'+acctInfo+'。新建请求间隔至少 '+j.limits.cooldown_seconds+' 秒，账号级每日安全上限 '+j.limits.daily_create_limit+' 场。';
}).catch(()=>riskHealth.textContent='保护状态暂不可读取，请刷新页面重试。');

document.getElementById('series-end-mode')?.addEventListener('change',e=>{const until=e.target.value==='until';document.getElementById('series-count-group').hidden=until;document.getElementById('series-until-group').hidden=!until;});
