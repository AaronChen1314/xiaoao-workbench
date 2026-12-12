document.querySelectorAll('details[data-member-guide]').forEach((guide) => {
  const key = `workbench:guide:${guide.dataset.memberGuide}`;
  const summary = guide.querySelector('summary');
  try {
    const saved = localStorage.getItem(key);
    if (saved === 'open') guide.open = true;
    else if (saved === 'dismissed') guide.open = false;
  } catch {
    // The native disclosure remains usable when storage is unavailable.
  }
  const updateLabel = () => {
    summary.textContent = guide.open ? '收起使用指引' : '查看使用指引';
  };
  updateLabel();
  guide.addEventListener('toggle', () => {
    updateLabel();
    try {
      localStorage.setItem(key, guide.open ? 'open' : 'dismissed');
    } catch {
      // Opening and closing still work for this visit.
    }
  });
});

const commandList = document.querySelector('[data-qq-commands]');
if (commandList) {
  const status = commandList.querySelector('[role="status"]');
  commandList.querySelectorAll('[data-copy-command]').forEach((button) => {
    button.hidden = false;
    button.addEventListener('click', async () => {
      const command = button.previousElementSibling;
      status.textContent = '';
      try {
        await navigator.clipboard.writeText(command.textContent);
        status.textContent = `已复制「${command.textContent}」`;
      } catch {
        const selection = window.getSelection();
        if (selection) {
          const range = document.createRange();
          range.selectNodeContents(command);
          selection.removeAllRanges();
          selection.addRange(range);
        }
        status.textContent = `请手动复制「${command.textContent}」`;
      }
    });
  });
}
