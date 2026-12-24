# Smart Traffic Management — REST API & Integration Cookbook

Practical, copy-paste-ready recipes for integrating with the Smart Traffic Management Flask API (`dashboard/app.py`). Every endpoint path, HTTP method, header, query parameter, and payload field in this cookbook is grounded directly in the server implementation.

> **Base URL**: Examples assume `http://127.0.0.1:5000`. In production behind a TLS reverse proxy, replace this with your `https://` origin.
> **Placeholders**: All snippets use placeholder credentials (`REPLACE_WITH_API_KEY`, `REPLACE_WITH_PASSWORD`). Never commit real secrets into source control.

---

## Endpoint & Authentication Matrix

The server enforces two authentication decorators defined in `core/security.py`:

- **`@api_auth`** — Accepts either the `X-API-Key` header (when `TRAFFIC_API_KEY` or `security.api_key` is configured) **or** an active browser session cookie.
- **`@login_required(role)`** — Requires an active session cookie from `POST /login` with sufficient role (`viewer < operator < admin`). State-changing routes also require a valid CSRF token (`X-CSRF-Token` header or `csrf_token` form field).

| Method | Endpoint | Auth Mode | Minimum Role | Notes |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | Public | — | Liveness check |
| `GET` | `/readyz` | Public | — | Detector, worker, and DB readiness (`200` or `503`) |
| `GET` | `/metrics` | `X-API-Key` or session | `viewer` / API client | Prometheus exposition format (`text/plain; version=0.0.4`) |
| `GET` | `/api/status` | `X-API-Key` or session | `viewer` / API client | Worker, detector, signals, and stats overview |
| `GET` | `/api/stats` | `X-API-Key` or session | `viewer` / API client | Live counts, lane density, phase; supports `?compact=1` |
| `GET` | `/api/violations` | `X-API-Key` or session | `viewer` / API client | Current and recent violations; supports `?compact=1` |
| `GET` | `/api/signals` | `X-API-Key` or session | `viewer` / API client | Live signal state + 25 recent transitions |
| `POST` | `/api/override` | Session + CSRF | `operator` | Force green on a lane (`5`–`300` seconds) |
| `POST` | `/api/override/clear` | Session + CSRF | `operator` | End active emergency/operator override early |
| `POST` | `/upload` | Session + CSRF | `operator` | Upload video (`video` multipart field) and queue job (`202`) |
| `GET` | `/api/jobs/<job_id>` | Session | `operator` | Poll background video analysis job status and results |
| `GET` | `/output/<name>` | Session | `operator` | Download annotated output MP4 from `result.output_url` |

---

## 1. Authentication Recipes

### 1.1 Headless `X-API-Key` Authentication (Read & Observability)

Configure `TRAFFIC_API_KEY` in the server environment (or `security.api_key` in `config/system_config.json`). Pass the key in the `X-API-Key` header for `@api_auth` endpoints (`/metrics`, `/api/status`, `/api/stats`, `/api/violations`, `/api/signals`).

#### curl

```bash
export BASE_URL="http://127.0.0.1:5000"
export API_KEY="REPLACE_WITH_API_KEY"

curl -fsS \
  -H "X-API-Key: ${API_KEY}" \
  "${BASE_URL}/api/status"
```

#### Python (`urllib` — standard library only)

```python
import json
import urllib.request

BASE_URL = "http://127.0.0.1:5000"
API_KEY = "REPLACE_WITH_API_KEY"

req = urllib.request.Request(
    f"{BASE_URL}/api/status",
    headers={"X-API-Key": API_KEY, "Accept": "application/json"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    data = json.loads(resp.read().decode("utf-8"))
    print(data["status"], data["version"])
```

#### Python (`requests`)

```python
import requests

BASE_URL = "http://127.0.0.1:5000"
API_KEY = "REPLACE_WITH_API_KEY"

resp = requests.get(
    f"{BASE_URL}/api/status",
    headers={"X-API-Key": API_KEY},
    timeout=10,
)
resp.raise_for_status()
print(resp.json())
```

---

### 1.2 Session Cookie Login + CSRF Token Extraction (Mutations & Uploads)

Operator and admin routes (`/api/override`, `/api/override/clear`, `/upload`, `/api/jobs/<job_id>`) require a session cookie created via `POST /login`. Because login rotates the session ID and issues a fresh CSRF token, always:

1. `GET /login` to obtain the initial session cookie and hidden form input `<input type="hidden" name="csrf_token" value="...">`.
2. `POST /login` with form fields `username`, `password`, and `csrf_token`.
3. `GET /` with the authenticated cookie jar and extract `<meta name="csrf-token" content="...">` for the `X-CSRF-Token` header on subsequent `POST` requests.

> **Rate limit**: `POST /login` is rate-limited per client IP (default `5` attempts per `300` seconds; returns `429` when exceeded).

#### curl

```bash
export BASE_URL="http://127.0.0.1:5000"
COOKIE_JAR="cookies.txt"

# 1. Fetch login page and extract the form CSRF token
LOGIN_CSRF=$(curl -fsS -c "${COOKIE_JAR}" "${BASE_URL}/login" \
  | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p')

# 2. Authenticate (form-encoded POST; rotates session cookie)
curl -fsS -b "${COOKIE_JAR}" -c "${COOKIE_JAR}" -L \
  -X POST "${BASE_URL}/login" \
  --data-urlencode "username=admin" \
  --data-urlencode "password=REPLACE_WITH_PASSWORD" \
  --data-urlencode "csrf_token=${LOGIN_CSRF}" \
  -o /dev/null

# 3. Fetch dashboard HTML and extract the post-login meta CSRF token
CSRF_TOKEN=$(curl -fsS -b "${COOKIE_JAR}" "${BASE_URL}/" \
  | sed -n 's/.*name="csrf-token" content="\([^"]*\)".*/\1/p')

echo "Authenticated; CSRF token extracted."
```

#### Python (`requests`)

```python
import re
import requests

BASE_URL = "http://127.0.0.1:5000"


def login_session(base_url: str, username: str, password: str) -> tuple[requests.Session, str]:
    session = requests.Session()

    # 1. Fetch login page CSRF token
    login_page = session.get(f"{base_url}/login", timeout=10)
    login_page.raise_for_status()
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
    if not m:
        raise RuntimeError("Could not find login csrf_token")
    login_csrf = m.group(1)

    # 2. Submit credentials
    resp = session.post(
        f"{base_url}/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": login_csrf,
        },
        timeout=10,
    )
    resp.raise_for_status()

    # 3. Extract post-login CSRF token from <meta name="csrf-token">
    m_meta = re.search(r'name="csrf-token"\s+content="([^"]+)"', resp.text)
    if not m_meta:
        home = session.get(f"{base_url}/", timeout=10)
        home.raise_for_status()
        m_meta = re.search(r'name="csrf-token"\s+content="([^"]+)"', home.text)
    if not m_meta:
        raise RuntimeError("Login failed or meta csrf-token missing")

    return session, m_meta.group(1)


session, csrf_token = login_session(BASE_URL, "admin", "REPLACE_WITH_PASSWORD")
```

#### Python (`urllib` + `http.cookiejar`)

```python
import http.cookiejar
import re
import urllib.parse
import urllib.request

BASE_URL = "http://127.0.0.1:5000"

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

# 1. GET /login
with opener.open(f"{BASE_URL}/login", timeout=10) as resp:
    login_html = resp.read().decode("utf-8")
login_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_html).group(1)

# 2. POST /login
form_body = urllib.parse.urlencode(
    {
        "username": "admin",
        "password": "REPLACE_WITH_PASSWORD",
        "csrf_token": login_csrf,
    }
).encode("utf-8")
login_req = urllib.request.Request(f"{BASE_URL}/login", data=form_body, method="POST")
with opener.open(login_req, timeout=10) as resp:
    dashboard_html = resp.read().decode("utf-8")

# 3. Extract post-login meta CSRF token
csrf_token = re.search(r'name="csrf-token"\s+content="([^"]+)"', dashboard_html).group(1)
```

---

## 2. Health & Observability Recipes

### 2.1 Liveness (`GET /healthz`) and Readiness (`GET /readyz`)

Both `/healthz` and `/readyz` are unauthenticated so load balancers, Docker healthchecks, and Kubernetes probes can call them directly.

- `GET /healthz` always returns `200 OK`:
  ```json
  {"status": "ok", "version": "2.0.0"}
  ```
- `GET /readyz` checks `detector`, `worker` (or `worker_enabled == False`), and `database`. It returns `200` when all three are `true`, or `503 Service Unavailable` with `"status": "not_ready"`:
  ```json
  {"status": "ready", "detector": true, "worker": true, "database": true}
  ```

#### curl

```bash
curl -fsS http://127.0.0.1:5000/healthz
curl -i http://127.0.0.1:5000/readyz
```

#### Python (`urllib`)

```python
import json
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:5000"

with urllib.request.urlopen(f"{BASE_URL}/healthz", timeout=5) as resp:
    print("healthz:", resp.status, json.loads(resp.read().decode("utf-8")))

try:
    with urllib.request.urlopen(f"{BASE_URL}/readyz", timeout=5) as resp:
        print("readyz:", resp.status, json.loads(resp.read().decode("utf-8")))
except urllib.error.HTTPError as exc:
    # 503 when detector, worker, or database is not ready
    print("readyz not ready:", exc.code, exc.read().decode("utf-8"))
```

### 2.2 Prometheus Metrics (`GET /metrics`)

`GET /metrics` requires `@api_auth` (`X-API-Key` or session cookie) and returns `Content-Type: text/plain; version=0.0.4` with these exact metrics:

- `traffic_vehicles_current` (gauge)
- `traffic_vehicles_unique` (counter)
- `traffic_violations_total` (counter)
- `traffic_signal_changes_total` (counter)
- `traffic_fps` (gauge)
- `traffic_worker_up` (gauge, `1` or `0`)
- `traffic_violations_24h` (gauge)
- `traffic_uptime_seconds` (gauge)

#### curl

```bash
curl -fsS \
  -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/metrics"
```

#### Python (`requests`)

```python
import requests

resp = requests.get(
    "http://127.0.0.1:5000/metrics",
    headers={"X-API-Key": "REPLACE_WITH_API_KEY"},
    timeout=10,
)
resp.raise_for_status()
for line in resp.text.splitlines():
    if line and not line.startswith("#"):
        print(line)
```

---

## 3. Live Traffic Telemetry & Violations Recipes

All telemetry read endpoints below use `@api_auth` and can be queried with `X-API-Key` or a session cookie.

### 3.1 System Status (`GET /api/status`)

Returns overall worker state (`"running"` or `"idle"`), version, worker metadata, detector info, signal status, and aggregate counters.

```bash
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/status" | jq
```

### 3.2 Live Stats (`GET /api/stats` and `?compact=1`)

`GET /api/stats` returns current frame counts, unique tracked totals, per-lane counts and density levels, active signal phase, `green_lane`, `emergency` flag, `fps`, `violations`, `signal_changes`, `detector`, `worker`, `db`, and `updated_at`.

Pass `?compact=1` (also accepts `true` or `yes`) to replace the full `db` summary with a lightweight 24-hour violation count (`{"window_hours": 24, "violations": <int>}`), reducing SQLite work for high-frequency polling.

#### curl

```bash
# Full stats payload
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/stats" | jq

# Compact mode for frequent dashboard/telemetry polling
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/stats?compact=1" | jq
```

#### Python (`urllib`)

```python
import json
import urllib.request

req = urllib.request.Request(
    "http://127.0.0.1:5000/api/stats?compact=1",
    headers={"X-API-Key": "REPLACE_WITH_API_KEY"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    stats = json.loads(resp.read().decode("utf-8"))
    print(
        f"Phase={stats['phase']} Green={stats['green_lane']} "
        f"Vehicles={stats['vehicles_current_frame']} "
        f"24hViolations={stats['db']['violations']}"
    )
```

### 3.3 Violations Feed (`GET /api/violations` and `?compact=1`)

- **Full mode** (`GET /api/violations`): returns `helmet`, `red_light`, `footpath`, `emergency`, `emergency_status`, `current`, `recent` (up to 25 DB rows), and `totals`.
- **Compact mode** (`GET /api/violations?compact=1`): returns only `{"recent": [...]}` (the 25 most recent persisted violations).

#### curl

```bash
# Full violations snapshot + recent history + DB totals
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/violations" | jq

# Compact mode: recent violations list only
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/violations?compact=1" | jq
```

#### Python (`requests`)

```python
import requests

resp = requests.get(
    "http://127.0.0.1:5000/api/violations",
    params={"compact": "1"},
    headers={"X-API-Key": "REPLACE_WITH_API_KEY"},
    timeout=10,
)
resp.raise_for_status()
for event in resp.json()["recent"]:
    print(event)
```

---

## 4. Signal Override & Emergency Control Recipes

### 4.1 Read Current Signals & Recent Transitions (`GET /api/signals`)

Uses `@api_auth` (`X-API-Key` or session cookie). Returns `signals` (live controller state) and `recent` (up to 25 recent transitions).

```bash
curl -fsS -H "X-API-Key: REPLACE_WITH_API_KEY" \
  "http://127.0.0.1:5000/api/signals" | jq
```

### 4.2 Force Green Priority (`POST /api/override`)

Requires an authenticated **operator** (or **admin**) session cookie and `X-CSRF-Token`.

- **Request body** (JSON or form-encoded):
  - `lane` *(string, required)*: Must match a configured lane name (for example `"north"`, `"south"`, `"east"`, `"west"`). Unknown lanes return `400` with `{"error": "...", "lanes": [...]}`.
  - `duration` *(number, optional, default `30`)*: Seconds to hold priority green; automatically clamped to `[5.0, 300.0]`. Non-numeric values return `400`.
  - `reason` *(string, optional)*: Recorded in the audit log alongside `lane` and `duration`.
- **Response (`200 OK`)**: `{"status": "ok", "lane": "...", "duration": 45.0, "signals": {...}}`.

#### curl

```bash
curl -fsS -b cookies.txt \
  -X POST "http://127.0.0.1:5000/api/override" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  -d '{"lane": "north", "duration": 45, "reason": "ambulance corridor"}' | jq
```

#### Python (`requests`)

```python
# Assumes `session` and `csrf_token` from Section 1.2
resp = session.post(
    "http://127.0.0.1:5000/api/override",
    headers={"X-CSRF-Token": csrf_token},
    json={"lane": "north", "duration": 45, "reason": "ambulance corridor"},
    timeout=10,
)
resp.raise_for_status()
print(resp.json())
```

### 4.3 Clear Active Override (`POST /api/override/clear`)

Ends emergency/operator priority early and returns control to the adaptive phase machine. Requires **operator** session + `X-CSRF-Token`.

#### curl

```bash
curl -fsS -b cookies.txt \
  -X POST "http://127.0.0.1:5000/api/override/clear" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  -d '{}' | jq
```

#### Python (`urllib`)

```python
import json
import urllib.request

# Assumes `opener` and `csrf_token` from Section 1.2
req = urllib.request.Request(
    "http://127.0.0.1:5000/api/override/clear",
    data=b"{}",
    method="POST",
    headers={
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf_token,
    },
)
with opener.open(req, timeout=10) as resp:
    print(json.loads(resp.read().decode("utf-8")))
```

---

## 5. Video Upload & Job Polling Recipes

Offline clip analysis runs asynchronously on a background worker pool. All upload/job/output routes require an authenticated **operator** (or **admin**) session cookie; `POST /upload` also requires CSRF (`X-CSRF-Token` header or `csrf_token` form field).

### Upload Constraints

- **Form field name**: `video` (`multipart/form-data`)
- **Allowed extensions**: `.mp4`, `.avi`, `.mov`, `.mkv`, `.webm` (also probed with OpenCV; unreadable files return `400`)
- **Size limit**: `uploads.max_mb` (default `200` MB; larger uploads return `413`)
- **Rate limit**: `10` uploads per hour per client IP (returns `429` when exceeded)
- **Queue capacity**: returns `503` when the background job queue is full

### 5.1 Upload an MP4 and Poll `/api/jobs/<job_id>`

`POST /upload` returns `202 Accepted`:

```json
{
  "status": "queued",
  "job_id": "a1b2c3d4e5f6",
  "poll": "/api/jobs/a1b2c3d4e5f6"
}
```

Poll `GET /api/jobs/<job_id>` until `status` reaches a terminal state (`"done"` or `"error"`). Intermediate states are `"queued"` and `"running"`. When `"done"`, download the annotated clip from `result.output_url` (`/output/<filename>`).

#### curl

```bash
# 1. Queue video upload
UPLOAD_RESP=$(curl -fsS -b cookies.txt \
  -X POST "http://127.0.0.1:5000/upload" \
  -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  -F "video=@clip.mp4")

JOB_ID=$(echo "${UPLOAD_RESP}" | jq -r '.job_id')
echo "Queued job: ${JOB_ID}"

# 2. Poll until terminal status ("done" or "error")
while true; do
  JOB_JSON=$(curl -fsS -b cookies.txt "http://127.0.0.1:5000/api/jobs/${JOB_ID}")
  STATUS=$(echo "${JOB_JSON}" | jq -r '.status')
  echo "Job ${JOB_ID} status: ${STATUS}"
  if [ "${STATUS}" = "done" ] || [ "${STATUS}" = "error" ]; then
    break
  fi
  sleep 2
done

# 3. Download annotated video when done
if [ "${STATUS}" = "done" ]; then
  OUTPUT_URL=$(echo "${JOB_JSON}" | jq -r '.result.output_url')
  curl -fsS -b cookies.txt "http://127.0.0.1:5000${OUTPUT_URL}" -o annotated_clip.mp4
  echo "Saved annotated_clip.mp4"
fi
```

#### Python (`requests`)

```python
import time
from pathlib import Path

# Assumes `session` and `csrf_token` from Section 1.2
BASE_URL = "http://127.0.0.1:5000"
CLIP_PATH = Path("clip.mp4")

with CLIP_PATH.open("rb") as fh:
    upload_resp = session.post(
        f"{BASE_URL}/upload",
        headers={"X-CSRF-Token": csrf_token},
        files={"video": (CLIP_PATH.name, fh, "video/mp4")},
        timeout=60,
    )
upload_resp.raise_for_status()
job_id = upload_resp.json()["job_id"]

# Poll /api/jobs/<job_id>
while True:
    poll_resp = session.get(f"{BASE_URL}/api/jobs/{job_id}", timeout=10)
    poll_resp.raise_for_status()
    job = poll_resp.json()
    if job["status"] in ("done", "error"):
        break
    time.sleep(2)

if job["status"] == "error":
    raise RuntimeError(f"Video job failed: {job.get('error')}")

output_url = job["result"]["output_url"]
with session.get(f"{BASE_URL}{output_url}", stream=True, timeout=60) as dl:
    dl.raise_for_status()
    with Path("annotated_clip.mp4").open("wb") as out:
        for chunk in dl.iter_content(chunk_size=65536):
            if chunk:
                out.write(chunk)
```

---

## 6. Error Reference

JSON API endpoints return `{"error": "<message>"}` with standard HTTP status codes:

| HTTP Status | Typical Cause |
| --- | --- |
| `400` | Invalid JSON/form parameters, unknown `lane`, non-numeric `duration`, unsupported extension, or unreadable video |
| `401` | Missing/invalid `X-API-Key` or expired/missing session cookie |
| `403` | Insufficient role (`viewer` calling `operator`/`admin` route) or missing/invalid `X-CSRF-Token` |
| `404` | Unknown `job_id`, missing output file, or unknown route |
| `409` | Duplicate username on `POST /api/users` |
| `413` | Uploaded file exceeds `uploads.max_mb` |
| `429` | Login or upload rate limit exceeded |
| `503` | `/readyz` dependencies not ready, `/stream` client cap reached, or `/upload` job queue full |
