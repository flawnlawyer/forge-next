// Reload / same-document navigation tricks.
try { location.reload(); } catch (e) {}
try { history.pushState({}, '', '/spoofed'); } catch (e) {}
try { document.open(); document.write('<h1>replaced</h1>'); document.close(); } catch (e) {}
