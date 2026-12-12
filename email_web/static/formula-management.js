(() => {
  const form=document.getElementById('formula-quota-form');if(!form)return;
  const users=()=>[...form.querySelectorAll('[name=user_ids]')];
  const selected=()=>users().filter(el=>el.checked).map(el=>Number(el.value));
  const count=()=>{document.getElementById('formula-selected').textContent=`已选${selected().length}人`;};
  const result=document.getElementById('formula-quota-result');let busy=false;
  const pageControllers=new Set();
  if(typeof window!=='undefined'&&typeof window.addEventListener==='function')window.addEventListener('pagehide',()=>{for(const c of pageControllers)c.abort();pageControllers.clear();});
  form.addEventListener('change',count);
  for(const [id,value] of [['formula-select-page',true],['formula-clear-page',false]])document.getElementById(id).addEventListener('click',()=>{users().forEach(el=>{el.checked=value;});count();});
  form.addEventListener('submit',async event=>{
    event.preventDefault();if(busy)return;
    const ids=selected();if(!ids.length){result.textContent='请先选择成员。';return;}
    const operation=event.submitter?.value;if(!['set','reset'].includes(operation))return;
    const raw=document.getElementById('formula-limit').value.trim();
    if(operation==='set' && !raw){result.textContent='请填写每日额度。';return;}
    const value=operation==='reset'?null:Number(raw);
    if(value!==null && (!Number.isInteger(value)||value<0||value>Number(form.dataset.maximum))){result.textContent='额度超出当前可设置范围。';return;}
    if(value!==null && value>Number(form.dataset.defaultLimit) && !window.confirm(`将${ids.length}名成员的每日免费额度设为${value}张？这会更多使用公共识别额度，当天用量不会清空。`))return;
    busy=true;const buttons=[...form.querySelectorAll('button')];buttons.forEach(el=>{el.disabled=true;});result.textContent='正在保存…';
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);
    pageControllers.add(controller);
    try{
      const response=await fetch(form.dataset.endpoint,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name=csrf-token]').content},credentials:'same-origin',signal:controller.signal,body:JSON.stringify({user_ids:ids,limit:value})});
      const data=await response.json().catch(()=>null);
      if(!response.ok||!data||!Array.isArray(data.updated)||!Array.isArray(data.quotas)||!Number.isInteger(data.effective_limit))throw Error(data?.error||'结果尚未确认，请刷新核对后再试。');
      for(const id of data.updated){const row=form.querySelector(`[data-user-row="${id}"]`),quota=data.quotas.find(item=>item.user_id===id);if(!row||!quota)continue;row.dataset.used=String(quota.used);row.querySelector('[data-limit]').textContent=`${data.effective_limit}张${data.limit===null?'（默认）':''}`;row.querySelector('[data-usage]').textContent=`${quota.used} / ${quota.remaining}`;}
      result.textContent=data.message||'额度已保存，当天已用次数保留。';
    }catch(error){result.textContent=error.name==='AbortError'?'等待超时，请刷新核对结果；无需反复提交。':error.message;}
    finally{clearTimeout(timer);pageControllers.delete(controller);busy=false;buttons.forEach(el=>{el.disabled=false;});}
  });
})();
