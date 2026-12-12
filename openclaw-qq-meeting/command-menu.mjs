const clean = value => typeof value === 'string' ? value.replace(/[\u0000-\u001f\u007f]/gu, ' ').trim() : '';
const display = value => clean(value).replace(/[<>]/gu, ' ').replace(/\s+/gu, ' ').trim();

export const MENU_COMMANDS = Object.freeze({
  help: '/meeting-help', list: '/meeting-list', create: '/meeting-create',
  detail: '/meeting-detail', update: '/meeting-update', cancel: '/meeting-cancel', group: '/meeting-group'
});

export function parseMenuCommand(text) {
  const value = clean(text);
  if (['天气','现在天气','现在的天气','报告现在天气','报告现在的天气','今天天气','今天的天气','查天气','查一下天气','天气怎么样','现在天气怎么样','现在天气？','现在天气?'].includes(value)) return 'weather';
  if (['你叫什么', '你叫什么？', '你叫什么?', '你是谁', '你是谁？', '你是谁?', '自我介绍'].includes(value)) return 'profile';
  if (['会议菜单', '/meeting-help', '你好', '帮助', '怎么用', '使用帮助', '你能做什么', '你能做什么？'].includes(value)) return 'help';
  if (['我的日程','查看我的日程','查询我的日程','我的安排','查看我的安排','最近日程'].includes(value)) return 'agenda';
  if (['/meeting-list', '我的会议', '查看我的会议', '查询我的会议'].includes(value)) return 'list';
  if (['查备忘','查看备忘','查看我的备忘','查询我的备忘','我的待办','查看待办','待办事项'].includes(value)) return 'memos';
  if (['备忘录', '我的备忘', '秘书', '个人秘书'].includes(value)) return 'secretary';
  if (value === '/meeting-create' || value === '预约会议') return 'create';
  if (value === '/meeting-detail' || value === '会议详情') return 'detail';
  if (value === '/meeting-update' || value === '修改会议') return 'update';
  if (value === '/meeting-cancel' || value === '取消会议') return 'cancel';
  if (value === '/meeting-group' || value === '群通知') return 'group';
  return null;
}

export function renderProfile() {
  return ['我是小奥同学，你的个人秘书和课题组会议助手。',
    '- 查询本人有权限的会议和日程。',
    '- 用文字或语音预约会议，或修改、取消已有会议。',
    '- 记录备忘、设置提醒、接收每日早报和晚间天气。',
    '- 信息明确的预约按服务端设置直接提交；修改或取消先核对摘要，无需确认码。'].join('\n');
}

export function renderMenuHelp() {
  return [
    '我是小奥同学，直接打字或发语音就能用：',
    '• 预约：明天下午三点半开一小时项目讨论，邀请张三。',
    '• 查询：我的日程（会议和备忘）；我的会议；我的待办。',
    '• 修改：明天的项目讨论改到下午四点。',
    '• 取消：取消明天的项目讨论。',
    '• 备忘：记一下周五提交材料；提醒我明天 9 点给王老师回电话。',
    '• 秘书设置：设置我在深圳；每日早报八点发安排，晚上八点半发天气。',
    '找不到或有多场相似会议时，我会请你选择。',
    '',
    '信息明确的预约按服务端设置直接提交；仅要草稿可说“先预览”。',
    '修改或取消先核对摘要，回复“确认”执行，回复“放弃”撤回；想改就直接说，无需确认码。',
    '群通知暂未开放。兼容原 /meeting-list 等菜单指令。'
  ].join('\n');
}

export function renderGroupAnnouncement({title, start, end, meetingCode, joinUrl, mentions = [], groupName = ''} = {}) {
  const safeTitle = display(title).slice(0, 200) || '未命名会议';
  const safeStart = display(start).slice(0, 80);
  const safeEnd = display(end).slice(0, 80);
  const safeCode = display(meetingCode).slice(0, 80) || '待生成';
  const safeUrl = /^https:\/\//iu.test(clean(joinUrl)) ? clean(joinUrl).slice(0, 500) : '待生成';
  const safeMentions = [];
  for (const item of (Array.isArray(mentions) ? mentions : [])) {
    const openid = clean(item?.openid).slice(0, 255);
    if (!openid || safeMentions.some(existing => existing.openid === openid)) continue;
    safeMentions.push({openid, name: display(item?.name).slice(0, 80) || '参会人'});
    if (safeMentions.length >= 100) break;
  }
  const mentionText = safeMentions.length ? safeMentions.map(item => `@${item.name}`).join(' ') : '无';
  const lines = [
    '【会议通知】',
    groupName ? `群组：${display(groupName).slice(0, 120)}` : '',
    `主题：${safeTitle}`,
    `时间（北京时间）：${safeStart}${safeEnd ? ` 至 ${safeEnd}` : ''}`,
    `会议号：${safeCode}`,
    `入会链接：${safeUrl}`,
    `参会：${mentionText}`,
    '请以最新通知为准。'
  ].filter(Boolean);
  return {text: lines.join('\n'), mentions: safeMentions};
}

export function renderGroupStatus({enabled = false, groupAllowlist = []} = {}) {
  if (!enabled) return '群通知当前关闭。请先完成平台群权限、指定群白名单和逐成员隔离验收。';
  return `群通知已配置${groupAllowlist.length ? `，允许群数量：${groupAllowlist.length}` : '，但尚未配置允许群'}。会议通知必须先私聊确认，再由后端生成固定格式。`;
}
