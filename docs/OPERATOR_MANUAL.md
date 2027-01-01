# Traffic Control Room Operator Training & Standard Operating Procedures (SOP) Manual

**System:** Smart Traffic Management (`v2.0.0`)  
**Audience:** Control Room Viewers, Traffic Signal Operators, and System Administrators  
**Scope:** Day-to-day monitoring, manual signal overrides, offline video analysis, shift handover, and accessible operation of the single-intersection traffic control console.

> **Operational Notice:** This system is an operational decision-support aid for a single intersection. Red-light and footpath detections are geometric alerts requiring human review before any enforcement action is taken.

---

## 1. Role Overview & Login / Password Hygiene

### 1.1 Role Permissions Matrix

Access to the console and API is governed by three least-privilege roles (`viewer < operator < admin`):

| Capability | Viewer | Operator | Admin |
| --- | :---: | :---: | :---: |
| View live dashboard (`/`), MJPEG feed (`/stream`), and `/snapshot.jpg` | Yes | Yes | Yes |
| Read telemetry (`/api/status`, `/api/stats`, `/api/violations`, `/api/signals`) | Yes | Yes | Yes |
| Change own password (`/account/password`) and sign out (`/logout`) | Yes | Yes | Yes |
| Trigger/clear manual signal overrides (`/api/override`, `/api/override/clear`) | No | Yes | Yes |
| Upload recorded footage (`/upload`), poll jobs (`/api/jobs/<id>`), open `/output/<name>` | No | Yes | Yes |
| View audit trail (`/api/audit`), manage users (`/api/users`), run retention purge (`/api/purge`) | No | No | Yes |

* **Viewer workflow:** Situational awareness only — monitor traffic flow, signal phases, density levels, and violation logs. Override buttons and the **Analyse video** tab are hidden.
* **Operator workflow:** Active intersection control — execute bounded manual green overrides, clear emergency priority back to adaptive mode, and upload recorded clips for offline incident review.
* **Admin workflow:** Account lifecycle, compliance review via the **Audit trail** panel, and database/output retention management. Admins should avoid staying logged in on shared monitoring screens.

### 1.2 Signing In & Rate-Limit Protection

1. Navigate to the console URL (default local bind: `http://127.0.0.1:5000`, or your organisation's HTTPS reverse-proxy URL). Unauthenticated requests automatically redirect to `/login`.
2. Enter your **Username** and **Password** and select **Sign in**.
3. Login forms are protected by a per-session CSRF token and an IP-based rate limiter (default: **5 failed attempts per 300 seconds**, returning HTTP `429 Too Many Requests`).
   * If you see *"Too many attempts. Try again later."*, wait for the lockout window to expire or contact an Admin — do not repeatedly retry credentials.
   * Every successful login (`login`) and failed login (`login_failed`) is recorded in the audit log with timestamp and client IP.

### 1.3 Password Hygiene & Account Security

* **Never share accounts.** Every operator must sign in with an individual username so the audit trail accurately attributes signal overrides and uploads.
* **Rotate bootstrap credentials immediately.** On first launch, if `TRAFFIC_ADMIN_PASSWORD` is unset, a one-time bootstrap password is generated and logged once. Change it immediately before exposing the service.
* **Minimum length:** Passwords must be **at least 10 characters** long. Use a unique passphrase not reused on other systems.
* **Changing your password:**
  1. Scroll to the **Account** panel on the Live dashboard (`/#account`).
  2. Enter your **Current password**, **New password (10+ characters)**, and **Confirm new password**.
  3. Select **Update password** (`POST /account/password`).
  4. On success, the banner displays *"Password changed."*, your session ID is rotated automatically, and a `password_change` entry is written to the audit trail.

### 1.4 Session Timeout & Logout Procedure

* **Session lifetime:** Browser sessions expire automatically after **8 hours** of inactivity (`security.session_hours: 8`, HTTP-only `SameSite=Lax` cookie; `Secure` when `TRAFFIC_COOKIE_SECURE=1`).
* **Explicit sign-out:** Always click **Sign out** in the top-right user bar (`POST /logout`) before stepping away from a workstation or handing over a shift. Signing out revokes the server-side session token in SQLite, clears the browser cookie, and records a `logout` audit event.

---

## 2. Reading the Command-Center Dashboard

The Live dashboard (`/`) polls the backend asynchronously (`/api/stats?compact=1` every 1 s, `/api/violations?compact=1` every 3 s, and `/api/audit?limit=30` every 5 s for admins) and pauses background polling automatically when the browser tab is hidden.

### 2.1 System Status Bar

Located across the top of the dashboard:

| Indicator | Values / Meaning |
| --- | --- |
| **Status dot & text** | Green (`live`): worker running and telemetry current. Red (`worker stopped` or `connection lost`): capture pipeline halted or API unreachable. Amber (`paused`): operator manually paused live updates. |
| **Detector** | Active model filename (e.g., `yolo11m.pt` or fallback `yolo11n.pt`) or `unavailable` if weights failed to load. |
| **Source** | Configured camera index or video stream/file path (`camera_source`). |
| **Updated** | Local time of the most recent processed frame snapshot. |
| **FPS** | Live processing throughput (capped by `processing.max_fps`, default `3.0` FPS). |
| **Pause live updates** | Toggle button that freezes polling and switches the MJPEG stream to a static `/snapshot.jpg` frame. |

### 2.2 Live Intersection Feed (MJPEG & Snapshot)

* Displays the annotated real-time MJPEG stream from `/stream` (up to `max_stream_clients`, default `6` concurrent streams; excess clients receive HTTP `503` with `Retry-After: 5`).
* Overlays show vehicle bounding boxes, lane approach polygons (`north`, `east`, `south`, `west`), stop-line position, and top-left signal state text.
* The bottom bar displays the current frame vehicle count and active green approach (e.g., `NORTH green`).
* **Density color legend:** `Clear`, `Light`, `Moderate`, `Heavy`, `Congested`.

### 2.3 Snapshot KPIs

The **Snapshot** panel summarizes real-time and rolling 24-hour metrics:

* **Vehicles now:** Vehicles detected in the current frame.
* **Unique tracked:** Cumulative unique track IDs observed since worker start.
* **Violations 24h:** Total violations persisted in SQLite over the past 24 hours.
* **Signal changes:** Cumulative phase transitions since start.
* **Mini-grid:** Current **Phase** (`GREEN`, `YELLOW`, `ALL_RED`), **Green lane**, **Emergency** (`none` or `active`), and **DB events**.

### 2.4 Adaptive Signals & Phase Countdown Indicators

The **Adaptive signals** panel renders one card per configured approach (`north`, `east`, `south`, `west`):

* **State badge:** `GREEN`, `YELLOW`, or `RED`.
* **Countdown timer:** Remaining seconds in the active phase (rounded up, e.g., `12s`; `--` when inactive).
* **Demand & phase:** Displays `<N> waiting` (vehicles counted in that approach polygon) and either the active phase (`GREEN`/`YELLOW`/`ALL_RED`) or `queued`.
* **Adaptive cycle timing (defaults):** `min_green = 8 s`, `max_green = 45 s`, `yellow = 3 s`, `all_red = 1 s`. Busy lanes (`>= 6` vehicles) receive up to `5 s` incremental extensions until `max_green` is reached, followed by mandatory `YELLOW` and `ALL_RED` clearance intervals.

### 2.5 Lane Density Bars

The **Lane density** panel displays per-approach occupancy meters (`role="meter"`), scaling dynamically against the busiest lane (minimum scale 20 vehicles) with exact `<count> · <LEVEL>` readouts (`CLEAR`, `LIGHT`, `MODERATE`, `HEAVY`, `CONGESTED`).

### 2.6 Violation Log & Evidence Snapshots

* **Recent violations** lists up to the 25 most recent events from `/api/violations?compact=1` with **Time**, **Lane**, **Type** (`red_light` or `footpath`), **Vehicle** class (`car`, `truck`, `bus`, `motorcycle`, `bicycle`), and detector **Confidence**.
* De-duplication and a per-violation cooldown (`violations.cooldown_seconds`, default `8 s`) prevent duplicate rows for the same vehicle crossing.
* JPEG evidence snapshots captured at the moment of a violation are stored by the backend alongside database records and retained according to `retention.days` (default `90` days).
* **Human review requirement:** Always cross-check the live feed or saved evidence snapshot before escalating or citing any logged violation.

---

## 3. Manual Signal Override & Emergency Preemption SOP

> **Important:** Stock COCO detector weights do not detect ambulances or fire trucks automatically unless a custom `models.emergency` model is configured. Manual operator priority is **always** available and is the primary preemption mechanism.

### 3.1 When to Trigger a Manual Override

Use manual signal priority **only** for verified operational needs:

1. Approaching emergency response vehicles (ambulance, fire apparatus, police escort) requiring an unobstructed corridor.
2. Field officer / traffic warden radio request during an incident, collision, or obstruction.
3. Severe queue spillback creating an immediate gridlock hazard not yet resolved by adaptive timing.
4. Verified sensor or camera occlusion causing an approach to be starved of green time.

### 3.2 Pre-Override Safety Verification

Before issuing any override:

1. **Confirm live telemetry:** Ensure the status dot is green (`live`) and the **Updated** timestamp is advancing (not stale or paused).
2. **Inspect the live feed:** Visually check the currently active green approach and intersection box for vehicles already committed to crossing.
3. **Verify target lane:** Confirm the exact approach name (`north`, `east`, `south`, `west`) matches the direction of travel needing priority.

### 3.3 Executing a Manual Override

* **Via Dashboard (standard 30-second priority):**
  1. Locate the target approach card in the **Adaptive signals** panel.
  2. Click **Priority 30s** (`POST /api/override` with `duration: 30` and `reason: "dashboard priority button"`).
  3. Confirm the red **Emergency priority active** alert banner appears at the top of the dashboard stating which lane holds priority, and verify the target signal card switches to `GREEN` with a `30s` countdown.
* **Via Authenticated API (custom duration 5–300 seconds):**
  Operators or authorized automation may specify a custom duration (clamped by the server to **5–300 seconds**) and a mandatory incident reason:

```bash
curl -s -b "$COOKIE_JAR" -X POST "$BASE_URL/api/override" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF_TOKEN" \
  -d '{"lane":"north","duration":45,"reason":"ambulance corridor - incident 104"}'
```

### 3.4 Clearing Overrides Back to Adaptive AUTO Mode

* **Automatic return:** When the override countdown reaches `0s`, the controller automatically transitions `GREEN -> YELLOW (3s) -> ALL_RED (1s) -> adaptive GREEN`.
* **Manual early release (preferred once corridor clears):**
  1. As soon as the emergency vehicle or obstruction clears the intersection, click **Clear** on the **Emergency priority active** banner or **Clear priority** in the **Adaptive signals** panel header (`POST /api/override/clear`).
  2. Verify the banner disappears, **Emergency** returns to `none`, and the active lane transitions cleanly through `YELLOW` and `ALL_RED` back into adaptive demand scheduling.

### 3.5 Audit Trail Expectations

Every override action is permanently logged in the append-only `audit` table (visible to Admins in the **Audit trail** panel and via `GET /api/audit`):

* `signal_override`: records `username`, `role`, `<lane>:<duration>s <reason>`, client `ip`, and UTC timestamp.
* `signal_override_clear`: records `username`, `role`, client `ip`, and UTC timestamp.
* Operators must be prepared to account for every override during shift review or incident inquiries.

---

## 4. Uploading & Analyzing Recorded Intersection Footage

Operators and Admins can run offline analysis on recorded intersection clips using the exact same YOLO detector, tracker, and violation logic as the live worker.

### 4.1 Supported Formats & Guardrails

| Constraint | Default Limit | Behaviour When Exceeded |
| --- | --- | --- |
| **Allowed extensions** | `.mp4`, `.avi`, `.mov`, `.mkv`, `.webm` | Rejected with HTTP `400` |
| **Video integrity probe** | Must be readable by OpenCV | Renamed/corrupt non-video files deleted and rejected (`400`) |
| **Maximum file size** | `200 MB` (`uploads.max_mb`) | Rejected with HTTP `413` |
| **Maximum frame count / duration** | `900` frames / `60 s` (`uploads.max_frames`, `max_duration_seconds`) | Rejected with HTTP `400` |
| **Upload rate limit** | `10` uploads per hour per IP | Rejected with HTTP `429` |
| **Background queue capacity** | `4` queued jobs (`uploads.max_queue_size`, `1` worker) | Rejected with HTTP `503` — retry once active job finishes |

### 4.2 Submitting a Clip & Monitoring Job Status

1. Select **Analyse video** in the top navigation bar (`/upload`).
2. Click the dropzone (**Choose a video or drop it here**) or drag-and-drop a supported video file onto it. Confirm the filename and size readout appear.
3. Click **Start analysis**. The page submits the file with your CSRF token (`POST /upload`) and receives HTTP `202 Accepted` with a `job_id`.
4. Monitor progress:
   * The UI progress bar and status label poll `GET /api/jobs/<job_id>` every second through `queued` -> `running` -> `done` (or `error`).
   * The raw uploaded input file is deleted automatically after processing completes.

```bash
# Optional CLI check for an active job
curl -s -b "$COOKIE_JAR" "$BASE_URL/api/jobs/$JOB_ID"
```

### 4.3 Reviewing Detected Violations & Downloading Output

1. When the job status reaches `complete`, the **Analysis complete** panel displays:
   * **Frames** (total frames in clip)
   * **Processed** (frames analyzed at `uploads.detection_interval`, default every 2nd frame)
   * **Vehicle detections** (cumulative detections)
   * **Violations** (detected red-light / footpath violations)
2. Click **Open annotated video** to view or download the rendered MP4 (`/output/annotated_<id>_<name>.mp4`).
3. **Output retention:** Annotated videos are subject to automatic cleanup based on `output_retention_hours` (default `24 h`), `max_output_files` (`50`), and `max_output_mb` (`500 MB`). Download and archive any evidentiary clips promptly to your organisation's records system.

---

## 5. Shift Handover Checklist & Escalation Matrix

### 5.1 Shift Handover Checklist

Complete every item jointly between the outgoing and incoming operators at shift change:

- [ ] **Health & Readiness Probes:** Confirm `GET /healthz` returns `{"status": "ok"}` (HTTP `200`) and `GET /readyz` returns `{"status": "ready", "detector": true, "worker": true, "database": true}` (HTTP `200`).
- [ ] **Live Feed & Telemetry:** Confirm status indicator is green (`live`), FPS is nominal, **Updated** timestamp is advancing, and **Pause live updates** is **off**.
- [ ] **Active Overrides & Signals:** Verify no unintended manual override is active (**Emergency** = `none`) and all four approaches (`north`, `east`, `south`, `west`) are cycling normally through `GREEN -> YELLOW -> ALL_RED`.
- [ ] **Violations & Incidents:** Review the **Recent violations** table for unusual spikes (which may indicate camera shift or miscalibrated lane polygons) and brief incoming staff on any open incidents.
- [ ] **Upload Queue & Storage:** Confirm no stuck offline video jobs and verify recent annotated outputs requiring retention have been archived.
- [ ] **Audit & Account Hygiene:** Admins review recent **Audit trail** entries for failed logins (`login_failed`) or unexpected overrides. Outgoing operator clicks **Sign out**; incoming operator signs in with their own credentials.

```bash
# Quick shift-start health verification
curl -fsS "$BASE_URL/healthz"
curl -fsS "$BASE_URL/readyz"
```

### 5.2 Escalation Matrix (Template)

Populate the contact placeholders with your local traffic management centre (TMC) roster prior to deployment:

| Severity | Condition / Symptoms | Immediate Operator Action | Escalation Role | Contact / Channel | Target Response |
| --- | --- | --- | --- | --- | --- |
| **P1 — Critical** | `/readyz` returns `503`, worker stopped, live feed blank, or signal stuck on a single phase | Verify physical intersection fallback; attempt single refresh; notify field traffic unit if intersection control is affected | On-Call Traffic Systems Engineer | `<ONCALL_PHONE / PAGER_CHANNEL>` | Immediate (< 5 min) |
| **P2 — High** | Sustained `connection lost`, detector `unavailable`, or repeated HTTP `503` on `/stream` | Check network link and browser session; capture timestamp and error text; switch to backup workstation | Control Room Shift Supervisor | `<SUPERVISOR_RADIO / PHONE>` | < 15 min |
| **P3 — Medium** | Upload job failures (`error`), `429` rate-limit lockouts, or miscalibrated lane counts / false violations | Document job ID / clip name / affected lane; pause offline uploads if queue is full | TMC Operations Support | `<OPS_TICKET_QUEUE / EMAIL>` | < 4 hours |
| **P4 — Low** | User account creation, role changes, password lockout resets, or retention purge requests | Submit standard access/change request with operator ID and supervisor approval | System Administrator | `<ADMIN_HELPDESK_CHANNEL>` | Next business day |

---

## 6. Keyboard Navigation & Accessibility Shortcuts

The console is built with semantic HTML, keyboard-accessible controls, visible focus rings (`.btn:focus-visible`), and ARIA live announcements so operators can work efficiently with keyboard-only navigation or assistive technologies.

### 6.1 Keyboard Navigation Map

| Key / Shortcut | Action |
| --- | --- |
| `Tab` (first press on any page) | Reveals and focuses the **Skip to main content** link (`#main-content`), bypassing the top navigation bar. |
| `Enter` on **Skip to main content** | Moves keyboard focus directly to `<main id="main-content">` (`tabindex="-1"`). |
| `Tab` / `Shift + Tab` | Moves forward / backward through navigation links (**Live**, **Analyse video**, **Audit**), **Sign out**, **Pause live updates**, per-lane **Priority 30s** buttons, **Clear priority**, and **Account** password inputs. |
| `Enter` or `Space` | Activates the focused button (e.g., **Pause live updates**, **Priority 30s**, **Clear priority**, **Start analysis**, **Update password**, **Sign out**). |
| `Enter` on file dropzone label (`#dropzone`) | Opens the native OS file picker to choose a recorded video clip on `/upload`. |
| Browser zoom (`Ctrl`/`Cmd` + `+` / `-` / `0`) | Reflows responsive dashboard panels without horizontal clipping. |

### 6.2 Screen Reader & Assistive Technology Support

* **Polite & Assertive Live Regions:**
  * `#live-region-polite` (`role="status"`, `aria-live="polite"`) announces non-urgent transitions such as telemetry restoration, emergency priority cleared, and video upload/analysis milestones.
  * `#live-region-assertive` (`role="alert"`, `aria-live="assertive"`) immediately announces urgent events: emergency priority activation (including lane name), worker stop, API connection loss, override failures, and upload/login errors.
* **Unique Accessible Button Labels:** Each lane override button carries an explicit `aria-label` (e.g., `Priority 30s for north lane`) so screen-reader users can distinguish approaches without relying on visual card layout.
* **Semantic Meters & Progress Bars:**
  * Lane density bars expose `role="meter"` with `aria-label`, `aria-valuemin`, `aria-valuemax`, `aria-valuenow`, and human-readable `aria-valuetext` (e.g., `5 vehicles, LIGHT`).
  * Video analysis progress exposes `role="progressbar"` with live `aria-valuenow` and `aria-valuetext` percentage updates.
* **Accessible Data Tables:** Both **Recent violations** and **Audit trail** tables include screen-reader captions (`.sr-only`) and `<th scope="col">` headers.

### 6.3 Motion Comfort & Pausing Live Motion

* **Pause live updates:** Clicking or pressing `Space`/`Enter` on **Pause live updates** toggles `aria-pressed="true"`, halts all API polling timers, switches the live status badge to `PAUSED`, and replaces the continuous MJPEG `/stream` with a single static `/snapshot.jpg` frame. Activate again to resume live streaming.
* **Reduced motion preference:** When the operating system or browser has **Reduce motion** enabled (`@media (prefers-reduced-motion: reduce)`), pulsing status-dot animations and CSS transitions on density bars, buttons, and progress bars are disabled automatically.
