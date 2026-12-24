/* Interactive HTML5 canvas zone calibration editor (self-hosted, zero CDN). */
(function () {
  const T = window.Traffic;
  const root = document.getElementById("calibration-root");
  if (!root || !T) return;

  const canvas = document.getElementById("zone-canvas");
  const ctx = canvas.getContext("2d");

  const el = {
    alert: document.getElementById("cal-alert"),
    dirtyBadge: document.getElementById("cal-dirty-badge"),
    frameModeBadge: document.getElementById("frame-mode-badge"),
    hint: document.getElementById("cal-hint"),
    coords: document.getElementById("cal-coords"),
    btnRefresh: document.getElementById("btn-refresh-frame"),
    btnOverlay: document.getElementById("btn-toggle-overlay"),
    btnNewLane: document.getElementById("btn-new-lane"),
    btnNewFootpath: document.getElementById("btn-new-footpath"),
    btnFinishDraw: document.getElementById("btn-finish-draw"),
    btnCancelDraw: document.getElementById("btn-cancel-draw"),
    btnReset: document.getElementById("btn-reset"),
    btnSave: document.getElementById("btn-save"),
    laneList: document.getElementById("lane-list"),
    laneCountBadge: document.getElementById("lane-count-badge"),
    footpathList: document.getElementById("footpath-list"),
    footpathCountBadge: document.getElementById("footpath-count-badge"),
    stoplineEnabled: document.getElementById("stopline-enabled"),
    stoplineLane: document.getElementById("stopline-lane"),
    stoplineY: document.getElementById("stopline-y"),
    btnAddStoplineOverride: document.getElementById("btn-add-stopline-override"),
    stoplineByLaneList: document.getElementById("stopline-by-lane-list"),
    selectedZoneType: document.getElementById("selected-zone-type"),
    selectedZoneBody: document.getElementById("selected-zone-body"),
  };

  const zonesUrl = root.dataset.zonesUrl || "/api/config/zones";
  const rawSnapshotUrl = root.dataset.rawSnapshotUrl || "/snapshot.jpg?raw=1";
  const overlaySnapshotUrl = root.dataset.overlaySnapshotUrl || "/snapshot.jpg";
  const defaultResolution = JSON.parse(root.dataset.resolution || "[1280, 720]");

  const LANE_PALETTE = ["#2dd4bf", "#38bdf8", "#f59e0b", "#fb923c", "#a78bfa", "#4ade80"];
  const FOOTPATH_COLOR = "#e879f9";
  const STOPLINE_COLOR = "#facc15";
  const DISABLED_COLOR = "#64748b";
  const HANDLE_RADIUS = 8;
  const MIDPOINT_RADIUS = 7;

  const state = {
    lanes: {},
    stopline: { enabled: true, y: 0.6, lane: "south", y_by_lane: {} },
    footpath_regions: {},
    selected: null, // { kind: "lane"|"footpath", id: string, vertexIndex: number|null }
    drawing: null,  // { kind: "lane"|"footpath", id: string, points: [[x,y], ...] }
    drag: null,     // { kind: "vertex"|"stopline", target: ... }
    hoverPoint: null,
    overlayMode: false,
    dirty: false,
    frameImage: null,
    frameLoaded: false,
    overlayTimer: null,
  };

  function clamp01(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 0;
    return Math.round(Math.min(1, Math.max(0, n)) * 10000) / 10000;
  }

  function laneColor(laneId) {
    const keys = Object.keys(state.lanes);
    const idx = Math.max(0, keys.indexOf(laneId));
    return LANE_PALETTE[idx % LANE_PALETTE.length];
  }

  function showAlert(message, kind) {
    if (!el.alert) return;
    el.alert.textContent = message;
    el.alert.className = "alert " + (kind === "error" ? "alert-error" : "alert-success");
    T.announce(message, kind === "error" ? "assertive" : "polite", { force: true });
  }

  function clearAlert() {
    if (!el.alert) return;
    el.alert.textContent = "";
    el.alert.className = "alert hidden";
  }

  function setDirty(isDirty) {
    state.dirty = Boolean(isDirty);
    if (el.dirtyBadge) {
      el.dirtyBadge.classList.toggle("hidden", !state.dirty);
    }
  }

  function toCanvasCoords(nx, ny) {
    return { x: nx * canvas.width, y: ny * canvas.height };
  }

  function eventToNormalized(evt) {
    const rect = canvas.getBoundingClientRect();
    const scaleX = canvas.width / (rect.width || 1);
    const scaleY = canvas.height / (rect.height || 1);
    const cx = (evt.clientX - rect.left) * scaleX;
    const cy = (evt.clientY - rect.top) * scaleY;
    return {
      cx: cx,
      cy: cy,
      nx: clamp01(cx / canvas.width),
      ny: clamp01(cy / canvas.height),
    };
  }

  function dist(ax, ay, bx, by) {
    return Math.hypot(ax - bx, ay - by);
  }

  function pointInPolygon(px, py, points) {
    let inside = false;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
      const xi = points[i][0];
      const yi = points[i][1];
      const xj = points[j][0];
      const yj = points[j][1];
      const intersect = ((yi > py) !== (yj > py)) &&
        (px < ((xj - xi) * (py - yi)) / ((yj - yi) || 1e-9) + xi);
      if (intersect) inside = !inside;
    }
    return inside;
  }

  function getZoneObject(kind, id) {
    if (kind === "lane") return state.lanes[id] || null;
    if (kind === "footpath") return state.footpath_regions[id] || null;
    return null;
  }

  function activeStoplines() {
    if (!state.stopline || !state.stopline.enabled) return [];
    const byLane = state.stopline.y_by_lane || {};
    const keys = Object.keys(byLane);
    if (keys.length > 0) {
      return keys.map(function (lane) {
        return { key: lane, isOverride: true, label: "STOP " + lane.toUpperCase(), y: Number(byLane[lane]) };
      });
    }
    const defaultLane = state.stopline.lane || "south";
    return [{ key: null, isOverride: false, label: "STOP " + defaultLane.toUpperCase(), y: Number(state.stopline.y) }];
  }

  // ------------------------------------------------------------------
  // Snapshot loading
  function loadSnapshot() {
    const baseUrl = state.overlayMode ? overlaySnapshotUrl : rawSnapshotUrl;
    const sep = baseUrl.indexOf("?") >= 0 ? "&" : "?";
    const img = new Image();
    img.onload = function () {
      state.frameImage = img;
      state.frameLoaded = true;
      if (img.naturalWidth > 0 && img.naturalHeight > 0) {
        if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
          canvas.width = img.naturalWidth;
          canvas.height = img.naturalHeight;
        }
      }
      renderCanvas();
    };
    img.onerror = function () {
      state.frameImage = null;
      state.frameLoaded = false;
      canvas.width = defaultResolution[0] || 1280;
      canvas.height = defaultResolution[1] || 720;
      renderCanvas();
    };
    img.src = baseUrl + sep + "t=" + Date.now();
  }

  function setOverlayMode(enabled) {
    state.overlayMode = Boolean(enabled);
    if (el.btnOverlay) {
      el.btnOverlay.setAttribute("aria-pressed", state.overlayMode ? "true" : "false");
    }
    if (el.frameModeBadge) {
      el.frameModeBadge.textContent = state.overlayMode ? "Live overlay" : "Raw snapshot";
      el.frameModeBadge.className = state.overlayMode ? "badge badge-live" : "badge";
    }
    if (state.overlayTimer !== null) {
      clearInterval(state.overlayTimer);
      state.overlayTimer = null;
    }
    loadSnapshot();
    if (state.overlayMode) {
      state.overlayTimer = setInterval(function () {
        if (!document.hidden && !state.drag) {
          loadSnapshot();
        }
      }, 2000);
    }
  }

  // ------------------------------------------------------------------
  // Canvas rendering
  function drawBackground() {
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    if (state.frameLoaded && state.frameImage) {
      ctx.drawImage(state.frameImage, 0, 0, w, h);
      return;
    }
    ctx.fillStyle = "#08101d";
    ctx.fillRect(0, 0, w, h);
    ctx.strokeStyle = "rgba(100, 126, 166, 0.2)";
    ctx.lineWidth = 1;
    for (let i = 1; i < 10; i++) {
      const gx = (w * i) / 10;
      const gy = (h * i) / 10;
      ctx.beginPath();
      ctx.moveTo(gx, 0);
      ctx.lineTo(gx, h);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(0, gy);
      ctx.lineTo(w, gy);
      ctx.stroke();
    }
    ctx.fillStyle = "#8ba0bf";
    ctx.font = "600 18px Inter, system-ui, sans-serif";
    ctx.fillText("No camera snapshot yet — calibrating on normalized [0.0, 1.0] grid", 24, 38);
  }

  function drawPolygonZone(kind, id, zone, color) {
    const region = zone.region || [];
    if (region.length < 2) return;
    const enabled = zone.enabled !== false;
    const isSelected = state.selected && state.selected.kind === kind && state.selected.id === id;
    const strokeColor = enabled ? color : DISABLED_COLOR;
    const pts = region.map(function (p) { return toCanvasCoords(p[0], p[1]); });

    ctx.save();
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < pts.length; i++) {
      ctx.lineTo(pts[i].x, pts[i].y);
    }
    ctx.closePath();

    ctx.fillStyle = strokeColor;
    ctx.globalAlpha = enabled ? (isSelected ? 0.28 : 0.18) : 0.08;
    ctx.fill();

    ctx.globalAlpha = enabled ? 0.95 : 0.55;
    ctx.strokeStyle = isSelected ? "#ffffff" : strokeColor;
    ctx.lineWidth = isSelected ? 3 : 2;
    if (!enabled) {
      ctx.setLineDash([8, 6]);
    }
    ctx.stroke();
    ctx.setLineDash([]);

    // Label pill
    const labelPrefix = kind === "footpath" ? "FOOTPATH " : "";
    const label = labelPrefix + id.toUpperCase() + (enabled ? "" : " (DISABLED)");
    const anchor = pts[0];
    ctx.font = "600 14px Inter, system-ui, sans-serif";
    const textWidth = ctx.measureText(label).width;
    const lx = Math.max(8, Math.min(canvas.width - textWidth - 20, anchor.x + 6));
    const ly = Math.max(24, anchor.y - 8);
    ctx.globalAlpha = 0.85;
    ctx.fillStyle = "#08101d";
    ctx.fillRect(lx - 5, ly - 15, textWidth + 10, 20);
    ctx.globalAlpha = 1;
    ctx.fillStyle = strokeColor;
    ctx.fillText(label, lx, ly);

    // Draw vertex handles & edge midpoint insertion handles on selected polygon
    if (isSelected) {
      for (let i = 0; i < pts.length; i++) {
        const a = pts[i];
        const b = pts[(i + 1) % pts.length];
        const mx = (a.x + b.x) / 2;
        const my = (a.y + b.y) / 2;
        ctx.beginPath();
        ctx.arc(mx, my, MIDPOINT_RADIUS, 0, Math.PI * 2);
        ctx.fillStyle = "#0b1626";
        ctx.fill();
        ctx.strokeStyle = strokeColor;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.fillStyle = "#e6edf7";
        ctx.font = "700 12px Inter, system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("+", mx, my + 0.5);
      }

      for (let i = 0; i < pts.length; i++) {
        const pt = pts[i];
        const activeVertex = state.selected.vertexIndex === i;
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, activeVertex ? HANDLE_RADIUS + 2 : HANDLE_RADIUS, 0, Math.PI * 2);
        ctx.fillStyle = activeVertex ? "#ffffff" : strokeColor;
        ctx.fill();
        ctx.strokeStyle = "#04101d";
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    }
    ctx.restore();
  }

  function drawStoplines() {
    const lines = activeStoplines();
    lines.forEach(function (sl) {
      const y = sl.y * canvas.height;
      ctx.save();
      ctx.strokeStyle = STOPLINE_COLOR;
      ctx.lineWidth = 3;
      ctx.setLineDash([10, 6]);
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(canvas.width, y);
      ctx.stroke();
      ctx.setLineDash([]);

      const text = sl.label + " y=" + sl.y.toFixed(3);
      ctx.font = "700 13px Inter, system-ui, sans-serif";
      const tw = ctx.measureText(text).width;
      const px = canvas.width - tw - 26;
      const py = Math.max(18, Math.min(canvas.height - 10, y - 6));
      ctx.fillStyle = "rgba(8, 16, 29, 0.9)";
      ctx.fillRect(px - 8, py - 15, tw + 16, 22);
      ctx.strokeStyle = STOPLINE_COLOR;
      ctx.lineWidth = 1.5;
      ctx.strokeRect(px - 8, py - 15, tw + 16, 22);
      ctx.fillStyle = STOPLINE_COLOR;
      ctx.fillText(text, px, py);
      ctx.restore();
    });
  }

  function drawInProgressPolygon() {
    if (!state.drawing) return;
    const pts = state.drawing.points.map(function (p) { return toCanvasCoords(p[0], p[1]); });
    const color = state.drawing.kind === "footpath" ? FOOTPATH_COLOR : "#2dd4bf";
    ctx.save();
    if (pts.length > 0) {
      ctx.beginPath();
      ctx.moveTo(pts[0].x, pts[0].y);
      for (let i = 1; i < pts.length; i++) {
        ctx.lineTo(pts[i].x, pts[i].y);
      }
      if (state.hoverPoint) {
        const hp = toCanvasCoords(state.hoverPoint.nx, state.hoverPoint.ny);
        ctx.lineTo(hp.x, hp.y);
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.5;
      ctx.setLineDash([6, 4]);
      ctx.stroke();
      ctx.setLineDash([]);

      pts.forEach(function (pt, idx) {
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, idx === 0 ? HANDLE_RADIUS + 2 : HANDLE_RADIUS - 1, 0, Math.PI * 2);
        ctx.fillStyle = idx === 0 ? "#ffffff" : color;
        ctx.fill();
        ctx.strokeStyle = "#04101d";
        ctx.lineWidth = 2;
        ctx.stroke();
      });
    }
    ctx.restore();
  }

  function renderCanvas() {
    drawBackground();
    Object.keys(state.lanes).forEach(function (laneId) {
      drawPolygonZone("lane", laneId, state.lanes[laneId], laneColor(laneId));
    });
    Object.keys(state.footpath_regions).forEach(function (fpId) {
      drawPolygonZone("footpath", fpId, state.footpath_regions[fpId], FOOTPATH_COLOR);
    });
    drawStoplines();
    drawInProgressPolygon();
  }

  // ------------------------------------------------------------------
  // Hit testing
  function hitTest(cx, cy, nx, ny) {
    // 1. Selected polygon vertices
    if (state.selected) {
      const zone = getZoneObject(state.selected.kind, state.selected.id);
      if (zone && Array.isArray(zone.region)) {
        for (let i = 0; i < zone.region.length; i++) {
          const pt = toCanvasCoords(zone.region[i][0], zone.region[i][1]);
          if (dist(cx, cy, pt.x, pt.y) <= HANDLE_RADIUS + 6) {
            return { type: "vertex", kind: state.selected.kind, id: state.selected.id, index: i };
          }
        }
        // 2. Selected polygon midpoints (insert vertex)
        for (let i = 0; i < zone.region.length; i++) {
          const a = toCanvasCoords(zone.region[i][0], zone.region[i][1]);
          const b = toCanvasCoords(zone.region[(i + 1) % zone.region.length][0], zone.region[(i + 1) % zone.region.length][1]);
          if (dist(cx, cy, (a.x + b.x) / 2, (a.y + b.y) / 2) <= MIDPOINT_RADIUS + 5) {
            return { type: "midpoint", kind: state.selected.kind, id: state.selected.id, afterIndex: i };
          }
        }
      }
    }

    // 3. Stop line horizontal bars
    const lines = activeStoplines();
    for (let i = 0; i < lines.length; i++) {
      const ly = lines[i].y * canvas.height;
      if (Math.abs(cy - ly) <= 9) {
        return { type: "stopline", line: lines[i] };
      }
    }

    // 4. Any polygon vertex or interior (footpaths first, then lanes)
    const groups = [
      { kind: "footpath", map: state.footpath_regions },
      { kind: "lane", map: state.lanes },
    ];
    for (let g = 0; g < groups.length; g++) {
      const grp = groups[g];
      const ids = Object.keys(grp.map);
      for (let k = 0; k < ids.length; k++) {
        const id = ids[k];
        const region = grp.map[id].region || [];
        for (let i = 0; i < region.length; i++) {
          const pt = toCanvasCoords(region[i][0], region[i][1]);
          if (dist(cx, cy, pt.x, pt.y) <= HANDLE_RADIUS + 5) {
            return { type: "vertex", kind: grp.kind, id: id, index: i };
          }
        }
      }
      for (let k = 0; k < ids.length; k++) {
        const id = ids[k];
        const region = grp.map[id].region || [];
        if (region.length >= 3 && pointInPolygon(nx, ny, region)) {
          return { type: "polygon", kind: grp.kind, id: id };
        }
      }
    }
    return null;
  }

  // ------------------------------------------------------------------
  // Drawing mode helpers
  function nextUniqueId(prefix, existingMap) {
    let idx = Object.keys(existingMap).length + 1;
    while (existingMap[prefix + "_" + idx]) {
      idx += 1;
    }
    return prefix + "_" + idx;
  }

  function startDrawing(kind) {
    const id = kind === "lane"
      ? nextUniqueId("lane", state.lanes)
      : nextUniqueId("footpath", state.footpath_regions);
    state.drawing = { kind: kind, id: id, points: [] };
    state.selected = null;
    if (el.btnFinishDraw) el.btnFinishDraw.classList.remove("hidden");
    if (el.btnCancelDraw) el.btnCancelDraw.classList.remove("hidden");
    if (el.hint) {
      el.hint.textContent = "Drawing " + kind + " '" + id + "': click canvas to place at least 3 vertices, then click Finish polygon or first point (Esc to cancel).";
    }
    renderAll();
  }

  function cancelDrawing() {
    state.drawing = null;
    state.hoverPoint = null;
    if (el.btnFinishDraw) el.btnFinishDraw.classList.add("hidden");
    if (el.btnCancelDraw) el.btnCancelDraw.classList.add("hidden");
    if (el.hint) {
      el.hint.textContent = "Drag vertices to reshape · Drag + midpoint handles to insert · Right-click vertex to remove · Drag stop line vertically";
    }
    renderAll();
  }

  function finishDrawing() {
    if (!state.drawing) return;
    if (state.drawing.points.length < 3) {
      showAlert("A polygon requires at least 3 vertices.", "error");
      return;
    }
    const kind = state.drawing.kind;
    const id = state.drawing.id;
    const points = state.drawing.points.slice();
    if (kind === "lane") {
      state.lanes[id] = { name: id.replace(/_/g, " "), region: points, enabled: true };
    } else {
      state.footpath_regions[id] = { name: id.replace(/_/g, " "), region: points, enabled: true };
    }
    state.selected = { kind: kind, id: id, vertexIndex: null };
    setDirty(true);
    clearAlert();
    cancelDrawing();
    renderAll();
  }

  function removeSelectedVertex(kind, id, vertexIndex) {
    const zone = getZoneObject(kind, id);
    if (!zone || !Array.isArray(zone.region)) return;
    if (zone.region.length <= 3) {
      showAlert("Cannot remove vertex: polygons must have at least 3 points.", "error");
      return;
    }
    zone.region.splice(vertexIndex, 1);
    if (state.selected && state.selected.kind === kind && state.selected.id === id) {
      state.selected.vertexIndex = null;
    }
    setDirty(true);
    clearAlert();
    renderAll();
  }

  // ------------------------------------------------------------------
  // Pointer & keyboard handlers
  canvas.addEventListener("pointerdown", function (evt) {
    if (evt.button !== 0) return;
    const pos = eventToNormalized(evt);

    if (state.drawing) {
      // Close polygon if clicking near first vertex when >= 3 points
      if (state.drawing.points.length >= 3) {
        const first = toCanvasCoords(state.drawing.points[0][0], state.drawing.points[0][1]);
        if (dist(pos.cx, pos.cy, first.x, first.y) <= HANDLE_RADIUS + 8) {
          finishDrawing();
          return;
        }
      }
      state.drawing.points.push([pos.nx, pos.ny]);
      renderCanvas();
      return;
    }

    const hit = hitTest(pos.cx, pos.cy, pos.nx, pos.ny);
    if (!hit) {
      state.selected = null;
      renderAll();
      return;
    }

    if (hit.type === "vertex") {
      state.selected = { kind: hit.kind, id: hit.id, vertexIndex: hit.index };
      state.drag = { type: "vertex", kind: hit.kind, id: hit.id, index: hit.index };
      canvas.setPointerCapture(evt.pointerId);
      renderAll();
      return;
    }

    if (hit.type === "midpoint") {
      const zone = getZoneObject(hit.kind, hit.id);
      if (zone && Array.isArray(zone.region)) {
        const insertAt = hit.afterIndex + 1;
        zone.region.splice(insertAt, 0, [pos.nx, pos.ny]);
        state.selected = { kind: hit.kind, id: hit.id, vertexIndex: insertAt };
        state.drag = { type: "vertex", kind: hit.kind, id: hit.id, index: insertAt };
        setDirty(true);
        canvas.setPointerCapture(evt.pointerId);
        renderAll();
      }
      return;
    }

    if (hit.type === "stopline") {
      state.drag = { type: "stopline", line: hit.line };
      canvas.setPointerCapture(evt.pointerId);
      return;
    }

    if (hit.type === "polygon") {
      state.selected = { kind: hit.kind, id: hit.id, vertexIndex: null };
      renderAll();
    }
  });

  canvas.addEventListener("pointermove", function (evt) {
    const pos = eventToNormalized(evt);
    if (el.coords) {
      el.coords.textContent = "x: " + pos.nx.toFixed(3) + ", y: " + pos.ny.toFixed(3);
    }

    if (state.drawing) {
      state.hoverPoint = pos;
      renderCanvas();
      return;
    }

    if (!state.drag) return;
    if (state.drag.type === "vertex") {
      const zone = getZoneObject(state.drag.kind, state.drag.id);
      if (zone && zone.region && zone.region[state.drag.index]) {
        zone.region[state.drag.index] = [pos.nx, pos.ny];
        setDirty(true);
        renderCanvas();
      }
    } else if (state.drag.type === "stopline") {
      if (state.drag.line.isOverride) {
        state.stopline.y_by_lane[state.drag.line.key] = pos.ny;
      } else {
        state.stopline.y = pos.ny;
      }
      setDirty(true);
      renderStoplineControls();
      renderCanvas();
    }
  });

  canvas.addEventListener("pointerup", function (evt) {
    if (state.drag) {
      state.drag = null;
      if (canvas.hasPointerCapture && canvas.hasPointerCapture(evt.pointerId)) {
        canvas.releasePointerCapture(evt.pointerId);
      }
      renderSidebar();
    }
  });

  canvas.addEventListener("contextmenu", function (evt) {
    evt.preventDefault();
    if (state.drawing) {
      if (state.drawing.points.length > 0) {
        state.drawing.points.pop();
        renderCanvas();
      }
      return;
    }
    const pos = eventToNormalized(evt);
    const hit = hitTest(pos.cx, pos.cy, pos.nx, pos.ny);
    if (hit && hit.type === "vertex") {
      removeSelectedVertex(hit.kind, hit.id, hit.index);
    }
  });

  document.addEventListener("keydown", function (evt) {
    if (evt.key === "Escape" && state.drawing) {
      cancelDrawing();
    } else if (evt.key === "Enter" && state.drawing) {
      finishDrawing();
    } else if (
      (evt.key === "Delete" || evt.key === "Backspace") &&
      document.activeElement === canvas &&
      state.selected &&
      state.selected.vertexIndex != null
    ) {
      evt.preventDefault();
      removeSelectedVertex(state.selected.kind, state.selected.id, state.selected.vertexIndex);
    }
  });

  // ------------------------------------------------------------------
  // Sidebar rendering
  function renderZoneList(container, kind, mapObj) {
    if (!container) return;
    const ids = Object.keys(mapObj);
    if (!ids.length) {
      container.innerHTML = '<p class="muted small">No ' + (kind === "lane" ? "lanes" : "footpath regions") + ' configured.</p>';
      return;
    }
    container.innerHTML = "";
    ids.forEach(function (id) {
      const zone = mapObj[id];
      const enabled = zone.enabled !== false;
      const isSelected = state.selected && state.selected.kind === kind && state.selected.id === id;
      const color = kind === "lane" ? laneColor(id) : FOOTPATH_COLOR;

      const card = document.createElement("div");
      card.className = "zone-card" + (isSelected ? " selected" : "") + (enabled ? "" : " disabled");
      card.dataset.zoneKind = kind;
      card.dataset.zoneId = id;

      const selectBtn = document.createElement("button");
      selectBtn.type = "button";
      selectBtn.className = "zone-select-btn";
      selectBtn.innerHTML =
        '<span class="zone-color-dot" style="background:' + (enabled ? color : DISABLED_COLOR) + '"></span>' +
        '<span>' + T.esc(id) + '</span>' +
        '<span class="zone-meta">' + (zone.region ? zone.region.length : 0) + ' pts</span>';
      selectBtn.addEventListener("click", function () {
        state.selected = { kind: kind, id: id, vertexIndex: null };
        renderAll();
      });

      const toggleLabel = document.createElement("label");
      toggleLabel.className = "zone-toggle";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = enabled;
      checkbox.setAttribute("aria-label", "Enable " + kind + " " + id);
      checkbox.addEventListener("change", function () {
        zone.enabled = checkbox.checked;
        setDirty(true);
        renderAll();
      });
      const toggleText = document.createElement("span");
      toggleText.textContent = enabled ? "On" : "Off";
      toggleLabel.appendChild(checkbox);
      toggleLabel.appendChild(toggleText);

      card.appendChild(selectBtn);
      card.appendChild(toggleLabel);

      if (kind === "footpath" || ids.length > 1) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-small btn-ghost";
        delBtn.textContent = "Delete";
        delBtn.setAttribute("aria-label", "Delete " + kind + " " + id);
        delBtn.addEventListener("click", function () {
          delete mapObj[id];
          if (state.selected && state.selected.kind === kind && state.selected.id === id) {
            state.selected = null;
          }
          if (kind === "lane" && state.stopline.y_by_lane && state.stopline.y_by_lane[id] != null) {
            delete state.stopline.y_by_lane[id];
          }
          setDirty(true);
          renderAll();
        });
        card.appendChild(delBtn);
      }

      container.appendChild(card);
    });
  }

  function renderStoplineControls() {
    if (el.stoplineEnabled) {
      el.stoplineEnabled.checked = state.stopline.enabled !== false;
    }
    if (el.stoplineY) {
      el.stoplineY.value = Number(state.stopline.y != null ? state.stopline.y : 0.6).toFixed(3);
    }
    const laneIds = Object.keys(state.lanes);
    if (el.stoplineLane) {
      el.stoplineLane.innerHTML = "";
      laneIds.forEach(function (id) {
        const opt = document.createElement("option");
        opt.value = id;
        opt.textContent = id;
        if (id === state.stopline.lane) opt.selected = true;
        el.stoplineLane.appendChild(opt);
      });
    }
    if (el.stoplineByLaneList) {
      const byLane = state.stopline.y_by_lane || {};
      const keys = Object.keys(byLane);
      el.stoplineByLaneList.innerHTML = "";
      if (!keys.length) {
        el.stoplineByLaneList.innerHTML = '<p class="muted small">Using default stop line for all approaches.</p>';
        return;
      }
      keys.forEach(function (laneKey) {
        const row = document.createElement("div");
        row.className = "override-row";

        const label = document.createElement("span");
        label.className = "small";
        label.textContent = laneKey;

        const input = document.createElement("input");
        input.type = "number";
        input.min = "0";
        input.max = "1";
        input.step = "0.005";
        input.value = Number(byLane[laneKey]).toFixed(3);
        input.setAttribute("aria-label", "Stop line Y for " + laneKey);
        input.addEventListener("input", function () {
          state.stopline.y_by_lane[laneKey] = clamp01(input.value);
          setDirty(true);
          renderCanvas();
        });

        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "btn btn-small btn-ghost";
        rmBtn.textContent = "Remove";
        rmBtn.addEventListener("click", function () {
          delete state.stopline.y_by_lane[laneKey];
          setDirty(true);
          renderAll();
        });

        row.appendChild(label);
        row.appendChild(input);
        row.appendChild(rmBtn);
        el.stoplineByLaneList.appendChild(row);
      });
    }
  }

  function renderInspector() {
    if (!el.selectedZoneBody || !el.selectedZoneType) return;
    if (!state.selected) {
      el.selectedZoneType.textContent = "None";
      el.selectedZoneBody.textContent = "Click a polygon on the canvas or select a zone from the list above to edit vertices.";
      return;
    }
    const zone = getZoneObject(state.selected.kind, state.selected.id);
    if (!zone) {
      state.selected = null;
      renderInspector();
      return;
    }
    el.selectedZoneType.textContent = state.selected.kind + ": " + state.selected.id;
    el.selectedZoneBody.innerHTML = "";

    const info = document.createElement("div");
    info.className = "small muted";
    const vText = state.selected.vertexIndex != null
      ? ("Selected vertex #" + (state.selected.vertexIndex + 1) + " of " + zone.region.length)
      : (zone.region.length + " vertices · " + (zone.enabled === false ? "disabled" : "active"));
    info.textContent = vText;
    el.selectedZoneBody.appendChild(info);

    const actions = document.createElement("div");
    actions.className = "inspector-actions";

    const addVertexBtn = document.createElement("button");
    addVertexBtn.type = "button";
    addVertexBtn.className = "btn btn-small btn-ghost";
    addVertexBtn.textContent = "+ Add vertex";
    addVertexBtn.addEventListener("click", function () {
      const pts = zone.region;
      if (pts.length >= 2) {
        const idx = state.selected.vertexIndex != null ? state.selected.vertexIndex : 0;
        const nextIdx = (idx + 1) % pts.length;
        const mid = [
          clamp01((pts[idx][0] + pts[nextIdx][0]) / 2),
          clamp01((pts[idx][1] + pts[nextIdx][1]) / 2),
        ];
        pts.splice(idx + 1, 0, mid);
        state.selected.vertexIndex = idx + 1;
        setDirty(true);
        renderAll();
      }
    });
    actions.appendChild(addVertexBtn);

    if (state.selected.vertexIndex != null && zone.region.length > 3) {
      const rmVertexBtn = document.createElement("button");
      rmVertexBtn.type = "button";
      rmVertexBtn.className = "btn btn-small btn-ghost";
      rmVertexBtn.textContent = "Remove vertex";
      rmVertexBtn.addEventListener("click", function () {
        removeSelectedVertex(state.selected.kind, state.selected.id, state.selected.vertexIndex);
      });
      actions.appendChild(rmVertexBtn);
    }

    el.selectedZoneBody.appendChild(actions);
  }

  function renderSidebar() {
    const laneIds = Object.keys(state.lanes);
    const activeLaneCount = laneIds.filter(function (id) { return state.lanes[id].enabled !== false; }).length;
    if (el.laneCountBadge) {
      el.laneCountBadge.textContent = activeLaneCount + "/" + laneIds.length + " active";
    }
    const fpIds = Object.keys(state.footpath_regions);
    if (el.footpathCountBadge) {
      el.footpathCountBadge.textContent = String(fpIds.length);
    }
    renderZoneList(el.laneList, "lane", state.lanes);
    renderZoneList(el.footpathList, "footpath", state.footpath_regions);
    renderStoplineControls();
    renderInspector();
  }

  function renderAll() {
    renderSidebar();
    renderCanvas();
  }

  // ------------------------------------------------------------------
  // API load & save
  async function loadZones() {
    clearAlert();
    try {
      const data = await T.fetchJSON(zonesUrl);
      state.lanes = data.lanes || {};
      state.stopline = data.stopline || { enabled: true, y: 0.6, lane: "south", y_by_lane: {} };
      if (!state.stopline.y_by_lane) state.stopline.y_by_lane = {};
      state.footpath_regions = data.footpath_regions || {};
      const laneKeys = Object.keys(state.lanes);
      state.selected = laneKeys.length ? { kind: "lane", id: laneKeys[0], vertexIndex: null } : null;
      setDirty(false);
      renderAll();
    } catch (err) {
      showAlert("Failed to load zones: " + err.message, "error");
    }
  }

  async function saveZones() {
    clearAlert();
    const activeLanes = Object.keys(state.lanes).filter(function (id) {
      return state.lanes[id].enabled !== false;
    });
    if (activeLanes.length === 0) {
      showAlert("At least one lane must remain enabled before saving.", "error");
      return;
    }
    if (el.btnSave) el.btnSave.disabled = true;
    try {
      const payload = {
        lanes: state.lanes,
        stopline: state.stopline,
        footpath_regions: state.footpath_regions,
      };
      const data = await T.fetchJSON(zonesUrl, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.lanes = data.lanes || state.lanes;
      state.stopline = data.stopline || state.stopline;
      state.footpath_regions = data.footpath_regions || state.footpath_regions;
      setDirty(false);
      renderAll();
      showAlert("Zones saved to config and hot-reloaded into the live pipeline.", "success");
      if (state.overlayMode) {
        setTimeout(loadSnapshot, 350);
      }
    } catch (err) {
      showAlert("Save failed: " + err.message, "error");
    } finally {
      if (el.btnSave) el.btnSave.disabled = false;
    }
  }

  // ------------------------------------------------------------------
  // Control event listeners
  if (el.btnRefresh) el.btnRefresh.addEventListener("click", loadSnapshot);
  if (el.btnOverlay) {
    el.btnOverlay.addEventListener("click", function () {
      setOverlayMode(!state.overlayMode);
    });
  }
  if (el.btnNewLane) el.btnNewLane.addEventListener("click", function () { startDrawing("lane"); });
  if (el.btnNewFootpath) el.btnNewFootpath.addEventListener("click", function () { startDrawing("footpath"); });
  if (el.btnFinishDraw) el.btnFinishDraw.addEventListener("click", finishDrawing);
  if (el.btnCancelDraw) el.btnCancelDraw.addEventListener("click", cancelDrawing);
  if (el.btnReset) el.btnReset.addEventListener("click", loadZones);
  if (el.btnSave) el.btnSave.addEventListener("click", saveZones);

  if (el.stoplineEnabled) {
    el.stoplineEnabled.addEventListener("change", function () {
      state.stopline.enabled = el.stoplineEnabled.checked;
      setDirty(true);
      renderCanvas();
    });
  }
  if (el.stoplineLane) {
    el.stoplineLane.addEventListener("change", function () {
      state.stopline.lane = el.stoplineLane.value;
      setDirty(true);
      renderCanvas();
    });
  }
  if (el.stoplineY) {
    el.stoplineY.addEventListener("input", function () {
      state.stopline.y = clamp01(el.stoplineY.value);
      setDirty(true);
      renderCanvas();
    });
  }
  if (el.btnAddStoplineOverride) {
    el.btnAddStoplineOverride.addEventListener("click", function () {
      const laneIds = Object.keys(state.lanes);
      const nextLane = laneIds.find(function (id) {
        return state.stopline.y_by_lane[id] == null;
      });
      if (!nextLane) {
        showAlert("All configured lanes already have stop line overrides.", "error");
        return;
      }
      state.stopline.y_by_lane[nextLane] = clamp01(state.stopline.y != null ? state.stopline.y : 0.6);
      setDirty(true);
      renderAll();
    });
  }

  // Init
  loadSnapshot();
  loadZones();
})();
