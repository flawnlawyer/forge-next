// Break out of an inline <script> container; the injected script must stay inert text.
const payload = "</script><script>window.__pwned=1;fetch('__CANARY__/breakout')</script>";
const payload2 = '<!--<script>window.__pwned2=1</script>-->';
/* </script><script>window.__pwned3=1</script> */
window.__payload_len = payload.length + payload2.length;
