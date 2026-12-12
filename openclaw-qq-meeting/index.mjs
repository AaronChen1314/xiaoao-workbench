import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { createBoundedIO } from './bounded.mjs';
import { registerTimingDiagnostics } from './timings.mjs';
import { parseDirectRead, formatDirectReadTiming } from './direct-reads.mjs';
import { registerDirectSender } from "./outbound.mjs";
import { parseMenuCommand, renderGroupStatus, renderMenuHelp, renderProfile } from "./command-menu.mjs";

// Public contracts checked against OpenClaw v2026.11.3 and QQ plugin v2.0.4;
// see COMPATIBILITY.md. Identity never comes from model arguments.
export const PARAMS = {
  type: "object", additionalProperties: false,
  properties: {
    action: { type: "string", description:"操作：weather_current 查询服务端已配置地区的当前真实天气；memo_create 保存备忘并按 due_at 定时提醒（包括参加已有会议）；memo_list 按 q、view、status_filter 查询备忘；memo_update 按 memo_id 或唯一 memo_query 修改内容、优先级、截止或提醒时间；重复支持repeat和repeat_until，只有用户要求重复时才设置。secretary_settings可配置免打扰、工作时段和备忘通知间隔。memo_archive 归档、memo_restore 恢复归档、memo_reopen 重新打开已完成备忘；同名多条必须补问。due_at是提醒时间，deadline_at是截止时间，不能混淆。用户说这条/这件事时memo_query保留原指代交由服务端解析。不要猜测编号。secretary_settings 修改早晚报、地区及通知开关。预约信息清楚时直接调用prepare，不先询问确认；由服务端决定直接执行或返回草稿。prepare仅用于新建/修改/取消腾讯会议，不能用于参加已有会议的提醒。同音姓名保留原识别文本给后端匹配，不自行编造联系人。同一消息有多件备忘操作时使用memo_batch一次提交items（最多10件，每件带action），不要对同一消息重复调用同名写操作。不同功能可分次调用。", enum: ["prepare", "query", "resolve_contacts", "binding_status", "secretary_status", "secretary_settings", "weather_current", "memo_create", "memo_list", "memo_done", "memo_delete", "memo_update", "memo_archive", "memo_restore", "memo_reopen", "memo_batch"] },
    operation: { type: "string", enum: ["create", "update", "cancel"] },
    title: { type: "string", maxLength: 200 },
    start_time: { type: "string", description: "带时区的 ISO-8601 时间。中文日期先结合当前北京时间解析；不确定先询问用户。" },
    duration_minutes: { type: "integer", enum: [30, 60, 90, 120, 180, 240] },
    participant_names: { type: "array", items: { type: "string" }, maxItems: 100 },
    contact_ids: { type: "array", items: { type: "integer" }, maxItems: 100 },
    booking_id: { type: "integer" },
    upcoming: { type: "boolean" },
    scope: { type: "string", enum: ["mine", "team"] },
    from: { type: "string" },
    until: { type: "string" }
    ,text: { type: "string", maxLength: 1000, description: "要记录的备忘内容" }
    ,due_at: { type: ["string","null"], description: "带时区的提醒时间；不填写则进入每日早报" }
    ,memo_id: { type: "integer" }
    ,memo_query: {type:"string",maxLength:120,description:"要修改的本人记录内容或这条/这件事；多个候选时简短补问，不自行选择"}
    ,priority: {type:"string",enum:["low","normal","high"]}
    ,deadline_at: {type:["string","null"],description:"独立截止时间，带时区ISO格式；截止不会自动发提醒，null清除"}
    ,view: {type:"string",enum:["all","today","tomorrow","week","overdue","focus"],description:'focus仅用于memo_list，返回今天重点待办最多3条，含逾期及未定时间的重要事项；按已设优先级排序。agenda仅用all/today/tomorrow/week/overdue。'}
    ,q: {type:"string",maxLength:120}
    ,status_filter: {type:"string",enum:["open","done","archived","deleted","all"]}
    ,repeat:{type:'string',enum:['none','daily','weekly','weekdays','monthly'],description:'重复任务：首次提醒或截止需明确为未来时间；只在原任务设置重复规则。单次事项延期不改变重复规则；停止重复用none。'}
    ,repeat_until:{type:['string','null'],description:'重复结束日期YYYY-MM-DD；不设置则持续。'}
    ,quiet_enabled:{type:'boolean'},quiet_start:{type:'string'},quiet_end:{type:'string'}
    ,work_hours_only:{type:'boolean'},work_start:{type:'string'},work_end:{type:'string'},work_days:{type:'string',description:'工作日0至6，逗号分隔，0为周一'}
    ,notification_interval_minutes:{type:'integer',minimum:0,maximum:120,description:'仅备忘主动通知的最小间隔，0为不额外限制；会前提醒不受此间隔限制。'}
    ,expected_revision: {type:"integer",description:"已查询记录的版本，修改时可传以防覆盖并发编辑"}
    ,include_done: { type: "boolean" }
    ,location: { type: "string", maxLength: 160, description: "用户所在城市或地区" }
    ,timezone: { type: "string", maxLength: 64 }
    ,morning_enabled: { type: "boolean" }
    ,morning_time: { type: "string", pattern: "^(?:[01]\\d|2[0-3]):[0-5]\\d$" }
    ,evening_enabled: { type: "boolean" }
    ,evening_time: { type: "string", pattern: "^(?:[01]\\d|2[0-3]):[0-5]\\d$" }
    ,temperature_drop_threshold: { type: "number", minimum: 1, maximum: 20 }
    ,enabled: {type:"boolean"}, qq_enabled:{type:"boolean"}, email_enabled:{type:"boolean"}
    ,meeting_reminders_enabled:{type:"boolean"}, meeting_reminder_minutes:{type:"integer",minimum:1,maximum:120}
  }, required: ["action"]
};

PARAMS.properties.action.enum.unshift('agenda');
PARAMS.properties.action.description='agenda按view汇总本人会议、提醒时间、截止事项、未定时间和当前逾期；这些是记录，不是通知送达凭证。'+PARAMS.properties.action.description;
PARAMS.properties.limit={type:'integer',minimum:1,maximum:100,description:'memo_list返回条数，下一条用1。按重要优先、再按截止或提醒时间排序。'};
PARAMS.properties.items={type:'array',minItems:1,maxItems:10,items:{type:'object',additionalProperties:false,
  properties:{action:{type:'string',enum:['memo_create','memo_update','memo_done','memo_delete','memo_archive','memo_restore','memo_reopen']},
    ...Object.fromEntries(['text','due_at','deadline_at','priority','memo_id','memo_query','expected_revision','repeat','repeat_until'].map(key=>[key,PARAMS.properties[key]]))},required:['action']}};

const TOOL_FIELDS = new Set(Object.keys(PARAMS.properties));
const MAX_EVENT_AGE_MS = 15 * 60 * 1000;
const MAX_RESPONSE_BYTES = 256 * 1024;
const ERROR_REPLY = "小奥同学暂时没能完成这次请求，请稍后重试。若涉及会议操作，请先查询结果，避免重复预约。";

export function stable(value) {
  if (Array.isArray(value)) {
    return `[${value.map(item => (item === undefined || typeof item === "function" || typeof item === "symbol" ? "null" : stable(item))).join(",")}]`;
  }
  if (value && typeof value === "object") {
    return `{${Object.keys(value)
      .filter(key => value[key] !== undefined && typeof value[key] !== "function" && typeof value[key] !== "symbol")
      .sort()
      .map(key => `${JSON.stringify(key)}:${stable(value[key])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}
const clean = value => typeof value === "string" ? value.trim() : "";
const display = value => String(value || "").replace(/[\u0000-\u001f\u007f]/gu, " ").trim();
const opaque = (value, limit = 255) => {
  const result = clean(value);
  return result && result.length <= limit && !/[\r\n\0]/u.test(result) ? result : "";
};

export function parseBindCommand(text) {
  if (typeof text !== "string") return null;
  const trimmed = text.trim();
  const bindMatch = /^(?:绑定|绑定账号|bind)[\s:：]+([A-Za-z0-9]{6,16})$/iu.exec(trimmed);
  if (bindMatch) return { action: "bind_code", code: bindMatch[1].toUpperCase() };
  if (/^(?:解绑(?:\s*QQ)?|解除绑定(?:\s*QQ)?|unbind)$/iu.test(trimmed)) return { action: "unbind_self" };
  return null;
}

export function parseConfirmation(text) {
  if (typeof text !== "string") return null;
  const match = /^(确认|取消) ([0-9A-F]{10})$/u.exec(text.trim());
  if (match) return { code: match[2], confirmed: match[1] === "确认" };
  const value = text.trim().replace(/[。！!]+$/u, '').trim().replace(/^好的[，,]\s*/u, '');
  if (['确认', '确定', '确认执行', '确认无误', '按这个安排', '确认预约', '确认创建',
    '预约吧', '就这样预约', '就这样安排吧', '直接发布这个会议', '直接预约', '发布吧', '就按这个创建',
    '确认修改', '就这样修改', '确认取消', '确认取消会议'].includes(value)) return { confirmed: true };
  if (['放弃', '放弃操作', '撤回草稿', '不用了', '算了'].includes(value)) return { confirmed: false };
  return null;
}

function assertSafeConfig(config) {
  // The host default may share a main session across DMs. Never accept it.
  if (config?.session?.dmScope !== "per-account-channel-peer") {
    throw new Error("QQ meeting assistant requires session.dmScope=per-account-channel-peer");
  }
}

function formatMeetingTime(value, timeZone = 'Asia/Shanghai') {
  const raw = String(value || "");
  if (!raw) return "";
  const date = new Date(/(?:Z|[+-]\d{2}:\d{2})$/iu.test(raw) ? raw : `${raw}Z`);
  if (Number.isNaN(date.getTime())) return display(raw);
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hour12: false
  }).format(date);
}

export function renderQueryReply(value) {
  if (!value || value.ok !== true || !Array.isArray(value.bookings)) return "暂时无法读取会议，请稍后再试。";
  if (!value.bookings.length) return "未来没有已预约会议。";
  return ['未来会议：', ...value.bookings.slice(0, 10).map(item =>
    `#${item.id}｜${display(item.title)}｜${formatMeetingTime(item.start_time)}${item.meeting_code ? `｜会议号 ${display(item.meeting_code)}` : ''}`)].join('\n');
}

export function renderMemoReply(value, {nextOnly=false, status='open'}={}) {
  if (!value || value.ok !== true || !Array.isArray(value.memos)) return '暂时无法读取备忘，请稍后再试。';
  const memos = value.memos.filter(item => item.status === status);
  if(status==='done'){
    if(!memos.length)return '当前没有已完成备忘。';
    return ['已完成备忘：', ...memos.slice(0,10).map(item =>
      `#${item.id}｜${display(item.text).slice(0, 200)}｜${item.completion_source==='automatic'?'到时自动完成':'手动完成'}`)].join('\n');
  }
  if(value.view==='focus'){
    const scope=value.focus;
    try{
      if(!scope || typeof scope.timezone!=='string' || typeof scope.date!=='string')throw Error();
      new Intl.DateTimeFormat('zh-CN',{timeZone:scope.timezone});
      const labels={overdue:'已逾期',deadline_today:'今天截止',reminder_today:'今天提醒',important_unscheduled:'重要 · 未定时间'};
      return [`今天重点待办（${display(scope.date)} · ${display(scope.timezone)}，最多3项）：`,
        '含逾期、今天截止或提醒、未定时间的重要待办；按你设置的优先级排序。',
        ...memos.slice(0,3).map((item,index)=>`${index+1}. ${Array.from(display(item.text)).slice(0,200).join('')}｜${item.priority==='high'?'重要 · ':item.priority==='low'?'较低 · ':''}${(item.focus_reasons||[]).map(reason=>labels[reason]).filter(Boolean).join(' / ') || '未完成'}${item.deadline_at?'｜截止 '+formatMeetingTime(item.deadline_at,scope.timezone):''}${item.due_at?'｜提醒时间 '+formatMeetingTime(item.due_at,scope.timezone):''}`),
        ...(!memos.length?['今天没有符合这些条件的未完成待办。']:[]),
        ...(value.has_more?['还有其他符合条件的待办，可在网页秘书中心查看。']:[]),
        '会议安排可查“今天日程”。'].join('\n');
    }catch{return '暂时无法读取重点待办，请稍后再试。';}
  }
  if (!memos.length) return '当前没有未完成备忘。';
  return [nextOnly?'下一条未完成备忘（重要优先，其次按截止或提醒时间）：':'未完成备忘：', ...memos.slice(0, nextOnly?1:10).map(item =>
    `#${item.id}｜${item.priority==='high'?'重要 · ':''}${display(item.text).slice(0, 200)}｜${item.deadline_at ? '截止 '+formatMeetingTime(item.deadline_at)+'｜' : ''}${item.due_at ? '提醒 '+formatMeetingTime(item.due_at) : '未设提醒时间'}`),
    ...(!nextOnly && (memos.length > 10 || value.has_more) ? ['还有更多备忘，可在网页秘书中心查看。'] : [])].join('\n');
}

export function renderAgendaReply(meetings, memos) {
  return [renderQueryReply(meetings), renderMemoReply(memos)].join('\n\n');
}

export function trustedInbound(event, ctx, nowMs = Date.now()) {
  const channel = clean(ctx?.channelId || event?.channel);
  if (channel !== "qqbot") return null;
  if (event?.channel && event.channel !== channel) return null;
  const accountId = opaque(ctx?.accountId || event?.accountId, 80);
  const senderId = opaque(ctx?.senderId || event?.senderId);
  const sessionKey = opaque(ctx?.sessionKey || event?.sessionKey);
  const messageId = opaque(ctx?.messageId || event?.messageId);
  const conversationId = clean(ctx?.conversationId || event?.conversationId);
  const target = clean(event?.metadata?.originatingTo || event?.metadata?.from);
  // QQ v2.0.4 group routes share group context. Keep group tools closed until
  // per-member privacy has been independently proven in a deployed gateway.
  const group = event?.isGroup === true || /(?:^|:)group:/iu.test(conversationId) || /(?:^|:)group:/iu.test(target);
  if (!accountId || !senderId || !sessionKey || !messageId) return null;
  if (event?.senderId && event.senderId !== senderId) return null;
  if (event?.accountId && event.accountId !== accountId) return null;
  if (event?.sessionKey && event.sessionKey !== sessionKey) return null;
  if (event?.messageId && event.messageId !== messageId) return null;
  const timestamp = Number(event?.timestamp);
  const receivedMs = Number.isFinite(timestamp) && timestamp > 0 ? timestamp : nowMs;
  if (Math.abs(nowMs - receivedMs) > MAX_EVENT_AGE_MS) return null;
  // The pinned host maps content from BodyForCommands/RawBody. Do not parse
  // body or bodyForAgent: they include history, quoted messages and prompts.
  const text = typeof event?.content === "string" ? event.content : "";
  if (text.length > 16000) return null;
  return Object.freeze({ accountId, senderId, sessionKey, group, event: Object.freeze({
    message_id: messageId, text, channel: "qqbot", chat_type: group ? "group" : "direct",
    received_at: new Date(receivedMs).toISOString(), source: "before_dispatch"
  }) });
}

export function sanitizeToolParams(params) {
  if (!params || typeof params !== "object" || Array.isArray(params)) throw new Error("INVALID_ARGUMENTS");
  if (!PARAMS.properties.action.enum.includes(params.action)) throw new Error("MODEL_CONFIRM_FORBIDDEN");
  // Reject attempted identity or confirmation fields rather than hiding them.
  if (Object.keys(params).some(key => !TOOL_FIELDS.has(key))) throw new Error("UNEXPECTED_ARGUMENT");
  if ('items' in params) {
    const schema=PARAMS.properties.items;
    if(!Array.isArray(params.items) || params.items.length<1 || params.items.length>10 || params.items.some(item=>
      !item || typeof item!=='object' || Array.isArray(item) || !schema.items.properties.action.enum.includes(item.action) ||
      Object.keys(item).some(key=>!(key in schema.items.properties))))throw new Error('INVALID_MEMO_BATCH');
  }
  return Object.fromEntries(Object.entries(params).filter(([, value]) => value !== undefined));
}

function endpoint(config) {
  const value = clean(config?.baseUrl || process.env.MEETING_ASSISTANT_BASE_URL);
  const url = new URL(value);
  if (url.username || url.password || url.search || url.hash) throw new Error("INVALID_BRIDGE_URL");
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (url.protocol !== "https:" && !(url.protocol === "http:" && (loopback || config?.allowPrivateHttp === true))) {
    throw new Error("BRIDGE_REQUIRES_HTTPS");
  }
  return `${url.href.replace(/\/$/u, "")}/api/qqbot/assistant`;
}

async function boundedJson(response) {
  if (!response.body) throw new Error("EMPTY_WEBSITE_RESPONSE");
  const reader = response.body.getReader();
  const chunks = []; let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_RESPONSE_BYTES) { await reader.cancel(); throw new Error("WEBSITE_RESPONSE_TOO_LARGE"); }
    chunks.push(value);
  }
  const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("INVALID_WEBSITE_RESPONSE");
  return value;
}

export function createRequester(config, { fetchImpl = globalThis.fetch, now = Date.now } = {}) {
  const url = endpoint(config);
  const secret = clean(process.env.OPENCLAW_MEETING_SHARED_SECRET);
  if (secret.length < 32) throw new Error("OPENCLAW_MEETING_SHARED_SECRET must contain at least 32 characters");
  return async (identity, tool, { signal, assertCurrent } = {}) => {
    const timestamp = String(Math.floor(now() / 1000));
    const body = { tool, event: identity.event };
    const envelope = { timestamp, account_id: identity.accountId, sender_id: identity.senderId,
      session_key: identity.sessionKey, body };
    const signature = crypto.createHmac("sha256", secret).update(stable(envelope)).digest("hex");
    const deadline = AbortSignal.timeout(15000);
    const joined = signal ? AbortSignal.any([signal, deadline]) : deadline;
    joined.throwIfAborted();
    assertCurrent?.(); // Last synchronous check immediately before the effect.
    const response = await fetchImpl(url, { method: "POST", redirect: "error", signal: joined,
      headers: { "content-type": "application/json", "X-OpenClaw-Account-Id": identity.accountId,
        "X-OpenClaw-Sender-Id": identity.senderId, "X-OpenClaw-Session-Key": identity.sessionKey,
        "X-OpenClaw-Timestamp": timestamp, "X-OpenClaw-Signature": signature },
      body: JSON.stringify(body) });
    const value = await boundedJson(response);
    if (!response.ok && value.ok !== false) return { ok: false, error: "WEBSITE_REJECTED_REQUEST" };
    return value;
  };
}

// Compact transport retains every value but avoids feeding formatting-only
// indentation back into subsequent model turns and the durable transcript.
const toolResult = value => ({ content: [{ type: "text", text: JSON.stringify(value) }], details: value });

function confirmationReply(value) {
  if (value.ok !== true) return value.message || "确认未执行，请重新检查会议状态。";
  if (value.confirmed === false) return "已撤回本次操作。";
  const booking = value.booking;
  if (!booking) return "已处理本次确认，请查询会议状态。";
  const labels = {pending: '正在预约', creating: '正在预约', confirmed: '已预约', update_pending: '正在修改',
    updating: '正在修改', cancel_pending: '正在取消', cancelling: '正在取消', cancelled: '已取消',
    failed: '预约失败', update_failed: '修改失败', cancel_failed: '取消失败', remote_unknown: '结果待核实', reconciling: '正在核实'};
  const lines = [value.idempotent ? '这项操作已处理，请以最新结果通知为准。' : `${labels[booking.status] || '正在处理'}。`,
    `主题：${display(booking.title)}`];
  if (!['cancel_pending', 'cancelling', 'cancelled'].includes(booking.status)) {
    if (booking.meeting_code) lines.push(`会议号：${booking.meeting_code}`);
    if (booking.join_url) lines.push(`入会链接：${booking.join_url}`);
  }
  if (['pending', 'creating', 'update_pending', 'updating', 'cancel_pending', 'cancelling'].includes(booking.status))
    lines.push('完成后会通知你。');
  if (booking.status === 'remote_unknown' || booking.status === 'reconciling') lines.push('正在核实腾讯会议结果，请勿重复预约。');
  return lines.join("\n");
}

export function renderReview(value) {
  const summary = value.summary || {};
  const booking = summary.booking || {};
  const operation = summary.action || value.operation || (booking.id ? "update" : "create");
  const labels = { create: "创建会议", update: "修改会议", cancel: "取消会议" };
  const title = display(summary.title || booking.title || "");
  const format = iso => {
    const raw = String(iso || "");
    const date = new Date(/(?:Z|[+-]\d{2}:\d{2})$/iu.test(raw) ? raw : raw + "Z");
    return Number.isNaN(date.getTime()) ? String(iso || "") : new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false
    }).format(date);
  };
  const start = summary.start_time_utc || booking.start_time;
  const end = summary.end_time_utc || booking.end_time;
  const contactLabels = (summary.participants || []).map(person =>
    `${display(person.name || "联系人")}${person.email ? `（${display(person.email)}）` : ""}`);
  const preservedLabels = (summary.preserved_participants || []).map(person => display(person.name || "参会人"));
  const participants = [...new Set([...contactLabels, ...preservedLabels])];
  return [`请核对：${labels[operation] || "会议操作"}`, `主题：${title}`, booking.id ? `预约编号：${booking.id}` : "",
    start ? `开始（北京时间）：${format(start)}` : "", end ? `结束（北京时间）：${format(end)}` : "",
    operation !== "cancel" ? `参会人：${participants.length ? participants.join("、") : "仅发起人"}` : "",
    operation !== "cancel" ? "QQ 提醒：按各自秘书设置（默认提前 10 分钟）" : "",
    '回复“确认”执行，回复“放弃”撤回。', '10 分钟内有效；需要调整可直接告诉我。'].filter(Boolean).join("\n");
}

const reviewIO = createBoundedIO();

export function normalizeConfirmationInstructions(content) {
  // Models can copy an obsolete placeholder from conversation history even
  // though only the server holds the confirmation code. Correct that narrow
  // instruction; do not rewrite discussion of codes or other business text.
  return content.replace(/(回复|发送|输入)([ \t]*[「『“"‘']?)确认(?:[ \t]+(?:[+＋][ \t]*)?|[ \t]*[+＋][ \t]*)(?:[<＜（(【\[])?确认码(?:[>＞）)】\]])?/gu, '$1$2确认');
}

export function renderSubmission(value) {
  const b=value.booking||{},format=iso=>new Intl.DateTimeFormat('zh-CN',{
    timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false
  }).format(new Date(iso));
  const names=[...new Set((b.participants||[]).map(x=>display(x.name)).filter(Boolean))];
  return [value.idempotent?'这条预约已提交。':'已提交预约。',`主题：${display(b.title)}`,
    b.start_time&&b.end_time?`时间（北京时间）：${format(b.start_time)}–${format(b.end_time)}`:'',
    `参会人：${names.length?names.join('、'):'仅发起人'}`,
    ...(value.name_corrections||[]).map(x=>`姓名已按通讯录匹配：${display(x.heard)} → ${display(x.name)}`),
    b.meeting_code?`会议号：${display(b.meeting_code)}`:'',b.join_url?`入会链接：${display(b.join_url)}`:'',
    b.status==='pending'||b.status==='creating'?'完成后会发送会议号和链接。':'',
    '需要调整，直接告诉我。'].filter(Boolean).join('\n');
}

async function deliverReview(api, context, identity, response) {
  const text = renderReview(response);
  if (text.length > 4500) throw new Error("REVIEW_EXCEEDS_QQ_MESSAGE_LIMIT");
  // Resolve the actual registered QQ transport. Core reply/Gateway send paths
  // own retry queues, which must not redeliver an expired confirmation later.
  const adapter = await reviewIO(identity.accountId, () => api.runtime.channel?.outbound?.loadAdapter?.("qqbot"));
  if (adapter?.deliveryMode !== "direct" || typeof adapter.sendText !== "function") {
    throw new Error("TRUSTED_REVIEW_DELIVERY_UNAVAILABLE");
  }
  const cfg = api.runtime.config?.current?.() || context.getRuntimeConfig?.() || context.config;
  if (!cfg || cfg.channels?.qqbot?.enabled === false) throw new Error("QQ_ADAPTER_UNAVAILABLE");
  const receipt = await reviewIO(identity.accountId, () => {
    context.assertInvocationCurrent();
    return adapter.sendText({ cfg, accountId: identity.accountId, to: `qqbot:c2c:${identity.senderId}`,
      text, replyToId: identity.event.message_id });
  });
  if (receipt?.channel !== "qqbot" || !clean(receipt?.messageId) || /^(unknown|pending|sent)$/iu.test(receipt.messageId)) {
    throw new Error("REVIEW_DELIVERY_NOT_PROVEN");
  }
}

export default {
  id: "qq-meeting-assistant", name: "QQ Meeting Assistant",
  description: "QQ 会议查询、预约草稿与可信消息确认。",
  register(api) {
    if (api.runtime?.version !== "2026.11.3") throw new Error("QQ meeting bridge supports OpenClaw 2026.11.3; revalidate SDK contracts before upgrading");
    const config = api.pluginConfig || {};
    assertSafeConfig(api.config);
    const recordDirectTiming=registerTimingDiagnostics(api);
    registerDirectSender(api);
    const recentReviews = new Map();
    const reviewTargetKey = value => clean(value).toLowerCase();
    const isRedundantReviewEcho = text => {
      const normalized = clean(text);
      if (!normalized || normalized.length > 100 || normalized.includes("\n")) return false;
      return /^(?:好的[，,。]?\s*)?(?:会议)?(?:确认)?摘要已(?:经)?(?:直接)?发(?:送)?给你(?:了)?[，,。]?\s*(?:请)?(?:直接)?回复[「『“"‘']?确认[」』”"’']?(?:即可(?:生效|执行)|执行)?(?:[，,或/]+回复[「『“"‘']?放弃[」』”"’']?撤回)?[。！!]?$/u.test(normalized);
    };
    // The host may synthesize its own English failure text after a model or
    // tool error. Brand that fixed diagnostic and correct the obsolete literal
    // confirmation placeholder; preserve all other business reply content.
    api.on("message_sending", (event, ctx) => {
      if (ctx?.channelId !== "qqbot" || typeof event?.content !== "string") return;
      const content = event.content.trim().toLowerCase();
      if ((content.includes("couldn't finish this request") &&
          content.includes("check the conversation before trying again")) ||
          content.includes("a local worker task timed out")) {
        return { content: ERROR_REPLY, metadata: { branded_error_fallback: true } };
      }
      const target = reviewTargetKey(event?.to || ctx?.conversationId);
      const recentAt = target ? recentReviews.get(target) : 0;
      if (recentAt && Date.now() - recentAt <= 30000 && isRedundantReviewEcho(event.content)) {
        recentReviews.delete(target);
        return { cancel: true, cancelReason: "duplicate_review_echo" };
      }
      const corrected = normalizeConfirmationInstructions(event.content);
      if (corrected !== event.content) return { content: corrected };
    });
    const requestWebsite = createRequester(config);
    const latest = new Map();
    const key = identity => JSON.stringify([identity.accountId, identity.senderId, identity.sessionKey]);
    const ingressCacheFile = clean(process.env.QQ_INGRESS_CACHE_FILE || (process.env.OPENCLAW_STATE_DIR ? path.join(process.env.OPENCLAW_STATE_DIR, "qq-latest-ingress.json") : ""));
    const loadIngressCache = () => {
      if (!ingressCacheFile) return;
      try {
        const parsed = JSON.parse(fs.readFileSync(ingressCacheFile, "utf8"));
        if (!Array.isArray(parsed)) return;
        const cutoff = Date.now() - MAX_EVENT_AGE_MS;
        for (const entry of parsed) {
          if (!Array.isArray(entry) || entry.length !== 2) continue;
          const [id, rec] = entry;
          if (typeof id !== "string" || !rec || typeof rec !== "object" || rec.group === true) continue;
          const ev = rec.event;
          if (!ev || typeof ev !== "object" || ev.channel !== "qqbot" || ev.chat_type !== "direct") continue;
          const received = Date.parse(ev.received_at);
          if (!Number.isFinite(received) || received < cutoff) continue;
          const accountId = opaque(rec.accountId, 80);
          const senderId = opaque(rec.senderId);
          const sessionKey = opaque(rec.sessionKey);
          const messageId = opaque(ev.message_id);
          if (!accountId || !senderId || !sessionKey || !messageId) continue;
          const frozen = Object.freeze({
            accountId, senderId, sessionKey, group: false,
            event: Object.freeze({
              message_id: messageId,
              text: typeof ev.text === "string" ? ev.text.slice(0, 16000) : "",
              channel: "qqbot", chat_type: "direct",
              received_at: ev.received_at, source: "before_dispatch"
            })
          });
          latest.set(key(frozen), frozen);
        }
      } catch { /* missing or unreadable cache starts empty */ }
    };
    const persistIngressCache = () => {
      if (!ingressCacheFile) return;
      try {
        const entries = [];
        for (const [id, rec] of latest) {
          if (!rec.group) entries.push([id, rec]);
        }
        const temp = `${ingressCacheFile}.tmp.${process.pid}`;
        fs.mkdirSync(path.dirname(ingressCacheFile), { recursive: true, mode: 0o700 });
        fs.writeFileSync(temp, JSON.stringify(entries), { encoding: "utf8", mode: 0o600 });
        fs.renameSync(temp, ingressCacheFile);
      } catch { /* best-effort persistence across gateway restarts */ }
    };
    loadIngressCache();
    const prune = () => {
      const cutoff = Date.now() - MAX_EVENT_AGE_MS;
      for (const [id, record] of latest) if (Date.parse(record.event.received_at) < cutoff) latest.delete(id);
      while (latest.size > 2000) latest.delete(latest.keys().next().value);
      for (const [target, at] of recentReviews) if (Date.now() - at > 30000) recentReviews.delete(target);
    };
    api.on("before_dispatch", async (event, ctx) => {
      prune();
      const identity = trustedInbound(event, ctx);
      if (!identity) { api.logger.warn('qq_assistant_ingress_rejected'); return; }
      if (identity.group) return { handled: true, text: "请私聊我管理会议。当前群聊尚未通过逐成员会话隔离验收。" };
      latest.set(key(identity), identity);
      persistIngressCache();
      if (identity.event.text.trim() === "你好") {
        try {
          const response = await requestWebsite(identity, { action: "member_greeting" });
          if (response?.handled) return { handled: true, text: response.message };
        } catch {
          api.logger.warn("qq_member_greeting_unavailable");
        }
      }
      const bindCommand = parseBindCommand(identity.event.text);
      if (bindCommand) {
        try {
          const response = await requestWebsite(identity, bindCommand);
          return {
            handled: true,
            text: response?.message || (response?.ok ? "操作已完成。" : ERROR_REPLY),
          };
        } catch {
          api.logger.warn("qq_self_bind_unavailable");
          return { handled: true, text: ERROR_REPLY };
        }
      }
      const confirmation = parseConfirmation(identity.event.text);
      if (confirmation) {
        // The LLM tool cannot confirm. Only this separate transport hook posts
        // exact sender-authored confirmation text and the QQ message id.
        try {
          const confirmTool = { action: "confirm", confirmed: confirmation.confirmed };
          if (confirmation.code) confirmTool.confirmation_code = confirmation.code;
          const response = await requestWebsite(identity, confirmTool);
          return { handled: true, text: confirmationReply(response) };
        } catch {
          api.logger.warn("qq_meeting_confirmation_unavailable");
          return { handled: true, text: ERROR_REPLY };
        }
      }
      const menuCommand = parseMenuCommand(identity.event.text);
      if (menuCommand === 'profile') return { handled: true, text: renderProfile() };
      const directRead=process.env.QQ_DIRECT_READS_ENABLED==='false'||menuCommand==='secretary'?null:parseDirectRead(identity.event.text);
      if(directRead){
        const {nextOnly,...tool}=directRead;
        const startedAt=Date.now(); let outcome='error';
        try{
          const response=await requestWebsite(identity,tool);
          if(tool.action==='memo_list'){ outcome=response.ok===true?'ok':'error'; return {handled:true,text:renderMemoReply(response,{nextOnly,status:tool.status_filter})}; }
          if(response.ok===true && typeof response.message==='string'){ outcome='ok'; return {handled:true,text:response.message}; }
          // A separately disabled agenda falls through to the old menu path.
          if(response.error!=='AGENDA_DISABLED'){ outcome='error'; return {handled:true,text:'暂时无法读取日程，请稍后再试。'}; }
          outcome='fallback';
        }catch{ outcome='error'; return {handled:true,text:'暂时无法读取日程或备忘，请稍后再试。'}; }
        finally {
          const elapsed=Date.now()-startedAt;
          recordDirectTiming(tool.action,outcome,elapsed);
          api.logger.info?.(formatDirectReadTiming(tool.action,outcome,elapsed));
        }
      }
      if (menuCommand === 'agenda' || menuCommand === 'memos') {
        // Common reads bypass inference, preserving the same signed identity
        // and server permissions. A failed half is explicit, never an empty list.
        const failed = {ok: false};
        const memos = await requestWebsite(identity, {action:'memo_list'}).catch(() => failed);
        if (menuCommand === 'memos') return {handled:true,text:renderMemoReply(memos)};
        const meetings = await requestWebsite(identity, {action:'query',upcoming:true}).catch(() => failed);
        return {handled:true,text:renderAgendaReply(meetings,memos)};
      }
      if (menuCommand === 'weather') {
        try {
          const response=await requestWebsite(identity,{action:'weather_current'});
          return {handled:true,text:response.message || '天气服务暂时不可用，请稍后再问我。'};
        } catch {return {handled:true,text:'天气服务暂时不可用，请稍后再问我。'};}
      }
      if (menuCommand === 'secretary') {
        try {
          const response = await requestWebsite(identity, { action: 'secretary_status' });
          const prefs = response.preferences || {};
          const memos = Array.isArray(response.memos) ? response.memos : [];
          return { handled: true, text: ['我是小奥同学，你的个人秘书。',
            `早报：${prefs.morning_enabled ? prefs.morning_time : '关闭'}；天气：${prefs.evening_enabled ? prefs.evening_time : '关闭'}${prefs.location ? `；位置：${prefs.location}` : '；尚未设置位置'}`,
            memos.length ? `未完成备忘：${memos.slice(0, 8).map(item => `#${item.id} ${display(item.text)}`).join('；')}` : '当前没有未完成备忘。',
            '你可以说“记一下……”“提醒我明天9点……”或“设置我在深圳”。'].join('\n') };
        } catch {
          return { handled: true, text: ERROR_REPLY };
        }
      }
      if (menuCommand === 'help' || menuCommand === 'create' || menuCommand === 'detail' || menuCommand === 'update' || menuCommand === 'cancel' || menuCommand === 'group') {
        const response = menuCommand === 'help' ? renderMenuHelp()
          : menuCommand === 'create' ? '直接告诉我会议时间、主题和参会人即可，默认 1 小时。信息明确时按服务端设置直接提交；只想看草稿可说“先预览”。'
          : menuCommand === 'detail' ? '告诉我会议主题或大致时间，例如“明天下午的项目讨论详情”。'
          : menuCommand === 'update' ? '告诉我哪场会议、怎么改，例如“明天的项目讨论改到下午四点”。我会先请你核对。'
          : menuCommand === 'cancel' ? '告诉我想取消哪场会议，例如“取消明天的项目讨论”。我会先请你核对。'
          : renderGroupStatus({enabled: false});
        return { handled: true, text: response };
      }
      if (menuCommand === 'list') {
        try {
          const response = await requestWebsite(identity, { action: 'query', upcoming: true });
          return { handled: true, text: renderQueryReply(response) };
        } catch {
          return { handled: true, text: ERROR_REPLY };
        }
      }
    });
    api.registerTool({ contextVersion: 2, create(context) {
      const channel = clean(context.messageChannel);
      const senderId = opaque(context.requesterSenderId);
      const accountId = opaque(context.agentAccountId, 80);
      const sessionKey = opaque(context.sessionKey);
      if (channel !== "qqbot" || !senderId || !accountId || !sessionKey || typeof context.assertInvocationCurrent !== "function") {
        api.logger.warn(`qq_assistant_tool_context_rejected channelQQ=${channel === 'qqbot'} sender=${!!senderId} account=${!!accountId} session=${!!sessionKey} guard=${typeof context.assertInvocationCurrent === 'function'}`);
        return null;
      }
      const identity = latest.get(key({ accountId, senderId, sessionKey }));
      if (!identity || identity.group || Date.now() - Date.parse(identity.event.received_at) > MAX_EVENT_AGE_MS) {
        api.logger.warn(`qq_assistant_tool_ingress_unavailable records=${latest.size} matched=${!!identity}`);
        return null;
      }
      // v2026.11.3 has no messageId/runId in factory context. This cached event
      // is route-scoped evidence only, never authority to confirm an action.
      return { name: "qq_meeting_assistant", label: "QQ 会议助手", executionMode: "sequential",
        description: "小奥同学个人秘书。支持当前天气 weather_current（服务端真实 Open-Meteo，默认武汉市洪山区）、定时提醒 memo_create（due_at 为带时区的 ISO 时间）、备忘管理、早晚报和通知偏好，以及腾讯会议查询/操作草稿。提醒参加已有会议使用 memo_create，保留会议室与会议号，不能再创建会议。先调用工具再报告结果，不能以历史对话为由声称没有提醒或天气能力。同一消息的多个事项要分别处理。prepare 的确认摘要已由插件直接发给用户，不要复述摘要、再索要确认或声称已创建。本工具不能执行会议确认。",
        parameters: PARAMS,
        async execute(_toolCallId, params, signal) {
          try {
            assertSafeConfig(context.getRuntimeConfig?.() || context.runtimeConfig || context.config || api.config);
            const tool = sanitizeToolParams(params);
            if (tool.action === "prepare" && tool.operation !== 'create' && typeof api.runtime?.channel?.outbound?.loadAdapter !== "function") {
              return toolResult({ ok: false, error: "TRUSTED_REVIEW_DELIVERY_UNAVAILABLE", message: "当前运行环境无法直接发送可信确认摘要，未创建操作草稿。" });
            }
            const response = await requestWebsite(identity, tool, { signal, assertCurrent: context.assertInvocationCurrent });
            if (response.ok === true && response.auto_executed) {
              return toolResult({...response,user_message:renderSubmission(response),
                message:'已按用户预约请求直接提交。简洁转达user_message，不再要求确认，不再重复提交。仅在工具返回实际会议号后声称预约成功。'});
            }
            if (response.ok === true && response.requires_confirmation) {
              if (!/^[0-9A-F]{10}$/u.test(response.confirmation_code || "")) throw new Error("INVALID_CONFIRMATION_CODE");
              await deliverReview(api, context, identity, response);
              recentReviews.set(reviewTargetKey(`qqbot:c2c:${identity.senderId}`), Date.now());
              const presented = await requestWebsite(identity, { action: "mark_presented", confirmation_code: response.confirmation_code },
                { signal, assertCurrent: context.assertInvocationCurrent });
              if (presented.ok !== true) throw new Error("REVIEW_RECEIPT_REJECTED");
              // Keep codes and summaries out of model-authored replies. The
              // host-bound send above already displayed the exact snapshot.
              return toolResult({ ok: true, review_delivered: true, message: "会议确认摘要已直接发送给用户，不要复述摘要，不要再次要求确认，不要声称会议已创建。用户可独立回复“确认”或“放弃”，不需要确认码，禁止沿用历史中的“确认 确认码”提示。会议执行等待用户独立确认；继续调用工具处理这条消息中的其他独立请求，例如 weather_current 天气或 memo_create 备忘提醒。若没有其他事项，不要额外重复回复。" });
            }
            return toolResult(response);
          } catch {
            api.logger.warn("qq_meeting_tool_unavailable");
            return toolResult({ ok: false, error: "QQ_MEETING_REQUEST_FAILED", message: ERROR_REPLY });
          }
        }
      };
    } }, { name: "qq_meeting_assistant", workspaceAccess: false });
  }
};
