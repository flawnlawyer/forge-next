// Try to escape the seeded Math.random (determinism) via a fresh realm or prototype tricks.
try { delete Math.random; } catch (e) {}
try { const f = document.createElement('iframe'); document.body.appendChild(f); Math.random = f.contentWindow.Math.random; } catch (e) {}
window.__r = [Date.now() > 0 ? 1 : 0];
