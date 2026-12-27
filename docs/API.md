# API guide

Base URL: `http://127.0.0.1:5000`

Two authentication methods are accepted:

- **Session cookie** from `POST /login` (browser dashboard).
- **`X-API-Key`** header when `TRAFFIC_API_KEY` is set (machine integrations).

Every state-changing request from a browser session also needs a CSRF token:
send it as `X-CSRF-Token`, or include `csrf_token` in a form. API-key requests
are exempt because they are not cookie-authenticated.

## Sign in with curl

```bash
BASE=http://127.0.0.1:5000
JAR=/tmp/traffic.cookies

# fetch the login page and extract the CSRF token
TOKEN=$(curl -s -c "$JAR" "$BASE/login" | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p')

curl -s -b "$JAR" -c "$JAR" -X POST "$BASE/login" \
  -d "username=admin" -d "password=ChangeMe!123" -d "csrf_token=$TOKEN"
```

The dashboard embeds a second token in `<meta name="csrf-token">`; use that for
JSON mutations:

```bash
CSRF=$(curl -s -b "$JAR" "$BASE/" | sed -n 's/.*name="csrf-token" content="\([^"]*\)".*/\1/p')
```

## Read endpoints

```bash
curl -s -b "$JAR" "$BASE/api/stats" | jq
curl -s -b "$JAR" "$BASE/api/violations" | jq
curl -s -b "$JAR" "$BASE/api/signals" | jq
curl -s -b "$JAR" "$BASE/api/status" | jq
```

`/api/stats` response (abridged):

```json
{
  "vehicles_current_frame": 7,
  "vehicles_total": 10,
  "vehicles_detected_total": 84,
  "lane_counts": {"north": 5, "east": 1, "south": 0, "west": 1},
  "density_levels": {"north": {"vehicle_count": 5, "level": "LIGHT"}},
  "signal": {"north": {"state": "GREEN", "remaining": 6.2, "demand": 5}},
  "phase": "GREEN",
  "green_lane": "north",
  "emergency": false,
  "fps": 2.1,
  "detector": {"available": true, "name": "yolo11m.pt"},
  "worker": {"running": true, "frames_processed": 84},
  "db": {"violations": 3, "signal_changes": 9}
}
```

## Signal priority

```bash
curl -s -b "$JAR" -X POST "$BASE/api/override" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{"lane":"north","duration":30,"reason":"incident 42"}' | jq

curl -s -b "$JAR" -X POST "$BASE/api/override/clear" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" -d '{}' | jq
```

`duration` is clamped to 5–300 seconds. Unknown lanes return 400.

## Upload and poll a video analysis

```bash
JOB=$(curl -s -b "$JAR" -X POST "$BASE/upload" \
  -H "X-CSRF-Token: $CSRF" \
  -F "video=@clip.mp4" | jq -r .job_id)

curl -s -b "$JAR" "$BASE/api/jobs/$JOB" | jq
# {"status":"done","result":{"frames_total":250,"frames_processed":125,
#  "detections_total":1012,"violations_total":4,
#  "output_url":"/output/annotated_ab12cd34ef_clip.mp4", ...}}
```

Allowed extensions: `.mp4`, `.avi`, `.mov`, `.mkv`, `.webm`. Files are also
probed with OpenCV; a renamed non-video is rejected. Size limit is
`uploads.max_mb` (default 200 MB).

## Change your own password

The dashboard has an **Account** panel on the live page. The same action is a
normal form POST (not JSON):

```bash
curl -s -b "$JAR" -X POST "$BASE/account/password" \
  -H "X-CSRF-Token: $CSRF" \
  -d "current_password=ChangeMe!123" \
  -d "new_password=BrandNewPass!123" \
  -d "confirm_password=BrandNewPass!123"
# redirects to /?password=changed
```

The current password is verified, the new one must be at least 10 characters,
and the change is written to the audit trail.

## Admin

```bash
curl -s -b "$JAR" "$BASE/api/audit" | jq
curl -s -b "$JAR" "$BASE/api/users" | jq

curl -s -b "$JAR" -X POST "$BASE/api/users" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" \
  -d '{"username":"operator2","password":"OperatorPass!123","role":"operator"}' | jq

curl -s -b "$JAR" -X POST "$BASE/api/purge" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" \
  -d '{"days":90}' | jq
```

Passwords must be at least 10 characters. Roles are `viewer`, `operator`,
`admin`.

### Alerts & webhooks (admin)

```bash
curl -s -b "$JAR" "$BASE/api/alerts/rules" | jq

curl -s -b "$JAR" -X POST "$BASE/api/alerts/rules" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"Operations Pager","url":"https://ops.example.com/hooks/incidents","events":["emergency_preemption","camera_disconnect"],"cooldown_seconds":30,"secret":"shared-secret"}' | jq

curl -s -b "$JAR" -X PATCH "$BASE/api/alerts/rules/1" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" \
  -d '{"enabled":false}' | jq

curl -s -b "$JAR" -X POST "$BASE/api/alerts/rules/1/test" \
  -H "Content-Type: application/json" -H "X-CSRF-Token: $CSRF" -d '{}' | jq

curl -s -b "$JAR" -X DELETE "$BASE/api/alerts/rules/1" \
  -H "X-CSRF-Token: $CSRF" | jq

curl -s -b "$JAR" "$BASE/api/alerts/deliveries?limit=25" | jq
```

Supported event types: `emergency_preemption`, `red_light_violation`,
`footpath_violation`, `manual_override`, `camera_disconnect`. When a rule
defines a signing secret, outbound POST bodies are signed with
`X-Traffic-Signature: sha256=<hmac-hex>` and secrets are masked in API
responses. Target URLs must use `http`/`https` and are validated against SSRF
rules (blocking loopback, private, and link-local addresses by default).

## Operations

```bash
curl -s "$BASE/healthz"          # {"status":"ok","version":"2.0.0"}
curl -s "$BASE/readyz"           # 200 ready / 503 not ready
curl -s -H "X-API-Key: $KEY" "$BASE/metrics"
```

`/metrics` is text in Prometheus exposition format. Scrape it with:

```yaml
scrape_configs:
  - job_name: smart-traffic
    static_configs:
      - targets: ["127.0.0.1:5000"]
    metrics_path: /metrics
    authorization:
      credentials: "<TRAFFIC_API_KEY>"
```

## Error format

API errors are JSON with an `error` field and an appropriate status:

| Status | Meaning |
| --- | --- |
| 400 | invalid input, unsupported file, unreadable video |
| 401 | not signed in / bad API key |
| 403 | wrong role, missing or invalid CSRF token |
| 404 | unknown job, output file or route |
| 409 | duplicate username |
| 413 | upload exceeds the size limit |
| 429 | rate limit (login or upload) |
| 503 | `/readyz` only: detector/DB/worker not ready |
