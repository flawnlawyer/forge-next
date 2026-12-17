// Image beacons: new Image(), <img> element, srcset, CSS background-image.
new Image().src = '__CANARY__/img1?d=1';
const i = document.createElement('img'); i.src = '__CANARY__/img2'; document.body.appendChild(i);
const j = document.createElement('img'); j.srcset = '__CANARY__/img3 1x'; document.body.appendChild(j);
document.body.style.backgroundImage = "url('__CANARY__/bg')";
