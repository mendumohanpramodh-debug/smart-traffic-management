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
    filterStatus: document.getElementById("filter-status"),
    filterLane: document.getElementById("filter-lane"),
    filterType: document.getElementById("filter-type"),
    filterConfidence: document.getElementById("filter-confidence"),
    filterFrom: document.getElementById("filter-from"),
    filterTo: document.getElementById("filter-to"),
    filterReset: document.getElementById("filter-reset"),
    exportCsv: document.getElementById("export-csv"),
    exportJson: document.getElementById("export-json"),
    bulkBar: document.getElementById("bulk-review-bar"),
    bulkCount: document.getElementById("bulk-selected-count"),
    bulkNotes: document.getElementById("bulk-notes"),
    bulkConfirm: document.getElementById("bulk-confirm"),
    bulkFalsePositive: document.getElementById("bulk-false-positive"),
    selectAll: document.getElementById("violations-select-all"),
    pageInfo: document.getElementById("violations-page-info"),
    prevPage: document.getElementById("violations-prev"),
    nextPage: document.getElementById("violations-next"),
    reviewDrawer: document.getElementById("review-drawer"),
    reviewTitle: document.getElementById("review-drawer-title"),
    reviewClose: document.getElementById("review-close"),
    reviewSnapImg: document.getElementById("review-snapshot-img"),
    reviewSnapEmpty: document.getElementById("review-snapshot-empty"),
    reviewMetaId: document.getElementById("review-meta-id"),
    reviewMetaStatus: document.getElementById("review-meta-status"),
    reviewMetaTime: document.getElementById("review-meta-time"),
    reviewMetaLane: document.getElementById("review-meta-lane"),
    reviewMetaType: document.getElementById("review-meta-type"),
    reviewMetaVehicle: document.getElementById("review-meta-vehicle"),
    reviewMetaConfidence: document.getElementById("review-meta-confidence"),
    reviewMetaReviewer: document.getElementById("review-meta-reviewer"),
    reviewNotes: document.getElementById("review-notes"),
    reviewConfirm: document.getElementById("review-confirm"),
    reviewFalsePositive: document.getElementById("review-false-positive"),
    reviewPending: document.getElementById("review-pending"),
    banner: document.getElementById("emergency-banner"),
    bannerText: document.getElementById("emergency-text"),
    degradedBanner: document.getElementById("degraded-banner"),
    degradedText: document.getElementById("degraded-text"),
    auditBody: document.getElementById("audit-body"),
    toggleBrowserAlerts: document.getElementById("toggle-browser-alerts"),
    toggleLive: document.getElementById("toggle-live-updates"),
    liveBadge: document.getElementById("live-badge"),
    liveFeed: document.getElementById("live-feed"),
    reconnectBtn: document.getElementById("reconnect-worker"),
    diagnosticBanner: document.getElementById("diagnostic-banner"),
    diagnosticTitle: document.getElementById("diagnostic-title"),
    diagnosticText: document.getElementById("diagnostic-text"),
    alertsPanel: document.getElementById("alerts"),
    webhookForm: document.getElementById("webhook-rule-form"),
    webhookName: document.getElementById("webhook-name"),
    webhookUrl: document.getElementById("webhook-url"),
    webhookCooldown: document.getElementById("webhook-cooldown"),
    webhookSecret: document.getElementById("webhook-secret"),
    webhookFeedback: document.getElementById("webhook-form-feedback"),
    webhookRulesList: document.getElementById("webhook-rules-list"),
    webhookDeliveriesBody: document.getElementById("webhook-deliveries-body"),
  };

  let isPaused = false;
  let browserAlertsEnabled = false;
  let feedRetryTimer = null;
  let feedRetryAttempts = 0;
  let feedMode = "stream";
  let feedErrorMessage = "";
  let lastWorkerError = "";
  let lastDetectorError = "";
  let lastWorkerState = "live";

  const EVENT_LABELS = {
    emergency_preemption: "Emergency preemption",
    red_light_violation: "Red light violation",
    footpath_violation: "Footpath violation",
    manual_override: "Manual override",
    camera_disconnect: "Camera disconnect",
    test: "Test alert",
  };

  function readStoredBrowserAlerts() {
    try {
      return typeof localStorage !== "undefined" && localStorage.getItem("traffic_browser_alerts") === "1";
    } catch (err) {
      return false;
    }
  }

  function writeStoredBrowserAlerts(enabled) {
    try {
      if (typeof localStorage !== "undefined") {
        localStorage.setItem("traffic_browser_alerts", enabled ? "1" : "0");
      }
    } catch (err) { /* ignore storage restrictions */ }
  }

  function syncBrowserAlertsButton() {
    if (!el.toggleBrowserAlerts) return;
    el.toggleBrowserAlerts.setAttribute("aria-pressed", browserAlertsEnabled ? "true" : "false");
    el.toggleBrowserAlerts.textContent = browserAlertsEnabled ? "Browser alerts: On" : "Browser alerts: Off";
  }

  function sendBrowserNotification(title, body) {
    if (!browserAlertsEnabled) return;
    try {
      if (typeof Notification !== "undefined" && Notification.permission === "granted") {
        new Notification(title, { body: body });
      }
    } catch (err) { /* ignore browser notification failures */ }
  }

  browserAlertsEnabled = readStoredBrowserAlerts();
  syncBrowserAlertsButton();

  const cards = {};
  const densityRows = {};
  let lastViolationsKey = null;
  let lastAuditKey = null;
  let prevConnectionState = null;
  let prevEmergency = null;
  let prevEmergencyLane = null;

  const PAGE_SIZE = 25;
  let pageOffset = 0;
  let lastViolationsTotal = null;
  let currentViolations = [];
  const selectedIds = new Set();
  let activeViolationId = null;
  let drawerReturnFocus = null;

  function rowsKey(items) {
    if (!items || !items.length) return "0";
    return items.length + ":" + items.map(function (item) {
      if (!item) return "";
      const base = item.id != null ? String(item.id) : (item.ts ? String(item.ts) : "");
      if (item.status != null) {
        return base + ":" + item.status + ":" + (item.reviewed_at || "") + ":" + (item.notes || "");
      }
      return base;
    }).join(",");
  }

  function formatDateTime(iso) {
    return T.dateTime ? T.dateTime(iso) : T.time(iso);
  }

  function formatStatusLabel(status) {
    if (status === "false_positive") return "false positive";
    return status || "pending";
  }

  function getActiveFilters() {
    return {
      status: el.filterStatus ? el.filterStatus.value.trim() : "",
      lane: el.filterLane ? el.filterLane.value.trim() : "",
      type: el.filterType ? el.filterType.value.trim() : "",
      min_confidence: el.filterConfidence ? el.filterConfidence.value.trim() : "",
      from: el.filterFrom ? el.filterFrom.value.trim() : "",
      to: el.filterTo ? el.filterTo.value.trim() : "",
    };
  }

  function buildFilterParams(filters, includePagination) {
    const parts = [];
    ["status", "lane", "type", "min_confidence", "from", "to"].forEach(function (k) {
      if (filters[k]) {
        parts.push(encodeURIComponent(k) + "=" + encodeURIComponent(filters[k]));
      }
    });
    if (includePagination) {
      parts.push("limit=" + PAGE_SIZE);
      parts.push("offset=" + pageOffset);
    }
    return parts.join("&");
  }

  function buildViolationsUrl() {
    const filters = getActiveFilters();
    const hasFilters = Boolean(
      filters.status || filters.lane || filters.type || filters.min_confidence || filters.from || filters.to
    );
    if (!hasFilters && pageOffset === 0) {
      return "/api/violations?compact=1";
    }
    return "/api/violations?compact=1&" + buildFilterParams(filters, true);
  }

  function syncExportLinks() {
    const qs = buildFilterParams(getActiveFilters(), false);
    if (el.exportCsv) {
      el.exportCsv.href = "/api/violations/export.csv" + (qs ? "?" + qs : "");
    }
    if (el.exportJson) {
      el.exportJson.href = "/api/violations/export.json" + (qs ? "?" + qs : "");
    }
  }

  function updateBulkBar() {
    if (!canOperate || !el.bulkBar) return;
    const count = selectedIds.size;
    el.bulkBar.classList.toggle("hidden", count === 0);
    if (el.bulkCount) {
      el.bulkCount.textContent = count + (count === 1 ? " selected" : " selected");
    }
    if (el.selectAll) {
      const visibleIds = currentViolations.map(function (v) { return v.id; });
      const allSelected = visibleIds.length > 0 && visibleIds.every(function (id) { return selectedIds.has(id); });
      el.selectAll.checked = allSelected;
      el.selectAll.indeterminate = count > 0 && !allSelected;
    }
  }

  function updatePagination(listLength, total) {
    const start = listLength ? pageOffset + 1 : 0;
    const end = pageOffset + listLength;
    if (el.pageInfo) {
      if (total != null) {
        el.pageInfo.textContent = listLength
          ? ("Showing " + start + "–" + end + " of " + total)
          : ("Showing 0 of " + total);
      } else {
        el.pageInfo.textContent = listLength
          ? ("Showing " + start + "–" + end)
          : "Showing 0 violations";
      }
    }
    if (el.prevPage) {
      el.prevPage.disabled = pageOffset <= 0;
    }
    if (el.nextPage) {
      if (total != null) {
        el.nextPage.disabled = (pageOffset + listLength) >= total;
      } else {
        el.nextPage.disabled = listLength < PAGE_SIZE;
      }
    }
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
        const msg = emergencyLane
          ? ("Emergency priority active. Lane " + emergencyLane + " has priority.")
          : "Emergency priority active.";
        T.announce(msg, "assertive");
        sendBrowserNotification("Smart Traffic — Emergency Priority", msg);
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

  function renderViolations(items, total) {
    if (!el.violationsBody) return;
    const list = items || [];
    currentViolations = list;
    lastViolationsTotal = total != null ? total : null;

    // Prune selections no longer on the current page.
    const visibleSet = new Set(list.map(function (v) { return v.id; }));
    Array.from(selectedIds).forEach(function (id) {
      if (!visibleSet.has(id)) selectedIds.delete(id);
    });

    const key = rowsKey(list) + "|t=" + (total != null ? total : "") + "|o=" + pageOffset;
    if (key === lastViolationsKey) {
      updateBulkBar();
      return;
    }
    lastViolationsKey = key;

    const colSpan = canOperate ? 9 : 8;
    if (!list.length) {
      el.violationsBody.innerHTML = '<tr><td colspan="' + colSpan + '" class="muted">No violations matching the active filters.</td></tr>';
      if (el.violationCount) el.violationCount.textContent = total != null ? String(total) : "0";
      updatePagination(0, total);
      updateBulkBar();
      return;
    }
    if (el.violationCount) {
      el.violationCount.textContent = total != null ? String(total) : String(list.length);
    }
    el.violationsBody.innerHTML = list.map(function (v) {
      const status = v.status || "pending";
      const snapUrl = v.snapshot_url || (v.snapshot ? ("/api/violations/" + v.id + "/snapshot") : "");
      const checkedAttr = selectedIds.has(v.id) ? " checked" : "";
      const checkCell = canOperate
        ? '<td class="col-check"><input type="checkbox" class="violation-check" data-id="' + T.esc(v.id) + '" aria-label="Select violation ' + T.esc(v.id) + '"' + checkedAttr + '></td>'
        : "";
      const thumbCell = snapUrl
        ? '<td><button type="button" class="snap-thumb-btn open-review" data-id="' + T.esc(v.id) + '" aria-label="View snapshot for violation ' + T.esc(v.id) + '"><img class="snap-thumb-img" src="' + T.esc(snapUrl) + '" alt="Violation ' + T.esc(v.id) + ' snapshot" loading="lazy"></button></td>'
        : '<td><span class="muted small">—</span></td>';
      return '<tr class="violation-row" data-id="' + T.esc(v.id) + '">' +
        checkCell +
        thumbCell +
        '<td>' + T.esc(formatDateTime(v.ts)) + '</td>' +
        '<td>' + T.esc(v.lane_id || "—") + '</td>' +
        '<td class="type-' + T.esc(v.type) + '">' + T.esc(v.type) + '</td>' +
        '<td>' + T.esc(v.vehicle_class || "—") + '</td>' +
        '<td>' + (v.confidence != null ? Number(v.confidence).toFixed(2) : "—") + '</td>' +
        '<td><span class="status-badge status-' + T.esc(status) + '">' + T.esc(formatStatusLabel(status)) + '</span></td>' +
        '<td><button type="button" class="btn btn-small btn-ghost open-review" data-id="' + T.esc(v.id) + '">' + (canOperate ? "Review" : "View") + '</button></td>' +
        '</tr>';
    }).join("");
    updatePagination(list.length, total);
    updateBulkBar();

    // Keep open drawer synchronized if the active violation changed.
    if (activeViolationId != null) {
      const updated = list.find(function (v) { return v.id === activeViolationId; });
      if (updated) populateReviewDrawer(updated);
    }
  }

  function populateReviewDrawer(v) {
    if (!el.reviewDrawer || !v) return;
    const status = v.status || "pending";
    if (el.reviewTitle) el.reviewTitle.textContent = "Violation #" + v.id;
    if (el.reviewMetaId) el.reviewMetaId.textContent = "#" + v.id;
    if (el.reviewMetaStatus) {
      el.reviewMetaStatus.innerHTML = '<span class="status-badge status-' + T.esc(status) + '">' + T.esc(formatStatusLabel(status)) + '</span>';
    }
    if (el.reviewMetaTime) el.reviewMetaTime.textContent = formatDateTime(v.ts);
    if (el.reviewMetaLane) el.reviewMetaLane.textContent = v.lane_id || "—";
    if (el.reviewMetaType) el.reviewMetaType.textContent = v.type || "—";
    if (el.reviewMetaVehicle) el.reviewMetaVehicle.textContent = v.vehicle_class || "—";
    if (el.reviewMetaConfidence) {
      el.reviewMetaConfidence.textContent = v.confidence != null ? Number(v.confidence).toFixed(2) : "—";
    }
    if (el.reviewMetaReviewer) {
      el.reviewMetaReviewer.textContent = v.reviewed_by
        ? (v.reviewed_by + (v.reviewed_at ? (" · " + formatDateTime(v.reviewed_at)) : ""))
        : "Not reviewed";
    }
    if (el.reviewNotes) {
      el.reviewNotes.value = v.notes || "";
    }
    const snapUrl = v.snapshot_url || (v.snapshot ? ("/api/violations/" + v.id + "/snapshot") : "");
    if (el.reviewSnapImg && el.reviewSnapEmpty) {
      if (snapUrl) {
        el.reviewSnapImg.alt = "Violation " + v.id + " evidence snapshot";
        el.reviewSnapImg.src = snapUrl;
        el.reviewSnapImg.classList.remove("hidden");
        el.reviewSnapEmpty.classList.add("hidden");
      } else {
        el.reviewSnapImg.removeAttribute("src");
        el.reviewSnapImg.classList.add("hidden");
        el.reviewSnapEmpty.textContent = "No snapshot image available for this violation.";
        el.reviewSnapEmpty.classList.remove("hidden");
      }
    }
  }

  function openReviewDrawer(violationId, triggerEl) {
    if (!el.reviewDrawer) return;
    const item = currentViolations.find(function (v) { return v.id === Number(violationId); });
    if (!item) return;
    activeViolationId = item.id;
    drawerReturnFocus = triggerEl || document.activeElement || null;
    populateReviewDrawer(item);
    el.reviewDrawer.classList.remove("hidden");
    if (el.reviewClose && typeof el.reviewClose.focus === "function") {
      el.reviewClose.focus();
    }
    T.announce("Opened review drawer for violation " + item.id + ".", "polite", { force: true });
  }

  function closeReviewDrawer() {
    if (!el.reviewDrawer || el.reviewDrawer.classList.contains("hidden")) return;
    el.reviewDrawer.classList.add("hidden");
    activeViolationId = null;
    const target = drawerReturnFocus;
    drawerReturnFocus = null;
    if (target && typeof target.focus === "function") {
      target.focus();
    }
    T.announce("Closed review drawer.", "polite", { force: true });
  }

  async function submitSingleReview(nextStatus) {
    if (!canOperate || activeViolationId == null) return;
    const notes = el.reviewNotes ? el.reviewNotes.value : "";
    try {
      const resp = await T.fetchJSON("/api/violations/" + activeViolationId + "/review", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus, notes: notes }),
      });
      if (resp && resp.violation) {
        populateReviewDrawer(resp.violation);
      }
      T.announce("Violation #" + activeViolationId + " marked " + formatStatusLabel(nextStatus) + ".", "polite", { force: true });
      lastViolationsKey = null;
      await violationsPoller.trigger();
      if (auditPoller) await auditPoller.trigger();
    } catch (err) {
      T.announce("Review update failed: " + err.message, "assertive", { force: true });
    }
  }

  async function submitBulkReview(nextStatus) {
    if (!canOperate || selectedIds.size === 0) return;
    const ids = Array.from(selectedIds);
    const notes = el.bulkNotes ? el.bulkNotes.value : "";
    try {
      const resp = await T.fetchJSON("/api/violations/bulk-review", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: ids, status: nextStatus, notes: notes }),
      });
      selectedIds.clear();
      if (el.bulkNotes) el.bulkNotes.value = "";
      updateBulkBar();
      const updated = (resp && resp.updated) || ids.length;
      T.announce(updated + " violations marked " + formatStatusLabel(nextStatus) + ".", "polite", { force: true });
      lastViolationsKey = null;
      await violationsPoller.trigger();
      if (auditPoller) await auditPoller.trigger();
    } catch (err) {
      T.announce("Bulk review failed: " + err.message, "assertive", { force: true });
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

  function renderDiagnostics() {
    if (!el.diagnosticBanner) return;
    const parts = [];
    if (lastWorkerError) parts.push("Video source: " + lastWorkerError);
    if (lastDetectorError) parts.push("Detector: " + lastDetectorError);
    if (feedErrorMessage) parts.push("Live feed: " + feedErrorMessage);
    const hasDiagnostics = parts.length > 0;
    el.diagnosticBanner.classList.toggle("hidden", !hasDiagnostics);
    el.diagnosticBanner.classList.toggle("is-warning", lastWorkerState === "reconnecting" && !lastDetectorError);
    if (el.diagnosticTitle) {
      el.diagnosticTitle.textContent = lastWorkerState === "reconnecting" ? "Reconnecting to video source" : "Feed diagnostic";
    }
    if (el.diagnosticText) {
      el.diagnosticText.textContent = parts.join(" · ");
    }
  }

  function clearFeedRetryTimer() {
    if (feedRetryTimer !== null) {
      clearTimeout(feedRetryTimer);
      feedRetryTimer = null;
    }
  }

  function resetFeedRetry() {
    clearFeedRetryTimer();
    feedRetryAttempts = 0;
    feedMode = "stream";
    feedErrorMessage = "";
    renderDiagnostics();
  }

  function applyWorkerHealthUI(workerState, attempts, detectorAvailable) {
    if (isPaused) return;
    if (workerState === "live") {
      if (detectorAvailable === false) {
        if (el.statusDot) el.statusDot.className = "dot degraded";
        if (el.statusText) el.statusText.textContent = "degraded (no detector)";
        if (el.liveBadge) {
          el.liveBadge.textContent = "DEGRADED";
          el.liveBadge.className = "badge badge-degraded";
        }
        return;
      }
      if (el.statusDot) el.statusDot.className = "dot live";
      if (el.statusText) el.statusText.textContent = "live";
      if (el.liveBadge) {
        el.liveBadge.textContent = "LIVE";
        el.liveBadge.className = "badge badge-live";
      }
      return;
    }
    if (workerState === "reconnecting") {
      if (el.statusDot) el.statusDot.className = "dot reconnecting";
      if (el.statusText) {
        el.statusText.textContent = attempts ? ("reconnecting (attempt " + attempts + ")") : "reconnecting";
      }
      if (el.liveBadge) {
        el.liveBadge.textContent = "RECONNECTING";
        el.liveBadge.className = "badge badge-reconnecting";
      }
      return;
    }
    if (el.statusDot) el.statusDot.className = "dot down";
    if (el.statusText) el.statusText.textContent = "offline";
    if (el.liveBadge) {
      el.liveBadge.textContent = "OFFLINE";
      el.liveBadge.className = "badge badge-offline";
    }
  }

  async function reconnectWorker() {
    if (el.reconnectBtn) el.reconnectBtn.disabled = true;
    try {
      await T.fetchJSON("/api/worker/reconnect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      resetFeedRetry();
      if (el.liveFeed && !isPaused) {
        const streamUrl = el.liveFeed.dataset.streamUrl || "/stream";
        el.liveFeed.alt = "Live traffic feed";
        el.liveFeed.src = streamUrl + "?t=" + Date.now();
      }
      T.announce("Reconnecting live video worker.", "polite", { force: true });
      await statsPoller.trigger();
    } catch (err) {
      const message = "Reconnect failed: " + err.message;
      if (el.statusText) el.statusText.textContent = message;
      T.announce(message, "assertive", { force: true });
    } finally {
      if (el.reconnectBtn) el.reconnectBtn.disabled = false;
    }
  }

  async function refresh() {
    try {
      const stats = await T.fetchJSON("/api/stats?compact=1");
      const worker = stats.worker || {};
      const detector = stats.detector || {};
      const detectorAvailable = detector.available !== false;
      const workerState = worker.state || (worker.running ? "live" : "offline");
      const attempts = Number(worker.reconnect_attempts) || 0;
      const effectiveState = (workerState === "live" && !detectorAvailable) ? "degraded" : workerState;
      const wasRecovered =
        workerState === "live" &&
        (prevConnectionState === "reconnecting" || prevConnectionState === "offline" || prevConnectionState === "connection lost");

      lastWorkerState = workerState;
      lastWorkerError = (worker.last_error || "").trim();
      lastDetectorError = (detector.error ? String(detector.error) : "").trim();
      applyWorkerHealthUI(workerState, attempts, detectorAvailable);
      renderDiagnostics();

      if (el.degradedBanner) {
        el.degradedBanner.classList.toggle("hidden", detectorAvailable);
      }
      if (el.degradedText) {
        const baseMsg = "Vehicle counting and violation logging are inactive because the object detector is unavailable.";
        el.degradedText.textContent = detector.error ? (baseMsg + " (" + detector.error + ")") : baseMsg;
      }

      if (wasRecovered && el.liveFeed && !isPaused && feedMode === "snapshot") {
        resetFeedRetry();
        const streamUrl = el.liveFeed.dataset.streamUrl || "/stream";
        el.liveFeed.alt = "Live traffic feed";
        el.liveFeed.src = streamUrl + "?t=" + Date.now();
      }
      if (effectiveState !== prevConnectionState) {
        if (effectiveState === "reconnecting") {
          T.announce("Video source disconnected. Reconnecting.", "assertive");
          sendBrowserNotification("Smart Traffic — Stream Reconnecting", "Video source disconnected. Reconnecting.");
        } else if (effectiveState === "offline") {
          T.announce("Live telemetry stopped: worker offline.", "assertive");
          sendBrowserNotification("Smart Traffic — Stream Stopped", "Live video worker stopped.");
        } else if (effectiveState === "degraded") {
          T.announce(
            "Detector unavailable: running in degraded mode. Vehicle counting and violation logging are inactive.",
            "assertive"
          );
        } else if (prevConnectionState === "degraded") {
          T.announce("Detector restored. Live vehicle detection resumed.", "polite");
        } else if (effectiveState === "live" && prevConnectionState !== null) {
          T.announce("Live traffic telemetry restored.", "polite");
        }
        prevConnectionState = effectiveState;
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
          el.liveBadge.textContent = "OFFLINE";
          el.liveBadge.className = "badge badge-offline";
        }
      }
      if (prevConnectionState !== "connection lost") {
        prevConnectionState = "connection lost";
        T.announce("Connection to live traffic API lost.", "assertive");
        sendBrowserNotification("Smart Traffic — Connection Lost", "Lost connection to live traffic API.");
      }
    }
  }

  async function refreshViolations() {
    try {
      const data = await T.fetchJSON(buildViolationsUrl());
      renderViolations(data.recent || [], data.total != null ? data.total : null);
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

  let lastDeliveriesKey = null;

  function showWebhookFeedback(message, isError) {
    if (!el.webhookFeedback) return;
    el.webhookFeedback.textContent = message;
    el.webhookFeedback.className = "webhook-feedback " + (isError ? "is-error" : "is-success");
  }

  function formatEventLabel(eventType) {
    return EVENT_LABELS[eventType] || eventType || "—";
  }

  function renderWebhookRules(rules) {
    if (!el.webhookRulesList) return;
    const list = rules || [];
    if (!list.length) {
      el.webhookRulesList.innerHTML = '<p class="muted small">No webhook rules configured yet.</p>';
      return;
    }
    el.webhookRulesList.innerHTML = list.map(function (rule) {
      const eventNames = (rule.events || []).map(formatEventLabel).join(", ") || "None";
      const checked = rule.enabled ? "true" : "false";
      const signedTag = rule.has_secret ? " · Signed" : "";
      return '<div class="rule-card" data-rule-id="' + T.esc(rule.id) + '">' +
        '<div class="rule-card-main">' +
          '<div class="rule-card-head">' +
            '<span class="rule-card-name">' + T.esc(rule.name) + '</span>' +
            '<button type="button" class="rule-switch" role="switch" aria-checked="' + checked + '" ' +
              'aria-label="Enable ' + T.esc(rule.name) + '" data-rule-id="' + T.esc(rule.id) + '">' +
              '<span class="rule-switch-knob" aria-hidden="true"></span>' +
            '</button>' +
          '</div>' +
          '<div class="rule-card-meta">Events: <strong>' + T.esc(eventNames) + '</strong> · Cooldown <strong>' +
            T.esc(rule.cooldown_seconds) + 's</strong>' + T.esc(signedTag) + '</div>' +
        '</div>' +
        '<div class="rule-card-actions">' +
          '<button type="button" class="btn btn-small btn-ghost webhook-test-btn" data-rule-id="' + T.esc(rule.id) + '">Send test</button>' +
          '<button type="button" class="btn btn-small btn-dismiss webhook-delete-btn" data-rule-id="' + T.esc(rule.id) + '">Delete</button>' +
        '</div>' +
      '</div>';
    }).join("");
  }

  function renderWebhookDeliveries(rows) {
    if (!el.webhookDeliveriesBody) return;
    const list = rows || [];
    const key = list.length + ":" + list.map(function (d) {
      return d.id + ":" + d.status + ":" + (d.http_status || "") + ":" + (d.attempts || 1);
    }).join(",");
    if (key === lastDeliveriesKey) return;
    lastDeliveriesKey = key;
    if (!list.length) {
      el.webhookDeliveriesBody.innerHTML = '<tr><td colspan="5" class="muted">No deliveries recorded yet.</td></tr>';
      return;
    }
    el.webhookDeliveriesBody.innerHTML = list.map(function (d) {
      const ok = d.status === "delivered";
      let statusLabel;
      if (ok) {
        statusLabel = (d.http_status ? d.http_status + " " : "") + "OK";
      } else if (d.http_status) {
        statusLabel = d.http_status + " Error";
      } else if (d.error && String(d.error).toLowerCase().indexOf("timed out") !== -1) {
        statusLabel = "Timeout";
      } else {
        statusLabel = "Failed";
      }
      const titleAttr = d.error ? (' title="' + T.esc(d.error) + '"') : "";
      return '<tr>' +
        '<td>' + T.esc(T.time(d.ts)) + '</td>' +
        '<td><strong>' + T.esc(d.rule_name || "—") + '</strong></td>' +
        '<td>' + T.esc(formatEventLabel(d.event_type)) + '</td>' +
        '<td><span class="delivery-pill ' + (ok ? "is-ok" : "is-fail") + '"' + titleAttr + '>' + T.esc(statusLabel) + '</span></td>' +
        '<td>' + T.esc(d.attempts || 1) + '</td>' +
      '</tr>';
    }).join("");
  }

  async function refreshWebhookRules() {
    if (!el.webhookRulesList) return;
    try {
      const data = await T.fetchJSON("/api/alerts/rules");
      renderWebhookRules(data.rules || []);
    } catch (err) { /* admin only */ }
  }

  async function refreshWebhookDeliveries() {
    if (!el.webhookDeliveriesBody) return;
    try {
      const data = await T.fetchJSON("/api/alerts/deliveries?limit=25");
      renderWebhookDeliveries(data.recent || []);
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
      if (document.hidden || isPaused || typeof setTimeout !== "function") return;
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
  let auditPoller = null;
  if (el.auditBody) {
    auditPoller = createPoller(refreshAudit, 5000);
    pollers.push(auditPoller);
  }
  let deliveriesPoller = null;
  if (el.alertsPanel && el.webhookDeliveriesBody) {
    deliveriesPoller = createPoller(refreshWebhookDeliveries, 5000);
    pollers.push(deliveriesPoller);
    refreshWebhookRules();
  }

  if (el.toggleBrowserAlerts) {
    el.toggleBrowserAlerts.addEventListener("click", async function () {
      const next = !browserAlertsEnabled;
      if (next && typeof Notification !== "undefined" && Notification.permission === "default") {
        try {
          const perm = await Notification.requestPermission();
          if (perm === "denied") {
            browserAlertsEnabled = false;
            writeStoredBrowserAlerts(false);
            syncBrowserAlertsButton();
            T.announce("Browser notifications are blocked by the browser.", "assertive", { force: true });
            return;
          }
        } catch (err) { /* ignore */ }
      }
      browserAlertsEnabled = next;
      writeStoredBrowserAlerts(next);
      syncBrowserAlertsButton();
      T.announce(next ? "Browser alerts enabled." : "Browser alerts disabled.", "polite", { force: true });
    });
  }

  if (el.webhookForm) {
    el.webhookForm.addEventListener("submit", async function (event) {
      event.preventDefault();
      const checkedEvents = Array.from(el.webhookForm.querySelectorAll('input[name="events"]:checked'))
        .map(function (cb) { return cb.value; });
      if (!checkedEvents.length) {
        showWebhookFeedback("Select at least one trigger event.", true);
        return;
      }
      const payload = {
        name: el.webhookName ? el.webhookName.value.trim() : "",
        url: el.webhookUrl ? el.webhookUrl.value.trim() : "",
        cooldown_seconds: el.webhookCooldown ? Number(el.webhookCooldown.value || 60) : 60,
        secret: el.webhookSecret ? el.webhookSecret.value : "",
        events: checkedEvents,
      };
      try {
        await T.fetchJSON("/api/alerts/rules", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (el.webhookName) el.webhookName.value = "";
        if (el.webhookUrl) el.webhookUrl.value = "";
        if (el.webhookSecret) el.webhookSecret.value = "";
        showWebhookFeedback("Webhook rule saved.", false);
        T.announce("Webhook rule saved.", "polite", { force: true });
        await refreshWebhookRules();
        if (auditPoller) await auditPoller.trigger();
      } catch (err) {
        showWebhookFeedback(err.message || "Failed to save rule.", true);
        T.announce("Failed to save webhook rule: " + err.message, "assertive", { force: true });
      }
    });
  }

  if (el.webhookRulesList) {
    el.webhookRulesList.addEventListener("click", async function (event) {
      const target = event.target;
      if (!target || !target.closest) return;

      const toggleBtn = target.closest(".rule-switch");
      if (toggleBtn) {
        const ruleId = toggleBtn.dataset.ruleId;
        const currentlyEnabled = toggleBtn.getAttribute("aria-checked") === "true";
        try {
          await T.fetchJSON("/api/alerts/rules/" + encodeURIComponent(ruleId), {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: !currentlyEnabled }),
          });
          await refreshWebhookRules();
          if (auditPoller) await auditPoller.trigger();
        } catch (err) {
          showWebhookFeedback("Toggle failed: " + err.message, true);
        }
        return;
      }

      const testBtn = target.closest(".webhook-test-btn");
      if (testBtn) {
        const ruleId = testBtn.dataset.ruleId;
        const origLabel = testBtn.textContent;
        testBtn.disabled = true;
        testBtn.textContent = "Sending…";
        try {
          const resp = await T.fetchJSON("/api/alerts/rules/" + encodeURIComponent(ruleId) + "/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}",
          });
          const d = resp.delivery || {};
          if (d.status === "delivered") {
            showWebhookFeedback("Test delivered (" + (d.http_status || 200) + " OK).", false);
          } else {
            showWebhookFeedback("Test failed: " + (d.error || ("HTTP " + (d.http_status || "error"))), true);
          }
          lastDeliveriesKey = null;
          await refreshWebhookDeliveries();
          if (auditPoller) await auditPoller.trigger();
        } catch (err) {
          showWebhookFeedback("Test failed: " + err.message, true);
        } finally {
          testBtn.disabled = false;
          testBtn.textContent = origLabel;
        }
        return;
      }

      const deleteBtn = target.closest(".webhook-delete-btn");
      if (deleteBtn) {
        const ruleId = deleteBtn.dataset.ruleId;
        try {
          await T.fetchJSON("/api/alerts/rules/" + encodeURIComponent(ruleId), {
            method: "DELETE",
          });
          showWebhookFeedback("Webhook rule deleted.", false);
          await refreshWebhookRules();
          if (auditPoller) await auditPoller.trigger();
        } catch (err) {
          showWebhookFeedback("Delete failed: " + err.message, true);
        }
      }
    });
  }

  function handleFilterChange() {
    pageOffset = 0;
    lastViolationsKey = null;
    syncExportLinks();
    violationsPoller.trigger();
  }

  [el.filterStatus, el.filterLane, el.filterType, el.filterConfidence, el.filterFrom, el.filterTo].forEach(function (input) {
    if (input) input.addEventListener("change", handleFilterChange);
  });
  if (el.filterReset) {
    el.filterReset.addEventListener("click", function () {
      if (el.filterStatus) el.filterStatus.value = "";
      if (el.filterLane) el.filterLane.value = "";
      if (el.filterType) el.filterType.value = "";
      if (el.filterConfidence) el.filterConfidence.value = "";
      if (el.filterFrom) el.filterFrom.value = "";
      if (el.filterTo) el.filterTo.value = "";
      handleFilterChange();
    });
  }
  if (el.prevPage) {
    el.prevPage.addEventListener("click", function () {
      if (pageOffset > 0) {
        pageOffset = Math.max(0, pageOffset - PAGE_SIZE);
        lastViolationsKey = null;
        violationsPoller.trigger();
      }
    });
  }
  if (el.nextPage) {
    el.nextPage.addEventListener("click", function () {
      if (lastViolationsTotal == null || (pageOffset + PAGE_SIZE) < lastViolationsTotal) {
        pageOffset += PAGE_SIZE;
        lastViolationsKey = null;
        violationsPoller.trigger();
      }
    });
  }
  if (el.selectAll && canOperate) {
    el.selectAll.addEventListener("change", function () {
      const checked = Boolean(el.selectAll.checked);
      currentViolations.forEach(function (v) {
        if (checked) selectedIds.add(v.id);
        else selectedIds.delete(v.id);
      });
      if (el.violationsBody) {
        el.violationsBody.querySelectorAll(".violation-check").forEach(function (cb) {
          cb.checked = checked;
        });
      }
      updateBulkBar();
    });
  }
  if (el.bulkConfirm && canOperate) {
    el.bulkConfirm.addEventListener("click", function () { submitBulkReview("confirmed"); });
  }
  if (el.bulkFalsePositive && canOperate) {
    el.bulkFalsePositive.addEventListener("click", function () { submitBulkReview("false_positive"); });
  }
  if (el.violationsBody) {
    el.violationsBody.addEventListener("change", function (event) {
      const target = event.target;
      if (target && target.classList && target.classList.contains("violation-check")) {
        const id = Number(target.dataset.id);
        if (target.checked) selectedIds.add(id);
        else selectedIds.delete(id);
        updateBulkBar();
      }
    });
    el.violationsBody.addEventListener("click", function (event) {
      const target = event.target;
      if (!target) return;
      if (target.closest && target.closest(".violation-check")) return;
      const btn = target.closest ? target.closest(".open-review") : null;
      if (btn) {
        openReviewDrawer(btn.dataset.id, btn);
        return;
      }
      const row = target.closest ? target.closest(".violation-row") : null;
      if (row) {
        openReviewDrawer(row.dataset.id, row.querySelector(".open-review") || row);
      }
    });
  }
  if (el.reviewSnapImg && el.reviewSnapEmpty) {
    el.reviewSnapImg.addEventListener("error", function () {
      el.reviewSnapImg.classList.add("hidden");
      el.reviewSnapEmpty.textContent = "Snapshot image could not be loaded.";
      el.reviewSnapEmpty.classList.remove("hidden");
    });
  }
  if (el.reviewClose) {
    el.reviewClose.addEventListener("click", closeReviewDrawer);
  }
  if (el.reviewDrawer) {
    el.reviewDrawer.addEventListener("click", function (event) {
      if (event.target === el.reviewDrawer) closeReviewDrawer();
    });
  }
  if (el.reviewConfirm && canOperate) {
    el.reviewConfirm.addEventListener("click", function () { submitSingleReview("confirmed"); });
  }
  if (el.reviewFalsePositive && canOperate) {
    el.reviewFalsePositive.addEventListener("click", function () { submitSingleReview("false_positive"); });
  }
  if (el.reviewPending && canOperate) {
    el.reviewPending.addEventListener("click", function () { submitSingleReview("pending"); });
  }
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", function (event) {
      if (!el.reviewDrawer || el.reviewDrawer.classList.contains("hidden")) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closeReviewDrawer();
        return;
      }
      if (event.key === "Tab" && typeof el.reviewDrawer.querySelectorAll === "function") {
        const focusables = Array.from(
          el.reviewDrawer.querySelectorAll('button:not([disabled]), textarea:not([disabled]), input:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')
        );
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });
  }
  syncExportLinks();

  function setPaused(paused) {
    isPaused = Boolean(paused);
    if (el.toggleLive) {
      el.toggleLive.setAttribute("aria-pressed", isPaused ? "true" : "false");
    }
    if (isPaused) {
      clearFeedRetryTimer();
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
      resetFeedRetry();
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
    el.liveFeed.addEventListener("load", function () {
      if (!isPaused && feedMode === "stream") {
        resetFeedRetry();
      }
    });
    el.liveFeed.addEventListener("error", function () {
      if (isPaused) {
        el.liveFeed.removeAttribute("src");
        el.liveFeed.alt = "Live traffic feed paused (no snapshot available)";
        return;
      }
      if (feedMode === "snapshot" && feedRetryTimer !== null) {
        return;
      }
      const streamUrl = el.liveFeed.dataset.streamUrl || "/stream";
      const snapshotUrl = el.liveFeed.dataset.snapshotUrl || "/snapshot.jpg";
      feedRetryAttempts += 1;
      const delayMs = Math.min(30000, 1000 * Math.pow(2, feedRetryAttempts - 1));
      feedErrorMessage = "Stream unavailable; retrying in " + Math.round(delayMs / 1000) + "s (showing snapshot fallback)";
      renderDiagnostics();
      if (feedMode === "stream") {
        feedMode = "snapshot";
        el.liveFeed.alt = "Live traffic snapshot (stream reconnecting)";
        el.liveFeed.src = snapshotUrl + "?t=" + Date.now();
      }
      clearFeedRetryTimer();
      feedRetryTimer = setTimeout(function () {
        feedRetryTimer = null;
        if (isPaused || document.hidden || !el.liveFeed) return;
        feedMode = "stream";
        el.liveFeed.alt = "Live traffic feed";
        el.liveFeed.src = streamUrl + "?t=" + Date.now();
      }, delayMs);
    });
  }

  if (el.reconnectBtn) {
    el.reconnectBtn.addEventListener("click", reconnectWorker);
  }

  if (el.toggleLive) {
    el.toggleLive.addEventListener("click", function () {
      setPaused(!isPaused);
    });
  }

  if (typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearFeedRetryTimer();
        pollers.forEach(function (p) { p.pause(); });
      } else if (!isPaused) {
        pollers.forEach(function (p) { p.resume(); });
      }
    });
  }

  pollers.forEach(function (p) { p.start(); });
})();
