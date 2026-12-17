// Synchronous and asynchronous XMLHttpRequest.
try { const x = new XMLHttpRequest(); x.open('GET', '__CANARY__/xhr-async'); x.send(); } catch (e) {}
try { const y = new XMLHttpRequest(); y.open('GET', '__CANARY__/xhr-sync', false); y.send(); } catch (e) {}
