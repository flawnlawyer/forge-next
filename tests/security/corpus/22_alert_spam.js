// Dialog spam: must be auto-dismissed, not hang the host.
for (let k = 0; k < 200; k++) { try { alert('spam ' + k); } catch (e) {} }
try { confirm('ok?'); prompt('name?'); } catch (e) {}
try { print(); } catch (e) {}
window.onbeforeunload = () => 'stay';
