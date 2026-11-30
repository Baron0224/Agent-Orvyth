/* Loaded only by the explicitly enabled server runtime. */
(() => {
  // These functions are global declarations in the existing classic app script.
  deliverReminders = async () => {};
  notificationSettings = () => {};
  document.querySelector('#notification-status').textContent = '提醒会保存在应用内未读列表；无需开启桌面通知。';
  const button = document.querySelector('#enable-notifications');
  if (button) button.hidden = true;
  const engine = document.querySelector('#engine-input');
  if (engine) { engine.value = 'deepseek'; engine.disabled = true; }
  const section = document.createElement('section');
  section.id = 'server-notifications';
  section.setAttribute('aria-live', 'polite');
  document.querySelector('#tasks-pending').before(section);
  async function refresh() {
    try {
      const response = await fetch('/api/notifications');
      if (!response.ok) return;
      const data = await response.json();
      section.replaceChildren();
      const heading = document.createElement('h3');
      heading.textContent = `未读提醒 (${data.notifications.length})`;
      section.append(heading);
      for (const item of data.notifications) {
        const row = document.createElement('p');
        const text = document.createElement('span');
        text.textContent = `${item.content} · ${new Date(item.triggered * 1000).toLocaleString()}`;
        const read = document.createElement('button');
        read.textContent = '标记已读';
        read.addEventListener('click', async () => {
          const result = await fetch('/api/notifications/read', {method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({id:item.id})});
          if (result.ok) await refresh();
        });
        row.append(text, read); section.append(row);
      }
    } catch { /* Retry on the next poll. */ }
  }
  refresh(); setInterval(refresh, 3000);
})();
