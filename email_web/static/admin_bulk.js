(() => {
  let pending = null, running = false;
  const modal = document.getElementById('bulk-users-modal');
  if (!modal) return;
  const output = document.getElementById('bulk-users-output');
  const confirm = document.getElementById('bulk-users-confirm');
  function render(data) {
    output.replaceChildren();
    const message = document.createElement('p'); message.textContent=data.message;output.appendChild(message);
    const list = document.createElement('ul');
    (data.results || []).forEach(item=>{
      const row=document.createElement('li');
      const format=value=>typeof value==='boolean' ? (value ? '启用' : '停用') : value || '（空）';
      row.textContent=`${item.name}（${item.account}）：${format(item.before)} → ${format(item.after)}${item.changed ? '' : ' · 无需修改'}`;
      list.appendChild(row);
    });
    (data.failures || []).forEach(item=>{const row=document.createElement('li');row.textContent=`#${item.id}：${item.reason}`;list.appendChild(row);});
    output.appendChild(list);
  }
  async function send(payload) {
    const response=await fetch('/admin/users/bulk',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrfToken},body:JSON.stringify(payload)});
    const data=await response.json();if(!response.ok)throw new Error(data.message || '操作失败');return data;
  }
  window.previewBulkUsers = async () => {
    if(running)return;
    const ids=Array.from(document.querySelectorAll('.bulk-user-cb:checked')).filter(input=>input.dataset.role==='user').map(input=>input.value);
    if(!ids.length){showToast('请在上方选择本页普通用户。','danger');return;}
    running=true; pending=null;confirm.hidden=false;confirm.disabled=true;
    document.getElementById('bulk-user-preview-btn').disabled=true;
    output.textContent='正在生成预览…';showBackdrop();modal.classList.remove('hidden');
    const payload={user_ids:ids,operation:document.getElementById('bulk-user-operation').value,note:document.getElementById('bulk-user-note').value,preview:true};
    try {const data=await send(payload);render(data);pending={...payload,preview:false,preview_token:data.preview_token};confirm.disabled=!data.changed_count;}
    catch(error){output.textContent=error.message;}
    finally {running=false;document.getElementById('bulk-user-preview-btn').disabled=false;}
  };
  confirm.addEventListener('click',async()=>{
    if(running || !pending)return;running=true;confirm.disabled=true;
    try {const data=await send(pending);render(data);pending=null;confirm.hidden=true;const reload=document.createElement('button');reload.className='btn btn-sm';reload.textContent='完成并刷新列表';reload.addEventListener('click',()=>location.reload());output.appendChild(reload);}
    catch(error){pending=null;output.textContent=error.message+' 请关闭窗口后重新预览。';}
    finally {running=false;}
  });
})();
