(() => {
  const $=(root,q)=>root.querySelector(q);
  const form=document.getElementById('meeting-form');
  const base='/api/meeting/notice';
  const csrf=document.querySelector('meta[name="csrf-token"]')?.content||'';
  const make=(tag,text='',cls='')=>{
    const n=document.createElement(tag); n.textContent=text; n.className=cls; return n;
  };
  const button=(text,fn)=>{
    const b=make('button',text,'btn btn-sm btn-outline'); b.type='button';
    b.onclick=async()=>{
      if(b.disabled)return; b.disabled=true;
      try{await fn(b)}catch(e){alert(e.message)}finally{b.disabled=false}
    };return b;
  };
  async function api(path='',data){
    const r=await fetch(base+path,{cache:'no-store',signal:AbortSignal.timeout(15000),
      ...(data?{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf},body:JSON.stringify(data)}:{})});
    const result=await r.json().catch(()=>({}));
    if(!r.ok||!r.headers.get('content-type')?.includes('json'))throw Error(result.error||({
      403:'无权操作，请核对当前团队与预约权限',409:'状态已改变，请刷新后重试',429:'操作太频繁，请稍后重试'
    })[r.status]||'加载失败，请刷新后重试');
    return result;
  }
  const states={pending:'待发送',sending:'发送中',sent:'发送服务已接受',failed:'失败',unknown:'待核实',obsolete:'已失效',skipped:'已跳过'};
  const events={invite:'邀请',change:'变更',remove:'移除',cancel:'取消',reminder:'提醒',test:'测试'};
  async function logs(root,team,id,issues=false,before=null){
    const query=new URLSearchParams();
    if(id)query.set('booking',id);
    if(issues)query.set('issues','1');
    if(before)query.set('before',before);
    const data=await api('/jobs?'+query);
    if(data.team!==team)throw Error('团队已切换，请刷新页面');
    const list=make('div','','nt-scroll');
    const head=make('div','','nt-line');
    head.append(make('strong','发送记录'),button('刷新',()=>logs(root,team,id,issues)));
    const failures=make('input');failures.type='checkbox';
    const filter=make('label');filter.append(failures,' 只看失败和待核实');
    failures.checked=issues;
    failures.onchange=async()=>{
      failures.disabled=true;
      try{await logs(root,team,id,failures.checked)}
      catch(e){failures.checked=issues;failures.disabled=false;alert(e.message)}
    };
    head.append(filter);
    root.replaceChildren(head,make('small','时间为计划发送时间（北京时间）。服务接受不代表对方已收到。','hint'),list);
    if(!data.rows.length)list.append(make('p',issues?'暂无失败或待核实的通知':'暂无发送记录','hint'));
    if(data.before)root.append(button('更早的记录',()=>logs(root,team,id,issues,data.before)));
    if(before)root.append(button('返回最新记录',()=>logs(root,team,id,issues)));
    for(const j of data.rows){
      const r=make('div','','nt-log');

      const label=j.booking?'#'+j.booking+' · ':'';
      r.append(make('span',label+j.user+' · '+(j.channel==='qq'?'QQ':'邮件')+events[j.event]),
        make('span',j.when+' · '+states[j.state],j.state==='failed'?'nt-error':'hint'));
      if(j.reason)r.append(make('small',j.reason));
      if(j.booking&&j.state==='failed'){
        r.append(button(j.state==='failed'?'重试':'重新发送',async()=>{
          if(j.state!=='failed'&&!confirm('对方可能已经收到，仍要再发一次吗？'))return;
          await api('/retry/'+j.id,{team,state:j.state}); await logs(root,team,id,issues);
        }));
      }
      list.append(r);
    }
  }
  async function addresses(root){
    const mode=root.dataset.notice;
    const d=await api('?mode='+mode);
    if(d.team!==Number(root.dataset.team))throw Error('团队已切换，请刷新');
    const rows=make('div','','nt-addresses'),log=make('section');
    const title=make('h3',d.name+' · 会议通知方式');
    root.replaceChildren(title,make('p','填写邮箱即可接收会议邮件，无需授权码。使用 QQ 邮箱也无需绑定 QQ 私聊。','hint'));
    if(mode==='admin'){
      const rules=make('details','','nt-advanced');
      rules.innerHTML='<summary>默认通知方式与会前提醒（同时选择时 QQ 优先，邮件备用）</summary><div class="nt-line"><label><input type="checkbox" value="email"> 邮件</label><label><input type="checkbox" value="qq"> QQ</label><label>提前 <input type="number" min="0" max="10080" required> 分钟</label></div><small>仅影响新预约，0 表示不提醒。</small>';
      const channels=[...rules.querySelectorAll('[type=checkbox]')], mins=$(rules,'[type=number]');
      channels.forEach(c=>c.checked=d.defaults.channels.includes(c.value));mins.value=d.defaults.minutes;
      const feedback=make('small','','nt-ok');
      rules.append(button('保存默认设置',async()=>{
        if(!mins.reportValidity())return;
        const values=channels.filter(c=>c.checked).map(c=>c.value);
        if(!values.length)throw Error('请选择至少一种通知方式');
        await api('/defaults',{team:d.team,notice:{team:d.team,minutes:Number(mins.value),channels:values}});
        feedback.textContent='已保存';
      }),feedback);
      root.append(rules);
      const search=make('input','','form-control');search.type='search';search.placeholder='搜索成员';
      search.oninput=()=>Array.from(rows.children).forEach(r=>r.hidden=!r.dataset.name.includes(search.value.trim().toLowerCase()));
      root.append(search);
    }
    log.className='nt-delivery-history';
    root.append(rows,log);
    const guidance={
      unbound:'如需私聊提醒，请联系系统管理员绑定小奥同学。',
      pending:'等待系统管理员审核绑定申请。',
      incomplete:'请联系系统管理员重新绑定。',
      muted:mode==='self'?'可在个人秘书中开启 QQ 通知。':'请成员在个人秘书中开启 QQ 通知。',
      offline:'已绑定，请联系系统管理员开启 QQ 服务。',
      bound:'预约时选择 QQ 即可发送私聊提醒。'
    };
    for(const p of d.people){
      const r=make('div','','nt-address');r.dataset.name=p.name.toLowerCase();
      const box=make('input','','form-control');box.type='email';box.placeholder='填写通知邮箱';box.value=p.address;box.maxLength=255;
      box.setAttribute('aria-label',p.name+'的会议通知邮箱');
      const enabled=make('input');enabled.type='checkbox';enabled.checked=p.enabled;
      const label=make('label');label.append(enabled,' 接收邮件');
      const status=make('small',p.email?'邮件已开启':p.address?'邮件已关闭':'未填写邮箱','nt-mail-state');
      status.dataset.on=String(p.email);status.setAttribute('role','status');
      const submit=async test=>{
        if(!box.reportValidity())return;
        if(test&&(!p.address||!p.enabled))throw Error('请先填写邮箱、勾选接收邮件并保存');
        if(test&&(box.value!==p.address||enabled.checked!==p.enabled))throw Error('请先保存变更');
        if(!test&&!box.value&&p.address&&!confirm('清空此团队的通知邮箱？'))return;
        await api('/address',{team:d.team,user:p.id,address:box.value,enabled:enabled.checked,test});
        if(!test){p.address=box.value.trim();box.value=p.address;p.enabled=enabled.checked=!!p.address&&enabled.checked}
        status.dataset.on=String(Boolean(p.address&&p.enabled));
        status.textContent=test?'测试邮件已排队':p.enabled?'已保存 · 邮件已开启':p.address?'已保存 · 邮件已关闭':'已清空邮箱';
        if(test)await logs(log,d.team);
      };
      const top=make('div','','nt-contact-top'),mail=make('div','','nt-mail-line'),chat=make('div','','nt-chat-line');
      top.append(make('strong',p.name),status);
      mail.append(box,label);
      const dirty=()=>{status.dataset.on='false';status.textContent='修改未保存'};
      box.oninput=enabled.onchange=dirty;
      if(p.reuse&&p.reuse!==p.address)mail.append(button('复用已有邮箱',()=>{box.value=p.reuse;enabled.checked=true;dirty()}));
      mail.append(button('保存',()=>submit(false)),button('测试邮件',()=>submit(true)));
      chat.append(make('span',p.qq_label||'QQ 私聊','nt-chat-state'),make('small',guidance[p.qq_state]||'','hint'));
      if(['unbound','pending','incomplete'].includes(p.qq_state)&&document.getElementById('qq-binding-form')){
        const link=make('a','管理绑定');link.href='#qq-binding-form';chat.append(link);
      }
      r.append(top,mail,chat);
      rows.append(r);
    }
    await logs(log,d.team);
  }
  async function picker(root,id){
    const source=Number(new URLSearchParams(location.search).get('reuse'));
    const d=await api(source?'?reuse='+source:'');
    if(d.team!==Number(root.dataset.team))throw Error('团队已切换，请刷新');
    const plan=id?await api('/plan/'+id):{};
    const key='notice:'+form?.dataset.draftAccount+':'+d.team+':'+form?.dataset.credentialId;
    let chosen=new Set();
    const pane=make('div','','nt-picker');
    pane.innerHTML='<div class="nt-line"><label><input type="checkbox" value="email" checked> 邮件</label><label><input type="checkbox" value="qq"> QQ</label><label>提前 <input type="number" min="0" max="10080" value="30" aria-label="提醒分钟"> 分钟</label></div><small class="hint">0 表示不提醒。未配置联系方式的成员会跳过。</small><div class="nt-line nt-reuse"><select aria-label="复用历史通知成员" class="form-control"><option value="">指定历史会议…</option></select></div><div class="nt-line nt-search"><input type="search" class="form-control" placeholder="搜索成员" aria-label="搜索通知成员"></div><div class="nt-tags"></div><div class="nt-scroll"></div><p role="status" class="nt-count"></p>';
    const search=$(pane,'[type=search]'),mins=$(pane,'[type=number]'),select=$(pane,'select');
    const checks=[...pane.querySelectorAll('input[type=checkbox]')];
    const read=()=>({ids:[...chosen],channels:checks.filter(c=>c.checked).map(c=>c.value),minutes:Number(mins.value)});
    const filtered=()=>d.people.filter(p=>p.name.toLowerCase().includes(search.value.trim().toLowerCase()));
    const render=()=>{
      const list=$(pane,'.nt-scroll'), tags=$(pane,'.nt-tags');list.replaceChildren();tags.replaceChildren();
      const s=read(), selected=d.people.filter(p=>chosen.has(p.id));
      for(const p of selected)tags.append(button(p.name+' ×',()=>{chosen.delete(p.id);render()}));
      for(const p of filtered()){
        const l=make('label','','nt-person'),c=make('input');c.type='checkbox';c.checked=chosen.has(p.id);
        c.onchange=()=>{if(c.checked&&chosen.size>=50){c.checked=false;return alert('最多选择 50 人')}
          c.checked?chosen.add(p.id):chosen.delete(p.id);const top=list.scrollTop;render();list.scrollTop=top};
        l.append(c,make('span',p.name),make('small',p.email?'邮件已配':'缺邮箱',p.email?'nt-ok':'hint'),make('small',p.qq?'QQ 私聊可用':'QQ 私聊不可用',p.qq?'nt-ok':'hint'));list.append(l);
      }
      if(!list.children.length)list.append(make('p','没有匹配的成员','hint'));
      const count=selected.filter(p=>s.channels.some(c=>p[c])).length;
      const desc='已选 '+chosen.size+' 人 · 可通知 '+count+' 人';
      if(!id)root.dataset.reachable=String(count);
      $(pane,'.nt-count').textContent=desc+'  '+s.channels.map(c=>(c==='email'?'邮件 ':'QQ ')+selected.filter(p=>p[c]).length).join(' / ');
      if(!id){
        $(root,'summary').textContent='会议通知　'+(chosen.size?desc:'添加成员或复用上次');
        try{if(s.ids.length)sessionStorage.setItem(key,JSON.stringify(s));else sessionStorage.removeItem(key)}catch{}
      }
    };
    const use=s=>{
      chosen=new Set(d.people.filter(p=>s.ids.includes(p.id)).map(p=>p.id));
      checks.forEach(c=>c.checked=s.channels.includes(c.value));mins.value=s.minutes;search.value='';render();
    };
    search.oninput=render;checks.forEach(c=>c.onchange=render);mins.oninput=render;
    for(const h of d.history)select.add(new Option(h.date+' · '+h.title,h.id));
    const reuseMembers=h=>{
      use({...read(),ids:h.ids});
      $(pane,'.nt-count').textContent+=' · 已复用成员，通知方式和提醒保持不变';
    };
    select.onchange=()=>{if(select.value)reuseMembers(d.history.find(h=>h.id===+select.value))};
    if(d.history.length)$(pane,'.nt-reuse').prepend(button('复用上次',()=>{reuseMembers(d.history[0]);select.selectedIndex=1}));
    else $(pane,'.nt-reuse').hidden=true;
    $(pane,'.nt-search').append(button('全选',()=>{
      const ids=new Set([...chosen,...filtered().map(p=>p.id)]);if(ids.size>50)throw Error('最多选择 50 人，请先搜索');chosen=ids;render();
    }),button('清空',()=>{chosen.clear();render()}));
    const payload=()=>{
      const s=read();
      if(!mins.reportValidity()||!mins.value)throw Error('请填写 0–10080 分钟');
      if(s.ids.length&&!s.channels.length)throw Error('请选择邮件或 QQ');
      return {team:d.team,recipient_user_ids:s.ids,notice:{team:d.team,channels:s.channels,minutes:s.minutes,description:document.getElementById('meeting-description')?.value||'',credential:Number(form?.dataset.credentialId)}};
    };
    if(id){
      root.replaceChildren();
      if(plan.editable){
        root.append(pane);
        if(plan.settings)use(plan.settings);else use({...d.defaults,ids:[]});
        root.append(button('保存通知成员',async()=>{
          if(plan.settings?.ids.some(i=>!chosen.has(i))&&!confirm('被移除的成员将收到移除通知，确认继续？'))return;
          await api('/plan/'+id,{...payload(),previous:plan.settings});
          await picker(root,id);root.prepend(make('p','已保存，通知将按会议状态异步发送。','nt-ok'));
        }));
      }
      if(!plan.editable){
        const ids=plan.settings?.ids||[];
        const names=d.people.filter(p=>ids.includes(p.id)).map(p=>p.name);
        root.append(make('p',names.length?'通知成员 · '+names.join('、'):'没有可显示的团队通知成员'));
      }
      const log=make('section');root.append(log);await logs(log,d.team,id);
    }else{
      root.append(pane);let saved;
      try{saved=JSON.parse(sessionStorage.getItem(key))}catch{}
      if(saved)use(saved);else use({...d.defaults,ids:[]});
      window.meetingNoticePayload=payload;
      window.meetingOverlap=async data=>{
        const r=await api('/overlap',data);
        return [r.duplicate?'已有同主题、同时间的预约，请勿重复提交。':'',
          r.account?'当前账号已有时间重叠。':r.overlap?'团队其他账号有同时段会议。':'',
          r.people?'所选成员中有人已登记同时段会议。':''].filter(Boolean).join('\n');
      };
      window.clearNoticeDraft=()=>{try{sessionStorage.removeItem(key)}catch{}};

      const reuse=source;
      if(reuse){
        const h=d.history.find(x=>x.id===reuse);
        if(h)reuseMembers(h);else root.append(make('p','这场会议没有可复用的通知成员，已保留当前选择。','hint'));
        const copyKey='reuse:'+form.dataset.draftAccount+':'+d.team+':'+reuse;
        const title=sessionStorage.getItem(copyKey);
        sessionStorage.removeItem(copyKey);
        if(title){
          const sel=document.getElementById('meeting-title');
          sel.value=[...sel.options].some(o=>o.value===title)?title:'其他';
          document.getElementById('custom-title').value=title;sel.dispatchEvent(new Event('change'));
        }
        root.open=true;
      }
    }
  }
  async function initPersonalNotificationEmail(root){
    const badge=root.querySelector('#pne-status-badge');
    const currentEmail=root.querySelector('#pne-current-email');
    const qqBadge=root.querySelector('#pne-qq-badge');
    const policySummary=root.querySelector('#pne-policy-summary');
    const formEl=root.querySelector('#pne-form');
    const emailInput=root.querySelector('#pne-email-input');
    const enabledInput=root.querySelector('#pne-enabled-input');
    const saveBtn=root.querySelector('#pne-save-btn');
    const testBtn=root.querySelector('#pne-test-btn');
    const feedback=root.querySelector('#pne-feedback');
    if(!formEl||!emailInput)return;

    const showFeedback=(ok,text)=>{
      if(!feedback)return;
      if(!text){feedback.hidden=true;feedback.textContent='';feedback.className='pne-msg';return;}
      feedback.hidden=false;
      feedback.className='pne-msg '+(ok?'is-ok':'is-err');
      feedback.textContent=text;
    };

    let savedEmail='';
    let savedEnabled=true;

    const renderState=(data)=>{
      const state=data.email_state||data;
      const policy=data.policy||{};
      const email=state.email||'';
      savedEmail=email;
      savedEnabled=email?Boolean(state.email_enabled):true;
      if(currentEmail)currentEmail.textContent=email||'暂未填写';
      if(emailInput)emailInput.value=email;
      if(enabledInput)enabledInput.checked=savedEnabled;
      if(badge){
        badge.textContent=state.status_label||'未配置';
        badge.className='pne-badge '+(
          state.status==='ready'?'is-ready':
          (state.status==='error'||state.status==='inactive')?'is-err':'is-warn'
        );
      }
      if(qqBadge){
        qqBadge.textContent=policy.qq_label||'未绑定 QQ 机器人';
        qqBadge.className='pne-badge '+(policy.qq_bound?'is-ready':'is-warn');
      }
      if(policySummary){
        policySummary.textContent=policy.summary||'未绑定 QQ 机器人：将通过个人通知邮箱发送提醒与会议通知';
      }
      if(state.last_error&&feedback&&feedback.hidden){
        showFeedback(false,state.last_error);
      }
    };

    const callAccountApi=async(url,payload)=>{
      const r=await fetch(url,{
        cache:'no-store',
        signal:AbortSignal.timeout(15000),
        ...(payload!==undefined?{
          method:'POST',
          headers:{'Content-Type':'application/json','X-CSRFToken':csrf},
          body:JSON.stringify(payload)
        }:{})
      });
      const result=await r.json().catch(()=>({}));
      return {ok:r.ok&&result.ok!==false,status:r.status,data:result};
    };

    const load=async()=>{
      const res=await callAccountApi('/api/account/notification-email');
      if(!res.ok){
        if(badge){badge.textContent='加载失败';badge.className='pne-badge is-err';}
        showFeedback(false,res.data.error||'无法加载个人通知邮箱配置，请刷新重试');
        return;
      }
      renderState(res.data);
    };

    formEl.addEventListener('submit',async(e)=>{
      e.preventDefault();
      if(saveBtn)saveBtn.disabled=true;
      showFeedback(true,'正在保存…');
      try{
        const res=await callAccountApi('/api/account/notification-email',{
          email:emailInput.value.trim(),
          email_enabled:enabledInput?enabledInput.checked:true
        });
        if(!res.ok){
          showFeedback(false,res.data.error||res.data.message||'保存失败，请检查邮箱格式');
          return;
        }
        renderState(res.data);
        showFeedback(true,res.data.message||'个人通知邮箱已保存');
      }catch(err){
        showFeedback(false,err.message||'保存失败，请稍后重试');
      }finally{
        if(saveBtn)saveBtn.disabled=false;
      }
    });

    if(testBtn){
      testBtn.addEventListener('click',async()=>{
        if(testBtn.disabled)return;
        const currentInput=emailInput.value.trim();
        const currentCheck=enabledInput?enabledInput.checked:true;
        if(currentInput!==savedEmail||(currentInput&&currentCheck!==savedEnabled)){
          showFeedback(false,'检测到邮箱有未保存修改，请先点击「保存邮箱」后再发送测试邮件');
          return;
        }
        testBtn.disabled=true;
        showFeedback(true,'正在发送测试邮件…');
        try{
          const res=await callAccountApi('/api/account/notification-email/test',{});
          if(res.data&&(res.data.email_state||res.data.policy))renderState(res.data);
          showFeedback(res.ok,res.data.message||res.data.error||(res.ok?'测试邮件发送成功':'测试邮件发送失败'));
        }catch(err){
          showFeedback(false,err.message||'测试邮件发送失败，请稍后重试');
        }finally{
          testBtn.disabled=false;
        }
      });
    }

    await load();
  }
  document.querySelectorAll('[data-personal-notification-email]').forEach(root=>{
    initPersonalNotificationEmail(root).catch(()=>{});
  });
  document.querySelectorAll('[data-notice]').forEach(root=>{
    const mode=root.dataset.notice;
    const ready=mode==='book'?picker(root):addresses(root);
    ready.catch(e=>root.append(make('p',e.message,'nt-error')));
  });
  document.querySelectorAll('[data-plan]').forEach(b=>b.onclick=async()=>{
    const dialog=make('dialog','','nt-dialog'),body=make('div','正在加载…');
    const close=button('关闭',()=>dialog.close());
    dialog.append(close,make('h3',b.dataset.title+' · 会议通知'),body);body.dataset.team=b.dataset.team;
    dialog.onclose=()=>dialog.remove();document.body.append(dialog);dialog.showModal();
    try{await picker(body,+b.dataset.plan)}catch(e){body.textContent=e.message}
  });
  document.querySelectorAll('[data-reuse]').forEach(a=>a.onclick=()=>sessionStorage.setItem('reuse:'+a.dataset.actor+':'+a.dataset.team+':'+a.dataset.reuse,a.dataset.title));
})();
