const $ = selector => document.querySelector(selector);
const input = $('#message'), send = $('#send'), clear = $('#clear');
const messages = $('#messages'), area = $('#scroll-area'), notice = $('#notice');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
let state = null, activeChat = null, busy = false, ready = false, initialized = false;
let currentReply = null;
const queuedMessages = [];
const HISTORY_BATCH_SIZE = 50;
let historyMessages = [], historyStart = 0;
const earlierMessages = document.createElement('button');
earlierMessages.id = 'load-earlier'; earlierMessages.type = 'button'; earlierMessages.hidden = true;
earlierMessages.textContent = '加载更早';
messages.before(earlierMessages);
earlierMessages.addEventListener('click', loadEarlierMessages);
let draftAvatar = '', managingChat = null, petTimer = null, confirmResolve = null;
const taskBusy = new Set();
function setNotice(text = '') { notice.textContent = text; }
const notificationButton = $('#enable-notifications'), notificationStatus = $('#notification-status');
const notifier = window.OrvythNotifications.create({
  Notification: window.Notification, storage: window.localStorage,
  focus: () => window.focus(),
  failed: () => { notificationStatus.textContent = '系统通知未能显示，请检查浏览器和电脑的通知设置。'; }
});
const shownReminders = new Set();
let chimeContext = null;
function chimeAudio() {
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return null;
  if (!chimeContext) chimeContext = new Audio();
  if (chimeContext.state === 'suspended') chimeContext.resume().catch(() => {});
  return chimeContext;
}
function playChime() {
  const audio = chimeAudio(); if (!audio) return;
  try {
    const start = audio.currentTime;
    [[880, 0], [1174.66, 0.16]].forEach(([frequency, delay]) => {
      const tone = audio.createOscillator(), gain = audio.createGain();
      tone.type = 'sine'; tone.frequency.value = frequency;
      gain.gain.setValueAtTime(0.0001, start + delay);
      gain.gain.exponentialRampToValueAtTime(0.16, start + delay + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + delay + 0.3);
      tone.connect(gain).connect(audio.destination);
      tone.start(start + delay); tone.stop(start + delay + 0.32);
    });
  } catch {}
}
function notificationSettings() {
  if (state?.native_reminders) {
    notificationButton.hidden = true;
    notificationStatus.textContent = 'Windows 登录后，Orvyth 提醒进程会按时发系统通知，网页可以关闭。';
    return;
  }
  const permission = notifier.permission();
  notificationButton.hidden = permission === 'unsupported';
  notificationButton.disabled = permission === 'denied';
  notificationButton.textContent = permission === 'granted' ? '测试桌面通知' : '开启桌面通知';
  notificationStatus.textContent = permission === 'unsupported' ? '当前浏览器不支持桌面通知，可换用 Chrome 或 Edge。' :
    permission === 'denied' ? '通知被阻止，请在浏览器设置中允许。' :
    permission === 'granted' ? '浏览器已允许通知。请点上方按钮测试（会响一声提示音），并确认电脑右下角是否出现通知。页面需保持打开。' : '点击开启后，请在浏览器的提示中选择允许；页面需保持打开。';
}
function reminderKey(task) { return `${task.id}:${task.due_at ?? task.occurrence_date}`; }
function showReminderPopup(tasks) {
  const old = document.querySelector('.reminder-popup'); if (old) old.remove();
  const popup = document.createElement('div'); popup.className = 'reminder-popup'; popup.setAttribute('role', 'alert');
  const close = document.createElement('button'); close.type = 'button'; close.setAttribute('aria-label', '关闭提醒'); close.textContent = '×';
  close.addEventListener('click', () => popup.remove());
  const title = document.createElement('strong'); title.textContent = 'Orvyth 网页提醒';
  const content = document.createElement('span'); content.textContent = `时间到：${tasks.map(task => task.title).join('、')}`;
  popup.append(close, title, content); document.body.append(popup);
}
async function deliverReminders(tasks) {
  const due = tasks.filter(task => task.remind_due && !task.done && !task.waiting);
  const fresh = due.filter(task => !shownReminders.has(reminderKey(task)));
  fresh.forEach(task => shownReminders.add(reminderKey(task)));
  const claimed = (await Promise.all(fresh.map(async task => {
    try {
      const result = await requestJSON('/api/tasks/fire', {id: task.id});
      return result.claimed ? task : null;
    } catch {
      return null;
    } finally {
      shownReminders.delete(reminderKey(task));
    }
  }))).filter(Boolean);
  const popup = claimed.filter(task => !notifier.notify(task));
  if (popup.length) {
    const text = `时间到：${popup.map(task => task.title).join('、')}`;
    $('#task-notice').textContent = text;
    if (!busy) setPet('happy', text);
    showReminderPopup(popup);
    playChime();
  }
}
notificationButton.addEventListener('click', async () => {
  if (!notifier.supported()) return;
  const waiting = setTimeout(() => {
    notificationStatus.textContent = '正在等待浏览器授权，请查看地址栏附近是否有通知权限提示。';
  }, 2000);
  try {
    const permission = await Notification.requestPermission();
    clearTimeout(waiting);
    notificationSettings();
    if (permission === 'granted') {
      notifier.retry();
      playChime();
      const test = new Notification('Orvyth 通知已开启', {body:'提醒到时间时，会像这样弹出，并响一声提示音。', tag:'orvyth-notification-test'});
      test.addEventListener('click', () => { window.focus(); test.close(); });
      test.addEventListener('show', () => { notificationStatus.textContent = '浏览器已发送测试，请确认电脑右下角是否出现通知、是否听到提示音。页面需保持打开。'; });
      test.addEventListener('error', () => { notificationStatus.textContent = '测试通知未显示，请检查浏览器和电脑通知设置。'; });
      if (state) deliverReminders(state.tasks);
    }
  } catch { clearTimeout(waiting); notificationStatus.textContent = '暂时无法开启桌面通知，请检查浏览器和电脑的通知设置。'; }
});
notificationSettings();
function composerControls() {
  send.disabled = !ready || !initialized || !input.value.trim();
  $('#stop-reply').hidden = !currentReply;
  send.querySelector('span').textContent = currentReply ? '排队发送' : '发送';
  input.readOnly = false;
}
function controls() {
  composerControls();
  clear.disabled = busy || !initialized || !messages.children.length;
  $('#new-chat').disabled = !initialized;
  document.querySelectorAll('.chat-open,.chat-more').forEach(button => { button.disabled = !initialized; });
  document.querySelectorAll('[data-prompt]').forEach(button => { button.disabled = busy || !ready || !initialized; });
}
function resize(composerOnly = false) {
  input.style.height = 'auto'; input.style.height = `${Math.min(input.scrollHeight, 144)}px`;
  $('#counter').textContent = `${input.value.length} / 2000`;
  if (composerOnly) composerControls(); else controls();
}
function follow(force = false) {
  if (force || area.scrollHeight - area.scrollTop - area.clientHeight < 180) area.scrollTop = area.scrollHeight;
}
function paintAvatar(target, avatar, name) {
  target.replaceChildren();
  if (avatar) {
    const image = document.createElement('img'); image.src = avatar; image.alt = '用户头像';
    image.addEventListener('error', () => { target.textContent = Array.from(name || '我')[0]; }, {once:true});
    target.append(image);
  } else target.textContent = Array.from(name === '我的空间' ? '我' : name || '我')[0];
}
function formatAssistantText(text) {
  // Hide the old, automatically appended citation footer without changing stored chats.
  text = text.replace(/\n\n资料来源：[^\n]*?\s+https?:\/\/[^\s]+\s*$/u, '');
  if (text.includes('```')) return text;
  const lines = text.split('\n');
  const isList = line => /^\s*(?:[-*•]\s+|\d+[.、)]\s*|[👉●◆])/.test(line);
  return lines.map((line, i) => {
    if (!i) return line;
    const previous = lines[i - 1];
    if (!line.trim() || !previous.trim() || isList(line) || isList(previous)) return '\n' + line;
    const separator = /[\u3400-\u9fff，。！？；：、]$/.test(previous.trimEnd()) && /^[\u3400-\u9fff]/.test(line.trimStart()) ? '' : ' ';
    return separator + line.trimStart();
  }).join('');
}
function markEngine(entry, info) {
  if (!entry || !info || !info.engine) return;
  let tag = entry.querySelector('.engine-tag');
  if (!tag) {
    tag = document.createElement('span'); tag.className = 'engine-tag';
    const label = entry.querySelector('.label');
    if (!label) return;
    label.append(tag);
  }
  const text = info.label || (info.engine === 'deepseek' ? '云端 deepseek-flash' : '本机模型');
  tag.textContent = text;
  tag.title = info.reason ? text + ' · ' + info.reason : text;
  tag.dataset.engine = info.engine;
  entry.dataset.engine = info.engine;
}
function addMessage(role, text = '', complete = true, parent = messages) {
  $('#welcome').hidden = true;
  const entry = document.createElement('article'); entry.className = `message ${role}`;
  const label = document.createElement('div'); label.className = 'label';
  const avatar = document.createElement('span'); avatar.className = 'message-avatar'; avatar.setAttribute('aria-hidden','true');
  if (role === 'user') paintAvatar(avatar, state?.profile.avatar, state?.profile.name);
  else avatar.textContent = 'o';
  const name = document.createElement('span');
  name.textContent = role === 'user' ? (state?.profile.name === '我的空间' ? '你' : state?.profile.name || '你') : 'Orvyth';
  label.append(avatar, name);
  const body = document.createElement('div'); body.className = 'body'; body.textContent = role === 'assistant' ? formatAssistantText(text) : text;
  body.rawText=text;
  if(role==='assistant'&&complete)window.OrvythAnswerView.render(body,text);
  entry.append(label, body);
  let copy = null;
  if (role === 'assistant') {
    copy = document.createElement('button'); copy.type = 'button'; copy.className = 'message-copy';
    copy.textContent = '复制'; copy.setAttribute('aria-label', '复制这条回答'); copy.hidden = !complete || !text;
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(body.rawText ?? body.textContent);
        copy.textContent = '已复制'; copy.setAttribute('aria-label', '回答已复制');
        clearTimeout(copy.resetTimer);
        copy.resetTimer = setTimeout(() => { copy.textContent = '复制'; copy.setAttribute('aria-label', '复制这条回答'); }, 1800);
      } catch { setNotice('复制失败，请选中回答后手动复制。'); }
    });
    entry.append(copy);
  }
  parent.append(entry); return {entry, body, copy};
}
function renderStoredMessage(message, parent) {
  const item = addMessage(message.role, message.content, true, parent);
  markEngine(item.entry, message.engine);
  if (message.task_trace) window.OrvythTaskProgress.render(item.entry, message.task_trace);
  if (message.file_results) window.OrvythAnswerView.files(item.entry, message.file_results);
}
function updateEarlierMessages() {
  earlierMessages.hidden = historyStart === 0;
  earlierMessages.textContent = `加载更早（还有 ${historyStart} 条）`;
}
function loadEarlierMessages() {
  if (!historyStart) return;
  const top = area.getBoundingClientRect().top;
  const anchor = [...messages.children].find(entry => entry.getBoundingClientRect().bottom > top) || messages.firstElementChild;
  const before = anchor?.getBoundingClientRect().top;
  const nextStart = Math.max(0, historyStart - HISTORY_BATCH_SIZE);
  const fragment = document.createDocumentFragment();
  for (const message of historyMessages.slice(nextStart, historyStart)) renderStoredMessage(message, fragment);
  messages.prepend(fragment); historyStart = nextStart; updateEarlierMessages();
  if (anchor) area.scrollTop += anchor.getBoundingClientRect().top - before;
}
function syncSavedMessages(data) {
  const entries = [...messages.children];
  if (data.messages.length !== historyStart + entries.length) return;
  const saved = data.messages.slice(historyStart);
  // A stopped or unsaved turn must never be mistaken for a saved message.
  if (!entries.every((entry, i) => entry.classList.contains(saved[i].role) &&
      (saved[i].role !== 'user' || entry.querySelector('.body').rawText === saved[i].content))) return;
  entries.forEach((entry, i) => {
    if (entry.classList.contains('stopped') || entry.classList.contains('failed')) return;
    const body = entry.querySelector('.body');
    if (saved[i].role === 'assistant' && body.rawText !== saved[i].content) {
      window.OrvythAnswerView.render(body, saved[i].content);
    }
  });
}
async function requestJSON(path, body) {
  const response = await fetch(path, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请求失败，请稍后重试。');
  return data;
}
function renderProfile() {
  const profile = state.profile;
  $('#profile-name').textContent = profile.name;
  paintAvatar($('#user-avatar'), profile.avatar, profile.name);
  $('#pet-name').textContent = profile.pet_name;
  $('#pet').dataset.kind=profile.pet_kind || 'dog';
  window.dispatchEvent(new CustomEvent('orvyth-pet-change',{detail:profile.pet_kind || 'dog'}));
  $('#pet').setAttribute('aria-label', `和${profile.pet_name}互动`);
  document.body.classList.toggle('motion-off', !profile.pet_motion);
  document.querySelectorAll('.message.user .message-avatar').forEach(avatar => paintAvatar(avatar,profile.avatar,profile.name));
  document.querySelectorAll('.message.user .label > span:last-child').forEach(label => { label.textContent = profile.name === '我的空间' ? '你' : profile.name; });
}
function renderHistory() {
  const list = $('#chat-list'), scroll = list.scrollTop; list.replaceChildren();
  for (const chat of state.chats) {
    const row = document.createElement('div'); row.className = `chat-row${chat.id === activeChat ? ' active' : ''}`;
    const open = document.createElement('button'); open.type = 'button'; open.className = 'chat-open'; open.textContent = chat.title; open.title = chat.title;
    if (chat.id === activeChat) open.setAttribute('aria-current','page');
    open.addEventListener('click', () => switchChat(chat.id));
    const more = document.createElement('button'); more.type = 'button'; more.className = 'chat-more'; more.textContent = '···'; more.setAttribute('aria-label', `管理聊天：${chat.title}`);
    more.addEventListener('click', () => openChatActions(chat)); row.append(open, more); list.append(row);
  }
  list.scrollTop = scroll;
  $('#chat-title').textContent = state.chats.find(chat => chat.id === activeChat)?.title || '新聊天';
}
function taskRow(task) {
  const row = document.createElement('li'); row.className = 'task-row';
  const check = document.createElement('input'); check.type = 'checkbox'; check.checked = !!task.done && !task.waiting; check.id = `task-${task.id}`; check.disabled = taskBusy.has(task.id) || !!task.waiting || !!task.expired;
  const label = document.createElement('label'); label.htmlFor = check.id;
  const title = document.createElement('span'); title.textContent = task.title; label.append(title);
  if (task.remind_time) {
    const detail = document.createElement('small'); detail.className = 'task-schedule';
    const due = task.due_at ? new Date(task.due_at * 1000).toLocaleString('zh-CN', {hour12:false}) : task.remind_time;
    if (task.missed) detail.textContent = `已错过 · 原定 ${due}`;
    else if (task.daily) detail.textContent = task.last_fire_date === task.occurrence_date
      ? `每天 · 今天已提醒，明天 ${task.remind_time}` : `每天 · ${task.remind_time}`;
    else if (task.expired) detail.textContent = '周期已结束';
    else detail.textContent = task.waiting ? `等待 ${due} · 一次` : `已提醒 · ${due}`;
    label.append(detail);
  }
  check.addEventListener('change', () => updateTask(task, 'toggle', {done:check.checked}));
  const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×'; remove.setAttribute('aria-label', `删除任务：${task.title}`); remove.disabled = taskBusy.has(task.id);
  remove.addEventListener('click', () => updateTask(task, 'delete'));
  row.append(check, label, remove); return row;
}
function renderTasks() {
  const pending = state.tasks.filter(task => !task.done && !task.waiting), waiting = state.tasks.filter(task => task.waiting), done = state.tasks.filter(task => task.done && !task.waiting);
  $('#tasks-pending').replaceChildren(...pending.map(taskRow)); $('#tasks-scheduled').replaceChildren(...waiting.map(taskRow)); $('#tasks-done').replaceChildren(...done.map(taskRow));
  $('#scheduled-tasks').hidden = !waiting.length; $('#scheduled-label').textContent = `即将提醒 (${waiting.length})`;
  $('#tasks-empty').hidden = pending.length > 0 || waiting.length > 0;
  $('#task-count').textContent = String(pending.length);
  $('#completed-tasks').hidden = !done.length; $('#completed-label').textContent = `已完成 (${done.length})`;
}
function applyState(data, full = false) {
  state = data;
  notificationSettings();
  if (full) activeChat = data.active_chat;
  renderProfile(); renderHistory(); renderTasks();
  if (full) {
    messages.replaceChildren(); $('#welcome').hidden = false;
    historyMessages = data.messages;
    historyStart = Math.max(0, historyMessages.length - HISTORY_BATCH_SIZE);
    const fragment = document.createDocumentFragment();
    for (const message of historyMessages.slice(historyStart)) renderStoredMessage(message, fragment);
    messages.append(fragment); updateEarlierMessages();
    for(const item of queuedMessages.filter(item=>item.chat===activeChat)){item.user=addMessage('user',item.text);queueBadge(item);}
    follow(true);
  } else if (data.active_chat === activeChat) {
    historyMessages = data.messages;
  }
  controls();
}
async function checkConnection() {
  const status = $('#connection'); status.textContent = '正在连接'; status.className = 'connection';
  try {
    const data = await requestJSON('/api/status'); ready = data.ready;
    status.textContent = data.provider === 'deepseek' ? (data.verified ? '云端曾连接成功' : data.configured ? '密钥已配置·未验证' : '云端未配置') : ready ? '可以聊天' : '暂未连接'; status.className = `connection ${ready ? 'ready' : 'error'}`;
    const note = $('#engine-note');
    if (note) note.textContent = data.engine === 'auto'
      ? (data.cloud_key === false ? '未找到云端密钥：自动模式目前全部使用本机模型。' : '自动模式：简单问题用本机，复杂问题切云端。')
      : '只切换聊天模型；账户、长期档案和当前任务状态都不变。';
    $('#reconnect').hidden = ready; setNotice(data.provider === 'deepseek' || data.engine === 'auto' ? data.message : ready ? '' : data.message);
  } catch {
    ready = false; status.textContent = '服务已断开'; status.className = 'connection error'; $('#reconnect').hidden = false;
    setNotice('请保持启动窗口开启，再点检查连接。');
  }
  controls();
}
async function initialize() {
  try {
    const data = await requestJSON('/api/session'); initialized = true; applyState(data, true);
    deliverReminders(data.tasks);
    await checkConnection();
    const missed = data.tasks.filter(task => task.missed && task.done).length;
    if (missed) setNotice(`有 ${missed} 条已过期提醒已归档到已完成。`);
  } catch (error) { setNotice(error.message || '连接失败，请刷新页面。'); $('#reconnect').hidden = false; }
  controls();
}
function setPet(mood, text) {
  clearTimeout(petTimer); $('#pet').dataset.mood = mood;
  $('#pet-status').textContent = ({idle:'安静陪伴中', happy:'收到你的互动', thinking:'正在认真思考', speaking:'正在回复你'})[mood];
  if (text) $('#pet-bubble').textContent = text;
  if (mood === 'happy') petTimer = setTimeout(() => { if (!busy) setPet('idle'); }, 1500);
}
function interactPet() {
  if (busy) { $('#pet-bubble').textContent = '我在认真想你的话，再等我一小会儿。'; return; }
  const count = state?.tasks.filter(task => !task.done).length || 0;
  const lines = ['被你点到了。我在呢，想说什么就慢慢说。', '收到你的摸摸了。今天也想听你说说。', count ? `还有 ${count} 件小事，我们可以一件件来。` : '今天的小事和大事，都可以放在这里。'];
  setPet('happy', lines[Math.floor(Math.random() * lines.length)]);
}
function stopReply(showNotice=true) {
  const run=currentReply;if(!run)return;
  currentReply=null;run.controller.abort();run.writer.cancel();
  window.OrvythAnswerView.render(run.answer.body,run.writer.text);
  run.answer.entry.classList.remove('pending');run.answer.entry.classList.add('stopped');
  busy=false;resize();
  queueMicrotask(drainQueue);
  if(showNotice)setNotice(run.networkDone?'已停止显示，完整已生成回答仍保留在聊天记录中。':'已停止当前回复；中断前的文字可能未完整保存。');
}
window.addEventListener('pagehide',()=>{queuedMessages.length=0;stopReply(false);});
function queueBadge(item) {
  const badge=document.createElement('span');badge.className='queue-status';badge.textContent='排队中';badge.setAttribute('role','status');
  const remove=document.createElement('button');remove.type='button';remove.textContent='删除排队消息';
  remove.addEventListener('click',()=>{const index=queuedMessages.indexOf(item);if(index>=0){queuedMessages.splice(index,1);item.user.entry.remove();controls();}});
  item.badge=badge;item.remove=remove;item.user.entry.append(badge,remove);
}
function drainQueue() {
  if(busy || !ready || !initialized)return;
  const index=queuedMessages.findIndex(item=>item.chat===activeChat);if(index<0)return;
  const item=queuedMessages.splice(index,1)[0];item.badge.remove();item.remove.remove();
  void runReply(item);
}
let replyRevision = 0;
async function refreshChatLater(chat) {
  const revision = replyRevision;
  try {
    if(state?.server_mode){
      for(;;){const status=await requestJSON('/api/chat/save-status?chat_id='+encodeURIComponent(chat));
        if(status.state==='error')throw Error(status.message);
        if(status.state!=='saving')break;
        await new Promise(resolve=>setTimeout(resolve,250));
      }
    }
    const next=await requestJSON('/api/session');
    if(!busy && activeChat===chat && revision===replyRevision && !queuedMessages.some(item=>item.chat===chat)){
      syncSavedMessages(next); applyState(next);
    }
  } catch(error){if(activeChat===chat)setNotice(error.message||'回答已收到，列表暂时未刷新。');}
}
async function submit(text) {
  text=text.trim();if(!text || !ready || !initialized)return;
  if(text==='/clear'){if(!busy)await clearConversation();else setNotice('请等当前回答结束后再清空。');return;}
  if(text.length>2000){setNotice('一次最多发送 2000 字，请拆短一些。');return;}
  const item={text,chat:activeChat,user:addMessage('user',text)};queueBadge(item);queuedMessages.push(item);
  input.value='';resize();follow(true);drainQueue();
}
async function runReply(item) {
  replyRevision++;
  const text=item.text,conversation=item.chat;
  busy=true;setNotice();resize();
  const answer=addMessage('assistant','正在想怎么回答…',false);item.user.entry.after(answer.entry);
  answer.entry.classList.add('pending'); follow(true); setPet('thinking', '这句话我听见了，正在认真想。');
  let output = '', done = false, taskActive = false;
  const run={controller:new AbortController(),answer,networkDone:false,writer:null};
  const renderStream=visible=>{
    if(currentReply!==run || activeChat!==conversation)return;
    const nearBottom=area.scrollHeight-area.scrollTop-area.clientHeight<180;
    answer.entry.classList.remove('pending');answer.body.rawText=visible;answer.body.textContent=visible;follow(nearBottom);
  };
  let visibleText='';
  run.writer={append(chunk){visibleText+=chunk;renderStream(visibleText);},finish(){return Promise.resolve(visibleText);},cancel(){},get text(){return visibleText;}};
  currentReply=run;controls();
  try {
    let response;
    for(let attempt=0;;attempt++){
      response=await fetch('/api/chat',{signal:run.controller.signal,method:'POST',headers:{'Content-Type':'application/json','X-Orvyth-Engine':'1'},body:JSON.stringify({message:text,chat_id:conversation})});
      if(response.status!==409 || attempt>=100)break;
      await response.body.cancel();
      await new Promise(resolve=>setTimeout(resolve,100));
      if(currentReply!==run)return;
    }
    if (!response.ok) { const data = await response.json(); throw new Error(data.error || '暂时无法回答，请重试。'); }
    const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '';
    const consume = line => {
      if(currentReply!==run)return;
      if (!line.trim()) return; const event = JSON.parse(line);
      if (event.type === 'error') throw new Error(event.message);
      if (event.type === 'engine') markEngine(answer.entry, event);
      if (event.type === 'task') { taskActive=event.task.state==='running'; window.OrvythTaskProgress.render(answer.entry,event.task); }
      if (event.type === 'files') window.OrvythAnswerView.files(answer.entry,event.items);
      if (event.type === 'done') {done = true;run.networkDone=true;}
      if (event.type === 'status' && !output) answer.body.textContent = event.message;
      if (event.type === 'tool' && !output) answer.body.textContent = (event.name === 'list_project' ? '正在查看目录：' : '正在读取：') + event.path;
      if (event.type === 'delta') {
        if (!output) setPet('speaking', '想好一点，就先说给你听。');
        output += event.content; run.writer.append(event.content);
      }
    };
    try {
      while (true) {
        const part = await reader.read(); if (part.done) { buffer += decoder.decode(); break; }
        buffer += decoder.decode(part.value, {stream:true}); let index;
        while ((index = buffer.indexOf('\n')) !== -1) { consume(buffer.slice(0,index)); buffer = buffer.slice(index+1); }
        if(done)break;
      }
      if (buffer.trim()) consume(buffer);
      if (!done || !output) throw new Error('回复中断，请稍后重试。');
      await run.writer.finish();
      if(currentReply!==run)return;
      window.OrvythAnswerView.render(answer.body,output);
      answer.copy.hidden = false;
    } finally { void reader.cancel().catch(() => {}); }
    void refreshChatLater(conversation);
    if(currentReply!==run)return;
    input.focus(); setPet('idle', '我听着呢，想继续说就接着说。');
  } catch (error) {
    run.writer.cancel();
    if(currentReply!==run)return;
    if(taskActive) window.OrvythTaskProgress.render(answer.entry,{state:'failed',steps:[{label:'连接中断，任务结果尚未确认。请检查文件后再重试。'}]});
    answer.entry.classList.remove('pending'); answer.entry.classList.add('failed'); answer.body.textContent = run.writer.text || error.message || '这次没能收到回答。';
    setNotice(error.message || '服务暂时无法连接，请重试。'); if(!input.value)input.value = text; setPet('idle', '这次连接没跟上，我们可以再试一次。');
  } finally { if(currentReply===run){currentReply=null;busy=false;resize();queueMicrotask(drainQueue);} }
}
async function conversationAction(path, data) {
  if (!initialized) return;
  if(currentReply)stopReply(false);
  if(busy)return;
  busy = true; controls(); setNotice();
  try { applyState(await requestJSON(path, data), true); input.value = ''; closeDrawers(); }
  catch (error) { setNotice(error.message); }
  finally { busy = false; resize(); input.focus();drainQueue(); }
}
function switchChat(id) { return conversationAction('/api/chats/open', {chat_id:id}); }
function confirmAction(title, copy) {
  $('#confirm-title').textContent = title; $('#confirm-copy').textContent = copy; $('#confirm-dialog').showModal();
  return new Promise(resolve => { confirmResolve = resolve; });
}
function finishConfirm(result) { const resolve = confirmResolve; confirmResolve = null; $('#confirm-dialog').close(); resolve?.(result); }
async function clearConversation() {
  if (busy || !initialized) return;
  if (await confirmAction('清空当前聊天？', '这会删除当前聊天中的记录，其他聊天和任务会保留。此操作无法在页面恢复。')) await conversationAction('/api/clear', {chat_id:activeChat});
}
function openChatActions(chat) {
  managingChat = chat.id; $('#chat-name-input').value = chat.title; $('#chat-action-error').textContent = ''; $('#chat-actions-dialog').showModal();
}
async function updateTask(task, action, extra = {}) {
  if (taskBusy.has(task.id)) return; taskBusy.add(task.id); renderTasks(); $('#task-notice').textContent = '';
  try {
    applyState(await requestJSON(`/api/tasks/${action}`, {id:task.id,...extra}));
    if (action === 'toggle') setPet('happy', extra.done ? '又完成了一件小事，替你记下啦。' : '没关系，重新放回待办里就好。');
  } catch (error) { $('#task-notice').textContent = error.message; }
  finally { taskBusy.delete(task.id); renderTasks(); }
}
async function openSettings() {
  if (!state) return;
  $('#profile-menu').hidden = true; $('#profile-button').setAttribute('aria-expanded','false');
  const profile = state.profile; draftAvatar = profile.avatar;
  selectPetDraft(profile.pet_kind || 'dog');
  $('#name-input').value = profile.name; $('#pet-name-input').value = profile.pet_name; $('#motion-input').checked = profile.pet_motion;
  $('#address-input').value = profile.user_address || '';
  $('#engine-input').value = ['auto','local','deepseek'].includes(profile.chat_engine) ? profile.chat_engine : 'auto';
  paintAvatar($('#avatar-edit'), draftAvatar, profile.name); $('#settings-error').textContent = ''; $('#settings-dialog').showModal();

}
function closeDrawers() { $('#sidebar').classList.remove('open'); $('#companion-panel').classList.remove('open'); $('#drawer-shade').hidden = true; }
function openDrawer(id) { closeDrawers(); $(id).classList.add('open'); $('#drawer-shade').hidden = false; }
$('#composer').addEventListener('submit', event => { event.preventDefault(); submit(input.value); });
$('#stop-reply').addEventListener('click',()=>stopReply());
input.addEventListener('input', () => resize(true));
input.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) { event.preventDefault(); submit(input.value); }
});
document.querySelectorAll('[data-prompt]').forEach(button => button.addEventListener('click', () => submit(button.dataset.prompt)));
clear.addEventListener('click', clearConversation);
$('#new-chat').addEventListener('click', () => conversationAction('/api/chats/new', {}));
$('#reconnect').addEventListener('click', () => initialized ? checkConnection() : initialize());
$('#rename-form').addEventListener('submit', async event => {
  event.preventDefault();
  try { applyState(await requestJSON('/api/chats/rename',{chat_id:managingChat,title:$('#chat-name-input').value})); $('#chat-actions-dialog').close(); }
  catch(error) { $('#chat-action-error').textContent = error.message; }
});
$('#delete-chat').addEventListener('click', async () => {
  if (!await confirmAction('删除这段聊天？','聊天及其中的记录会从本机列表删除，无法在页面恢复。任务和个人资料不会受影响。')) return;
  try { applyState(await requestJSON('/api/chats/delete', {chat_id:managingChat}),true); $('#chat-actions-dialog').close(); }
  catch(error) { $('#chat-action-error').textContent = error.message; }
});
$('#close-chat-actions').addEventListener('click', () => $('#chat-actions-dialog').close());
$('#confirm-cancel').addEventListener('click', () => finishConfirm(false)); $('#confirm-ok').addEventListener('click', () => finishConfirm(true));
$('#confirm-dialog').addEventListener('cancel', event => { event.preventDefault(); finishConfirm(false); });
$('#task-form').addEventListener('submit', async event => {
  event.preventDefault(); const title = $('#task-input').value.trim(); if (!title) return;
  const button = $('#task-form button'); if (button.disabled) return; button.disabled = true; $('#task-notice').textContent = '';
  try { applyState(await requestJSON('/api/tasks/add', {title})); $('#task-input').value = ''; setPet('happy','这件事已经记好啦，按你的节奏来。'); }
  catch(error) { $('#task-notice').textContent = error.message; }
  finally { button.disabled = false; }
});
$('#profile-button').addEventListener('click', () => { const menu = $('#profile-menu'); menu.hidden = !menu.hidden; $('#profile-button').setAttribute('aria-expanded',String(!menu.hidden)); });
document.addEventListener('click', event => { if (!event.target.closest('.sidebar-bottom')) { $('#profile-menu').hidden = true; $('#profile-button').setAttribute('aria-expanded','false'); } });
$('#settings').addEventListener('click', openSettings);
const pairingDialog = $('#desktop-pairing-dialog');
const pairingStatus = $('#desktop-pairing-status');
function showPairedDevices(devices) {
  const list = $('#desktop-pairing-devices');
  list.replaceChildren();
  for (const device of devices) {
    const row = document.createElement('li');
    const button = document.createElement('button');
    row.append('桌面精灵 · ' + device.label + '… ');
    button.type = 'button';
    button.textContent = '撤销';
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        showPairedDevices((await requestJSON('/api/desktop/revoke', {id: device.id})).devices);
        pairingStatus.textContent = '已撤销。桌面精灵需重新配对。';
      } catch (error) { pairingStatus.textContent = error.message; button.disabled = false; }
    });
    row.append(button);
    list.append(row);
  }
}
async function openDesktopPairing() {
  $('#profile-menu').hidden = true;
  $('#desktop-pairing-devices').replaceChildren();
  pairingStatus.textContent = '';
  if (!pairingDialog.open) pairingDialog.showModal();
  try {
    showPairedDevices((await requestJSON('/api/desktop/list', {})).devices);
  } catch (error) { pairingStatus.textContent = error.message; }
}
$('#open-desktop-pairing').addEventListener('click', openDesktopPairing);
$('#desktop-pairing-close').addEventListener('click', () => pairingDialog.close());
$('#desktop-pairing-form').addEventListener('submit', async event => {
  event.preventDefault();
  const field = $('#desktop-pairing-code');
  const button = event.submitter;
  button.disabled = true;
  try {
    await requestJSON('/api/desktop/approve', {code: field.value});
    field.value = '';
    pairingStatus.textContent = '已确认。回到桌面精灵，重新发送消息完成配对。';
  } catch (error) { pairingStatus.textContent = error.message; }
  finally { button.disabled = false; }
});
if (new URLSearchParams(location.search).get('desktop') === '1') {
  window.addEventListener('load', openDesktopPairing, {once: true});
}
$('#settings-close').addEventListener('click', () => $('#settings-dialog').close());
$('#settings-form').noValidate = true;
$('#settings-form').addEventListener('submit', async event => {
  event.preventDefault(); $('#settings-save').disabled = true; $('#settings-error').textContent = '';
  try {
    const data = await requestJSON('/api/profile',{name:$('#name-input').value,pet_name:$('#pet-name-input').value,pet_motion:$('#motion-input').checked,pet_kind:$('#pet-kind-input').value,avatar:draftAvatar,user_address:$('#address-input').value,chat_engine:$('#engine-input').value});
    applyState(data); $('#settings-dialog').close(); await checkConnection(); setNotice('设置已保存在本机，后续回复将使用新设置。');
  } catch(error) { $('#settings-error').textContent = error.message; }
  finally { $('#settings-save').disabled = false; }
});
$('#avatar-edit').addEventListener('click', () => $('#avatar-file').click()); $('#choose-avatar').addEventListener('click', () => $('#avatar-file').click());
$('#remove-avatar').addEventListener('click', () => { draftAvatar = ''; paintAvatar($('#avatar-edit'),'', $('#name-input').value); });
$('#avatar-file').addEventListener('change', async () => {
  const file = $('#avatar-file').files[0]; if (!file) return;
  let url;
  try {
    if (!['image/png','image/jpeg','image/webp'].includes(file.type) || file.size > 10*1024*1024) throw new Error('请选择不超过 10MB 的 JPG、PNG 或 WebP 图片。');
    url = URL.createObjectURL(file); const image = new Image();
    await new Promise((resolve,reject) => { image.addEventListener('load', resolve); image.addEventListener('error', () => reject(new Error('无法读取这张图片，请换一张。'))); image.src = url; });
    if (image.naturalWidth > 10000 || image.naturalHeight > 10000) throw new Error('图片尺寸太大，请缩小后再试。');
    const canvas = document.createElement('canvas'); canvas.width = canvas.height = 128;
    const size = Math.min(image.naturalWidth,image.naturalHeight);
    canvas.getContext('2d').drawImage(image,(image.naturalWidth-size)/2,(image.naturalHeight-size)/2,size,size,0,0,128,128);
    draftAvatar = canvas.toDataURL('image/png'); paintAvatar($('#avatar-edit'),draftAvatar,$('#name-input').value); $('#settings-error').textContent = '';
  } catch(error) { $('#settings-error').textContent = error.message; }
  finally { if (url) URL.revokeObjectURL(url); $('#avatar-file').value = ''; }
});
$('#privacy').addEventListener('click', () => { $('#profile-menu').hidden = true; $('#privacy-text').textContent = state?.privacy || ''; $('#privacy-dialog').showModal(); });
$('#close-privacy').addEventListener('click', () => $('#privacy-dialog').close());
$('#nav-toggle').addEventListener('click', () => openDrawer('#sidebar')); $('#pet-toggle').addEventListener('click', () => openDrawer('#companion-panel'));
$('#close-pet').addEventListener('click', closeDrawers); $('#drawer-shade').addEventListener('click',closeDrawers);
document.addEventListener('keydown', event => { if (event.key === 'Escape') { closeDrawers(); $('#profile-menu').hidden = true; } });
$('#pet').addEventListener('click',interactPet); $('#pet-pat').addEventListener('click',interactPet);
$('#pet-talk').addEventListener('click', () => { closeDrawers(); input.focus(); setPet('happy','我听着呢，先说你最想说的那句。'); });
let checkingReminders = false;
async function refreshReminders() {
  if (checkingReminders || !initialized || !state?.tasks.some(task => task.remind_time)) return;
  checkingReminders = true;
  try {
    const data = await requestJSON('/api/session');
    deliverReminders(data.tasks);
    // Avoid changing the chat UI during streaming; the notification still arrives.
    if (!busy) applyState(data);
  } catch {} finally { checkingReminders = false; }
}
setInterval(refreshReminders, 5000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshReminders(); });
setInterval(() => { if (!document.hidden && !busy && initialized && !document.querySelector('dialog[open]')) setPet('idle', state.tasks.some(task => !task.done) ? '待办我替你记着，想聊也随时可以说。' : '安静待一会儿也没关系，我在这儿。'); },60000);
initialize();

function selectPetDraft(kind){
 $('#pet-kind-input').value=kind;
 $('#chosen-pet-label').textContent=kind==='cat'?'小猫 ›':kind==='rabbit'?'小兔子 ›':kind==='robot'?'小机器人 ›':'小柴犬 ›';
 document.querySelectorAll('[data-pet-kind]').forEach(card=>card.setAttribute('aria-pressed',String(card.dataset.petKind===kind)));
}
$('#choose-pet').addEventListener('click',()=>$('#pet-choice-dialog').showModal());
$('#pet-choice-close').addEventListener('click',()=>$('#pet-choice-dialog').close());
document.querySelectorAll('[data-pet-kind]').forEach(card=>card.addEventListener('click',()=>{selectPetDraft(card.dataset.petKind);$('#pet-choice-dialog').close();}));

/* Explicit, account-scoped memory management; no client-side personal profile storage. */
let memoryEditing=null, memoryBusy=false;
const memoryCategories={name:'姓名',school:'学校',personal:'个人资料',preference:'回答偏好',habit:'长期习惯',other:'其他／待整理'};
function resetMemoryForm(){memoryEditing=null;$('#memory-content').value='';$('#memory-category').value='other';$('#memory-save').textContent='添加记忆';$('#memory-cancel').hidden=true;}
function renderMemories(entries){
 const list=$('#memory-list');list.replaceChildren();$('#memory-clear').disabled=!entries.length;
 if(!entries.length){const empty=document.createElement('p');empty.textContent='还没有长期档案。你可以在这里添加，或在聊天中明确说“记住：……” 。';list.append(empty);return;}
 for(const item of entries){const card=document.createElement('section');card.className='memory-entry';const label=document.createElement('strong');label.textContent=memoryCategories[item.category]||memoryCategories.other;const content=document.createElement('p');content.className='memory-content';content.textContent=item.content;const meta=document.createElement('small');const date=item.updated_at?new Date(item.updated_at):null;meta.textContent=({legacy:'旧记忆原文',explicit_chat:'聊天中明确保存',settings:'设置中手动保存'}[item.source]||'已保存记录')+' · '+(date&&!Number.isNaN(date.getTime())?date.toLocaleString():'旧记录未记录时间');const actions=document.createElement('div');actions.className='memory-actions';
 const edit=document.createElement('button');edit.type='button';edit.textContent='编辑';edit.addEventListener('click',()=>{memoryEditing=item.id;$('#memory-content').value=item.content;$('#memory-category').value=item.category;$('#memory-save').textContent='保存编辑';$('#memory-cancel').hidden=false;$('#memory-form').scrollIntoView({block:'nearest'});$('#memory-content').focus();});
 const remove=document.createElement('button');remove.type='button';remove.textContent='删除';remove.addEventListener('click',async()=>{if(await confirmAction('删除这条记忆？','删除长期档案不会删除旧聊天内容。'))memoryChange({action:'delete',id:item.id});});actions.append(edit,remove);card.append(label,content,meta,actions);list.append(card);
 }
}
async function loadMemories(){if(memoryBusy)return;$('#memory-status').textContent='正在读取…';try{const data=await requestJSON('/api/memory');renderMemories(data.entries);$('#memory-status').textContent='仅当前本机账户可见。';}catch(error){$('#memory-status').textContent=error.message;}}
async function memoryChange(payload){
 if(memoryBusy)return;memoryBusy=true;const buttons=Array.from($('#memory-dialog').querySelectorAll('button'));buttons.forEach(b=>b.disabled=true);
 try{const data=await requestJSON('/api/memory',payload);resetMemoryForm();renderMemories(data.entries);$('#memory-status').textContent='已保存。更改用于后续回答；旧聊天原消息不变。';}
 catch(error){$('#memory-status').textContent=error.message;}
 finally{memoryBusy=false;buttons.forEach(b=>b.disabled=false);$('#memory-clear').disabled=!$('#memory-list .memory-entry');}
}
$('#manage-memory').addEventListener('click',()=>{resetMemoryForm();$('#memory-dialog').showModal();loadMemories();});$('#memory-close').addEventListener('click',()=>$('#memory-dialog').close());$('#memory-reload').addEventListener('click',loadMemories);$('#memory-cancel').addEventListener('click',resetMemoryForm);
$('#memory-form').addEventListener('submit',event=>{event.preventDefault();memoryChange({action:memoryEditing?'edit':'add',id:memoryEditing,category:$('#memory-category').value,content:$('#memory-content').value});});
$('#memory-clear').addEventListener('click',async()=>{if(await confirmAction('清空长期档案？','只清空当前账户的长期记忆，不能在页面撤销。旧聊天仍保留。'))memoryChange({action:'clear',confirmed:true});});
