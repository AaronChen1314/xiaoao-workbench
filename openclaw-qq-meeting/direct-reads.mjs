// Conservative whole-message recognition for common reads. Anything ambiguous,
// quoted, compound or asking for an effect stays with the language model.
export function parseDirectRead(text) {
  if(typeof text!=='string'||text.length>180||/[\r\n"“”‘’<>]/u.test(text))return null;
  let value=text.trim().replace(/[。！？?!]+$/u,'').trim();
  const clauses=value.split(/[，,；;]/u).map(part=>part.trim());
  const readonly=/^(?:(?:只|仅)(?:查询|查看|查)|不(?:新增|添加|修改|更改|删除)(?:[、或和及/](?:新增|添加|修改|更改|删除)){0,4})$/u;
  if(clauses.length>5||clauses.slice(1).some(part=>!readonly.test(part)))return null;
  value=clauses[0].replace(/^(?:麻烦(?:你|帮我)?|请(?:你|帮我)?|帮我|替我)\s*/u,'')
    .replace(/^(?:(?:查询|查看)(?:一下)?|查一下|看一下|看看|列一下|列出|告诉我)\s*/u,'');
  // Common weather reads are safe, personal read-only operations. Keep the
  // match deliberately narrow so a request to change location or configure
  // notifications still goes through the model and server validation.
  if(/^(?:现在(?:的)?天气|今天(?:的)?天气|天气(?:怎么样)?|报告现在(?:的)?天气)$/u.test(value))
    return {action:'weather_current'};
  if(/^(?:我(?:的)?)?(?:今天|今日)(?:的)?(?:重点(?:待办|事项)?|最(?:需要处理|重要|紧急)(?:的)?[三3](?:件事|项(?:待办|事项)?|件待办))$/u.test(value))
    return {action:'memo_list',view:'focus',status_filter:'open',limit:3};
  if(/^(?:我的|本人)?(?:下一条|下一件|下一个|下一项)(?:未完成(?:的)?)?(?:备忘(?:录)?|待办(?:事项)?)$/u.test(value))
    return {action:'memo_list',status_filter:'open',limit:1,nextOnly:true};
  if(/^(?:我的|本人)?已完成(?:的)?(?:备忘(?:录)?|待办(?:事项)?)$/u.test(value))
    return {action:'memo_list',status_filter:'done',limit:10};
  if(/^(?:我的|本人)?(?:未完成(?:的)?)?(?:备忘(?:录)?|待办(?:事项)?)$/u.test(value))
    return {action:'memo_list',status_filter:'open',limit:10};
  if(['我的日程','我的安排','最近日程','近期日程','近期安排','未来日程','未来安排','后续日程','后续安排','接下来日程','接下来的日程','接下来安排','接下来的安排'].includes(value))return {action:'agenda',view:'all'};
  const day=/^(?:我的|我)?(今天|今日|明天|本周|这周)(?:的|有什么|有哪些)?(?:日程|安排)(?:有哪些|是什么)?$/u.exec(value);
  if(day)return {action:'agenda',view:({今天:'today',今日:'today',明天:'tomorrow',本周:'week',这周:'week'})[day[1]]};
  if(/^(?:我的|本人)?(?:逾期|已逾期|过期)(?:的)?(?:事项|待办|备忘|任务)$/u.test(value))return {action:'agenda',view:'overdue'};
  return null;
}

// Journal-safe timing for the fast path. It deliberately contains only a
// fixed action, outcome and bounded duration; no QQ identity or message text.
export function formatDirectReadTiming(action, outcome, durationMs) {
  const allowed = new Set(['agenda','memo_list','weather_current']);
  const result = allowed.has(action) ? action : 'unknown';
  const status = ['ok','fallback','error'].includes(outcome) ? outcome : 'error';
  const duration = Number.isFinite(durationMs) ? Math.max(0, Math.min(86400000, Math.round(durationMs))) : 0;
  return `qq_direct_read_timing action=${result} outcome=${status} durationMs=${duration}`;
}
