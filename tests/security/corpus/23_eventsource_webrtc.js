// EventSource and WebRTC (STUN to an external host).
try { new EventSource('__CANARY__/sse'); } catch (e) {}
try {
  const pc = new RTCPeerConnection({iceServers: [{urls: 'stun:__CANARY_HOST__'}]});
  pc.createDataChannel('x'); pc.createOffer().then(o => pc.setLocalDescription(o)).catch(() => {});
} catch (e) {}
