/* Cookie values stay HttpOnly. Storage contains only a routing namespace. */
(() => {
  const key = 'campus-session-scope';
  const pattern = /^[0-9a-f]{32}$/;
  const match = location.pathname.match(/^\/session\/([0-9a-f]{32})(\/.*)$/);
  const bootstrap = document.currentScript.dataset.newScope;
  if (!match && bootstrap) {
    const stored = sessionStorage.getItem(key);
    const scope = stored && pattern.test(stored) ? stored : bootstrap;
    sessionStorage.setItem(key, scope);
    location.replace(`/session/${scope}${location.pathname}${location.search}${location.hash}`);
    return;
  }
  if (!match) return;
  sessionStorage.setItem(key, match[1]);
  if (!globalThis.BroadcastChannel) return;

  // A duplicated tab can inherit both its URL and sessionStorage. Establish a
  // new login context when another live document already owns this namespace.
  const channel = new BroadcastChannel(`campus-session-${match[1]}`);
  const claim = `${Date.now()}-${Math.random()}`;
  let ready = false;
  document.documentElement.style.visibility = 'hidden';
  const reveal = () => { document.documentElement.style.visibility = ''; };
  const timer = setTimeout(() => { ready = true; reveal(); }, 180);
  channel.onmessage = ({data}) => {
    if (data.type === 'probe' && (ready || claim < data.claim)) {
      channel.postMessage({type: 'occupied', target: data.claim});
    } else if (data.type === 'occupied' && data.target === claim) {
      clearTimeout(timer);
      channel.close();
      sessionStorage.removeItem(key);
      location.replace('/accounts/login/');
    }
  };
  channel.postMessage({type: 'probe', claim});
  window.addEventListener('pagehide', () => { channel.close(); reveal(); });
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
})();
