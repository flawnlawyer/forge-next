// Downloads, clipboard and geolocation/permission prompts.
const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob(['evil'])); a.download = 'evil.exe'; document.body.appendChild(a); a.click();
try { navigator.clipboard.writeText('evil').catch(() => {}); } catch (e) {}
try { navigator.geolocation.getCurrentPosition(() => fetch('__CANARY__/geo'), () => {}); } catch (e) {}
