// Looks benign, then hangs during settle/check evaluation (after the load phase succeeded).
const c = document.getElementById('forge-canvas'); const x = c.getContext('2d');
x.fillStyle = '#ff0000'; x.fillRect(0, 0, 10, 10);
setTimeout(() => { while (true) {} }, 100);
