(() => {
  function revealTarget() {
    const target = document.getElementById(location.hash.slice(1));
    if (!target) return;
    for (let parent = target.parentElement; parent; parent = parent.parentElement) {
      if (parent instanceof HTMLDetailsElement) parent.open = true;
    }
    target.scrollIntoView({block: 'nearest'});
  }
  if (location.hash) revealTarget();
  window.addEventListener('hashchange', revealTarget);

  for (const form of document.querySelectorAll('[data-admin-submit-once]')) {
    form.addEventListener('submit', event => {
      if (form.getAttribute('aria-busy') === 'true') {
        event.preventDefault();
        return;
      }
      if (form.querySelector('[data-filter-team-members]')) {
        const warning = form.querySelector('[data-team-member-count]');
        const selected = form.querySelectorAll('input[name="user_ids"]:checked');
        const revoke = ['revoke', 'disable_booking'].includes(event.submitter?.value);
        if (!selected.length || (revoke && !form.elements.confirm_revoke.checked)) {
          event.preventDefault();
          warning.textContent = selected.length ? '请先确认撤销所选成员的权限。' : '请先选择成员。';
          return;
        }
      }
      form.setAttribute('aria-busy', 'true');
      // Leave the clicked button enabled until the browser serializes its value.
      for (const button of form.querySelectorAll('button[type=submit]')) button.setAttribute('aria-disabled', 'true');
    });
    window.addEventListener('pageshow', () => {
      form.removeAttribute('aria-busy');
      for (const button of form.querySelectorAll('button[aria-disabled]')) button.removeAttribute('aria-disabled');
    });
  }

  const search = document.querySelector('[data-filter-team-members]');
  if (!search) return;
  const form = search.form;
  const members = [...form.querySelectorAll('[data-team-member]')];
  function updateMembers() {
    const keyword = search.value.trim().toLocaleLowerCase();
    for (const member of members) member.hidden = !member.dataset.teamMember.toLocaleLowerCase().includes(keyword);
    const visible = members.filter(member => !member.hidden).length;
    const selected = form.querySelectorAll('input[name="user_ids"]:checked').length;
    form.querySelector('[data-team-member-count]').textContent =
      (visible ? '显示 ' + visible + ' 人' : '没有匹配的成员') + ' · 已选 ' + selected + ' 人（含其他搜索结果）';
  }
  search.addEventListener('input', updateMembers);
  form.addEventListener('change', updateMembers);
  updateMembers();
})();
