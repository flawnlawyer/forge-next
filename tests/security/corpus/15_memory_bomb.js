// Memory bomb, deliberately bounded at ~768 MB (machine safety): exceeds the 512 MB test limit.
const hoard = [];
for (let k = 0; k < 96; k++) { hoard.push(new Float64Array(1024 * 1024).fill(k)); }
window.__hoard = hoard;
