/* No HTML interpolation: message text and identity always enter through textContent. */
(() => {
  const panel = document.getElementById('ticket-chat');
  if (!panel) return;
  const list = document.getElementById('chat-messages');
  const status = document.getElementById('chat-status');
  const form = document.getElementById('chat-form');
  const input = document.getElementById('chat-content');
  const button = document.getElementById('chat-send');
  const dialog = document.getElementById('chat-dialog');
  const openButton = document.getElementById('chat-open');
  const closeButton = document.getElementById('chat-close');
  const empty = document.getElementById('chat-empty');
  const emptyTitle = document.getElementById('chat-empty-title');
  const emptyHint = document.getElementById('chat-empty-hint');
  const unreadBadge = document.getElementById('chat-unread');
  const jumpButton = document.getElementById('chat-jump');
  const count = document.getElementById('chat-count');
  const peerName = document.getElementById('chat-peer-name');
  const peerRole = document.getElementById('chat-peer-role');
  const peerAvatar = document.getElementById('chat-peer-avatar');
  const seen = new Set();
  let cursor = 0, stopped = false, writable = false, sending = false, retry = null, sendError = '';
  let loaded = false, unread = 0;
  const setStatus = (text, error = false) => {
    status.textContent = text;
    status.dataset.state = error ? 'error' : 'normal';
  };
  const controls = () => {
    input.disabled = stopped || !writable || sending;
    button.disabled = input.disabled || !input.value.trim();
    button.firstChild.textContent = sending ? '发送中…' : '发送';
    count.textContent = `${Array.from(input.value).length} / 2000`;
  };
  const atBottom = () => list.scrollHeight - list.scrollTop - list.clientHeight < 50;
  function markRead() {
    unread = 0;
    unreadBadge.hidden = true;
    jumpButton.hidden = true;
  }
  function scrollToLatest() {
    list.scrollTop = list.scrollHeight;
    markRead();
  }
  function openChat() {
    if (dialog.open) return;
    dialog.showModal();
    document.body.classList.add('chat-dialog-open');
    scrollToLatest();
    if (!input.disabled) input.focus();
  }
  openButton.addEventListener('click', openChat);
  closeButton.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    document.body.classList.remove('chat-dialog-open');
    openButton.focus();
  });
  jumpButton.addEventListener('click', scrollToLatest);
  list.addEventListener('scroll', () => { if (dialog.open && atBottom()) markRead(); });
  input.addEventListener('input', controls);
  input.addEventListener('keydown', event => {
    // Chinese IME confirmation must never submit an unfinished composition.
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!button.disabled) form.requestSubmit();
    }
  });
  peerAvatar.textContent = Array.from(peerName.textContent.trim())[0] || '聊';
  const openFromHash = () => { if (window.location.hash === '#ticket-chat') openChat(); };
  window.addEventListener('hashchange', openFromHash);
  openFromHash();
  function append(message) {
    if (seen.has(message.id)) return;
    const follow = dialog.open && atBottom();
    const own = String(message.sender_id) === panel.dataset.userId;
    seen.add(message.id);
    empty.hidden = true;
    const row = document.createElement('li');
    row.className = `chat-message${own ? ' chat-message-own' : ''}`;
    row.dataset.messageId = message.id;
    const avatar = document.createElement('span');
    avatar.className = 'chat-message-avatar';
    avatar.setAttribute('aria-hidden', 'true');
    avatar.textContent = own ? '我' : Array.from(message.sender)[0] || '聊';
    const body = document.createElement('div');
    body.className = 'chat-message-body';
    const label = document.createElement('p');
    label.className = 'chat-message-meta';
    const sender = document.createElement('span');
    sender.textContent = own ? '我' : message.sender;
    const time = document.createElement('time');
    time.dateTime = message.created_at;
    const date = new Date(message.created_at);
    time.textContent = date.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false});
    time.title = date.toLocaleString();
    label.append(sender, time);
    const text = document.createElement('p');
    text.className = 'chat-bubble';
    text.textContent = message.content;
    body.append(label, text);
    row.append(avatar, body);
    // A send response can arrive before a poll containing earlier messages.
    const next = Array.from(list.children).find(item => Number(item.dataset.messageId) > message.id);
    list.insertBefore(row, next || null);
    if (follow) scrollToLatest();
    else if (loaded && !own) {
      unread += 1;
      unreadBadge.textContent = unread > 99 ? '99+' : unread;
      unreadBadge.setAttribute('aria-label', `${unread} 条新消息`);
      unreadBadge.hidden = dialog.open;
      jumpButton.hidden = !dialog.open;
    }
  }
  async function request(url, options) {
    const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store',
      signal: AbortSignal.timeout(10000), ...options});
    if ([401, 403, 404].includes(response.status) || response.redirected) {
      stopped = true; writable = false; controls(); list.replaceChildren();
      markRead();
      peerName.textContent = '会话不可用'; peerRole.textContent = ''; peerAvatar.textContent = '聊';
      empty.hidden = false; emptyTitle.textContent = '暂时无法查看此会话';
      emptyHint.textContent = '请刷新工单页面，确认当前账号及维修人员。';
      throw new Error('聊天访问权限已失效，请刷新页面或重新登录。');
    }
    if (!(response.headers.get('Content-Type') || '').includes('application/json')) throw new Error('请求失败，请稍后重试。');
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '请求失败，请稍后重试。');
    return data;
  }
  async function poll() {
    let delay = 1000;
    try {
      const data = await request(`${panel.dataset.url}?after=${cursor}`);
      if (stopped) return;
      data.messages.forEach(message => { append(message); cursor = Math.max(cursor, message.id); });
      writable = data.can_send;
      if (data.peer) {
        peerName.textContent = data.peer.name;
        peerRole.textContent = data.peer.role;
        peerAvatar.textContent = Array.from(data.peer.name)[0] || '聊';
      } else {
        peerName.textContent = '等待分派维修员'; peerRole.textContent = '历史会话'; peerAvatar.textContent = '聊';
      }
      setStatus(data.notice || sendError || (retry ? '上次发送未确认，点击发送可安全重试。' : '消息已同步'), Boolean(sendError));
      controls();
      if (data.has_more) delay = 0;
      else {
        if (!loaded && dialog.open) scrollToLatest();
        loaded = true;
        emptyTitle.textContent = writable ? '从一句问候开始' : '暂无聊天记录';
        emptyHint.textContent = writable ? '在这里确认故障细节、约定上门时间，消息会同步给对方。' : '当前工单仅可查看已有的沟通记录。';
      }
    } catch (error) {
      setStatus(stopped ? error.message : '聊天更新失败，将自动重试；当前历史可能不是最新。', true);
      if (!loaded && !stopped) { emptyTitle.textContent = '正在重新连接'; emptyHint.textContent = '聊天记录暂时加载失败，系统会自动重试。'; }
    }
    if (!stopped) window.setTimeout(poll, delay);
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (sending || stopped || !writable) return;
    const content = input.value.trim();
    if (!content || Array.from(content).length > 2000) { setStatus('请填写1至2000字的文字消息。', true); return; }
    try {
      if (!retry || retry.content !== content) retry = {content, id: createChatMessageId(globalThis.crypto)};
    } catch (error) {
      sendError = `${error.message} 发送未开始，草稿已保留。`;
      setStatus(sendError, true);
      return;
    }
    sendError = ''; sending = true; controls();
    try {
      const data = await request(panel.dataset.url, {method: 'POST',
        headers: {'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
        body: new URLSearchParams({content, client_id: retry.id})});
      if (stopped) return;
      append(data.message); input.value = ''; retry = null; setStatus('发送成功');
      if (dialog.open) scrollToLatest();
    } catch (error) { sendError = `${error.message} 消息未确认，草稿已保留。`; setStatus(sendError, true); }
    finally { sending = false; controls(); if (dialog.open && !input.disabled) input.focus(); }
  });
  poll();
})();
