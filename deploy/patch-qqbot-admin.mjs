import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

// Pin the exact published npm artifact before editing its gateway hooks.
export const UPSTREAM_SHA256 = "fc6be46f07a79f4fac3ac1ac7baf7701bf18d116b70705b00994eeecc59007c3";
export const REPLACEMENT = `function checkCommandAuth(_ctx) {
  // QQ_MEETING_MULTIUSER_ADMIN_COMMANDS_DISABLED: manage via website/host.
  return "Shared bot management commands are disabled; use the website administrator or host.";
}`;
const digest = value => crypto.createHash("sha256").update(value).digest("hex");

const FRIEND_HOOK_BEFORE = '    const gatewayLog = this.log.child("gateway");\n    this.bot.on("message", async (ctx, msg) => {';
const FRIEND_HOOK_AFTER = FRIEND_HOOK_BEFORE.replace('    this.bot.on("message", async (ctx, msg) => {', String.raw`
    const invitationClaims = new Map();
    this.bot.on("rawEvent", (event) => {
      const data = event.data;
      if (event.eventType !== "FRIEND_ADD" || !data || ![2001, 2002, 2003, 2004].includes(data.scene)) return;
      if (typeof data.openid !== "string" || !data.openid || data.openid.length > 255 || typeof data.scene_param !== "string" || !/^xo_[A-Za-z0-9_-]{27}$/.test(data.scene_param)) return;
      const pending = forwardXiaoAoFriendInvite(this.account.accountId, data).catch(() => {
        gatewayLog.warn("XiaoAo QQ invitation callback unavailable");
      }).finally(() => {
        if (invitationClaims.get(data.openid) === pending) invitationClaims.delete(data.openid);
      });
      invitationClaims.set(data.openid, pending);
    });
    async function forwardXiaoAoFriendInvite(accountId, event) {
      const secret = (process.env.OPENCLAW_MEETING_SHARED_SECRET || "").trim();
      if (secret.length < 32 || !accountId) throw new Error("QQ invitation bridge is not configured");
      const base = new URL(process.env.MEETING_ASSISTANT_BASE_URL || "http://127.0.0.1:49707");
      if (base.protocol !== "http:" || base.hostname !== "127.0.0.1" || base.username || base.password) {
        throw new Error("QQ invitation bridge requires a local workbench");
      }
      const body = { callback_data: event.scene_param, event_type: "FRIEND_ADD" };
      const timestamp = String(Math.floor(Date.now() / 1000));
      const sessionKey = "qq-friend-add";
      const senderId = event.openid;
      const canonical = JSON.stringify({ account_id: accountId, body, sender_id: senderId, session_key: sessionKey, timestamp });
      const signature = require("node:crypto").createHmac("sha256", secret).update(canonical).digest("hex");
      const response = await fetch(new URL("/api/qqbot/events", base), {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(5000),
        headers: {
          "content-type": "application/json", "X-OpenClaw-Account-Id": accountId,
          "X-OpenClaw-Sender-Id": senderId, "X-OpenClaw-Session-Key": sessionKey,
          "X-OpenClaw-Timestamp": timestamp, "X-OpenClaw-Signature": signature,
        },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error("QQ invitation callback rejected");
    }
    this.bot.on("message", async (ctx, msg) => {
      await invitationClaims.get(msg.senderId);`);

export function patchedSource(source) {
  if (digest(source) !== UPSTREAM_SHA256) throw new Error("Official QQ plugin artifact hash differs from audited 2.0.4; refusing to patch");
  const pattern = /function checkCommandAuth\(ctx\) \{[\s\S]*?\n\}/gu;
  const matches = [...source.matchAll(pattern)];
  if (matches.length !== 1 || !matches[0][0].includes('allowFrom.includes(ctx.message.senderId)')) {
    throw new Error("Official QQ admin authorization callback does not match audited contract");
  }
  if (source.split(FRIEND_HOOK_BEFORE).length !== 2) {
    throw new Error("Official QQ gateway dispatch hook differs from audited contract");
  }
  const output = source.replace(pattern, REPLACEMENT).replace(FRIEND_HOOK_BEFORE, FRIEND_HOOK_AFTER);
  new vm.Script(output, { filename: "audited-openclaw-qqbot-2.0.4.cjs" });
  return output;
}

export function patchPackage(packageDirectory) {
  const root = path.resolve(packageDirectory);
  const meta = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  if (meta.name !== "@tencent-connect/openclaw-qqbot" || meta.version !== "2.0.4") throw new Error("Expected official QQ plugin 2.0.4");
  const target = path.join(root, "dist", "index.cjs");
  const source = fs.readFileSync(target, "utf8");
  const output = patchedSource(source);
  const temporary = target + ".meeting-audit.tmp";
  fs.writeFileSync(temporary, output, { encoding: "utf8", mode: 0o600 });
  fs.renameSync(temporary, target);
  fs.writeFileSync(path.join(root, "qq-meeting-security-patch.json"), JSON.stringify({
    upstreamPackage: meta.name, upstreamVersion: meta.version, upstreamSha256: UPSTREAM_SHA256,
    patchedSha256: digest(output), patch: "deny-shared-bot-management-and-forward-friend-invites"
  }, null, 2) + "\n");
  return { upstream: UPSTREAM_SHA256, patched: digest(output) };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (process.argv.length !== 3) throw new Error("Usage: node deploy/patch-qqbot-admin.mjs /absolute/path/to/official/qqbot/package");
  const result = patchPackage(process.argv[2]);
  process.stdout.write(`QQ bot 2.0.4 command authorization patched: ${result.patched}\n`);
}
