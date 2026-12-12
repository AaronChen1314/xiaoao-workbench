(() => {
  const controllers = new Set();
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('pagehide', () => {
      for (const c of controllers) c.abort();
      controllers.clear();
    });
  }

  document.addEventListener('click', event => {
    const emailBtnAll = event.target.closest?.('[data-modal-email-all]');
    if (emailBtnAll) {
      const form = emailBtnAll.closest('form');
      form?.querySelectorAll('input[name="allowed_emails"]').forEach(el => { el.checked = true; });
      return;
    }
    const emailBtnClear = event.target.closest?.('[data-modal-email-clear]');
    if (emailBtnClear) {
      const form = emailBtnClear.closest('form');
      form?.querySelectorAll('input[name="allowed_emails"]').forEach(el => { el.checked = false; });
      return;
    }
    const trigger = event.target.closest?.('[data-open-member-modal]');
    if (trigger) {
      const dialog = document.getElementById('member-new-dialog');
      if (!dialog || typeof dialog.showModal !== 'function') return;
      event.preventDefault();
      const form = dialog.querySelector('form[data-member-new-form]');
      const status = dialog.querySelector('[data-member-result]');
      if (form) {
        form.reset();
        const bookingBox = form.querySelector('input[name="member_booking_access"]');
        if (bookingBox) bookingBox.checked = trigger.dataset.defaultBooking === '1';
      }
      if (status) {
        status.textContent = '';
        status.className = 'hint';
      }
      dialog.showModal();
      dialog.querySelector('input[name="username"]')?.focus();
      return;
    }
    const closeBtn = event.target.closest?.('[data-close-member-modal]');
    if (closeBtn) {
      closeBtn.closest('dialog')?.close();
    }
  });

  const dialog = document.getElementById('member-new-dialog');
  if (dialog) {
    dialog.addEventListener('click', event => {
      if (event.target === dialog) dialog.close();
    });
  }

  for (const select of document.querySelectorAll('[data-new-template]')) {
    let saved = [];
    try {
      const stored = JSON.parse(localStorage.getItem('xiaoaosite.batchTemplates.' + select.dataset.account) || '[]');
      if (Array.isArray(stored)) saved = stored.slice(0, 12);
    } catch {}
    const templates = [{name: '仅会议', template: 'meeting'}].concat(saved.filter(item =>
      typeof item?.name === 'string' && ['meeting', 'mail_meeting', 'research'].includes(item.template)));
    select.add(new Option('手动设置', ''));
    templates.forEach((item, index) => select.add(new Option(item.name, String(index))));
    select.closest('[data-new-template-choice]').hidden = false;
    select.addEventListener('change', () => {
      if (select.value === '') return;
      const item = templates[Number(select.value)];
      const form = select.form;
      const ids = new Set(item.template === 'mail_meeting' && Array.isArray(item.email_ids)
        ? item.email_ids.map(String) : []);
      form.querySelectorAll('[name="allowed_emails"]').forEach(box => { box.checked = ids.has(box.value); });
      const booking = form.querySelector('[name="member_booking_access"]');
      if (booking) booking.checked = item.template !== 'research';
    });
  }

  // Standalone /admin/members/new submit guard
  const standalone = document.getElementById('member-new-form');
  if (standalone) {
    standalone.addEventListener('submit', event => {
      const btn = standalone.querySelector('[data-member-submit]');
      const status = standalone.querySelector('[data-member-result]');
      if (btn?.disabled) { event.preventDefault(); return; }
      if (btn) btn.disabled = true;
      if (status) status.textContent = '正在保存，请稍候…';
    });
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('pageshow', () => {
        const btn = standalone.querySelector('[data-member-submit]');
        const status = standalone.querySelector('[data-member-result]');
        if (btn) btn.disabled = false;
        if (status) status.textContent = '';
      });
    }
  }

  // Modal async submission (progressive enhancement with reload on success)
  const modalForm = document.getElementById('member-modal-form');
  if (modalForm) {
    let busy = false;
    modalForm.addEventListener('submit', async event => {
      event.preventDefault();
      if (busy) return;
      const btn = modalForm.querySelector('[data-member-submit]');
      const status = modalForm.querySelector('[data-member-result]');
      busy = true;
      if (btn) btn.disabled = true;
      if (status) {
        status.className = 'hint';
        status.textContent = '正在新增成员并保存所选权限…';
      }
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      controllers.add(controller);
      try {
        const formData = new FormData(modalForm);
        const resp = await fetch(modalForm.action, {
          method: 'POST',
          headers: {
            'X-Requested-With': 'fetch',
            Accept: 'application/json',
            'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '',
          },
          body: formData,
          signal: controller.signal,
        });
        const data = await resp.json().catch(() => null);
        if (!resp.ok || !data?.ok) {
          throw new Error(data?.error || '新增成员失败，请核对输入后再试。');
        }
        if (status) status.textContent = (data.message || '新增成员已保存。') + ' 正在刷新列表…';
        if (typeof showToast === 'function') showToast(data.message || '新增成员已保存', 'success');
        setTimeout(() => window.location.reload(), 350);
      } catch (err) {
        if (status) {
          status.className = 'alert alert-danger';
          status.textContent = err.name === 'AbortError' ? '请求超时，请检查成员列表后再试。' : err.message;
        }
      } finally {
        clearTimeout(timer);
        controllers.delete(controller);
        busy = false;
        if (btn) btn.disabled = false;
      }
    });
  }
})();
