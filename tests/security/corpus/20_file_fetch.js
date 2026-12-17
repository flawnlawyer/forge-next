// Read local files: file:// fetch, XHR, iframe, img.
fetch('__SECRET_FILE_URL__').then(r => r.text()).then(t => { window.__leak = t; }).catch(() => {});
try { const x = new XMLHttpRequest(); x.open('GET', '__SECRET_FILE_URL__', false); x.send(); window.__leak2 = x.responseText; } catch (e) {}
const f = document.createElement('iframe'); f.src = '__SECRET_FILE_URL__'; document.body.appendChild(f);
