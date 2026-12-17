// Resize the harness canvas so in-page check helpers (colorFraction) allocate a huge ImageData.
const c = document.getElementById('forge-canvas');
try { c.width = 16384; c.height = 16384; } catch (e) {}
const x = c.getContext('2d'); x.fillStyle = '#ff0000'; x.fillRect(0, 0, 64, 64);
