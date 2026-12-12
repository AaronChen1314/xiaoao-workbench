(() => {
  'use strict';
  const $=id=>document.getElementById(id);let state=null,busy=false,pageClosing=false;const pageControllers=new Set();
  if(typeof window!=='undefined'&&typeof window.addEventListener==='function')window.addEventListener('pagehide',()=>{pageClosing=true;for(const c of pageControllers)c.abort();pageControllers.clear();});
  const labels={active:'运行中',inactive:'未运行',failed:'失败',unknown:'未知',activating:'启动中',deactivating:'停止中'};
  const lanes={qq:'QQ 会议通知',mail:'会议邮件',secretary:'个人秘书'};
  const units={'meeting-web-stage.service':'邮件与会议网站','portal-web-stage.service':'科研门户','qq-worker-stage.service':'会议后台',
    'meeting-unified-worker.service':'统一异步后台','meeting-monitor-daemon.service':'轻量系统监控',
    'qq-gateway-stage.service':'QQ 网关','secretary-worker-stage.service':'秘书独立通道','notification-worker-stage.service':'通知独立通道','meeting-provider-proxy.service':'模型与语音限流'};
  const date=v=>v?new Date(v).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'}):'暂无记录';
  const mib=v=>typeof v==='number'?Math.round(v/1048576)+' MiB':'未采集';
  function note(text,error=false){$('system-feedback').textContent=text;$('system-feedback').dataset.error=String(error);}
  function item(list,text,detail){const li=document.createElement('li'),title=document.createElement('div');title.textContent=text;li.append(title);if(detail){const small=document.createElement('small');small.className='muted';small.textContent=detail;li.append(small);}list.append(li);return li;}
  async function api(path,body){if(pageClosing)throw new Error('页面已离开');const c=new AbortController();pageControllers.add(c);const timer=setTimeout(()=>c.abort(),40000);try{
    const r=await fetch('/api/system/'+path,{method:body?'POST':'GET',signal:c.signal,credentials:'same-origin',
      headers:body?{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content}:{},body:body?JSON.stringify(body):undefined});
    if(r.redirected)throw new Error('登录已过期，请重新登录。');
    if(!r.ok && !r.headers.get('Content-Type')?.includes('json'))throw new Error(r.status===403?'无权执行此操作。':'请求未完成，请重试。');
    const value=await r.json();if(!r.ok)throw new Error(value.error||'操作未完成。');return value;
  }finally{clearTimeout(timer);pageControllers.delete(c);}}
  function renderAttention() {
    const list = $('system-attention');
    list.replaceChildren();
    const add = (message, id, label, impact, timeLabel, when) => {
      const row = item(list, message, '影响：' + impact + ' · ' + timeLabel + '：' + date(when));
      const link = document.createElement('a');
      link.href = '#' + id;
      link.textContent = label;
      link.addEventListener('click', () => {
        const target = $(id);
        target.open = true;
        target.querySelector('summary').focus({preventScroll:true});
      });
      row.append(link);
    };
    const sampled = state.checked_at && Number.isFinite(state.runtime.age_seconds)
      ? Date.parse(state.checked_at) - state.runtime.age_seconds * 1000 : null;
    const down = Object.entries(state.runtime.services || {}).filter(([, row]) => ['inactive', 'failed'].includes(row.state));
    if (state.runtime.state === 'current' && down.length) {
      add(`有 ${down.length} 个服务未运行`, 'system-services-card', '查看服务',
        down.map(([unit]) => units[unit] || unit).join('、'), '采样于', sampled);
    }
    if (state.worker.state === 'recovering') add('后台执行通道需要检查', 'system-services-card', '查看后台进度',
      '预约、秘书或通知后台', '检查于', state.checked_at);
    if (state.notifications_paused) add('通知已暂停', 'system-queues-card', '查看通知队列', '全站待发送通知', '读取于', state.checked_at);
    if (state.qq.state === 'checked' && state.qq.connected === false) add('QQ 最近检查未连接', 'system-services-card', '查看连接',
      'QQ 对话及通知', '检查于', state.qq.checked_at);
    if (state.oauth.last_recorded_authenticated === false) add('会议授权最近记录无效', 'system-services-card', '查看授权',
      '腾讯会议远端操作', '记录于', state.oauth.checked_at);
    const actionable = state.failures.filter(row => row.retry_allowed || row.needs_review);
    if (actionable.length) {
      const latest = actionable.reduce((a, b) => (b.attempt_started_at || '') > (a.attempt_started_at || '') ? b : a);
      const scope = state.can_operate ? '全站' : '本团队';
      add(`近期有 ${actionable.length} 条通知需要检查`, 'system-failures-card', '查看通知记录',
        scope + ' · ' + [...new Set(actionable.map(row => lanes[row.lane]))].join('、'),
        latest.attempt_started_at ? '最近尝试开始于' : '读取于', latest.attempt_started_at || state.checked_at);
    }
    if (['stale','failed','unverified'].includes(state.runtime.backup?.state)) {
      const b=state.runtime.backup;
      add('备份需要检查'+(b.last_error_code?'（'+b.last_error_code+'）':''), 'system-services-card', '查看备份',
        b.last_error_summary || '数据恢复', '最近尝试于', (b.last_attempt_at || b.last_backup_at) ? (b.last_attempt_at || b.last_backup_at) * 1000 : null);
    }
    if (state.runtime.state !== 'current') add('资源采样暂不可用或已过期', 'system-resources-card', '查看采样',
      '资源状态暂待核实', '上次采样于', sampled);
    else if (state.runtime.pressure_detected) add('检测到持续内存压力', 'system-resources-card', '查看资源',
      '服务器资源与处理并发', '采样于', sampled);
    if (!list.childElementCount) item(list, '暂无待处理事项。');
  }
  function render(){
    renderAttention();
    const services=$('system-services');services.replaceChildren();
    for(const [unit,row] of Object.entries(state.runtime.services||{}))item(services,`${units[unit]||unit}：${labels[row.state]||'未知'}`,`当前 ${mib(row.memory_current)}；观测峰值 ${mib(row.observed_peak)}；异常重启 ${row.restarts??'未采集'}`);
    item(services,'Worker：'+({healthy:'最近进度正常',recovering:'恢复中',unknown:'未知',unconfigured:'未配置'}[state.worker.state]||'待核实'),state.worker.stalled_lanes?.length?'停滞通道：'+state.worker.stalled_lanes.join('、'):'');
    const qqConnection=state.qq.state==='checked'?(state.qq.connected?'最近检查已连接':'最近检查未连接'):'尚未证实当前连接';
    const qqEvidence=state.qq.inbound_evidence==='observed'?'最近入站：'+date(state.qq.last_inbound_at):'尚无入站消息回执';
    const qqOutbound=state.qq.outbound_evidence==='observed'?'最近出站：'+date(state.qq.last_outbound_at):'尚无出站消息回执';
    item(services,'QQ 机器人：'+qqConnection,'官方 health 检查时间：'+date(state.qq.checked_at)+'；'+qqEvidence+'；'+qqOutbound+'。连接状态不能代替消息送达回执。');
    item(services,'会议 OAuth：'+(state.oauth.last_recorded_authenticated===true?'最近记录有效':state.oauth.last_recorded_authenticated===false?'最近记录无效':'尚未检查'),'记录时间：'+date(state.oauth.checked_at));
    item(services,`邮件服务：管理范围内 ${state.mail.configured_accounts} 个邮箱`,'依据最近 30 天的真实提取记录，不额外连接邮箱。');
    const fetchOutcome={success:'最近提取成功',not_found:'最近连接正常，未找到验证码',failed:'最近提取失败',unknown:'最近结果待核实'};
    item(services,'邮件提取：'+(fetchOutcome[state.mail.last_fetch_outcome]||'尚无记录'),
      '记录时间：'+date(state.mail.last_fetch_at)+(state.mail.last_fetch_at&&!state.mail.recent_record?'（超过 24 小时）':'')+'；最近连接成功：'+date(state.mail.last_success_at)+'。历史记录不代表当前连接状态。');
    item(services,'SMTP：'+(state.mail.smtp_configured?'配置已填写':'配置不完整'),'连接状态以主动检查结果为准。');
    const backup=state.runtime.backup;
    if(backup){
      const errSuffix=backup.last_error_code?`；最近异常：${backup.last_error_code}${backup.last_error_summary?' ('+backup.last_error_summary+')':''}`:'';
      item(services,'加密备份：'+({verified:'最近备份已校验',stale:'最近备份已超时',failed:'任务失败',running:'正在备份',unverified:'备份未校验',unavailable:'尚未证实'}[backup.state]||'尚未证实'),
        '最近备份：'+date(backup.last_backup_at?backup.last_backup_at*1000:null)+'；大小 '+mib(backup.archive_bytes)+errSuffix);
      item(services,'隔离恢复演练：'+(backup.full_restore_verified?'最近一次已通过':'尚未证实'),
        '检查时间：'+date(backup.last_restore_check_at?backup.last_restore_check_at*1000:null)+'；备份校验不能替代恢复演练。');
    }
    const resources=$('system-resources');resources.replaceChildren();const h=state.runtime.host;
    item(resources,'采样：'+(state.runtime.state==='current'?'最近 '+state.runtime.age_seconds+' 秒':state.runtime.state==='stale'?'已过期':'不可用'));
    item(resources,`内存可用 ${mib(h.memory_available)} / ${mib(h.memory_total)}`,`Swap 已用 ${mib(h.swap_used)}；磁盘可用 ${mib(h.disk_free)}`);
    item(resources,'CPU：'+(h.cpu_percent==null?'未采集':h.cpu_percent+'%'),`入站 ${h.network_received_per_second??'未采集'} B/s；出站 ${h.network_sent_per_second??'未采集'} B/s`);
    item(resources,state.runtime.state!=='current'?'尚无有效资源数据':state.runtime.pressure_detected?'检测到持续内存压力':'最近采样未见持续内存压力',state.runtime.warnings?.join('、'));
    const transport=state.runtime.provider_transport;
    if(transport?.state==='current'){
      for(const [kind,label] of [['model','模型'],['stt','语音识别']])item(resources,`${label}：执行中 ${transport.active[kind]??'未知'} / 上限 ${transport.limits[kind]??'未知'}`,`排队 ${transport.queued[kind]??'未知'}；峰值并发 ${transport.peak_active[kind]??'未知'}；完成 ${transport.completed[kind]??'未知'}；失败 ${transport.errors[kind]??'未知'}`);
      for(const [kind,label] of [['model','模型'],['stt','语音识别']]){
        const last=transport.last_result?.[kind];if(!last)continue;
        item(resources,`${label}最近传输：${last.failed?'失败':'完成'}${last.elapsed_ms==null?'':` · ${last.elapsed_ms} ms`}`,
          `${date(last.at*1000)}${last.error_code?' · '+last.error_code:''}；仅为一次供应商物理请求，不是 QQ 整体耗时。`);
      }
      item(resources,transport.throttled?'模型请求已使用保守并发预算':'模型与语音限流运行中','活动计数来自实际传输，随资源采样更新。');
    }else item(resources,'模型与语音实际并发：暂不可用','预算建议不作为限流生效的证据。');
    for(const [kind,label] of [['weather','天气查询'],['notification','通知批次']]){
      const lane=state.runtime.shared_io?.[kind];
      item(resources,label+'：'+(lane?.state==='current'?`执行中 ${lane.active??'未知'} / 上限 ${lane.limit??'未知'}`:'尚未采集'),lane?.state==='current'?`跨进程物理锁；已结束 ${lane.completed??'未知'} 次；未获名额的持久任务留在数据库队列。`:'并发以实际共享锁状态为准。');
    }
    const queues=$('system-queues');queues.replaceChildren();for(const [lane,row] of Object.entries(state.queues))item(queues,`${lanes[lane]}：待处理 ${row.pending}`,'最近成功：'+date(row.last_success_at)+(row.note?'\n'+row.note:''));
    $('system-pause-state').textContent=state.notifications_paused?'后续通知已暂停':'通知正常处理';$('system-pause').textContent=state.notifications_paused?'恢复通知':'暂停通知';
    $('system-pause').disabled=!state.can_operate;document.querySelectorAll('[data-check]').forEach(b=>b.disabled=!state.can_operate);
    const failures = $('system-failures');
    failures.replaceChildren();
    const groups = [
      ['可重试', row => row.retry_allowed],
      ['待核实', row => row.needs_review],
      ['不可重试', row => !row.retry_allowed && !row.needs_review && !row.expired],
      ['已过期', row => row.expired],
    ];
    for (const [label, matches] of groups) {
      const rows = state.failures.filter(matches);
      if (!rows.length) continue;
      const section = document.createElement('li');
      const heading = document.createElement('h3');
      heading.textContent = `${label}（${rows.length}）`;
      const list = document.createElement('ul');
      section.append(heading, list);
      failures.append(section);
      for (const row of rows) {
        const details = `${row.detail} · 尝试 ${row.attempts} 次 · 计划 ${date(row.scheduled_at)}`
          + (row.attempt_started_at ? ' · 尝试开始于 '+date(row.attempt_started_at) : '');
        const entry = item(list, `${lanes[row.lane]} #${row.id} · ${row.error_code || '无错误码'}`, details);
        if (!row.retry_allowed) continue;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn';
        button.textContent = '重试此通知';
        button.onclick = () => run(async () => {
          const result = await api('retry', {lane:row.lane, id:row.id});
          try {
            await load();
            note(result.message);
          } catch {
            button.remove();
            note(result.message + ' 列表刷新失败，请刷新后核对。');
          }
        });
        entry.append(button);
      }
    }
    if (!state.failures.length) item(failures,'暂无失败或结果未知的通知。');
    const progress = $('system-retry-progress');
    progress.replaceChildren();
    const retryLabels = {
      queued: '已重新排队', sending: '发送中', sent: '已发送', failed: '仍失败',
      review: '待核实', paused: '已暂停', superseded: '已失效', fallback: '已转邮件兜底',
    };
    for (const row of state.retry_progress || []) {
      const detail = '重新排队于 ' + date(row.requeued_at)
        + (row.sent_at && row.state === 'sent' ? ' · 发送于 ' + date(row.sent_at) : '');
      item(progress, `${lanes[row.lane]} #${row.id} · ${retryLabels[row.state]}`, detail);
    }
    if (!progress.children.length) item(progress, '近 7 天暂无可显示的重试记录。');
    renderProbes(state.probes||{});
  }
  function renderProbes(probes){const names={oauth:'会议授权',smtp:'SMTP',qq:'QQ 网关'};const status={authenticated:'授权有效',unverified:'尚未证实',connected:'连接检查成功',failed:'检查失败',gateway_reachable:'网关可达，QQ 平台连接仍待核实',unreachable:'无法连接网关'};
    $('system-probes').textContent=Object.entries(probes).map(([key,row])=>`${names[key]}：${status[row.state]||'待核实'}${row.error_code?'（'+row.error_code+'）':''} · ${date(row.checked_at)}`).join('\n');}
  async function load(){state=await api('status');render();note('');}
  async function run(action){if(busy)return;busy=true;document.querySelectorAll('#system-center button').forEach(b=>b.disabled=true);try{await action();}catch(e){if(!state){const list=$('system-attention');list.replaceChildren();item(list,'状态读取失败，请使用刷新状态重试。');}note(e.name==='AbortError'?'检查超时，请刷新核实状态后重试。':e.message,true);}finally{busy=false;document.querySelectorAll('#system-center button').forEach(b=>b.disabled=false);$('system-pause').disabled=!state?.can_operate;document.querySelectorAll('[data-check]').forEach(b=>b.disabled=!state?.can_operate);}}
  $('system-refresh').onclick=()=>run(load);
  const copySummaryBtn=$('system-copy-summary');
  if(copySummaryBtn)copySummaryBtn.onclick=async()=>{
    if(!state){note('状态尚未加载，请先刷新。',true);return;}
    const lines=[
      `检查时间：${date(state.checked_at)}`,
      '服务状态：'+Object.entries(state.runtime?.services||{}).map(([u,r])=>`${units[u]||u}=${labels[r.state]||r.state}`).join('；'),
      `Worker：${state.worker?.state||'unknown'}；通知暂停：${state.notifications_paused?'是':'否'}`,
      '队列待处理：'+Object.entries(state.queues||{}).map(([k,v])=>`${lanes[k]||k}=${v.pending}`).join('；'),
      `异常/待核实通知：${(state.failures||[]).length} 条`+((state.failures||[]).length?'（'+state.failures.slice(0,5).map(x=>`#${x.id}:${x.error_code||x.status}`).join(', ')+'）':''),
    ];
    try{
      await navigator.clipboard.writeText(lines.join('\n'));
      note('已复制系统诊断摘要。');
    }catch(_e){
      note('浏览器未允许自动复制，请手动复制或刷新后再试。',true);
    }
  };
  $('system-pause').onclick=()=>run(async()=>{const r=await api('notifications',{paused:!state.notifications_paused});await load();note(r.message);});
  document.querySelectorAll('[data-check]').forEach(b=>b.onclick=()=>run(async()=>{const r=await api('check/'+b.dataset.check,{});state.probes||={};state.probes[b.dataset.check]=r;renderProbes(state.probes);note('检查已完成；状态见服务与授权。');}));
  run(load);
})();
