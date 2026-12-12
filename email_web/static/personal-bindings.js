(() => {
  'use strict';

  const POP3_HOSTS = {
    'qq.com': 'pop.qq.com',
    'vip.qq.com': 'pop.qq.com',
    'foxmail.com': 'pop.qq.com',
    '163.com': 'pop.163.com',
    'vip.163.com': 'pop.163.com',
    '126.com': 'pop.126.com',
    'yeah.net': 'pop.yeah.net',
    'sina.com': 'pop.sina.com',
    'sina.cn': 'pop.sina.com',
    'sohu.com': 'pop3.sohu.com',
    'aliyun.com': 'pop3.aliyun.com',
    'outlook.com': 'outlook.office365.com',
    'hotmail.com': 'outlook.office365.com',
    'live.com': 'outlook.office365.com',
    'gmail.com': 'pop.gmail.com',
    'icloud.com': 'pop.mail.me.com',
    'me.com': 'pop.mail.me.com',
  };

  function resolvePop3Guide(email) {
    const cleaned = (email || '').replace(/\s+/g, '').toLowerCase();
    const domain = cleaned.includes('@') ? cleaned.split('@')[1] : '';
    if (!domain || ['qq.com', 'vip.qq.com', 'foxmail.com'].includes(domain)) {
      return {
        title: 'QQ 邮箱获取 POP3 授权码步骤',
        steps: [
          '登录 QQ 邮箱网页版（mail.qq.com）。',
          '进入「设置」→「账号」。',
          '找到 POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV 服务设置。',
          '按页面要求开启 POP3/SMTP 服务。',
          '根据页面提示完成验证并生成授权码。',
          '将生成的授权码复制到网站的 POP3 授权码输入框。',
        ],
      };
    }
    if (['163.com', 'vip.163.com', '126.com', 'yeah.net'].includes(domain)) {
      return {
        title: '网易邮箱（163 / 126 / yeah.net）获取 POP3 授权码步骤',
        steps: [
          `登录对应网易邮箱网页版（如 mail.${domain === 'vip.163.com' ? 'vip.163.com' : domain}）。`,
          '点击顶部「设置」→「POP3/SMTP/IMAP」。',
          '开启「POP3/SMTP 服务」，按提示完成安全验证。',
          '点击「新增授权密码」并完成验证，记录生成的授权码。',
          '将授权码粘贴到网站的 POP3 授权码输入框。',
        ],
      };
    }
    if (['outlook.com', 'hotmail.com', 'live.com'].includes(domain)) {
      return {
        title: 'Outlook / Hotmail 邮箱 POP3 设置步骤',
        steps: [
          '登录 Outlook 网页版（outlook.live.com），进入右上角「设置」→「邮件」→「同步电子邮件」。',
          '开启「允许设备和应用使用 POP」并保存。',
          '若账号开启了双重验证，请前往 Microsoft 账号安全设置生成「应用密码」。',
          '将应用密码或对应授权凭证填入 POP3 授权码输入框。',
        ],
      };
    }
    if (domain === 'gmail.com') {
      return {
        title: 'Gmail 获取 POP3 应用专用密码步骤',
        steps: [
          '登录 Gmail 网页版，进入「设置」→「查看所有设置」→「转发和 POP/IMAP」，启用 POP。',
          '在 Google 账号「安全性」中开启「两步验证」。',
          '进入「应用专用密码」，生成一个新的邮件专用密码。',
          '将生成的 16 位应用专用密码填入 POP3 授权码输入框。',
        ],
      };
    }
    if (['aliyun.com', 'sina.com', 'sina.cn', 'sohu.com', 'icloud.com', 'me.com'].includes(domain)) {
      return {
        title: `${domain} 邮箱获取 POP3 授权码步骤`,
        steps: [
          `登录 ${domain} 对应邮箱网页版或账号安全中心。`,
          '在「设置 → 客户端/POP3/SMTP」中开启 POP3 服务。',
          '按服务商提示生成「客户端授权码」或「应用专用密码」（非登录密码）。',
          '将生成的授权码复制到网站的 POP3 授权码输入框。',
        ],
      };
    }
    return {
      title: `${domain} 邮箱获取 POP3 授权码指引`,
      steps: [
        `登录 ${domain} 邮箱网页版（或联系您的高校/企业邮箱管理员）。`,
        '在邮箱「设置 → 账户安全 / 客户端设置」中确认已开启 POP3 服务。',
        '若邮箱要求独立客户端密码或应用专用密码，请生成后复制。',
        '如高校/企业邮箱使用自定义服务器地址，可展开下方「高级」填写 POP3 主机和端口。',
      ],
    };
  }

  function inferPopHost(email) {
    const cleaned = (email || '').replace(/\s+/g, '').toLowerCase();
    if (!cleaned.includes('@')) return 'pop.qq.com';
    const domain = cleaned.split('@')[1];
    return POP3_HOSTS[domain] || (domain ? `pop.${domain}` : 'pop.qq.com');
  }

  function validateFullEmail(raw) {
    const cleaned = (raw || '').replace(/\s+/g, '').toLowerCase();
    if (!cleaned) return '请输入完整邮箱地址，包含 @ 及域名。';
    if ((cleaned.match(/@/g) || []).length !== 1) return '请填写完整邮箱地址，包含 @ 及域名（不要包含多个 @）。';
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(cleaned)) return '邮箱格式不正确，例如：member@example.com。';
    return null;
  }

  async function postJson(url, body) {
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok && data.ok !== false, status: res.status, data };
  }

  function showStatusMsg(el, ok, text) {
    if (!el) return;
    el.hidden = false;
    el.className = 'pb-msg ' + (ok ? 'is-success' : 'is-error');
    el.textContent = text || '';
  }

  function initPersonalMailWidget(prefix, options = {}) {
    const form = document.getElementById(`${prefix}-mail-form`);
    if (!form) return null;
    const addrInput = document.getElementById(`${prefix}-mail-addr`);
    const codeInput = document.getElementById(`${prefix}-mail-code`);
    const hostInput = document.getElementById(`${prefix}-mail-host`);
    const portInput = document.getElementById(`${prefix}-mail-port`);
    const submitBtn = document.getElementById(`${prefix}-mail-submit`);
    const msgEl = document.getElementById(`${prefix}-mail-msg`);
    const helpBtn = document.getElementById(`${prefix}-pop3-help-btn`);
    const helpBox = document.getElementById(`${prefix}-pop3-help-box`);
    const helpTitle = document.getElementById(`${prefix}-pop3-help-title`);
    const helpList = document.getElementById(`${prefix}-pop3-help-list`);
    let hostManuallyEdited = false;

    function renderPop3Help() {
      if (!helpTitle || !helpList) return;
      const guide = resolvePop3Guide(addrInput?.value || '');
      helpTitle.textContent = guide.title;
      helpList.replaceChildren();
      guide.steps.forEach(stepText => {
        const li = document.createElement('li');
        li.textContent = stepText;
        helpList.appendChild(li);
      });
    }

    helpBtn?.addEventListener('click', () => {
      if (!helpBox) return;
      const nextHidden = !helpBox.hidden;
      helpBox.hidden = nextHidden;
      helpBtn.setAttribute('aria-expanded', nextHidden ? 'false' : 'true');
      if (!nextHidden) renderPop3Help();
    });

    hostInput?.addEventListener('input', () => {
      hostManuallyEdited = true;
    });

    addrInput?.addEventListener('input', () => {
      if (hostInput && !hostManuallyEdited) {
        hostInput.value = inferPopHost(addrInput.value);
      }
      if (helpBox && !helpBox.hidden) {
        renderPop3Help();
      }
    });

    form.addEventListener('submit', async e => {
      e.preventDefault();
      const addr = (addrInput?.value || '').trim();
      const authCode = codeInput?.value || '';
      const emailErr = validateFullEmail(addr);
      if (emailErr) {
        showStatusMsg(msgEl, false, emailErr);
        return;
      }
      if (!authCode.trim()) {
        showStatusMsg(msgEl, false, '请输入邮箱 POP3 授权码。');
        return;
      }
      const origLabel = submitBtn?.textContent || '保存并测试';
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '验证连接中…';
      }
      const payload = {
        email_address: addr,
        auth_code: authCode,
      };
      if (hostInput && hostInput.value.trim()) payload.pop_host = hostInput.value.trim();
      if (portInput && portInput.value.trim()) payload.pop_port = portInput.value.trim();

      const res = await postJson('/api/personal/mail', payload);
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = origLabel;
      }
      if (!res.ok) {
        showStatusMsg(msgEl, false, res.data.error || res.data.message || '邮箱连接验证失败，请核对邮箱地址与 POP3 授权码。');
        return;
      }
      showStatusMsg(msgEl, true, res.data.message || '邮箱绑定成功。');
      if (typeof options.onSuccess === 'function') {
        options.onSuccess(res.data);
      }
    });

    return { renderPop3Help };
  }

  function initPersonalMeetingWidget(prefix, options = {}) {
    const startBtn = document.getElementById(`${prefix}-oauth-btn`);
    if (!startBtn) return null;
    const checkBtn = document.getElementById(`${prefix}-oauth-check-btn`);
    const badgeEl = document.getElementById(`${prefix}-oauth-status`);
    const qrBox = document.getElementById(`${prefix}-qr-box`);
    const qrImg = document.getElementById(`${prefix}-oauth-qr`);
    const oauthLink = document.getElementById(`${prefix}-oauth-link`);
    const msgEl = document.getElementById(`${prefix}-meeting-msg`);
    const nextBtn = document.getElementById(`${prefix}-step3-next`);
    const openApiForm = document.getElementById(`${prefix}-openapi-form`);
    let pollTimer = null;
    const api = options.api || '/api/personal/meeting';
    const scope = options.teamId ? {team_id: options.teamId} : {};
    let activeCredentialId = options.credentialId || null;
    let activeCreateNew = false;

    function buildStatusUrl() {
      const params = new URLSearchParams();
      if (options.teamId) params.set('team_id', String(options.teamId));
      if (activeCreateNew) params.set('create_new', '1');
      else if (activeCredentialId) params.set('credential_id', String(activeCredentialId));
      const qs = params.toString();
      return api + '/oauth/status' + (qs ? '?' + qs : '');
    }

    function stopPoll() {
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
    }
    window.addEventListener('pagehide', stopPoll);

    function applyPayload(payload, { silentIfIdle = false } = {}) {
      const status = payload?.status || 'idle';
      const authUrl = payload?.auth_url || payload?.url || '';
      const qrDataUrl = payload?.qr_data_url || '';

      if (badgeEl) {
        badgeEl.className = 'pb-status-badge';
        if (status === 'authenticated') {
          badgeEl.classList.add('is-ok');
          badgeEl.textContent = payload.account ? `已授权（${payload.account}）` : '已授权';
        } else if (status === 'expired') {
          badgeEl.classList.add('is-err');
          badgeEl.textContent = '授权失效';
        } else if (status === 'failed' || status === 'error') {
          badgeEl.classList.add('is-err');
          badgeEl.textContent = '授权失败';
        } else if (status === 'starting' || status === 'awaiting_authorization') {
          badgeEl.classList.add('is-pending');
          badgeEl.textContent = status === 'awaiting_authorization' ? '授权中（请微信扫码）' : '授权中…';
        } else {
          badgeEl.textContent = '未授权';
        }
      }

      if (authUrl && status !== 'authenticated') {
        if (qrBox) qrBox.hidden = false;
        if (qrImg && qrDataUrl) {
          qrImg.src = qrDataUrl;
          qrImg.hidden = false;
        }
        if (oauthLink) {
          oauthLink.href = authUrl;
          oauthLink.hidden = false;
        }
      } else if (status === 'authenticated' || status === 'failed' || status === 'error') {
        if (qrBox) qrBox.hidden = true;
      }

      if (status === 'authenticated') {
        stopPoll();
        if (nextBtn) nextBtn.hidden = false;
        showStatusMsg(msgEl, true, '腾讯会议授权已生效，可用于会议预约。');
        if (activeCreateNew) {
          activeCreateNew = false;
          if (typeof window !== 'undefined' && window.location) {
            setTimeout(() => window.location.reload(), 600);
          }
        }
        if (typeof options.onAuthenticated === 'function') options.onAuthenticated(payload);
        return;
      }
      if (status === 'expired') {
        stopPoll();
        showStatusMsg(msgEl, false, '腾讯会议授权已失效，请重新点击扫码授权。');
        return;
      }
      if (status === 'failed' || status === 'error') {
        stopPoll();
        showStatusMsg(msgEl, false, payload?.error || '扫码授权未完成，请重新扫码或稍后重试。');
        return;
      }
      if (status === 'starting' || status === 'awaiting_authorization') {
        showStatusMsg(msgEl, true, status === 'awaiting_authorization' ? '请使用微信扫描上方二维码确认授权。' : '正在准备授权二维码…');
        stopPoll();
        pollTimer = setTimeout(() => { void pollStatus(); }, 1500);
        return;
      }
      if (!silentIfIdle) {
        showStatusMsg(msgEl, false, '当前尚未完成授权，请点击「一键扫码授权腾讯会议」。');
      }
    }

    async function pollStatus(manual = false) {
      try {
        const res = await fetch(buildStatusUrl(), { cache: 'no-store' });
        const data = await res.json().catch(() => ({}));
        applyPayload(data, { silentIfIdle: !manual });
      } catch (_err) {
        stopPoll();
        showStatusMsg(msgEl, false, '暂时无法读取授权状态，请稍后重试。');
      }
    }

    async function beginOAuth({ credentialId = options.credentialId || null, createNew = false } = {}) {
      activeCredentialId = credentialId;
      activeCreateNew = Boolean(createNew);
      if (typeof options.onStart === 'function') options.onStart();
      if (nextBtn) nextBtn.hidden = true;
      if (badgeEl) {
        badgeEl.className = 'pb-status-badge is-pending';
        badgeEl.textContent = '授权中…';
      }
      startBtn.disabled = true;
      try {
        const body = { ...scope, reauthorize: true };
        if (activeCreateNew) body.create_new = true;
        else if (activeCredentialId) body.credential_id = activeCredentialId;
        const res = await postJson(api + '/oauth/start', body);
        applyPayload(res.ok ? res.data : { ...res.data, status: 'failed' });
      } finally {
        startBtn.disabled = false;
      }
    }

    startBtn.addEventListener('click', () => { void beginOAuth(); });

    document.getElementById(`${prefix}-add-account-btn`)?.addEventListener('click', () => {
      void beginOAuth({ credentialId: null, createNew: true });
    });

    document.querySelectorAll('.js-team-reauth-cred').forEach(btn => {
      btn.addEventListener('click', () => {
        const cid = Number(btn.dataset.credentialId || 0) || null;
        void beginOAuth({ credentialId: cid, createNew: false });
      });
    });

    checkBtn?.addEventListener('click', () => { activeCreateNew = false; void pollStatus(true); });

    openApiForm?.addEventListener('submit', async e => {
      e.preventDefault();
      const appid = document.getElementById(`${prefix}-appid`)?.value || '';
      const sid = document.getElementById(`${prefix}-sid`)?.value || '';
      const skey = document.getElementById(`${prefix}-skey`)?.value || '';
      const res = await postJson(api + '/openapi', {
        ...scope,
        api_app_id: appid,
        secret_id: sid,
        secret_key: skey,
      });
      showStatusMsg(msgEl, res.ok, res.data.message || res.data.error);

    });

    return { stopPoll, pollStatus };
  }

  window.PersonalBindings = {
    resolvePop3Guide,
    inferPopHost,
    validateFullEmail,
    initPersonalMailWidget,
    initPersonalMeetingWidget,
  };
})();
