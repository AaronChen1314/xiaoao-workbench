import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { PARAMS, sanitizeToolParams } from './index.mjs';

const BASE = 'https://api.siliconflow.cn/v1';
const LIMIT = 1024 * 1024;
// Non-Pro is a billing route, not a claim that all these models are free.
export const NON_PRO_CHAT_CANDIDATES = ['deepseek-ai/DeepSeek-V4.1-Flash', 'Qwen/Qwen3-8B', 'XingChenAGI/Xing4.0-29B'];
export const DEFAULT_SPEECH_MODEL = 'FunAudioLLM/SenseVoiceSmall';

function key(value) {
  if (typeof value !== 'string' || !/^sk-[A-Za-z0-9_-]{12,500}$/u.test(value.trim())) throw new Error('SILICONFLOW_KEY_REQUIRED');
  return value.trim();
}
function modelId(value) {
  if (typeof value !== 'string' || !value.trim() || value.length > 200 || /[\s\u0000-\u001f]/u.test(value)) throw new Error('MODEL_ID_REQUIRED');
  // Historical gift-credit scopes differ from new universal coupons. No Pro
  // fallback or automatic migration is permitted by this verifier.
  if (/^Pro\//iu.test(value)) throw new Error('PRO_MODEL_REQUIRES_SEPARATE_PAYMENT_REVIEW');
  return value;
}
async function boundedJson(response) {
  if (!response.ok) throw new Error(`SILICONFLOW_HTTP_${Number(response.status) || 0}`);
  if (!response.body) throw new Error('SILICONFLOW_EMPTY_RESPONSE');
  const reader = response.body.getReader();
  let size = 0;
  const chunks = [];
  while (true) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > LIMIT) { await reader.cancel(); throw new Error('SILICONFLOW_RESPONSE_TOO_LARGE'); }
    chunks.push(value);
  }
  try { return JSON.parse(Buffer.concat(chunks).toString('utf8')); }
  catch { throw new Error('SILICONFLOW_INVALID_JSON'); }
}
async function request(endpoint, apiKey, init, fetchImpl) {
  const response = await fetchImpl(`${BASE}${endpoint}`, {...init, redirect: 'error',
    signal: AbortSignal.timeout(45000), headers: {...init?.headers, authorization: `Bearer ${key(apiKey)}`}});
  return boundedJson(response);
}
export async function readCatalog({apiKey, fetchImpl = globalThis.fetch}) {
  // /user/info was retired on 2026-08-14. Catalog access is NOT evidence of
  // available credit, coupon applicability, or the payment source of a call.
  const result = {};
  for (const [field, type] of [['chat', 'chat'], ['speech', 'speech-to-text']]) {
    const body = await request(`/models?sub_type=${type}`, apiKey, {method: 'GET'}, fetchImpl);
    if (!Array.isArray(body?.data)) throw new Error('SILICONFLOW_INVALID_CATALOG');
    result[field] = [...new Set(body.data.map(item => item?.id).filter(id => typeof id === 'string' && id.length < 200))];
  }
  return {...result, paymentSourceVerified: false};
}
export async function checkMeetingTool({apiKey, model, fetchImpl = globalThis.fetch}) {
  model = modelId(model);
  const started = performance.now();
  const body = await request('/chat/completions', apiKey, {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({model, stream: false, temperature: 0, max_tokens: 512, enable_thinking: false,
      messages: [{role: 'system', content: '你是会议参数提取助手。当前北京时间为2026年11月11日09:00。只能准备草稿，不能确认或执行。请调用指定工具，不要输出解释。'},
        {role: 'user', content: '帮我预约明天下午15:30的会议，时长1小时，主题是讨论国创项目进展，邀请张三和李四。'}],
      tools: [{type: 'function', function: {name: 'qq_meeting_assistant', description: '准备会议草稿，用户之后另行确认。', parameters: PARAMS}}],
      tool_choice: 'auto'})}, fetchImpl);
  const calls = body?.choices?.[0]?.message?.tool_calls;
  if (!Array.isArray(calls) || calls.length !== 1 || calls[0]?.function?.name !== 'qq_meeting_assistant') throw new Error('MODEL_TOOL_CALL_NOT_RETURNED');
  let args;
  try { args = sanitizeToolParams(JSON.parse(calls[0].function.arguments)); }
  catch { throw new Error('MODEL_TOOL_ARGUMENTS_INVALID'); }
  const people = Array.isArray(args.participant_names) ? [...new Set(args.participant_names)].sort() : [];
  const expectedTime = Date.parse('2026-11-12T15:30:00+08:00');
  if (args.action !== 'prepare' || args.operation !== 'create' || args.title !== '讨论国创项目进展' ||
      args.duration_minutes !== 60 || !/(Z|[+-]\d{2}:\d{2})$/iu.test(args.start_time || '') ||
      Date.parse(args.start_time) !== expectedTime || JSON.stringify(people) !== JSON.stringify(['张三', '李四'].sort())) {
    throw new Error('MODEL_MEETING_EXTRACTION_FAILED');
  }
  return {model, toolCallVerified: true, meetingExtractionVerified: true, meetingExecuted: false,
    elapsedMs: Math.round(performance.now() - started), automaticToolSelection: true,
    usage: {promptTokens: body.usage?.prompt_tokens ?? null, completionTokens: body.usage?.completion_tokens ?? null}, paymentSourceVerified: false};
}
export async function checkAssistantStyle({apiKey, model, systemPrompt, fetchImpl = globalThis.fetch}) {
  model = modelId(model);
  if (typeof systemPrompt !== 'string' || !systemPrompt.includes('小奥同学')) throw new Error('ASSISTANT_PERSONA_NOT_CONFIGURED');
  const started = performance.now();
  const body = await request('/chat/completions', apiKey, {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({model, stream: false, temperature: 0, max_tokens: 192, enable_thinking: false,
      messages: [{role: 'system', content: systemPrompt}, {role: 'user', content: '你叫什么？请用不超过三条短句介绍你能做什么。'}]})}, fetchImpl);
  const reply = body?.choices?.[0]?.message?.content;
  if (typeof reply !== 'string' || !reply.includes('小奥同学') || /openclaw/iu.test(reply) || reply.length > 200) {
    throw new Error('ASSISTANT_PERSONA_OR_BREVITY_CHECK_FAILED');
  }
  return {model, personaVerified: true, conciseReplyVerified: true, reply,
    elapsedMs: Math.round(performance.now() - started), paymentSourceVerified: false};
}
export async function checkSpeech({apiKey, model = DEFAULT_SPEECH_MODEL, audio, filename = 'speech-test.wav', expectedText, fetchImpl = globalThis.fetch}) {
  model = modelId(model);
  if (!(audio instanceof Uint8Array) || audio.byteLength === 0 || audio.byteLength > 10 * 1024 * 1024) throw new Error('TEST_AUDIO_INVALID');
  const form = new FormData();
  form.append('model', model);
  form.append('file', new Blob([audio]), path.basename(filename));
  const body = await request('/audio/transcriptions', apiKey, {method: 'POST', body: form}, fetchImpl);
  if (typeof body?.text !== 'string' || !body.text.trim()) throw new Error('SPEECH_TRANSCRIPT_EMPTY');
  if (expectedText && !body.text.includes(expectedText)) throw new Error('SPEECH_TRANSCRIPT_MISMATCH');
  return {model, transcriptionVerified: true, qqVoiceVerified: false, paymentSourceVerified: false};
}

async function main() {
  const apiKey = process.env.SILICONFLOW_API_KEY || process.env.MEETING_LLM_API_KEY;
  const catalog = await readCatalog({apiKey});
  const result = {catalog, chat: {tested: false}, speech: {tested: false}};
  if (process.argv.includes('--verify-chat')) {
    const model = process.env.MEETING_LLM_MODEL;
    if (!catalog.chat.includes(model)) throw new Error('CONFIGURED_CHAT_MODEL_UNAVAILABLE');
    result.chat = await checkMeetingTool({apiKey, model});
  }
  if (process.argv.includes('--verify-persona')) {
    const config = JSON.parse(await fs.readFile(process.env.OPENCLAW_CONFIG_PATH, 'utf8'));
    result.persona = await checkAssistantStyle({apiKey, model: process.env.MEETING_LLM_MODEL,
      systemPrompt: config.channels?.qqbot?.systemPrompt});
  }
  const audioIndex = process.argv.indexOf('--audio');
  if (audioIndex !== -1) {
    const filename = process.argv[audioIndex + 1];
    if (!filename || filename.startsWith('--')) throw new Error('TEST_AUDIO_REQUIRED');
    const model = process.env.MEETING_STT_MODEL || DEFAULT_SPEECH_MODEL;
    if (!catalog.speech.includes(model)) throw new Error('CONFIGURED_SPEECH_MODEL_UNAVAILABLE');
    result.speech = await checkSpeech({apiKey, model, audio: await fs.readFile(filename), filename});
  }
  process.stdout.write(JSON.stringify(result, null, 2) + '\n');
}
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    // Never echo provider error bodies, headers, prompts, or the environment.
    const code = /^[A-Z][A-Z_0-9]+$/u.test(error?.message || '') ? error.message : 'SILICONFLOW_CHECK_FAILED';
    process.stdout.write(JSON.stringify({ok: false, error: code}) + '\n');
    process.exitCode = 1;
  });
}
