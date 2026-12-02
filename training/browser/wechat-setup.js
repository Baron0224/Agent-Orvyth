function bind(id, path) {
  const button = document.getElementById(id);
  if (!button) return;
  button.addEventListener('click', async () => {
    const response = await fetch(path, { method: 'POST' });
    const data = await response.json();
    alert(data.ok ? '已完成' : '不可操作：机主已锁定或没有候选。');
    location.reload();
  });
}

bind('confirm', '/api/wechat/confirm');
bind('reset', '/api/wechat/reset');