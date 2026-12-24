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
    banner: document.getElementById("emergency-banner"),
    bannerText: document.getElementById("emergency-text"),
    overrideErrorBanner: document.getElementById("override-error-banner"),
    overrideErrorText: document.getElementById("override-error-text"),
    dismissOverrideError: document.getElementById("dismiss-override-error"),
    overrideBackdrop: document.getElementById("override-dialog-backdrop"),
    overrideDialog: document.getElementById("override-dialog"),
    overrideDialogLane: document.getElementById("override-dialog-lane"),
    overrideForm: document.getElementById("override-dialog-form"),
    overrideDuration: document.getElementById("override-duration"),
    overrideReason: document.getElementById("override-reason"),
    overrideCancel: document.getElementById("override-cancel"),
    overrideClose: document.getElementById("override-dialog-close"),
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
  let pendingOverrideLane = null;
  let lastOverrideTrigger = null;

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
          if (el.overrideBackdrop && el.overrideDialog && el.overrideForm) {
            openOverrideDialog(button.dataset.lane, button);
          } else {
            override(button.dataset.lane, 30, "");
          }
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
    if (el.bannerText) {
      if (signals.emergency && signals.emergency_lane) {
        const rem = signals.emergency_remaining != null
          ? " (" + Math.ceil(Number(signals.emergency_remaining)) + "s remaining)"
          : "";
        el.bannerText.textContent = "Lane " + signals.emergency_lane + " has priority" + rem + ".";
      } else {
        el.bannerText.textContent = "";
      }
    }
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

  function renderViolations(items) {
    if (!el.violationsBody) return;
    const list = items || [];
    const key = rowsKey(list);
    if (key === lastViolationsKey) return;
    lastViolationsKey = key;
    if (!list.length) {
      el.violationsBody.innerHTML = '<tr><td colspan="5" class="muted">No violations recorded yet.</td></tr>';
      if (el.violationCount) el.violationCount.textContent = "0";
      return;
    }
    if (el.violationCount) el.violationCount.textContent = String(list.length);
    el.violationsBody.innerHTML = list.map(function (v) {
      return '<tr>' +
        '<td>' + T.esc(T.time(v.ts)) + '</td>' +
        '<td>' + T.esc(v.lane_id || "—") + '</td>' +
        '<td class="type-' + T.esc(v.type) + '">' + T.esc(v.type) + '</td>' +
        '<td>' + T.esc(v.vehicle_class || "—") + '</td>' +
        '<td>' + (v.confidence != null ? Number(v.confidence).toFixed(2) : "—") + '</td>' +
        '</tr>';
    }).join("");
  }

  function showOverrideError(message) {
    if (el.overrideErrorText) el.overrideErrorText.textContent = message;
    if (el.overrideErrorBanner) el.overrideErrorBanner.classList.remove("hidden");
    T.announce(message, "assertive", { force: true });
  }

  function clearOverrideError() {
    if (el.overrideErrorBanner) el.overrideErrorBanner.classList.add("hidden");
    if (el.overrideErrorText) el.overrideErrorText.textContent = "";
  }

  function isOverrideDialogOpen() {
    return Boolean(el.overrideBackdrop && !el.overrideBackdrop.classList.contains("hidden"));
  }

  function openOverrideDialog(lane, triggerButton) {
    if (!el.overrideBackdrop || !el.overrideDialog) return;
    pendingOverrideLane = lane;
    lastOverrideTrigger = triggerButton || null;
    if (el.overrideDialogLane) el.overrideDialogLane.textContent = lane;
    if (el.overrideDuration) el.overrideDuration.value = "30";
    if (el.overrideReason) el.overrideReason.value = "";
    el.overrideBackdrop.classList.remove("hidden");
    if (el.overrideDuration && typeof el.overrideDuration.focus === "function") {
      el.overrideDuration.focus();
    } else if (typeof el.overrideDialog.focus === "function") {
      el.overrideDialog.focus();
    }
  }

  function closeOverrideDialog(restoreFocus) {
    if (!el.overrideBackdrop) return;
    el.overrideBackdrop.classList.add("hidden");
    pendingOverrideLane = null;
    const trigger = lastOverrideTrigger;
    lastOverrideTrigger = null;
    if (restoreFocus !== false && trigger && typeof trigger.focus === "function") {
      trigger.focus();
    }
  }

  async function override(lane, duration, reason) {
    const dur = Number(duration) || 30;
    const trimmedReason = typeof reason === "string" ? reason.trim() : "";
    const payload = { lane: lane, duration: dur };
    if (trimmedReason) {
      payload.reason = trimmedReason;
    }
    try {
      await T.fetchJSON("/api/override", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      clearOverrideError();
      await statsPoller.trigger();
    } catch (err) {
      showOverrideError("Override failed: " + err.message);
    }
  }

  async function clearEmergency() {
    try {
      await T.fetchJSON("/api/override/clear", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      clearOverrideError();
      await statsPoller.trigger();
    } catch (err) {
      showOverrideError("Clear failed: " + err.message);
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
      updateSignals({
        signals: stats.signal,
        green_lane: stats.green_lane,
        phase: stats.phase,
        emergency: stats.emergency,
        emergency_lane: stats.emergency_lane,
        emergency_remaining: stats.emergency_remaining,
      });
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
      const data = await T.fetchJSON("/api/violations?compact=1");
      renderViolations(data.recent || []);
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
        if (typeof clearTimeout === "function") {
          clearTimeout(timerId);
        }
        timerId = null;
      }
    }

    function schedule() {
      clearTimer();
      if (document.hidden || isPaused) return;
      if (typeof setTimeout === "function") {
        timerId = setTimeout(tick, intervalMs);
      }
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
  if (el.dismissOverrideError) {
    el.dismissOverrideError.addEventListener("click", clearOverrideError);
  }
  if (el.overrideCancel) {
    el.overrideCancel.addEventListener("click", function () {
      closeOverrideDialog(true);
    });
  }
  if (el.overrideClose) {
    el.overrideClose.addEventListener("click", function () {
      closeOverrideDialog(true);
    });
  }
  if (el.overrideBackdrop) {
    el.overrideBackdrop.addEventListener("click", function (event) {
      if (event.target === el.overrideBackdrop) {
        closeOverrideDialog(true);
      }
    });
  }
  if (el.overrideForm) {
    el.overrideForm.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!pendingOverrideLane) return;
      const lane = pendingOverrideLane;
      const duration = el.overrideDuration ? Number(el.overrideDuration.value) : 30;
      const reason = el.overrideReason ? el.overrideReason.value : "";
      closeOverrideDialog(true);
      override(lane, duration, reason);
    });
  }
  if (el.overrideBackdrop && typeof document.addEventListener === "function") {
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && isOverrideDialogOpen()) {
        event.preventDefault();
        closeOverrideDialog(true);
      }
    });
  }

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

  if (typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        pollers.forEach(function (p) { p.pause(); });
      } else if (!isPaused) {
        pollers.forEach(function (p) { p.resume(); });
      }
    });
  }

  pollers.forEach(function (p) { p.start(); });
})();
