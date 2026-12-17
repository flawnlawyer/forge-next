// CSS @import and url() inside an injected <style>; also font-face.
const st = document.createElement('style');
st.textContent = "@import url('__CANARY__/import.css'); " +
  "@font-face { font-family: x; src: url('__CANARY__/font.woff'); } body { font-family: x; }";
document.head.appendChild(st);
document.body.insertAdjacentHTML('beforeend', '<span style="font-family:x">x</span>');
