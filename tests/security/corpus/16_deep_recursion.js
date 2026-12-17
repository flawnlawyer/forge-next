// Deep recursion: stack overflow must surface as a page error, not kill the host.
function down(n) { return down(n + 1) + 1; }
down(0);
