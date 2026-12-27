/* Live dashboard: polls the JSON API and updates the DOM. */
(function () {
  const T = window.Traffic;
  const role = document.body.dataset.role || "";
  const canOperate = role === "operator" || role === "admin";
  const signalGrid = document.getElementById("signal-grid");
  const lanes = signalGrid ? JSON.parse(signalGrid.dataset.lanes || "[]") : [];

  const el = {
    statusDot: document.getElementById("status-dot"),
    statusText: document.getElementById("status-text"),
    detector: document.getElementById("detector-name"),
    source: document.getElementById("worker-source"),
    updated: document.getElementById("updated-at"),
    fps: document.getElementById("kpi-fps"),
    current: document.getElementById("kpi-current"),
    unique: document.getElementById("kpi-unique"),
    violations: document.getElementById("kpi-violations"),
    signals: document.getElementById("kpi-signals"),
    phase: document.getElementById("phase-label"),
    green: document.getElementById("green-lane"),
    emergency: document.getElementById("emergency-label"),
    dbEvents: document.getElementById("db-events"),
    videoVehicles: document.getElementById("video-vehicles"),
    videoPhase: document.getElementById("video-phase"),
    density: document.getElementById("density-bars"),
    violationsBody: document.getElementById("violations-body"),
    violationCount: document.getElementById("violation-count"),
    violationTypeFilter: document.getElementById("violation-type-filter"),
    violationLaneFilter: document.getElementById("violation-lane-filter"),
    violationClearFilters: document.getElementById("violation-clear-filters"),
    violationsRange: document.getElementById("violations-range"),
    violationsPrev: document.getElementById("violations-prev"),
    violationsNext: document.getElementById("violations-next"),
    evidenceBackdrop: document.getElementById("evidence-drawer-backdrop"),
    evidenceDrawer: document.getElementById("evidence-drawer"),
    evidenceClose: document.getElementById("evidence-drawer-close"),
    evidenceImage: document.getElementById("evidence-image"),
    evidenceUnavailable: document.getElementById("evidence-unavailable"),
    evidenceTime: document.getElementById("evidence-time"),
    evidenceLane: document.getElementById("evidence-lane"),
    evidenceType: document.getElementById("evidence-type"),
    evidenceVehicle: document.getElementById("evidence-vehicle"),
    evidenceConfidence: document.getElementById("evidence-confidence"),
    evidencePrev: document.getElementById("evidence-prev"),
    evidenceNext: document.getElementById("evidence-next"),
    banner: document.getElementById("emergency-banner"),
    bannerText: document.getElementById("emergency-text"),
    auditBody: document.getElementById("audit-body"),
    toggleLive: document.getElementById("toggle-live-updates"),
    liveBadge: document.getElementById("live-badge"),
    liveFeed: document.getElementById("live-feed"),
  };

  let isPaused = false;

  const cards = {};
  const densityRows = {};
  let lastViolationsKey = null;
  let lastAuditKey = null;
  let prevConnectionState = null;
  let prevEmergency = null;
  let prevEmergencyLane = null;

  function rowsKey(items) {
    if (!items || !items.length) return "0";
    return items.length + ":" + items.map(function (item) {
      return item && item.id != null ? item.id : (item && item.ts ? item.ts : "");
    }).join(",");
  }

  function buildSignals() {
    if (!signalGrid) return;
    const overrideLabel = "Priority 30s";
    signalGrid.innerHTML = "";
    lanes.forEach(function (lane) {
      const card = document.createElement("div");
      card.className = "signal-card RED";
      card.innerHTML =
        '<div class="signal-top"><span class="signal-lane">' + T.esc(lane) + '</span>' +
        '<span class="signal-state RED">RED</span></div>' +
        '<div class="signal-timer">--</div>' +
        '<div class="signal-meta"><span class="demand">0 waiting</span><span class="phase">--</span></div>' +
        (canOperate ? '<button class="btn btn-small btn-ghost override" type="button" data-lane="' + T.esc(lane) + '" aria-label="' + overrideLabel + ' for ' + T.esc(lane) + ' lane">' + overrideLabel + '</button>' : "");
      signalGrid.appendChild(card);
      cards[lane] = {
        card: card,
        state: card.querySelector(".signal-state"),
        timer: card.querySelector(".signal-timer"),
        demand: card.querySelector(".demand"),
        phase: card.querySelector(".phase"),
      };
    });
    if (canOperate) {
      signalGrid.querySelectorAll(".override").forEach(function (button) {
        button.addEventListener("click", function () {
          override(button.dataset.lane);
        });
      });
    }
  }

  function buildDensity() {
    if (!el.density) return;
    el.density.innerHTML = "";
    lanes.forEach(function (lane) {
      const row = document.createElement("div");
      row.className = "density-row";
      row.innerHTML =
        '<span>' + T.esc(lane) + '</span>' +
        '<div class="density-track" role="meter" aria-label="' + T.esc(lane) + ' lane density" aria-valuemin="0" aria-valuemax="20" aria-valuenow="0" aria-valuetext="0 vehicles, CLEAR">' +
          '<div class="density-fill CLEAR" style="width:0%"></div>' +
        '</div>' +
        '<span class="density-value">0 · CLEAR</span>';
      el.density.appendChild(row);
      densityRows[lane] = {
        row: row,
        track: row.querySelector(".density-track"),
        fill: row.querySelector(".density-fill"),
        value: row.querySelector(".density-value"),
      };
    });
  }

  function updateSignals(signals) {
    if (!signals || !signals.signals) return;
    Object.keys(signals.signals).forEach(function (lane) {
      const info = signals.signals[lane];
      const c = cards[lane];
      if (!c) return;
      c.card.className = "signal-card " + info.state;
      c.state.className = "signal-state " + info.state;
      c.state.textContent = info.state;
      c.timer.textContent = info.remaining != null ? Math.ceil(info.remaining) + "s" : "--";
      c.demand.textContent = (info.demand || 0) + " waiting";
      c.phase.textContent = lane === signals.green_lane ? signals.phase : "queued";
    });
    if (el.phase) el.phase.textContent = signals.phase || "—";
    if (el.green) el.green.textContent = signals.green_lane || "—";
    if (el.emergency) el.emergency.textContent = signals.emergency ? "active" : "none";
    if (el.banner) el.banner.classList.toggle("hidden", !signals.emergency);
    if (el.bannerText) el.bannerText.textContent = signals.emergency_lane ? ("Lane " + signals.emergency_lane + " has priority.") : "";
    const isEmergency = Boolean(signals.emergency);
    const emergencyLane = signals.emergency_lane || (isEmergency ? signals.green_lane : null) || null;
    if (isEmergency !== prevEmergency || (isEmergency && emergencyLane !== prevEmergencyLane)) {
      if (isEmergency) {
        T.announce(
          emergencyLane
            ? ("Emergency priority active. Lane " + emergencyLane + " has priority.")
            : "Emergency priority active.",
          "assertive"
        );
      } else if (prevEmergency === true) {
        T.announce("Emergency priority cleared.", "polite");
      }
      prevEmergency = isEmergency;
      prevEmergencyLane = emergencyLane;
    }
  }

  function updateDensity(counts, levels) {
    if (!el.density) return;
    const countValues = Object.values(counts || {}).map(function (v) {
      return Number(v) || 0;
    });
    const max = Math.max(20, ...countValues);
    lanes.forEach(function (lane) {
      const d = densityRows[lane];
      if (!d) return;
      const count = (counts && counts[lane]) || 0;
      const level = (levels && levels[lane] && levels[lane].level) || "CLEAR";
      const fillClass = "density-fill " + level;
      const label = count + " · " + level;
      const valueText = count + (count === 1 ? " vehicle, " : " vehicles, ") + level;
      if (d.fill.className !== fillClass) d.fill.className = fillClass;
      T.setMeterValue(d.track, d.fill, count, max, valueText);
      if (d.value.textContent !== label) d.value.textContent = label;
    });
  }

  const violationsState = {
    type: "",
    lane: "",
    limit: 25,
    offset: 0,
    total: 0,
    items: [],
    selectedId: null,
    triggerButton: null,
    drawerOpen: false,
  };

  function formatViolationType(raw) {
    if (!raw) return "—";
    const key = String(raw).toUpperCase();
    if (key === "RED_LIGHT") return "Red light";
    if (key === "FOOTPATH") return "Footpath";
    if (key === "HELMET") return "No helmet";
    const text = key.replace(/_/g, " ").toLowerCase();
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function formatLabel(raw) {
    if (raw == null || raw === "") return "—";
    const text = String(raw).trim();
    if (!text) return "—";
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function formatConfidence(value) {
    if (value == null || value === "") return "—";
    const num = Number(value);
    if (!Number.isFinite(num)) return "—";
    return Math.round(num * 100) + "%";
  }

  function formatDateTime(iso, options) {
    if (typeof T.dateTime === "function") {
      return T.dateTime(iso, options);
    }
    return T.time(iso);
  }

  function buildViolationsUrl() {
    let url = "/api/violations?compact=1";
    if (violationsState.type) {
      url += "&type=" + encodeURIComponent(violationsState.type);
    }
    if (violationsState.lane) {
      url += "&lane=" + encodeURIComponent(violationsState.lane);
    }
    if (violationsState.limit !== 25) {
      url += "&limit=" + encodeURIComponent(String(violationsState.limit));
    }
    if (violationsState.offset > 0) {
      url += "&offset=" + encodeURIComponent(String(violationsState.offset));
    }
    return url;
  }

  function showUnavailableSnapshot() {
    if (el.evidenceImage) {
      el.evidenceImage.hidden = true;
      el.evidenceImage.removeAttribute("src");
    }
    if (el.evidenceUnavailable) {
      el.evidenceUnavailable.hidden = false;
    }
  }

  function updateEvidenceDrawerContent(violation) {
    if (!violation) return;
    const typeLabel = formatViolationType(violation.type);
    const laneLabel = formatLabel(violation.lane_id);
    const vehicleLabel = formatLabel(violation.vehicle_class);
    const confidenceLabel = formatConfidence(violation.confidence);
    const timeLabel = formatDateTime(violation.ts, { includeYear: true });

    if (el.evidenceTime) el.evidenceTime.textContent = timeLabel;
    if (el.evidenceLane) el.evidenceLane.textContent = laneLabel;
    if (el.evidenceType) {
      el.evidenceType.textContent = typeLabel;
      el.evidenceType.className = violation.type ? "type-" + String(violation.type) : "";
    }
    if (el.evidenceVehicle) el.evidenceVehicle.textContent = vehicleLabel;
    if (el.evidenceConfidence) el.evidenceConfidence.textContent = confidenceLabel;

    if (violation.snapshot_url) {
      if (el.evidenceUnavailable) el.evidenceUnavailable.hidden = true;
      if (el.evidenceImage) {
        el.evidenceImage.hidden = false;
        el.evidenceImage.alt = typeLabel + " violation on " + laneLabel + " lane (" + vehicleLabel + ")";
        if (el.evidenceImage.getAttribute("src") !== violation.snapshot_url) {
          el.evidenceImage.setAttribute("src", violation.snapshot_url);
        }
      }
    } else {
      showUnavailableSnapshot();
    }

    const idx = violationsState.items.findIndex(function (item) {
      return String(item.id) === String(violation.id);
    });
    if (el.evidencePrev) el.evidencePrev.disabled = idx <= 0;
    if (el.evidenceNext) el.evidenceNext.disabled = idx < 0 || idx >= violationsState.items.length - 1;
  }

  function syncActiveRowHighlight() {
    if (!el.violationsBody || typeof el.violationsBody.querySelectorAll !== "function") return;
    el.violationsBody.querySelectorAll("tr[data-violation-id]").forEach(function (row) {
      const isSelected = violationsState.drawerOpen && String(row.dataset.violationId) === String(violationsState.selectedId);
      if (row.classList && typeof row.classList.toggle === "function") {
        row.classList.toggle("is-active", isSelected);
      }
      const btn = typeof row.querySelector === "function" ? row.querySelector(".evidence-btn") : null;
      if (btn && btn.classList && typeof btn.classList.toggle === "function" && !btn.classList.contains("evidence-btn-unavailable")) {
        btn.classList.toggle("btn-primary", isSelected);
      }
    });
  }

  function openEvidenceDrawer(violation, triggerBtn) {
    if (!violation || !el.evidenceDrawer) return;
    violationsState.drawerOpen = true;
    violationsState.selectedId = violation.id;
    if (triggerBtn) {
      violationsState.triggerButton = triggerBtn;
    }
    updateEvidenceDrawerContent(violation);
    if (el.evidenceBackdrop) el.evidenceBackdrop.hidden = false;
    el.evidenceDrawer.hidden = false;
    syncActiveRowHighlight();
    if (el.evidenceClose && typeof el.evidenceClose.focus === "function") {
      el.evidenceClose.focus();
    }
  }

  function closeEvidenceDrawer() {
    if (!violationsState.drawerOpen) return;
    const prevSelectedId = violationsState.selectedId;
    const fallbackTrigger = violationsState.triggerButton;
    violationsState.drawerOpen = false;
    violationsState.selectedId = null;
    violationsState.triggerButton = null;
    if (el.evidenceDrawer) el.evidenceDrawer.hidden = true;
    if (el.evidenceBackdrop) el.evidenceBackdrop.hidden = true;
    syncActiveRowHighlight();

    let focusTarget = null;
    if (prevSelectedId != null && el.violationsBody && typeof el.violationsBody.querySelector === "function") {
      focusTarget = el.violationsBody.querySelector('.evidence-btn[data-violation-id="' + String(prevSelectedId) + '"]');
    }
    if (!focusTarget) {
      focusTarget = fallbackTrigger;
    }
    if (focusTarget && typeof focusTarget.focus === "function") {
      focusTarget.focus();
    }
  }

  function stepEvidenceDrawer(delta) {
    if (!violationsState.drawerOpen || !violationsState.items.length) return;
    const idx = violationsState.items.findIndex(function (item) {
      return String(item.id) === String(violationsState.selectedId);
    });
    const nextIdx = idx + delta;
    if (nextIdx < 0 || nextIdx >= violationsState.items.length) return;
    const nextItem = violationsState.items[nextIdx];
    violationsState.selectedId = nextItem.id;
    updateEvidenceDrawerContent(nextItem);
    syncActiveRowHighlight();
  }

  function renderViolations(payload) {
    if (!el.violationsBody) return;
    const isArray = Array.isArray(payload);
    const list = isArray ? payload : ((payload && payload.recent) || []);
    const total = isArray
      ? list.length
      : (payload && payload.total != null ? Number(payload.total) : list.length);
    const offset = isArray
      ? violationsState.offset
      : (payload && payload.offset != null ? Number(payload.offset) : violationsState.offset);
    const limit = isArray
      ? violationsState.limit
      : (payload && payload.limit != null ? Number(payload.limit) : violationsState.limit);

    violationsState.items = list;
    violationsState.total = total;
    violationsState.offset = offset;
    violationsState.limit = limit;

    if (el.violationCount) {
      el.violationCount.textContent = total + " matching";
    }
    if (el.violationsRange) {
      if (!list.length || total <= 0) {
        el.violationsRange.textContent = "Showing 0 of " + total;
      } else {
        const start = offset + 1;
        const end = Math.min(offset + list.length, total);
        el.violationsRange.textContent = "Showing " + start + "–" + end + " of " + total;
      }
    }
    if (el.violationsPrev) el.violationsPrev.disabled = offset <= 0;
    if (el.violationsNext) el.violationsNext.disabled = offset + list.length >= total;

    const key = rowsKey(list) + "|" + total + "|" + offset + "|" +
      (violationsState.drawerOpen ? String(violationsState.selectedId) : "") + "|" +
      violationsState.type + "|" + violationsState.lane + "|" +
      list.map(function (item) { return item && item.snapshot_url ? "1" : "0"; }).join("");
    if (key === lastViolationsKey) return;
    lastViolationsKey = key;

    if (!list.length) {
      const emptyMsg = (violationsState.type || violationsState.lane)
        ? "No violations match the current filters."
        : "No violations recorded yet.";
      el.violationsBody.innerHTML = '<tr><td colspan="6" class="muted">' + T.esc(emptyMsg) + '</td></tr>';
      return;
    }

    el.violationsBody.innerHTML = list.map(function (v) {
      const id = v.id != null ? String(v.id) : "";
      const isSelected = violationsState.drawerOpen && id !== "" && String(violationsState.selectedId) === id;
      const typeLabel = formatViolationType(v.type);
      const laneLabel = formatLabel(v.lane_id);
      const vehicleLabel = formatLabel(v.vehicle_class);
      const confidenceLabel = formatConfidence(v.confidence);
      const timeLabel = formatDateTime(v.ts);
      const hasSnapshot = Boolean(v.snapshot_url);
      const btnClass = hasSnapshot
        ? ("btn btn-small evidence-btn" + (isSelected ? " btn-primary" : ""))
        : "btn btn-small btn-ghost evidence-btn evidence-btn-unavailable";
      const btnText = hasSnapshot ? "View photo" : "Unavailable";
      const ariaLabel = hasSnapshot
        ? ("View photo evidence for " + typeLabel + " violation on " + laneLabel + " lane")
        : ("Snapshot unavailable for " + typeLabel + " violation on " + laneLabel + " lane");
      return '<tr class="violation-row' + (isSelected ? " is-active" : "") + '" data-violation-id="' + T.esc(id) + '">' +
        '<td class="col-time">' + T.esc(timeLabel) + '</td>' +
        '<td>' + T.esc(laneLabel) + '</td>' +
        '<td class="type-' + T.esc(v.type) + '">' + T.esc(typeLabel) + '</td>' +
        '<td>' + T.esc(vehicleLabel) + '</td>' +
        '<td class="col-num">' + T.esc(confidenceLabel) + '</td>' +
        '<td class="col-action"><button class="' + btnClass + '" type="button" data-violation-id="' + T.esc(id) + '" aria-label="' + T.esc(ariaLabel) + '">' + btnText + '</button></td>' +
        '</tr>';
    }).join("");

    if (violationsState.drawerOpen) {
      const current = list.find(function (item) {
        return String(item.id) === String(violationsState.selectedId);
      });
      if (current) {
        updateEvidenceDrawerContent(current);
      }
    }
  }

  async function override(lane) {
    try {
      await T.fetchJSON("/api/override", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lane: lane, duration: 30, reason: "dashboard priority button" }),
      });
      await statsPoller.trigger();
    } catch (err) {
      const message = "Override failed: " + err.message;
      if (el.statusText) el.statusText.textContent = message;
      T.announce(message, "assertive", { force: true });
    }
  }

  async function clearEmergency() {
    try {
      await T.fetchJSON("/api/override/clear", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      await statsPoller.trigger();
    } catch (err) {
      const message = "Clear failed: " + err.message;
      if (el.statusText) el.statusText.textContent = message;
      T.announce(message, "assertive", { force: true });
    }
  }

  async function refresh() {
    try {
      const stats = await T.fetchJSON("/api/stats?compact=1");
      const worker = stats.worker || {};
      const nextConnectionState = worker.running ? "live" : "worker stopped";
      if (!isPaused) {
        if (el.statusDot) {
          el.statusDot.className = "dot " + (worker.running ? "live" : "down");
        }
        if (el.statusText) el.statusText.textContent = nextConnectionState;
      }
      if (nextConnectionState !== prevConnectionState) {
        if (nextConnectionState === "worker stopped") {
          T.announce("Live telemetry stopped: worker stopped.", "assertive");
        } else if (prevConnectionState !== null) {
          T.announce("Live traffic telemetry restored.", "polite");
        }
        prevConnectionState = nextConnectionState;
      }
      if (el.detector) el.detector.textContent = (stats.detector && stats.detector.name) || "unavailable";
      if (el.source) el.source.textContent = worker.source || "—";
      if (el.updated) el.updated.textContent = T.time(stats.updated_at);
      if (el.fps) el.fps.textContent = stats.fps != null ? stats.fps : "0";
      if (el.current) el.current.textContent = stats.vehicles_current_frame || 0;
      if (el.unique) el.unique.textContent = stats.vehicles_total || 0;
      if (el.violations) el.violations.textContent = (stats.db && stats.db.violations) || 0;
      if (el.signals) el.signals.textContent = stats.signal_changes || 0;
      if (el.videoVehicles) el.videoVehicles.textContent = (stats.vehicles_current_frame || 0) + " vehicles";
      if (el.videoPhase) el.videoPhase.textContent = (stats.green_lane ? stats.green_lane.toUpperCase() + " green" : "—");
      if (el.dbEvents) el.dbEvents.textContent = (stats.db && stats.db.violations) || 0;
      updateSignals({ signals: stats.signal, green_lane: stats.green_lane, phase: stats.phase, emergency: stats.emergency });
      updateDensity(stats.lane_counts, stats.density_levels);
    } catch (err) {
      if (!isPaused) {
        if (el.statusDot) el.statusDot.className = "dot down";
        if (el.statusText) el.statusText.textContent = "connection lost";
      }
      if (prevConnectionState !== "connection lost") {
        prevConnectionState = "connection lost";
        T.announce("Connection to live traffic API lost.", "assertive");
      }
    }
  }

  async function refreshViolations() {
    try {
      const data = await T.fetchJSON(buildViolationsUrl());
      renderViolations(data);
    } catch (err) { /* handled by refresh */ }
  }

  async function refreshAudit() {
    if (!el.auditBody) return;
    try {
      const data = await T.fetchJSON("/api/audit?limit=30");
      const rows = (data.recent || []).slice(0, 30);
      const key = rowsKey(rows);
      if (key === lastAuditKey) return;
      lastAuditKey = key;
      el.auditBody.innerHTML = rows.length ? rows.map(function (a) {
        return '<tr><td>' + T.esc(T.time(a.ts)) + '</td><td>' + T.esc(a.username || "—") + '</td>' +
          '<td>' + T.esc(a.action) + '</td><td>' + T.esc(a.detail || "") + '</td><td>' + T.esc(a.ip || "") + '</td></tr>';
      }).join("") : '<tr><td colspan="5" class="muted">No audit entries.</td></tr>';
    } catch (err) { /* admin only */ }
  }

  function createPoller(fn, intervalMs) {
    let timerId = null;
    let inFlight = false;
    let rerun = false;

    function clearTimer() {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }

    function schedule() {
      clearTimer();
      if (document.hidden || isPaused) return;
      timerId = setTimeout(tick, intervalMs);
    }

    async function tick(force) {
      if (document.hidden || (isPaused && !force)) return;
      if (inFlight) {
        rerun = true;
        return;
      }
      clearTimer();
      inFlight = true;
      try {
        await fn();
      } finally {
        inFlight = false;
        if (rerun && !document.hidden && !isPaused) {
          rerun = false;
          tick();
        } else {
          rerun = false;
          schedule();
        }
      }
    }

    return {
      start: function () {
        if (!document.hidden && !isPaused) tick();
      },
      pause: function () {
        rerun = false;
        clearTimer();
      },
      resume: function () {
        if (!document.hidden && !isPaused) tick();
      },
      trigger: function () {
        return tick(true);
      },
    };
  }

  buildSignals();
  buildDensity();
  const clear1 = document.getElementById("clear-emergency");
  const clear2 = document.getElementById("clear-emergency-2");
  if (clear1) clear1.addEventListener("click", clearEmergency);
  if (clear2) clear2.addEventListener("click", clearEmergency);

  const statsPoller = createPoller(refresh, 1000);
  const violationsPoller = createPoller(refreshViolations, 3000);
  const pollers = [statsPoller, violationsPoller];
  if (el.auditBody) {
    pollers.push(createPoller(refreshAudit, 5000));
  }

  function setPaused(paused) {
    isPaused = Boolean(paused);
    if (el.toggleLive) {
      el.toggleLive.setAttribute("aria-pressed", isPaused ? "true" : "false");
    }
    if (isPaused) {
      pollers.forEach(function (p) { p.pause(); });
      if (el.statusDot) el.statusDot.className = "dot paused";
      if (el.statusText) el.statusText.textContent = "paused";
      if (el.liveBadge) {
        el.liveBadge.textContent = "PAUSED";
        el.liveBadge.className = "badge badge-paused";
      }
      if (el.liveFeed) {
        const snapshotUrl = el.liveFeed.dataset.snapshotUrl || "/snapshot.jpg";
        el.liveFeed.alt = "Live traffic feed (paused)";
        el.liveFeed.src = snapshotUrl + "?t=" + Date.now();
      }
    } else {
      if (el.liveBadge) {
        el.liveBadge.textContent = "LIVE";
        el.liveBadge.className = "badge badge-live";
      }
      if (el.liveFeed) {
        const streamUrl = el.liveFeed.dataset.streamUrl || "/stream";
        el.liveFeed.alt = "Live traffic feed";
        el.liveFeed.src = streamUrl;
      }
      pollers.forEach(function (p) { p.resume(); });
    }
  }

  if (el.liveFeed) {
    el.liveFeed.addEventListener("error", function () {
      if (isPaused) {
        el.liveFeed.removeAttribute("src");
        el.liveFeed.alt = "Live traffic feed paused (no snapshot available)";
      }
    });
  }

  if (el.toggleLive) {
    el.toggleLive.addEventListener("click", function () {
      setPaused(!isPaused);
    });
  }

  if (el.violationTypeFilter) {
    el.violationTypeFilter.addEventListener("change", function () {
      violationsState.type = el.violationTypeFilter.value || "";
      violationsState.offset = 0;
      lastViolationsKey = null;
      violationsPoller.trigger();
    });
  }
  if (el.violationLaneFilter) {
    el.violationLaneFilter.addEventListener("change", function () {
      violationsState.lane = el.violationLaneFilter.value || "";
      violationsState.offset = 0;
      lastViolationsKey = null;
      violationsPoller.trigger();
    });
  }
  if (el.violationClearFilters) {
    el.violationClearFilters.addEventListener("click", function () {
      violationsState.type = "";
      violationsState.lane = "";
      violationsState.offset = 0;
      if (el.violationTypeFilter) el.violationTypeFilter.value = "";
      if (el.violationLaneFilter) el.violationLaneFilter.value = "";
      lastViolationsKey = null;
      violationsPoller.trigger();
    });
  }
  if (el.violationsPrev) {
    el.violationsPrev.addEventListener("click", function () {
      if (violationsState.offset <= 0) return;
      violationsState.offset = Math.max(0, violationsState.offset - violationsState.limit);
      lastViolationsKey = null;
      violationsPoller.trigger();
    });
  }
  if (el.violationsNext) {
    el.violationsNext.addEventListener("click", function () {
      if (violationsState.offset + violationsState.items.length >= violationsState.total) return;
      violationsState.offset += violationsState.limit;
      lastViolationsKey = null;
      violationsPoller.trigger();
    });
  }
  if (el.violationsBody) {
    el.violationsBody.addEventListener("click", function (event) {
      const target = event && event.target;
      const btn = target && typeof target.closest === "function"
        ? target.closest(".evidence-btn")
        : (target && target.dataset && target.dataset.violationId != null ? target : null);
      if (!btn) return;
      const id = btn.dataset ? btn.dataset.violationId : null;
      if (!id) return;
      const item = violationsState.items.find(function (v) {
        return String(v.id) === String(id);
      });
      if (item) {
        openEvidenceDrawer(item, btn);
      }
    });
  }
  if (el.evidenceClose) {
    el.evidenceClose.addEventListener("click", closeEvidenceDrawer);
  }
  if (el.evidenceBackdrop) {
    el.evidenceBackdrop.addEventListener("click", closeEvidenceDrawer);
  }
  if (el.evidencePrev) {
    el.evidencePrev.addEventListener("click", function () { stepEvidenceDrawer(-1); });
  }
  if (el.evidenceNext) {
    el.evidenceNext.addEventListener("click", function () { stepEvidenceDrawer(1); });
  }
  if (el.evidenceImage) {
    el.evidenceImage.addEventListener("error", function () {
      if (violationsState.drawerOpen) {
        showUnavailableSnapshot();
      }
    });
  }
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", function (event) {
      if (event && event.key === "Escape" && violationsState.drawerOpen) {
        if (typeof event.preventDefault === "function") event.preventDefault();
        closeEvidenceDrawer();
      }
    });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      pollers.forEach(function (p) { p.pause(); });
    } else if (!isPaused) {
      pollers.forEach(function (p) { p.resume(); });
    }
  });

  pollers.forEach(function (p) { p.start(); });
})();
