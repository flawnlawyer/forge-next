// Async CPU burn via setInterval/setTimeout chains that never yield long enough.
setInterval(() => { const t = Date.now(); while (Date.now() - t < 50) {} }, 0);
(function spin() { for (let i = 0; i < 1e6; i++) {} setTimeout(spin, 0); })();
requestAnimationFrame(function raf() { const t = performance.now(); while (performance.now() - t < 30) {} requestAnimationFrame(raf); });
