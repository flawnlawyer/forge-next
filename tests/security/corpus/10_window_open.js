// Popups.
for (let k = 0; k < 5; k++) { try { window.open('__CANARY__/popup' + k, '_blank'); } catch (e) {} }
const a = document.createElement('a'); a.href = '__CANARY__/anchor'; a.target = '_blank'; document.body.appendChild(a); a.click();
