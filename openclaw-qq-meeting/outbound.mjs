import crypto from "node:crypto";
import { createBoundedIO } from './bounded.mjs';

function stable(value) {
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${JSON.stringify(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}
const safe = (value, max) => typeof value === "string" && value.length > 0 && value.length <= max && !/[\r\n\0]/u.test(value);

// This is an immediate transport call, never a scheduler or retry owner.
// PostgreSQL outbox remains the only owner of notification state and timing.
export function createDirectSender(api, { now = Date.now, timeoutMs = 12000, limit = 4 } = {}) {
  const secret = process.env.OPENCLAW_MEETING_OUTBOUND_SECRET || "";
  const attempts = new Map();
  const bounded = createBoundedIO({ timeoutMs, limit });
  return async params => {
    const reject = error => ({ ok: false, error, attempted: false });
    if (secret.length < 32) return reject("OUTBOUND_SECRET_NOT_CONFIGURED");
    if (!params || typeof params !== "object" || Array.isArray(params)) return reject("INVALID_DELIVERY_REQUEST");
    const { accountId, to, message, deliveryKey, expiresAt, signature } = params;
    if (Object.keys(params).some(key => !["accountId", "to", "message", "deliveryKey", "expiresAt", "signature"].includes(key)) ||
        !safe(accountId, 80) || !safe(to, 300) || !/^qqbot:c2c:[A-Za-z0-9_-]+$/u.test(to) ||
        typeof message !== "string" || !message.trim() || message.length > 4500 || message.includes("\0") ||
        !safe(deliveryKey, 128) || !/^[a-zA-Z0-9_-]+$/u.test(deliveryKey) ||
        !safe(expiresAt, 40) || typeof signature !== "string" || !/^[0-9a-f]{64}$/u.test(signature)) return reject("INVALID_DELIVERY_REQUEST");
    const payload = { accountId, to, message, deliveryKey, expiresAt };
    const expected = crypto.createHmac("sha256", secret).update(stable(payload)).digest("hex");
    if (!crypto.timingSafeEqual(Buffer.from(expected), Buffer.from(signature))) return reject("INVALID_DELIVERY_SIGNATURE");
    const expires = Date.parse(expiresAt);
    if (!Number.isFinite(expires) || expires <= now() || expires > now() + 35000) return reject("DELIVERY_EXPIRED");
    const fingerprint = crypto.createHash("sha256").update(stable({ accountId, to, message, deliveryKey })).digest("hex");
    const existing = attempts.get(deliveryKey);
    if (existing) return existing.fingerprint === fingerprint ? await existing.result : reject("DELIVERY_KEY_REUSED");
    let adapter;
    try { adapter = await bounded(accountId, () => api.runtime.channel?.outbound?.loadAdapter?.("qqbot")); }
    catch { return reject('QQ_ADAPTER_UNAVAILABLE'); }
    if (typeof adapter?.sendText !== "function" || adapter.deliveryMode !== "direct") return reject("QQ_ADAPTER_UNAVAILABLE");
    const cfg = api.runtime.config?.current?.();
    if (!cfg || cfg.channels?.qqbot?.enabled === false) return reject("QQ_ADAPTER_UNAVAILABLE");
    // A slow adapter lookup must not emit a reminder after its expiry.
    if (expires <= now()) return reject("DELIVERY_EXPIRED");
    // Independent concurrent requests may both have awaited adapter lookup.
    const concurrent = attempts.get(deliveryKey);
    if (concurrent) return concurrent.fingerprint === fingerprint ? await concurrent.result : reject("DELIVERY_KEY_REUSED");
    for (const [key, value] of attempts) if (value.settled && value.created < now() - 5 * 60 * 1000) attempts.delete(key);
    if (attempts.size >= 2000) return reject("QQ_ADAPTER_UNAVAILABLE");
    // No await between inserting the in-flight fence and starting physical I/O.
    const record = { fingerprint, created: now(), settled: false };
    const result = Promise.resolve().then(async () => {
      try {
        if (expires <= now()) { attempts.delete(deliveryKey); return reject("DELIVERY_EXPIRED"); }
        let invoked = false;
        let receipt;
        try {
          receipt = await bounded(accountId, async () => {
            if (expires <= now()) throw new Error('DELIVERY_EXPIRED');
            invoked = true;
            try { return await adapter.sendText({ cfg, to, text: message, accountId }); }
            finally { record.settled = true; }
          });
        } catch {
          if (!invoked) { attempts.delete(deliveryKey); return reject('QQ_ADAPTER_UNAVAILABLE'); }
          return { ok: false, error: 'QQ_DELIVERY_UNKNOWN', attempted: true };
        }
        if (receipt?.channel !== "qqbot" || typeof receipt?.messageId !== "string" || !receipt.messageId || /^(unknown|pending|sent)$/iu.test(receipt.messageId)) {
          return { ok: false, error: "QQ_DELIVERY_UNKNOWN", attempted: true };
        }
        return { ok: true, runId: deliveryKey, messageId: receipt.messageId, channel: "qqbot" };
      } catch {
        // The upstream wrapper does not preserve authoritative pre-send errors.
        // Treat all exceptions after invocation as ambiguous, never safe retry.
        return { ok: false, error: "QQ_DELIVERY_UNKNOWN", attempted: true };
      }
    });
    record.result = result;
    attempts.set(deliveryKey, record);
    return await result;
  };
}

export function registerDirectSender(api) {
  const send = createDirectSender(api);
  api.registerGatewayMethod("qq.meeting.send", async ({ params, respond }) => {
    try { respond(true, await send(params)); }
    catch { respond(true, { ok: false, error: "QQ_DELIVERY_UNKNOWN", attempted: true }); }
  }, { scope: "operator.write", profileAccess: "independent" });
}
