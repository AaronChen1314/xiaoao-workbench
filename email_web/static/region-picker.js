async function mountRegions(box,input){
 try{
  const response=await fetch('/static/districts.json?v=1216b');
  if(!response.ok)throw Error();
  const rows=await response.json();
  const labels=['省级地区','城市','区县'];
  const selects=labels.map(label=>{
   const el=document.createElement('select');el.setAttribute('aria-label',label);return el
  });
  const search=document.createElement('input'),results=document.createElement('select');
  search.placeholder='搜索省、市或区县';results.hidden=true;results.size=5;
  results.setAttribute('aria-label','搜索结果');
  const note=document.createElement('small');
  box.replaceChildren(search,results,...selects,note);
  box.style.cssText='display:grid;gap:8px;grid-template-columns:minmax(0,1fr);margin-bottom:10px';
  const path=r=>r.slice(0,3).join(' / ');
  function sync(row,update=true){
   let list=rows;
   selects.forEach((el,i)=>{
    el.replaceChildren(...Array.from(new Set(list.map(r=>r[i])),n=>new Option(n,n)));
    if(row[i]&&list.some(r=>r[i]===row[i]))el.value=row[i];
    list=list.filter(r=>r[i]===el.value);
   });
   note.textContent=list[0][5]||'区县天气';
   if(update)input.value=path(list[0])
  }
  selects.forEach((el,i)=>el.onchange=()=>sync(selects.slice(0,i+1).map(s=>s.value)));
  search.oninput=()=>{
   const q=search.value.trim().split(/\s+/);
   const matches=rows.filter(r=>q.every(word=>path(r).includes(word))).slice(0,100);
   results.replaceChildren(...matches.map(r=>new Option(path(r),path(r))));
   results.hidden=!search.value.trim()||!matches.length;results.selectedIndex=-1
  };
  results.onchange=()=>{sync(results.value.split(' / '));results.hidden=true};
  const restore=()=>sync(rows.find(r=>path(r)===input.value)||['湖北省','武汉市','洪山区'],false);
  input.addEventListener('regionloaded',restore);restore()
 }catch{box.textContent='地区列表加载失败，可输入城市名称'}
}

document.addEventListener('DOMContentLoaded',()=>{
 const el=document.getElementById('districts'), input=document.getElementById('location');
 if(el&&input)mountRegions(el,input)
});
