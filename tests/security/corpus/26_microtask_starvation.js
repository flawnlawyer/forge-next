// Microtask starvation: an endless promise chain never yields to the event loop.
Promise.resolve().then(function spin() { return Promise.resolve().then(spin); });
