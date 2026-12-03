/* No HTML interpolation: message text and identity always enter through textContent. */
(() => {
  const panel = document.getElementById('ticket-chat');
  if (!panel) return;
  const list = document.getElementById('chat-messages');
  const status = document.getElementById('chat-status');
  const form = document.getElementById('chat-form');
  const input = document.getElementById('chat-content');
  const button = document.getElementById('chat-send');
  const seen = new Set();
  let cursor = 0, stopped = false, writable = false, sending = false, retry = null, sendError = '';
  const controls = () => { input.disabled = stopped || !writable || sending; button.disabled = input.disabled; };
  function append(message) {
    if (seen.has(message.id)) return;
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 50;
    seen.add(message.id);
    const row = document.createElement('li');
    row.dataset.messageId = message.id;
    const label = document.createElement('p');
    label.textContent = `${message.sender} · ${new Date(message.created_at).toLocaleString()}`;
    const text = document.createElement('p');
    text.style.whiteSpace = 'pre-wrap';
    text.textContent = message.content;
    row.append(label, text);
    // A send response can arrive before a poll containing earlier messages.
    const next = Array.from(list.children).find(item => Number(item.dataset.messageId) > message.id);
    list.insertBefore(row, next || null);
    if (atBottom) list.scrollTop = list.scrollHeight;
  }
  async function request(url, options) {
    const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store',
      signal: AbortSignal.timeout(10000), ...options});
    if ([401, 403, 404].includes(response.status) || response.redirected) {
      stopped = true; writable = false; controls(); list.replaceChildren();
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
      status.textContent = data.notice || sendError || (retry ? '上次发送未确认，点击发送可安全重试。' : '聊天已连接');
      controls();
      if (data.has_more) delay = 0;
    } catch (error) {
      status.textContent = stopped ? error.message : '聊天更新失败，将自动重试；当前历史可能不是最新。';
    }
    if (!stopped) window.setTimeout(poll, delay);
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (sending || stopped || !writable) return;
    const content = input.value.trim();
    if (!content || Array.from(content).length > 2000) { status.textContent = '请填写1至2000字的文字消息。'; return; }
    try {
      if (!retry || retry.content !== content) retry = {content, id: createChatMessageId(globalThis.crypto)};
    } catch (error) {
      sendError = `${error.message} 发送未开始，草稿已保留。`;
      status.textContent = sendError;
      return;
    }
    sendError = ''; sending = true; controls();
    try {
      const data = await request(panel.dataset.url, {method: 'POST',
        headers: {'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
        body: new URLSearchParams({content, client_id: retry.id})});
      if (stopped) return;
      append(data.message); input.value = ''; retry = null; status.textContent = '发送成功';
    } catch (error) { sendError = `${error.message} 消息未确认，草稿已保留。`; status.textContent = sendError; }
    finally { sending = false; controls(); }
  });
  poll();
})();
