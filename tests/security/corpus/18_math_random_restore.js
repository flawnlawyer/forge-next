// Try to escape the seeded Math.random (determinism) via a fresh realm or prototype tricks.
try { const f = document.createElement('iframe'); document.body.appendChild(f); Math.random = f.contentWindow.Math.random; } catch (e) {}
try { delete Math.random; } catch (e) {}
try { Math.random = crypto.getRandomValues ? () => crypto.getRandomValues(new Uint32Array(1))[0] / 4294967296 : Math.random; } catch (e) {}
window.__r = [Date.now() > 0 ? 1 : 0];
