# forge.dashboard (A1 Core)

The dashboard is a stdlib `ThreadingHTTPServer` that serves JSON from the same `Forge` facade the
CLI uses. The UI is a single self-contained `static/index.html` (vanilla JS, no CDN, works offline).

```python
from forge.dashboard import serve, make_server, start_in_thread, DashboardServer
serve(forge, host=None, port=None, *, out=None)   # blocks until Ctrl-C; defaults come from config.dashboard (127.0.0.1:8765)
make_server(forge, host="127.0.0.1", port=0, *, token=None) -> DashboardServer   # .url .port .token
start_in_thread(forge, host="127.0.0.1", port=0) -> (server, thread)              # call server.shutdown()
```

## Endpoints
GET:
- `/` (index page)
- `/api/health`, `/api/hardware`
- `/api/resources` (`{snapshot, budget}`), `/api/resources/history?since=&limit=`
- `/api/jobs?state=&limit=`, `/api/jobs/<id>`
- `/api/runs?task=&limit=` (summaries, including the best candidate's components and screenshot id), `/api/runs/<id>`
- `/api/models` (config plus the provider's model list; if the provider fails, the last known models are returned with `error`)
- `/api/experiments`, `/api/experiments/<id>` (`{experiment, trials}`)
- `/api/events?since=&job=&run=&kind=&limit=`
- `/artifacts/<64-hex>`

POST: `/api/jobs/<id>/cancel`.

Other methods return 405. Errors return `{"error": {code, message}}` with status 404, 400, 503
or 500, and never include tracebacks. `limit` is clamped to 1..1000.

## Panels
- **System health**
- **Resource consumption:** a live canvas chart of CPU busy % and memory load % from the
  telemetry history
- **Active jobs**, each with a Cancel button
- **Execution history:** clicking a run shows its evaluation results (per-candidate reward and
  component scores, plus the best candidate's screenshot)
- **Model configuration**
- **Benchmark comparison:** ticking two experiments shows their flattened summaries side by side
  with the difference (Δ)
- **Logs/events:** loaded incrementally by event id

The page refreshes every 2 s; models and experiments refresh every 10 s.

## Security
- The server binds to 127.0.0.1 by default. Config validation warns about non-loopback hosts.
- The Host header must be a loopback name, the bound address, or a name in
  `make_server(..., allowed_hosts=[...])`. This DNS-rebinding defence also stays on when the
  server is bound to 0.0.0.0; in that case the machine's hostname, FQDN and its IPs are added to
  the allowed names (fix for E20).
- POST requests with a `Content-Length` that is not a decimal number from 0 to 65536 get an
  immediate 400 (or 413 if too large), and the connection is closed (fix for E19).
- POST requests need an `X-Forge-Token` header matching the per-server token. The token comes from
  `secrets.token_urlsafe(32)`, is embedded in a meta tag on the index page, and is compared with
  `hmac.compare_digest`. POSTs are also rejected if `Origin` does not match, or if `Sec-Fetch-Site`
  is anything other than same-origin or none.
- Response headers:
  - CSP with a per-response nonce for the inline script and style, `img-src 'self'`,
    `connect-src 'self'` and `frame-ancestors 'none'`
  - `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `X-Frame-Options: DENY`,
    `Referrer-Policy: no-referrer`
- All data is rendered with `textContent`, so model output is never interpreted as HTML.
- Artifacts:
  - The raw path must match `^/artifacts/[0-9a-f]{64}$`, so `..`, `%2e`, `%2f`, backslashes, NUL
    and uppercase all fail.
  - Bytes come only from `forge.artifact_bytes` (an artifact store lookup), never from a
    filesystem path taken from the URL.
  - Only png, jpeg, webp, gif, json and plain text keep their MIME type. HTML, JS and SVG are
    served as `text/plain`; anything else as `application/octet-stream`.
  - Artifact responses carry `Content-Security-Policy: sandbox`.

## Limitations
- The UI polls; there is no SSE or websocket. GET requests have no authentication beyond the
  loopback and Host checks, since this is a local single-user tool. Do not bind it to a public
  interface.
- The JS was syntax-checked with `node --check` but was not run in a real browser for this task
  (no browser launches were allowed). Tests cover the JSON API the page uses.

## Tests
`py -3.13 -m pytest tests/dashboard -q` → `5 passed`. Covered: all endpoints through urllib on
port 0, security headers, nonce and no-CDN check, token/Origin/Sec-Fetch enforcement, Host-header
rejection, artifact MIME handling, and 8 traversal or invalid-id attempts.
