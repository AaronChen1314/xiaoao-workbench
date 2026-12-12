(() => {
  'use strict';
  const root = document.getElementById('team-onboarding-app');
  if (!root) return;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  let activeStep = Number(root.dataset.initialStep || 1);
  let oauthPollTimer = null;

  const panels = [1, 2, 3].map(n => document.getElementById('wizard-step-' + n));
  const nodes = Array.from(document.querySelectorAll('[data-step-node]'));
  const progressLabel = document.getElementById('wizard-progress-label');

  function showStep(step) {
    activeStep = Math.max(1, Math.min(3, Number(step) || 1));
    panels.forEach((p, idx) => {
      if (p) p.hidden = idx + 1 !== activeStep;
    });
    nodes.forEach(node => {
      node.classList.toggle('is-active', Number(node.dataset.stepNode) === activeStep);
    });
    if (progressLabel) progressLabel.textContent = `当前第 ${activeStep} / 3 步`;
  }

  nodes.forEach(node => {
    node.addEventListener('click', () => showStep(node.dataset.stepNode));
  });
  showStep(activeStep);

  async function postJson(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok && data.ok !== false, status: res.status, data };
  }

  function setStatus(el, ok, msg) {
    if (!el) return;
    el.hidden = false;
    el.className = 'alert ' + (ok ? 'alert-success' : 'alert-danger');
    el.textContent = msg;
  }

  // Step 1: Mail configuration & test
  const mailForm = document.getElementById('onboarding-mail-form');
  const mailStatus = document.getElementById('onboarding-mail-status');
  const mailNextBtn = document.getElementById('onboarding-mail-next');
  mailForm?.addEventListener('submit', async e => {
    e.preventDefault();
    const btn = document.getElementById('onboarding-mail-test-btn');
    if (btn) btn.disabled = true;
    try {
      const payload = {
        display_name: document.getElementById('ob-mail-name')?.value || '',
        email_address: document.getElementById('ob-mail-addr')?.value || '',
        auth_code: document.getElementById('ob-mail-code')?.value || '',
        pop_host: document.getElementById('ob-mail-host')?.value || 'pop.qq.com',
        pop_port: document.getElementById('ob-mail-port')?.value || '995',
      };
      const res = await postJson('/api/onboarding/team/mail', payload);
      setStatus(mailStatus, res.ok, res.data.message || res.data.error || '测试完成');
      if (res.ok) {
        nodes[0]?.classList.add('is-done');
        if (mailNextBtn) mailNextBtn.hidden = false;
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  mailNextBtn?.addEventListener('click', () => showStep(2));

  // Step 2: Meeting mode switch + OAuth + OpenAPI
  const modeBtns = Array.from(document.querySelectorAll('[data-meeting-mode]'));
  const oauthPane = document.getElementById('ob-meeting-oauth-pane');
  const openapiPane = document.getElementById('ob-meeting-openapi-pane');
  modeBtns.forEach(btn => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.meetingMode;
      modeBtns.forEach(b => b.classList.toggle('is-active', b === btn));
      if (oauthPane) oauthPane.hidden = mode !== 'tmeet_oauth';
      if (openapiPane) openapiPane.hidden = mode !== 'openapi';
    });
  });

  const oauthStartBtn = document.getElementById('ob-oauth-start-btn');
  const oauthLink = document.getElementById('ob-oauth-link');
  const oauthStatus = document.getElementById('ob-meeting-status');
  const meetingNextBtn = document.getElementById('onboarding-meeting-next');

  async function pollOauth() {
    const res = await fetch('/api/onboarding/team/meeting/oauth/status', { cache: 'no-store' });
    const data = await res.json().catch(() => ({}));
    if (data.url && oauthLink) {
      oauthLink.href = data.url;
      oauthLink.hidden = false;
    }
    if (data.status === 'authenticated') {
      clearInterval(oauthPollTimer);
      oauthPollTimer = null;
      setStatus(oauthStatus, true, '腾讯会议扫码授权成功！' + (data.account ? `（${data.account}）` : ''));
      nodes[1]?.classList.add('is-done');
      if (meetingNextBtn) meetingNextBtn.hidden = false;
    } else if (data.status === 'failed') {
      clearInterval(oauthPollTimer);
      oauthPollTimer = null;
      setStatus(oauthStatus, false, data.error || '授权失败，请重试。');
    }
  }

  oauthStartBtn?.addEventListener('click', async () => {
    oauthStartBtn.disabled = true;
    try {
      const res = await postJson('/api/onboarding/team/meeting/oauth/start', { reauthorize: true });
      const data = res.data;
      if (data.status === 'authenticated') {
        setStatus(oauthStatus, true, '腾讯会议已处于有效授权状态。');
        nodes[1]?.classList.add('is-done');
        if (meetingNextBtn) meetingNextBtn.hidden = false;
      } else if (data.status === 'failed') {
        setStatus(oauthStatus, false, data.error || '发起授权失败。');
      } else {
        setStatus(oauthStatus, true, '已发起扫码授权，请点击下方链接完成扫码（自动检测结果）…');
        if (oauthPollTimer) clearInterval(oauthPollTimer);
        oauthPollTimer = setInterval(pollOauth, 2000);
        pollOauth();
      }
    } finally {
      oauthStartBtn.disabled = false;
    }
  });

  const openapiForm = document.getElementById('ob-openapi-form');
  openapiForm?.addEventListener('submit', async e => {
    e.preventDefault();
    const res = await postJson('/api/onboarding/team/meeting/openapi', {
      api_app_id: document.getElementById('ob-api-appid')?.value || '',
      api_sdk_id: document.getElementById('ob-api-sdkid')?.value || '',
      secret_id: document.getElementById('ob-api-secretid')?.value || '',
      secret_key: document.getElementById('ob-api-secretkey')?.value || '',
    });
    setStatus(oauthStatus, res.ok, res.data.message || res.data.error || '保存完成');
    if (res.ok) {
      nodes[1]?.classList.add('is-done');
      if (meetingNextBtn) meetingNextBtn.hidden = false;
    }
  });
  meetingNextBtn?.addEventListener('click', () => showStep(3));

  // Skip buttons
  document.querySelectorAll('[data-skip-step]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const step = btn.dataset.skipStep;
      const res = await postJson('/api/onboarding/team/skip', { step });
      if (step === '1') showStep(2);
      else if (step === '2') showStep(3);
      else if (res.data.redirect_url) location.href = res.data.redirect_url;
    });
  });

  // Step 3: Connectivity test & complete
  const testAllBtn = document.getElementById('ob-test-all-btn');
  const mailHealthEl = document.getElementById('ob-health-mail');
  const meetingHealthEl = document.getElementById('ob-health-meeting');
  testAllBtn?.addEventListener('click', async () => {
    testAllBtn.disabled = true;
    try {
      const res = await postJson('/api/onboarding/team/test-all', {});
      const mail = res.data.mail || {};
      const meeting = res.data.meeting || {};
      if (mailHealthEl) {
        mailHealthEl.textContent = (mail.ok ? '✅ 已连通：' : '⚠️ 未连通：') + (mail.message || '');
      }
      if (meetingHealthEl) {
        meetingHealthEl.textContent = (meeting.ok ? '✅ 已连通：' : '⚠️ 未连通：') + (meeting.message || '');
      }
      if (res.ok) nodes[2]?.classList.add('is-done');
    } finally {
      testAllBtn.disabled = false;
    }
  });

  document.getElementById('ob-complete-btn')?.addEventListener('click', async () => {
    const res = await postJson('/api/onboarding/team/complete', {});
    if (res.data.redirect_url) location.href = res.data.redirect_url;
  });

  document.getElementById('ob-gen-invite-btn')?.addEventListener('click', async () => {
    const out = document.getElementById('ob-invite-output');
    const res = await postJson('/api/team-invites/create', { days: 7, max_uses: 20 });
    if (out) {
      out.hidden = false;
      out.textContent = res.ok
        ? `团队邀请码：${res.data.code}（7 天内有效，最多 20 人使用）`
        : (res.data.error || '生成失败');
    }
  });
})();
