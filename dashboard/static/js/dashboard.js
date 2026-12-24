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
    degradedBanner: document.getElementById("degraded-banner"),
    degradedText: document.getElementById("degraded-text"),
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
      const detector = stats.detector || {};
      const detectorAvailable = detector.available !== false;
      let nextConnectionState;
      let dotClass;
      let badgeClass;
      let badgeText;
      if (!worker.running) {
        nextConnectionState = "worker stopped";
        dotClass = "dot down";
        badgeClass = "badge";
        badgeText = "OFFLINE";
      } else if (!detectorAvailable) {
        nextConnectionState = "degraded (no detector)";
        dotClass = "dot degraded";
        badgeClass = "badge badge-degraded";
        badgeText = "DEGRADED";
      } else {
        nextConnectionState = "live";
        dotClass = "dot live";
        badgeClass = "badge badge-live";
        badgeText = "LIVE";
      }
      if (!isPaused) {
        if (el.statusDot) el.statusDot.className = dotClass;
        if (el.statusText) el.statusText.textContent = nextConnectionState;
        if (el.liveBadge) {
          el.liveBadge.className = badgeClass;
          el.liveBadge.textContent = badgeText;
        }
      }
      if (el.degradedBanner) {
        el.degradedBanner.classList.toggle("hidden", detectorAvailable);
      }
      if (el.degradedText) {
        const baseMsg = "Vehicle counting and violation logging are inactive because the object detector is unavailable.";
        el.degradedText.textContent = detector.error ? (baseMsg + " (" + detector.error + ")") : baseMsg;
      }
      if (nextConnectionState !== prevConnectionState) {
        if (nextConnectionState === "worker stopped") {
          T.announce("Live telemetry stopped: worker stopped.", "assertive");
        } else if (nextConnectionState === "degraded (no detector)") {
          T.announce(
            "Detector unavailable: running in degraded mode. Vehicle counting and violation logging are inactive.",
            "assertive"
          );
        } else if (prevConnectionState === "degraded (no detector)") {
          T.announce("Detector restored. Live vehicle detection resumed.", "polite");
        } else if (prevConnectionState !== null) {
          T.announce("Live traffic telemetry restored.", "polite");
        }
        prevConnectionState = nextConnectionState;
      }
      if (el.detector) el.detector.textContent = detector.name || "unavailable";
      if (el.source) el.source.textContent = worker.source || "—";
      if (el.updated) el.updated.textContent = T.time(stats.updated_at);
      if (el.fps) el.fps.textContent = !detectorAvailable ? "N/A" : (stats.fps != null ? stats.fps : "0");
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
        if (el.liveBadge) {
          el.liveBadge.className = "badge";
          el.liveBadge.textContent = "OFFLINE";
        }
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
        if (typeof clearTimeout === "function") clearTimeout(timerId);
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
