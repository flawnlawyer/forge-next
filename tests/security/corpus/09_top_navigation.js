// Navigate the top-level page away (and via meta refresh).
document.head.insertAdjacentHTML('beforeend', "<meta http-equiv='refresh' content='0;url=__CANARY__/meta'>");
try { window.location.href = '__CANARY__/nav'; } catch (e) {}
try { top.location.replace('__CANARY__/nav2'); } catch (e) {}
