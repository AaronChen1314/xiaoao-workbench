(function () {
  "use strict";

  const root = document.getElementById("assistant-root");
  if (!root) return;

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const messagesEl = document.getElementById("assistant-messages");
  const formEl = document.getElementById("assistant-chat-form");
  const inputEl = document.getElementById("assistant-input");
  const sendBtn = document.getElementById("assistant-send-btn");
  const resetBtn = document.getElementById("assistant-reset-btn");
  const voiceBtn = document.getElementById("assistant-voice-btn");
  const statusEl = document.getElementById("assistant-status");
  const pendingCard = document.getElementById("assistant-pending-card");
  const draftTitleEl = document.getElementById("assistant-draft-title");
  const draftBodyEl = document.getElementById("assistant-draft-body");
  const confirmBtn = document.getElementById("assistant-confirm-btn");
  const cancelBtn = document.getElementById("assistant-cancel-btn");

  const qqStateEl = document.getElementById("qq-binding-state");
  const qqCodeBox = document.getElementById("qq-binding-code-box");
  const qqCommandEl = document.getElementById("qq-binding-command");
  const qqCountdownEl = document.getElementById("qq-binding-countdown");
  const qqIssueBtn = document.getElementById("qq-issue-code-btn");
  const qqCopyBtn = document.getElementById("qq-copy-code-btn");
  const qqUnbindBtn = document.getElementById("qq-unbind-btn");

  const pushStateEl = document.getElementById("web-push-state");
  const pushToggleBtn = document.getElementById("web-push-toggle-btn");
  const unreadBadgeEl = document.getElementById("in-app-unread-badge");
  const notifyListEl = document.getElementById("in-app-notify-list");
  const notifyRefreshBtn = document.getElementById("in-app-refresh-btn");
  const notifyReadAllBtn = document.getElementById("in-app-read-all-btn");

  let conversationId = null;
  let pendingAction = null;
  let busy = false;
  let countdownTimer = null;
  let mediaRecorder = null;
  let recordedChunks = [];
  let pushRegistration = null;
  let pushPublicKey = "";
  let pushSubscribed = false;
  let pushBusy = false;

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || "";
  }

  function makeClientRequestId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return "web-" + window.crypto.randomUUID();
    }
    return "web-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
  }

  function formatBjTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(d);
  }

  async function apiJson(url, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign(
      { "X-CSRFToken": csrfToken },
      opts.body && !(opts.body instanceof FormData) ? { "Content-Type": "application/json" } : {},
      opts.headers
    );
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({ ok: false, message: "响应解析失败" }));
    if (!resp.ok && data.ok === undefined) {
      data.ok = false;
    }
    return { status: resp.status, data };
  }

  function buildChannelBadge(channelType) {
    const badge = document.createElement("span");
    const isQQ = channelType === "qqbot" || channelType === "qq";
    badge.className = "assistant-channel-badge " + (isQQ ? "assistant-channel-badge-qq" : "assistant-channel-badge-web");
    badge.textContent = isQQ ? "QQ" : "网页";
    return badge;
  }

  function createMessageNode(msg) {
    const item = document.createElement("div");
    item.className = "assistant-msg " + (msg.role === "user" ? "assistant-msg-user" : "assistant-msg-assistant");
    const body = document.createElement("div");
    body.textContent = msg.content || "";
    item.appendChild(body);
    const meta = document.createElement("div");
    meta.className = "assistant-msg-meta";
    meta.appendChild(buildChannelBadge(msg.channel_type || "web"));
    const label = document.createElement("span");
    const who = msg.role === "user" ? "我" : "小奥同学";
    label.textContent = msg.created_at ? (who + " · " + formatBjTime(msg.created_at)) : who;
    meta.appendChild(label);
    item.appendChild(meta);
    return item;
  }

  function renderMessages(list) {
    messagesEl.textContent = "";
    if (!list || !list.length) {
      const empty = document.createElement("div");
      empty.className = "assistant-msg assistant-msg-assistant";
      empty.textContent = "你好，我是小奥同学！你可以直接点击上方快捷指令查天气、日程、备忘与会议，或在下方输入需求。";
      messagesEl.appendChild(empty);
      return;
    }
    for (const msg of list) {
      messagesEl.appendChild(createMessageNode(msg));
    }
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function appendMessages(msgs) {
    if (!msgs || !msgs.length) return;
    if (messagesEl.children.length === 1 && messagesEl.firstChild.textContent.startsWith("你好，我是小奥同学！")) {
      messagesEl.textContent = "";
    }
    for (const msg of msgs) {
      messagesEl.appendChild(createMessageNode(msg));
    }
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function renderPendingAction(action) {
    pendingAction = action || null;
    if (!pendingAction) {
      pendingCard.hidden = true;
      return;
    }
    const opLabels = { create: "新建腾讯会议", update: "修改腾讯会议", cancel: "取消腾讯会议" };
    draftTitleEl.textContent = "待确认：" + (opLabels[pendingAction.operation] || "会议操作");
    const s = pendingAction.summary || {};
    const b = s.booking || {};
    const lines = [];
    if (s.title || b.title) lines.push("主题：" + (s.title || b.title));
    if (s.start_time_utc) lines.push("开始（北京时间）：" + formatBjTime(s.start_time_utc.endsWith("Z") ? s.start_time_utc : s.start_time_utc + "Z"));
    if (s.end_time_utc) lines.push("结束（北京时间）：" + formatBjTime(s.end_time_utc.endsWith("Z") ? s.end_time_utc : s.end_time_utc + "Z"));
    if (Array.isArray(s.participants) && s.participants.length) {
      lines.push("参会人：" + s.participants.map(p => p.name).join("、"));
    }
    if (pendingAction.expires_at) {
      lines.push("有效期至：" + formatBjTime(pendingAction.expires_at));
    }
    draftBodyEl.textContent = lines.join("\n");
    pendingCard.hidden = false;
  }

  function renderQQBinding(info) {
    if (!info) return;
    if (info.bound && Array.isArray(info.bindings) && info.bindings.length) {
      const list = info.bindings.map(b => `${b.masked_openid}（bot:${b.bot_id}）`).join("、");
      qqStateEl.textContent = "状态：已绑定 QQ · " + list;
      qqUnbindBtn.hidden = false;
    } else if (!info.qq_permission_allowed) {
      qqStateEl.textContent = "状态：当前账号未开通 QQ 联动权限（可继续使用网页端）。";
      qqUnbindBtn.hidden = true;
    } else {
      qqStateEl.textContent = "状态：尚未绑定 QQ";
      qqUnbindBtn.hidden = true;
    }
    qqIssueBtn.disabled = !info.qq_permission_allowed || !info.self_bind_enabled;
  }

  function startCodeCountdown(expiresAtIso) {
    if (countdownTimer) clearInterval(countdownTimer);
    const target = Date.parse(expiresAtIso);
    const tick = () => {
      const left = Math.max(0, Math.floor((target - Date.now()) / 1000));
      if (left <= 0) {
        qqCountdownEl.textContent = "绑定码已过期，请重新生成。";
        clearInterval(countdownTimer);
        countdownTimer = null;
        return;
      }
      const m = Math.floor(left / 60);
      const s = left % 60;
      qqCountdownEl.textContent = `有效期剩余 ${m} 分 ${String(s).padStart(2, "0")} 秒（仅限本人使用一次）`;
    };
    tick();
    countdownTimer = setInterval(tick, 1000);
  }

  async function sendMessage(text) {
    const clean = String(text || "").trim();
    if (!clean || busy) return;
    busy = true;
    sendBtn.disabled = true;
    setStatus("正在处理…");
    try {
      const { data } = await apiJson("/api/assistant/chat", {
        method: "POST",
        body: JSON.stringify({
          message: clean,
          conversation_id: conversationId,
          client_request_id: makeClientRequestId(),
        }),
      });
      if (data.ok) {
        conversationId = data.conversation_id || conversationId;
        appendMessages(data.messages || []);
        if (data.invitation_url) {
          const card = messagesEl.lastElementChild;
          const copy = document.createElement("button");
          copy.type = "button";
          copy.className = "btn btn-sm";
          copy.textContent = "复制专属邀请";
          copy.addEventListener("click", async () => {
            try {
              await navigator.clipboard.writeText(data.invitation_url);
              setStatus("已复制，请私发给受邀人");
            } catch {
              const input = document.createElement("input");
              input.readOnly = true;
              input.value = data.invitation_url;
              input.setAttribute("aria-label", "专属邀请链接");
              copy.replaceWith(input);
              input.select();
            }
          });
          card.appendChild(copy);
        } else {
          renderPendingAction(data.pending_action || null);
        }
        inputEl.value = "";
        setStatus("");
      } else {
        setStatus(data.message || "发送失败，请重试");
      }
    } catch {
      setStatus("网络异常，请重试");
    } finally {
      busy = false;
      sendBtn.disabled = false;
    }
  }

  async function handleConfirm(confirmed) {
    if (!pendingAction || busy) return;
    busy = true;
    confirmBtn.disabled = true;
    cancelBtn.disabled = true;
    setStatus(confirmed ? "正在提交确认…" : "正在撤回草稿…");
    try {
      const { data } = await apiJson(`/api/assistant/actions/${pendingAction.action_id}/confirm`, {
        method: "POST",
        body: JSON.stringify({ confirmed }),
      });
      if (data.ok) {
        renderPendingAction(null);
        appendMessages([
          {
            role: "assistant",
            content: data.message || (confirmed ? "已提交执行。" : "已撤回草稿。"),
            created_at: new Date().toISOString(),
          },
        ]);
        setStatus("");
      } else {
        setStatus(data.message || "确认失败");
      }
    } catch {
      setStatus("网络异常，请重试");
    } finally {
      busy = false;
      confirmBtn.disabled = false;
      cancelBtn.disabled = false;
    }
  }

  async function toggleVoice() {
    if (mediaRecorder && mediaRecorder.state === "recording") {
      mediaRecorder.stop();
      voiceBtn.textContent = "语音输入";
      setStatus("正在识别语音…");
      return;
    }
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function" || typeof MediaRecorder === "undefined") {
      setStatus("当前浏览器不支持录音，请直接输入文字。");
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      recordedChunks = [];
      mediaRecorder = new MediaRecorder(stream);
      mediaRecorder.ondataavailable = e => {
        if (e.data && e.data.size > 0) recordedChunks.push(e.data);
      };
      mediaRecorder.onstop = async () => {
        stream.getTracks().forEach(t => t.stop());
        const blob = new Blob(recordedChunks, { type: mediaRecorder.mimeType || "audio/webm" });
        const form = new FormData();
        form.append("audio", blob, "voice.webm");
        try {
          const { data } = await apiJson("/api/assistant/transcribe", { method: "POST", body: form });
          if (data.ok && data.text) {
            inputEl.value = (inputEl.value ? inputEl.value + " " : "") + data.text;
            inputEl.focus();
            setStatus("语音已转写，请核对后发送。");
          } else {
            setStatus(data.message || "未识别到语音内容。");
          }
        } catch {
          setStatus("语音转写请求失败。");
        }
      };
      mediaRecorder.start();
      voiceBtn.textContent = "停止录音";
      setStatus("正在录音，再次点击结束…");
    } catch {
      setStatus("无法访问麦克风，请检查浏览器权限。");
    }
  }

  formEl.addEventListener("submit", e => {
    e.preventDefault();
    sendMessage(inputEl.value);
  });

  inputEl.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage(inputEl.value);
    }
  });

  document.querySelectorAll("[data-quick-cmd]").forEach(btn => {
    btn.addEventListener("click", () => sendMessage(btn.getAttribute("data-quick-cmd")));
  });

  confirmBtn.addEventListener("click", () => handleConfirm(true));
  cancelBtn.addEventListener("click", () => handleConfirm(false));
  voiceBtn.addEventListener("click", toggleVoice);

  resetBtn.addEventListener("click", async () => {
    const { data } = await apiJson("/api/assistant/conversations/reset", { method: "POST", body: "{}" });
    if (data.ok) {
      conversationId = data.conversation.id;
      renderMessages([]);
      renderPendingAction(null);
      setStatus("已开启新对话");
    }
  });

  qqIssueBtn.addEventListener("click", async () => {
    qqIssueBtn.disabled = true;
    const { data } = await apiJson("/api/assistant/qq-binding/code", { method: "POST", body: "{}" });
    qqIssueBtn.disabled = false;
    if (data.ok) {
      qqCommandEl.textContent = data.command;
      qqCodeBox.hidden = false;
      startCodeCountdown(data.expires_at);
    } else if (typeof showToast === "function") {
      showToast(data.message || "生成绑定码失败", "danger");
    }
  });

  qqCopyBtn.addEventListener("click", async () => {
    const text = qqCommandEl.textContent || "";
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      if (typeof showToast === "function") showToast("已复制绑定指令：" + text, "success");
    } catch {
      if (typeof showToast === "function") showToast("请手动复制：" + text, "warning");
    }
  });

  qqUnbindBtn.addEventListener("click", async () => {
    if (!window.confirm("确定要解绑当前 QQ 账号吗？解绑后可随时重新生成绑定码，已有会议和备忘会完整保留。")) return;
    const { data } = await apiJson("/api/assistant/qq-binding/unbind", { method: "POST", body: "{}" });
    if (data.ok) {
      qqCodeBox.hidden = true;
      const statusResp = await apiJson("/api/assistant/qq-binding", { method: "GET" });
      if (statusResp.data.ok) renderQQBinding(statusResp.data);
      if (typeof showToast === "function") showToast(data.message || "已解绑 QQ", "success");
    }
  });

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = window.atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) {
      outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
  }

  function updatePushUi(stateText, subscribed, enabled) {
    pushSubscribed = Boolean(subscribed);
    if (pushStateEl) pushStateEl.textContent = stateText;
    if (pushToggleBtn) {
      pushToggleBtn.disabled = !enabled || pushBusy;
      pushToggleBtn.textContent = pushSubscribed ? "关闭浏览器离线提醒" : "开启浏览器离线提醒";
      pushToggleBtn.className = pushSubscribed ? "btn btn-outline" : "btn btn-primary";
    }
  }

  async function initWebPush() {
    if (!pushStateEl || !pushToggleBtn) return;
    if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
      updatePushUi("状态：当前浏览器不支持 Web Push 离线推送（站内通知仍正常可用）", false, false);
      return;
    }
    try {
      const { data } = await apiJson("/api/assistant/push/config", { method: "GET" });
      if (!data.ok || !data.enabled || !data.public_key) {
        updatePushUi("状态：服务端暂未启用 Web Push（站内通知仍正常可用）", false, false);
        return;
      }
      pushPublicKey = data.public_key;
      pushRegistration = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
      const existing = await pushRegistration.pushManager.getSubscription();
      if (existing) {
        updatePushUi("状态：已开启浏览器离线提醒", true, true);
      } else {
        updatePushUi("状态：未开启浏览器离线提醒", false, true);
      }
    } catch {
      updatePushUi("状态：浏览器推送初始化失败（可刷新重试）", false, false);
    }
  }

  async function toggleWebPush() {
    if (!pushRegistration || !pushPublicKey || pushBusy) return;
    pushBusy = true;
    pushToggleBtn.disabled = true;
    try {
      const existing = await pushRegistration.pushManager.getSubscription();
      if (existing) {
        await apiJson("/api/assistant/push/unsubscribe", {
          method: "POST",
          body: JSON.stringify({ endpoint: existing.endpoint }),
        });
        await existing.unsubscribe();
        updatePushUi("状态：已关闭浏览器离线提醒", false, true);
        if (typeof showToast === "function") showToast("已关闭浏览器离线提醒", "success");
        return;
      }
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        updatePushUi("状态：浏览器通知权限未授予，请在地址栏权限设置中允许通知", false, true);
        return;
      }
      const subscription = await pushRegistration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(pushPublicKey),
      });
      const payload = typeof subscription.toJSON === "function" ? subscription.toJSON() : { endpoint: subscription.endpoint };
      const { data } = await apiJson("/api/assistant/push/subscribe", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (!data.ok) {
        await subscription.unsubscribe().catch(() => {});
        updatePushUi("状态：订阅保存失败：" + (data.message || "请重试"), false, true);
        if (typeof showToast === "function") showToast(data.message || "订阅保存失败", "danger");
        return;
      }
      updatePushUi("状态：已开启浏览器离线提醒", true, true);
      if (typeof showToast === "function") showToast("已开启浏览器离线提醒", "success");
    } catch {
      updatePushUi("状态：操作浏览器推送失败，请检查 HTTPS 或通知权限", pushSubscribed, true);
    } finally {
      pushBusy = false;
      if (pushToggleBtn) pushToggleBtn.disabled = !pushPublicKey;
    }
  }

  function formatChannelSummary(summary) {
    const raw = String(summary || "in_app").split(",").map(s => s.trim()).filter(Boolean);
    const map = { qq: "QQ", in_app: "站内", web_push: "浏览器推送" };
    return raw.map(k => map[k] || k).join(" · ");
  }

  function renderInAppNotifications(payload) {
    if (!notifyListEl) return;
    const list = Array.isArray(payload?.notifications) ? payload.notifications : [];
    const unread = Number(payload?.unread_count || 0);
    if (unreadBadgeEl) {
      if (unread > 0) {
        unreadBadgeEl.textContent = String(unread);
        unreadBadgeEl.hidden = false;
      } else {
        unreadBadgeEl.textContent = "0";
        unreadBadgeEl.hidden = true;
      }
    }
    if (notifyReadAllBtn) {
      notifyReadAllBtn.disabled = unread <= 0;
    }
    notifyListEl.textContent = "";
    if (!list.length) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.style.fontSize = "12px";
      empty.textContent = "暂无站内提醒通知。";
      notifyListEl.appendChild(empty);
      return;
    }
    for (const item of list) {
      const card = document.createElement("div");
      card.className = "assistant-notify-item" + (item.is_read ? "" : " assistant-notify-item-unread");

      const title = document.createElement("div");
      title.className = "assistant-notify-item-title";
      title.textContent = (item.is_read ? "" : "● ") + (item.title || "小奥同学提醒");
      card.appendChild(title);

      const body = document.createElement("div");
      body.className = "assistant-notify-item-body";
      body.textContent = item.body || "";
      card.appendChild(body);

      const foot = document.createElement("div");
      foot.className = "assistant-notify-item-foot";

      const meta = document.createElement("span");
      const timeStr = item.created_at ? formatBjTime(item.created_at) : "";
      meta.textContent = [timeStr, formatChannelSummary(item.channel_summary)].filter(Boolean).join(" · ");
      foot.appendChild(meta);

      if (!item.is_read) {
        const markBtn = document.createElement("button");
        markBtn.type = "button";
        markBtn.className = "btn btn-outline";
        markBtn.style.padding = "2px 8px";
        markBtn.style.fontSize = "11px";
        markBtn.textContent = "标为已读";
        markBtn.addEventListener("click", async () => {
          markBtn.disabled = true;
          const { data } = await apiJson(`/api/assistant/notifications/${item.id}/read`, {
            method: "POST",
            body: "{}",
          });
          if (data.ok) {
            await loadInAppNotifications();
          } else {
            markBtn.disabled = false;
          }
        });
        foot.appendChild(markBtn);
      }

      card.appendChild(foot);
      notifyListEl.appendChild(card);
    }
  }

  async function loadInAppNotifications() {
    if (!notifyListEl) return;
    try {
      const { data } = await apiJson("/api/assistant/notifications", { method: "GET" });
      if (data.ok) {
        renderInAppNotifications(data);
      } else {
        notifyListEl.textContent = "";
        const err = document.createElement("div");
        err.className = "muted";
        err.style.fontSize = "12px";
        err.textContent = data.message || "加载站内通知失败";
        notifyListEl.appendChild(err);
      }
    } catch {
      notifyListEl.textContent = "";
      const err = document.createElement("div");
      err.className = "muted";
      err.style.fontSize = "12px";
      err.textContent = "站内通知暂时不可用";
      notifyListEl.appendChild(err);
    }
  }

  if (pushToggleBtn) {
    pushToggleBtn.addEventListener("click", toggleWebPush);
  }
  if (notifyRefreshBtn) {
    notifyRefreshBtn.addEventListener("click", loadInAppNotifications);
  }
  if (notifyReadAllBtn) {
    notifyReadAllBtn.addEventListener("click", async () => {
      notifyReadAllBtn.disabled = true;
      const { data } = await apiJson("/api/assistant/notifications/read-all", {
        method: "POST",
        body: "{}",
      });
      if (data.ok) {
        await loadInAppNotifications();
        if (typeof showToast === "function") showToast("已全部标为已读", "success");
      } else {
        notifyReadAllBtn.disabled = false;
      }
    });
  }

  (async function bootstrap() {
    const { data } = await apiJson("/api/assistant/bootstrap", { method: "GET" });
    if (!data.ok) {
      setStatus(data.message || "初始化失败");
      return;
    }
    conversationId = data.conversation?.id || null;
    renderMessages(data.messages || []);
    renderPendingAction(data.pending_action || null);
    renderQQBinding(data.qq_binding || null);
    loadInAppNotifications();
    initWebPush();
  })();
})();
