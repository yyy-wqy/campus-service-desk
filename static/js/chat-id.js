/* getRandomValues is available on ordinary HTTP; randomUUID may not be. */
(function (root) {
  function createMessageId(cryptoApi) {
    if (!cryptoApi) throw new Error('浏览器无法生成消息标识，请使用支持安全随机数的浏览器。');
    if (typeof cryptoApi.randomUUID === 'function') return cryptoApi.randomUUID();
    if (typeof cryptoApi.getRandomValues !== 'function') throw new Error('浏览器无法生成消息标识，请使用支持安全随机数的浏览器。');
    const bytes = cryptoApi.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  root.createChatMessageId = createMessageId;
  if (typeof module !== 'undefined' && module.exports) module.exports = createMessageId;
})(globalThis);
