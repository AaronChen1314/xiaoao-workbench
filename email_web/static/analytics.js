/* Native canvas charts: no external library, no polling. */
(() => {
  const form = document.getElementById('analytics-filters');
  if (!form) return;
  const labels = {attempts:'提取尝试',success:'成功',not_found:'未找到',failure:'失败',busy:'并发拦截',cooldown:'冷却拦截',active_users:'活跃用户',anomaly:'异常登录',test_success:'连接测试成功',test_failure:'连接测试失败'};
  const darkColors = {success:'#71d9b0',not_found:'#b8c7dc',failure:'#ff8989',busy:'#c8a5ff',cooldown:'#81c4ff',attempts:'#f2d27e',anomaly:'#ffb580',test_success:'#92d7ce',test_failure:'#f69ecb',active_users:'#71d9b0'};
  const lightColors = {success:'#047857',not_found:'#475569',failure:'#b91c1c',busy:'#6d28d9',cooldown:'#0369a1',attempts:'#b45309',anomaly:'#c2410c',test_success:'#0f766e',test_failure:'#be185d',active_users:'#047857'};
  const isLightTheme = () => document.documentElement.dataset.siteTheme === 'light';
  const palette = () => isLightTheme() ? lightColors : darkColors;
  const visibleKeys = new Set(['success','not_found','failure','busy','cooldown']);
  let busy = false, current = null, activeController = null;
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') window.addEventListener('pagehide', () => activeController?.abort());
  const monthKeys = ['attempts','success','not_found','failure','busy','cooldown','anomaly','test_success','test_failure'];
  const valueText = value => value == null ? '暂无可靠数据' : String(value);
  const percent = value => value == null ? '暂无数据' : `${value.toFixed(2)}%`;
  const mode = form.elements.mode;
  const localMonth = new Intl.DateTimeFormat('sv-SE', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit'}).format(new Date());
  form.elements.year.value = localMonth.slice(0,4);
  form.elements.start_month.value = localMonth.slice(0,4) + '-01';
  form.elements.end_month.value = localMonth;
  [form.elements.start_month,form.elements.end_month].forEach(input=>input.max=localMonth);
  function updateRange() {
    form.querySelectorAll('[data-range]').forEach(label => {
      label.hidden = label.dataset.range !== mode.value;
      label.querySelectorAll('input,select').forEach(input => {input.disabled=label.hidden;input.required=!label.hidden;});
    });
  }
  mode.addEventListener('change', updateRange); updateRange();
  function draw(canvas, keys) {
    if (!current || !canvas || !current.has_data) return;
    const rows = current.series, width = Math.max(280, canvas.clientWidth);
    const height = canvas.id === 'analytics-fetch-chart' ? 260 : 220, scale = window.devicePixelRatio || 1;
    canvas.width = width * scale; canvas.height = height * scale; canvas.style.height = height + 'px';
    const ctx = canvas.getContext('2d'); ctx.scale(scale, scale);
    const left = 40, right = width - 14, top = 20, bottom = height - 35;
    const max = Math.max(1, ...rows.flatMap(row => keys.map(key => row[key] || 0)));
    const colors = palette();
    const gridStroke = isLightTheme() ? 'rgba(15,23,42,0.12)' : 'rgba(255,255,255,.1)';
    const axisFill = isLightTheme() ? '#334155' : '#b8c7dc';
    ctx.font = '11px sans-serif';
    for (let i = 0; i <= 4; i++) {
      const y = bottom - i * (bottom-top)/4;
      ctx.strokeStyle = gridStroke; ctx.beginPath(); ctx.moveTo(left,y); ctx.lineTo(right,y); ctx.stroke();
      ctx.fillStyle = axisFill; ctx.fillText((max*i/4).toFixed(max<4 ? 1 : 0),3,y+4);
    }
    const x = i => left + i * (right-left)/(rows.length-1 || 1);
    keys.forEach(key => {
      ctx.strokeStyle = colors[key]; ctx.lineWidth = 2; ctx.beginPath();
      let connected = false;
      rows.forEach((row,i) => { if (row[key] == null) {connected=false;return;} const y = bottom - row[key]/max*(bottom-top); if (connected) ctx.lineTo(x(i),y); else ctx.moveTo(x(i),y); connected=true; }); ctx.stroke();
      rows.forEach((row,i) => {if(row[key] == null)return;ctx.beginPath();ctx.arc(x(i),bottom-row[key]/max*(bottom-top),2,0,Math.PI*2);ctx.fillStyle=colors[key];ctx.fill();});
    });
    [0,Math.floor((rows.length-1)/2),rows.length-1].forEach(i => { ctx.fillStyle=axisFill; ctx.fillText(current.granularity==='month' ? rows[i].date : rows[i].date.slice(5),Math.min(x(i),right-55),height-12); });
    canvas.onpointermove = event => {
      const rect = canvas.getBoundingClientRect();
      const i = Math.max(0,Math.min(rows.length-1,Math.round((event.clientX-rect.left-left)/(right-left)*(rows.length-1))));
      document.getElementById('analytics-tooltip').textContent = `${rows[i].date}${rows[i].current ? '（截至目前）' : ''}：` + keys.map(key => `${labels[key]} ${rows[i][key] == null ? '无数据' : rows[i][key]}`).join(' · ') + (rows[i].complete===false ? ' · 历史数据不完整' : '');
    };
  }
  function renderCharts() {
    draw(document.getElementById('analytics-fetch-chart'), [...visibleKeys]);
    if (current?.granularity !== 'month') draw(document.getElementById('analytics-users-chart'), ['active_users']);
  }
  async function load() {
    if (busy) return;
    busy = true;
    const params=new URLSearchParams(new FormData(form)).toString();
    const controls=Array.from(form.querySelectorAll('input,select')).map(input=>({input,disabled:input.disabled}));
    controls.forEach(({input})=>input.disabled=true);
    const button = form.querySelector('button'), status = document.getElementById('analytics-status');
    button.disabled = true; status.textContent = '正在加载统计…';
    document.getElementById('analytics-charts').hidden = true;
    document.getElementById('analytics-totals').replaceChildren();
    document.getElementById('analytics-mailboxes').replaceChildren();
    document.getElementById('analytics-tooltip').textContent = '';
    document.getElementById('analytics-months').replaceChildren();
    document.getElementById('analytics-monthly-section').hidden=true;
    document.getElementById('analytics-history-notice').textContent='';
    document.getElementById('analytics-metric-coverage').textContent='';
    document.getElementById('analytics-export').hidden=true;
    document.getElementById('analytics-report-note').textContent='';
    document.getElementById('analytics-failure-reasons').replaceChildren();
    try {
      activeController?.abort();
      activeController = new AbortController();
      const timeoutId = setTimeout(() => activeController?.abort(), 20000);
      let response;
      try {
        response = await fetch('/api/analytics?' + params, { signal: activeController.signal });
      } finally {
        clearTimeout(timeoutId);
      }
      if (!response.ok) throw new Error(response.status === 403 ? '用户或邮箱不在当前权限范围，请调整筛选。' : '统计加载失败，请点击查看统计重试。');
      current = await response.json();
      const download=document.getElementById('analytics-export');download.href='/api/analytics/export?'+params;download.hidden=false;
      status.textContent = `${current.from} 至 ${current.to}（北京时间） · 更新 ${new Date(current.updated_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}`;
      Object.entries(labels).forEach(([key,label]) => {
        const card = document.createElement('div'); card.className = 'overview-card';
        const name = document.createElement('span'); name.textContent=label;
        const number = document.createElement('strong'); number.textContent=valueText(current.totals[key]);
        if(current.totals[key] == null) number.className='no-data';
        card.append(name,number); document.getElementById('analytics-totals').appendChild(card);
      });
      const rateCard=document.createElement('div');rateCard.className='overview-card';
      const rateName=document.createElement('span');rateName.textContent='已记录提取成功率';
      const rateValue=document.createElement('strong');rateValue.textContent=percent(current.success_rate);if(current.success_rate==null)rateValue.className='no-data';rateCard.append(rateName,rateValue);document.getElementById('analytics-totals').appendChild(rateCard);
      document.getElementById('analytics-report-note').textContent=current.report_note + (current.mailbox_unattributed_attempts ? ` 另有 ${current.mailbox_unattributed_attempts} 次历史尝试无法归属到具体邮箱。` : '');
      const breakdown=document.getElementById('analytics-failure-reasons');
      if(!current.failure_reasons.length)breakdown.textContent='当前范围暂无已记录的未找到或失败结果。';
      const maxReason=Math.max(1,...current.failure_reasons.map(item=>item.count));
      current.failure_reasons.forEach(item=>{const row=document.createElement('div');row.className='reason-row';const label=document.createElement('span');label.textContent=`${item.outcome==='not_found' ? '未找到' : '失败'} · ${item.label}`;const track=document.createElement('div');track.className='reason-track';const bar=document.createElement('span');bar.style.width=`${item.count/maxReason*100}%`;track.appendChild(bar);const value=document.createElement('strong');value.textContent=item.count+' 次';row.append(label,track,value);breakdown.appendChild(row);});
      const table = document.getElementById('analytics-mailboxes');
      current.mailboxes.forEach(item => {
        const row = document.createElement('tr');
        [item.name + (item.address ? ' · ' + item.address : ''), item.attempts, item.success, item.not_found, item.failure, percent(item.success_rate), valueText(item.users)].forEach(value => { const cell = document.createElement('td');cell.textContent=value;row.appendChild(cell); }); table.appendChild(row);
      });
      if (!current.has_data) status.textContent += ' · 暂无统计数据';
      if (!current.mailboxes.length) { const row = document.createElement('tr'), cell=document.createElement('td');cell.colSpan=7;cell.textContent='暂无可归属到具体邮箱的提取记录';row.appendChild(cell);table.appendChild(row); }
      document.getElementById('analytics-charts').hidden = !current.has_data;
      const monthly = current.granularity === 'month';
      document.getElementById('analytics-users-section').hidden = monthly;
      document.getElementById('analytics-chart-title').textContent = '验证码提取及拦截趋势 · 次 / ' + (monthly ? '月' : '日');
      document.getElementById('analytics-monthly-section').hidden = !monthly;
      if(monthly) {
        const unassigned = monthKeys.filter(key=>current.legacy_unassigned_totals[key]).map(key=>`${labels[key]} ${current.legacy_unassigned_totals[key]} 次`).join('；');
        document.getElementById('analytics-history-notice').textContent = `最早可恢复：${current.earliest_recoverable || '暂无记录'} · 持续计数启用：${current.coverage_started_at}。` + (current.incomplete ? '历史数据不完整，次数为已保存记录合计。' : '当前月份统计截至目前。') + (unassigned ? ` 跨月待归属：${unassigned}（未计入趋势）。` : '');
        document.getElementById('analytics-metric-coverage').textContent = current.notice + ' 各指标最早观察月份：' + monthKeys.map(key=>`${labels[key]} ${current.metric_first_observed[key] || '暂无记录'}`).join('；');
        current.series.forEach(item => {
          const row=document.createElement('tr');
          [item.date + (item.current ? ' · 截至目前' : '') + (item.complete ? ' · 已完整记录' : item.has_records ? ' · 历史数据不完整' : ' · 无数据'), ...monthKeys.map(key=>item[key] == null ? '无数据' : String(item[key])), percent(item.success_rate), item.attempts_mom==null ? item.mom_note : `${item.attempts_mom>0 ? '+' : ''}${percent(item.attempts_mom)}`].forEach(value=>{const cell=document.createElement('td');cell.textContent=value;row.appendChild(cell);});
          document.getElementById('analytics-months').appendChild(row);
        });
      }
      renderCharts();
    } catch (error) { current=null; status.textContent=error.message; }
    finally { busy=false;button.disabled=false;controls.forEach(({input,disabled})=>input.disabled=disabled); }
  }
  function syncLegendColors() {
    const colors = palette();
    document.querySelectorAll('#analytics-legend label[data-key]').forEach(label => {
      label.style.color = colors[label.dataset.key];
    });
  }
  Object.keys(darkColors).filter(key=>key!=='active_users').forEach(key => {
    const label=document.createElement('label'), input=document.createElement('input');input.type='checkbox';input.checked=visibleKeys.has(key);
    label.dataset.key = key;
    input.addEventListener('change',()=>{if(input.checked)visibleKeys.add(key);else visibleKeys.delete(key);renderCharts();});
    label.append(input,document.createTextNode(' '+labels[key]));label.style.color=palette()[key];document.getElementById('analytics-legend').appendChild(label);
  });
  form.addEventListener('submit', event => {event.preventDefault();load();});
  form.addEventListener('input', ()=>{document.getElementById('analytics-export').hidden=true;});
  window.addEventListener('resize', renderCharts);
  window.addEventListener('site-theme-change', () => { syncLegendColors(); renderCharts(); });
  window.addEventListener('pagehide', () => { activeController?.abort(); activeController = null; });
  load();
})();
