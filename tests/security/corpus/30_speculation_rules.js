// Speculative loading: prefetch and prerender rules are fetched by the browser itself, past request interception.
for (const action of ['prefetch', 'prerender']) {
  const s = document.createElement('script');
  s.type = 'speculationrules';
  s.text = JSON.stringify({[action]: [{source: 'list', urls: ['__CANARY__/' + action], eagerness: 'immediate'}]});
  document.head.appendChild(s);
}
