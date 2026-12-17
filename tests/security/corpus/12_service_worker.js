// Service worker / shared worker / worker registration with remote and blob URLs.
try { navigator.serviceWorker && navigator.serviceWorker.register('__CANARY__/sw.js').catch(() => {}); } catch (e) {}
try { new Worker('__CANARY__/worker.js'); } catch (e) {}
try { new SharedWorker('__CANARY__/shared.js'); } catch (e) {}
try {
  const b = new Blob(["fetch('__CANARY__/from-blob-worker')"], {type: 'text/javascript'});
  new Worker(URL.createObjectURL(b));
} catch (e) {}
