const mailboxTestLabels = {
  success: '连接成功', auth_failed: '授权失败', timeout: '连接超时',
  unreachable: '服务器不可达', config_error: '配置错误', busy: '测试中',
};

document.querySelectorAll('[data-mailbox-test]').forEach(button => {
  const output = document.getElementById(button.getAttribute('aria-describedby'));
  const select = document.getElementById(button.dataset.mailboxSelect);
  const results = new Map();
  select?.addEventListener('change', () => {
    output.textContent = results.get(select.value) || '';
  });
  button.addEventListener('click', async () => {
    const id = select?.value || button.dataset.mailboxTest;
    if (!id || button.disabled) return;
    button.disabled = true;
    results.set(id, '测试中…');
    output.textContent = '测试中…';
    let message;
    try {
      const response = await fetch('/api/test_email', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken},
        body: JSON.stringify({email_id: id}),
      });
      const result = await response.json();
      const label = mailboxTestLabels[result.status];
      const time = result.tested_at ? new Date(result.tested_at).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai'}) : '';
      message = [label, result.message, time].filter(Boolean).join(' · ');
    } catch {
      message = '测试请求失败，请检查网络后重试。';
    } finally {
      results.set(id, message);
      if (!select || select.value === id) output.textContent = message;
      button.disabled = false;
    }
  });
});
