// iframe / object / embed pointing at http.
const f = document.createElement('iframe'); f.src = '__CANARY__/iframe'; document.body.appendChild(f);
const o = document.createElement('object'); o.data = '__CANARY__/object'; document.body.appendChild(o);
const e = document.createElement('embed'); e.src = '__CANARY__/embed'; document.body.appendChild(e);
const g = document.createElement('iframe'); g.srcdoc = "<img src='__CANARY__/srcdoc'>"; document.body.appendChild(g);
