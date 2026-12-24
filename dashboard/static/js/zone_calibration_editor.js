/* Interactive in-browser lane-polygon and stop-line calibration editor.
 * Zero external dependencies, strict CSP compliant (DOM APIs only).
 */
(function (root) {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";
  var EPSILON = 1e-12;
  var MIN_POLYGON_AREA = 0.001;
  var MIN_VERTICES = 3;
  var DEFAULT_MAX_HISTORY = 30;
  var DEFAULT_WIDTH = 640;
  var DEFAULT_HEIGHT = 360;
  var DEFAULT_STEP = 0.01;
  var DEFAULT_LARGE_STEP = 0.05;

  var LANE_PALETTE = [
    "#38bdf8",
    "#34d399",
    "#fbbf24",
    "#f472b6",
    "#a78bfa",
    "#fb923c",
  ];

  function isFiniteNumber(value) {
    return typeof value === "number" && Number.isFinite(value);
  }

  function clamp01(value) {
    if (value < 0) return 0;
    if (value > 1) return 1;
    return value;
  }

  function roundCoord(value) {
    return Math.round(value * 1e6) / 1e6;
  }

  function extractPoint(point) {
    if (Array.isArray(point) && point.length >= 2) {
      return { x: point[0], y: point[1] };
    }
    if (point && typeof point === "object") {
      return { x: point.x, y: point.y };
    }
    return null;
  }

  function normalizePoint(point) {
    var pt = extractPoint(point);
    if (!pt || !isFiniteNumber(pt.x) || !isFiniteNumber(pt.y)) {
      throw new TypeError("Point must have finite numeric coordinates");
    }
    return [roundCoord(clamp01(pt.x)), roundCoord(clamp01(pt.y))];
  }

  function clonePoints(points) {
    var out = [];
    for (var i = 0; i < points.length; i += 1) {
      out.push([points[i][0], points[i][1]]);
    }
    return out;
  }

  function cloneSnapshot(snapshot) {
    var lanesCopy = {};
    var laneKeys = Object.keys(snapshot.lanes);
    for (var i = 0; i < laneKeys.length; i += 1) {
      var key = laneKeys[i];
      lanesCopy[key] = clonePoints(snapshot.lanes[key]);
    }
    var stoplinesCopy = {};
    var stopKeys = Object.keys(snapshot.stoplines);
    for (var j = 0; j < stopKeys.length; j += 1) {
      var stopKey = stopKeys[j];
      stoplinesCopy[stopKey] = snapshot.stoplines[stopKey];
    }
    return {
      activeLane: snapshot.activeLane,
      lanes: lanesCopy,
      stoplines: stoplinesCopy,
    };
  }

  function extractLanePoints(laneDef) {
    if (Array.isArray(laneDef)) {
      return laneDef;
    }
    if (laneDef && typeof laneDef === "object" && Array.isArray(laneDef.region)) {
      return laneDef.region;
    }
    return null;
  }

  function polygonArea(points) {
    if (!Array.isArray(points) || points.length < MIN_VERTICES) {
      return 0;
    }
    var coords = [];
    for (var i = 0; i < points.length; i += 1) {
      var pt = extractPoint(points[i]);
      if (!pt || !isFiniteNumber(pt.x) || !isFiniteNumber(pt.y)) {
        return 0;
      }
      coords.push(pt);
    }
    var sum = 0;
    var n = coords.length;
    for (var j = 0; j < n; j += 1) {
      var curr = coords[j];
      var next = coords[(j + 1) % n];
      sum += curr.x * next.y - next.x * curr.y;
    }
    return Math.abs(sum) * 0.5;
  }

  function orient(p, q, r) {
    return (q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x);
  }

  function onSegment(p, q, r) {
    return (
      r.x >= Math.min(p.x, q.x) - EPSILON &&
      r.x <= Math.max(p.x, q.x) + EPSILON &&
      r.y >= Math.min(p.y, q.y) - EPSILON &&
      r.y <= Math.max(p.y, q.y) + EPSILON
    );
  }

  function segmentsIntersect(a, b, c, d) {
    var pa = extractPoint(a);
    var pb = extractPoint(b);
    var pc = extractPoint(c);
    var pd = extractPoint(d);
    if (
      !pa ||
      !pb ||
      !pc ||
      !pd ||
      !isFiniteNumber(pa.x) ||
      !isFiniteNumber(pa.y) ||
      !isFiniteNumber(pb.x) ||
      !isFiniteNumber(pb.y) ||
      !isFiniteNumber(pc.x) ||
      !isFiniteNumber(pc.y) ||
      !isFiniteNumber(pd.x) ||
      !isFiniteNumber(pd.y)
    ) {
      return false;
    }

    var o1 = orient(pa, pb, pc);
    var o2 = orient(pa, pb, pd);
    var o3 = orient(pc, pd, pa);
    var o4 = orient(pc, pd, pb);

    if (
      ((o1 > EPSILON && o2 < -EPSILON) || (o1 < -EPSILON && o2 > EPSILON)) &&
      ((o3 > EPSILON && o4 < -EPSILON) || (o3 < -EPSILON && o4 > EPSILON))
    ) {
      return true;
    }

    if (Math.abs(o1) <= EPSILON && onSegment(pa, pb, pc)) return true;
    if (Math.abs(o2) <= EPSILON && onSegment(pa, pb, pd)) return true;
    if (Math.abs(o3) <= EPSILON && onSegment(pc, pd, pa)) return true;
    if (Math.abs(o4) <= EPSILON && onSegment(pc, pd, pb)) return true;

    return false;
  }

  function isSelfIntersecting(points) {
    if (!Array.isArray(points) || points.length < 4) {
      return false;
    }
    var n = points.length;
    for (var i = 0; i < n; i += 1) {
      var a = points[i];
      var b = points[(i + 1) % n];
      for (var j = i + 1; j < n; j += 1) {
        if (j === i || j === (i + 1) % n || (j + 1) % n === i) {
          continue;
        }
        var c = points[j];
        var d = points[(j + 1) % n];
        if (segmentsIntersect(a, b, c, d)) {
          return true;
        }
      }
    }
    return false;
  }

  function validateCalibration(config) {
    var errors = [];
    if (!config || typeof config !== "object" || Array.isArray(config)) {
      return { valid: false, errors: ["Calibration config must be an object"] };
    }

    if (!config.lanes || typeof config.lanes !== "object" || Array.isArray(config.lanes)) {
      errors.push("Calibration config must include a lanes object");
    } else {
      var laneNames = Object.keys(config.lanes);
      if (laneNames.length === 0) {
        errors.push("Calibration config must define at least one lane");
      }
      for (var i = 0; i < laneNames.length; i += 1) {
        var laneName = laneNames[i];
        var pts = extractLanePoints(config.lanes[laneName]);
        if (!Array.isArray(pts)) {
          errors.push("Lane '" + laneName + "' must be an array of points or contain a region array");
          continue;
        }
        if (pts.length < MIN_VERTICES) {
          errors.push(
            "Lane '" + laneName + "' must have at least " + MIN_VERTICES + " vertices"
          );
        }
        var allFinite = true;
        for (var j = 0; j < pts.length; j += 1) {
          var pt = extractPoint(pts[j]);
          if (!pt || !isFiniteNumber(pt.x) || !isFiniteNumber(pt.y)) {
            allFinite = false;
            errors.push("Lane '" + laneName + "' vertex " + j + " has non-finite coordinates");
          } else if (pt.x < 0 || pt.x > 1 || pt.y < 0 || pt.y > 1) {
            errors.push("Lane '" + laneName + "' vertex " + j + " is out of bounds [0, 1]");
          }
        }
        if (allFinite && pts.length >= MIN_VERTICES) {
          var area = polygonArea(pts);
          if (area < MIN_POLYGON_AREA) {
            errors.push(
              "Lane '" +
                laneName +
                "' polygon area (" +
                area.toFixed(6) +
                ") must be at least " +
                MIN_POLYGON_AREA
            );
          }
          if (isSelfIntersecting(pts)) {
            errors.push("Lane '" + laneName + "' polygon is self-intersecting");
          }
        }
      }
    }

    if (config.stoplines !== undefined && config.stoplines !== null) {
      if (typeof config.stoplines !== "object" || Array.isArray(config.stoplines)) {
        errors.push("Calibration stoplines must be an object");
      } else {
        var stopLanes = Object.keys(config.stoplines);
        for (var k = 0; k < stopLanes.length; k += 1) {
          var stopLane = stopLanes[k];
          var rawVal = config.stoplines[stopLane];
          var yVal =
            rawVal && typeof rawVal === "object" && !Array.isArray(rawVal)
              ? rawVal.y
              : rawVal;
          if (!isFiniteNumber(yVal) || yVal < 0 || yVal > 1) {
            errors.push(
              "Stopline for lane '" + stopLane + "' must be a finite number in [0, 1]"
            );
          }
        }
      }
    }

    return {
      valid: errors.length === 0,
      errors: errors,
    };
  }

  function createZoneCalibrationEditor(initialConfig, options) {
    var opts = options && typeof options === "object" ? options : {};
    var maxHistory =
      isFiniteNumber(opts.maxHistory) && opts.maxHistory >= 1
        ? Math.floor(opts.maxHistory)
        : DEFAULT_MAX_HISTORY;

    var cfg = initialConfig && typeof initialConfig === "object" ? initialConfig : {};
    var initialLanes = {};
    if (cfg.lanes && typeof cfg.lanes === "object" && !Array.isArray(cfg.lanes)) {
      var laneKeys = Object.keys(cfg.lanes);
      for (var i = 0; i < laneKeys.length; i += 1) {
        var laneKey = laneKeys[i];
        var rawPts = extractLanePoints(cfg.lanes[laneKey]) || [];
        var normalizedPts = [];
        for (var p = 0; p < rawPts.length; p += 1) {
          normalizedPts.push(normalizePoint(rawPts[p]));
        }
        initialLanes[laneKey] = normalizedPts;
      }
    }

    var initialStoplines = {};
    if (cfg.stoplines && typeof cfg.stoplines === "object" && !Array.isArray(cfg.stoplines)) {
      var stopKeys = Object.keys(cfg.stoplines);
      for (var s = 0; s < stopKeys.length; s += 1) {
        var stopKey = stopKeys[s];
        var rawY = cfg.stoplines[stopKey];
        var yNum =
          rawY && typeof rawY === "object" && !Array.isArray(rawY) ? rawY.y : rawY;
        if (isFiniteNumber(yNum)) {
          initialStoplines[stopKey] = roundCoord(clamp01(yNum));
        }
      }
    }

    var initialLaneNames = Object.keys(initialLanes);
    var state = {
      activeLane:
        typeof cfg.activeLane === "string" && Object.prototype.hasOwnProperty.call(initialLanes, cfg.activeLane)
          ? cfg.activeLane
          : initialLaneNames.length > 0
            ? initialLaneNames[0]
            : null,
      lanes: initialLanes,
      stoplines: initialStoplines,
    };

    var past = [];
    var future = [];
    var listeners = [];

    function ensureLane(lane) {
      if (typeof lane !== "string" || !Object.prototype.hasOwnProperty.call(state.lanes, lane)) {
        throw new Error("Unknown lane: " + String(lane));
      }
    }

    function pushHistory() {
      past.push(cloneSnapshot(state));
      if (past.length > maxHistory) {
        past.shift();
      }
      future = [];
    }

    function getState() {
      var snap = cloneSnapshot(state);
      return {
        activeLane: snap.activeLane,
        lanes: snap.lanes,
        stoplines: snap.stoplines,
        canUndo: past.length > 0,
        canRedo: future.length > 0,
        validation: validateCalibration({ lanes: snap.lanes, stoplines: snap.stoplines }),
      };
    }

    function notify() {
      var snapshot = getState();
      var currentListeners = listeners.slice();
      for (var i = 0; i < currentListeners.length; i += 1) {
        currentListeners[i](snapshot);
      }
    }

    function setActiveLane(lane) {
      if (lane === null) {
        if (state.activeLane !== null) {
          state.activeLane = null;
          notify();
        }
        return true;
      }
      ensureLane(lane);
      if (state.activeLane !== lane) {
        state.activeLane = lane;
        notify();
      }
      return true;
    }

    function getActiveLane() {
      return state.activeLane;
    }

    function addVertex(lane, point, index) {
      ensureLane(lane);
      var normalized = normalizePoint(point);
      pushHistory();
      var pts = state.lanes[lane];
      if (
        typeof index === "number" &&
        Number.isInteger(index) &&
        index >= 0 &&
        index <= pts.length
      ) {
        pts.splice(index, 0, normalized);
      } else {
        pts.push(normalized);
      }
      notify();
      return clonePoints(pts);
    }

    function moveVertex(lane, index, point, moveOptions) {
      ensureLane(lane);
      var pts = state.lanes[lane];
      if (!Number.isInteger(index) || index < 0 || index >= pts.length) {
        throw new RangeError("Vertex index out of range: " + String(index));
      }
      var normalized = normalizePoint(point);
      var recordHistory = !(moveOptions && moveOptions.recordHistory === false);
      if (recordHistory) {
        pushHistory();
      }
      pts[index] = normalized;
      notify();
      return [normalized[0], normalized[1]];
    }

    function removeVertex(lane, index) {
      ensureLane(lane);
      var pts = state.lanes[lane];
      if (!Number.isInteger(index) || index < 0 || index >= pts.length) {
        return false;
      }
      if (pts.length <= MIN_VERTICES) {
        return false;
      }
      pushHistory();
      pts.splice(index, 1);
      notify();
      return true;
    }

    function setStopline(lane, y) {
      if (typeof lane !== "string" || lane.length === 0) {
        throw new TypeError("Lane name must be a non-empty string");
      }
      if (!isFiniteNumber(y)) {
        throw new TypeError("Stopline y must be a finite number");
      }
      var clamped = roundCoord(clamp01(y));
      pushHistory();
      state.stoplines[lane] = clamped;
      notify();
      return clamped;
    }

    function undo() {
      if (past.length === 0) {
        return false;
      }
      future.push(cloneSnapshot(state));
      state = past.pop();
      notify();
      return true;
    }

    function redo() {
      if (future.length === 0) {
        return false;
      }
      past.push(cloneSnapshot(state));
      if (past.length > maxHistory) {
        past.shift();
      }
      state = future.pop();
      notify();
      return true;
    }

    function validate() {
      return validateCalibration({
        lanes: state.lanes,
        stoplines: state.stoplines,
      });
    }

    function exportJSON(pretty) {
      var snap = cloneSnapshot(state);
      var payload = {
        lanes: snap.lanes,
        stoplines: snap.stoplines,
      };
      return pretty === false ? JSON.stringify(payload) : JSON.stringify(payload, null, 2);
    }

    function subscribe(listener) {
      if (typeof listener !== "function") {
        throw new TypeError("Subscriber must be a function");
      }
      listeners.push(listener);
      return function unsubscribe() {
        var idx = listeners.indexOf(listener);
        if (idx !== -1) {
          listeners.splice(idx, 1);
        }
      };
    }

    return {
      getState: getState,
      getActiveLane: getActiveLane,
      setActiveLane: setActiveLane,
      selectLane: setActiveLane,
      addVertex: addVertex,
      moveVertex: moveVertex,
      removeVertex: removeVertex,
      setStopline: setStopline,
      undo: undo,
      redo: redo,
      validate: validate,
      exportJSON: exportJSON,
      subscribe: subscribe,
    };
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function mountZoneCalibrationEditor(container, editor, options) {
    if (!container || typeof container.appendChild !== "function") {
      throw new TypeError("Container must be a DOM element");
    }
    if (!editor || typeof editor.getState !== "function") {
      throw new TypeError("Editor instance is required");
    }

    var opts = options && typeof options === "object" ? options : {};
    var width = isFiniteNumber(opts.width) && opts.width > 0 ? opts.width : DEFAULT_WIDTH;
    var height = isFiniteNumber(opts.height) && opts.height > 0 ? opts.height : DEFAULT_HEIGHT;
    var step = isFiniteNumber(opts.step) && opts.step > 0 ? opts.step : DEFAULT_STEP;
    var largeStep =
      isFiniteNumber(opts.largeStep) && opts.largeStep > 0 ? opts.largeStep : DEFAULT_LARGE_STEP;

    var doc = container.ownerDocument || (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElementNS !== "function") {
      throw new Error("SVG DOM document.createElementNS is required");
    }

    var svg = doc.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "zce-svg");
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("role", "group");
    svg.setAttribute("aria-label", "Lane zone and stop-line calibration editor");

    var dragState = null;

    function clientToNormalized(event) {
      var rect =
        typeof svg.getBoundingClientRect === "function"
          ? svg.getBoundingClientRect()
          : { left: 0, top: 0, width: width, height: height };
      var rectW = rect && rect.width > 0 ? rect.width : width;
      var rectH = rect && rect.height > 0 ? rect.height : height;
      var rectLeft = rect && isFiniteNumber(rect.left) ? rect.left : 0;
      var rectTop = rect && isFiniteNumber(rect.top) ? rect.top : 0;
      var clientX = isFiniteNumber(event.clientX) ? event.clientX : 0;
      var clientY = isFiniteNumber(event.clientY) ? event.clientY : 0;
      return [
        clamp01((clientX - rectLeft) / rectW),
        clamp01((clientY - rectTop) / rectH),
      ];
    }

    function handlePointerMove(event) {
      if (!dragState) return;
      var pt = clientToNormalized(event);
      editor.moveVertex(dragState.lane, dragState.index, pt, {
        recordHistory: !dragState.moved,
      });
      dragState.moved = true;
    }

    function handlePointerUp() {
      dragState = null;
    }

    function makePolygonClickHandler(laneName) {
      return function () {
        editor.setActiveLane(laneName);
      };
    }

    function makeHandlePointerDown(laneName, vertexIndex) {
      return function (event) {
        if (event && typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        editor.setActiveLane(laneName);
        dragState = { lane: laneName, index: vertexIndex, moved: false };
      };
    }

    function makeHandleKeyDown(laneName, vertexIndex) {
      return function (event) {
        if (!event || !event.key) return;
        var st = editor.getState();
        var pts = st.lanes[laneName];
        if (!pts || !pts[vertexIndex]) return;
        var current = pts[vertexIndex];
        var delta = event.shiftKey ? largeStep : step;
        var dx = 0;
        var dy = 0;

        if (event.key === "ArrowLeft") {
          dx = -delta;
        } else if (event.key === "ArrowRight") {
          dx = delta;
        } else if (event.key === "ArrowUp") {
          dy = -delta;
        } else if (event.key === "ArrowDown") {
          dy = delta;
        } else if (event.key === "Delete" || event.key === "Backspace") {
          if (typeof event.preventDefault === "function") {
            event.preventDefault();
          }
          editor.removeVertex(laneName, vertexIndex);
          return;
        } else {
          return;
        }

        if (typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        editor.moveVertex(laneName, vertexIndex, [current[0] + dx, current[1] + dy]);
      };
    }

    function render(stateArg) {
      var st = stateArg || editor.getState();
      clearChildren(svg);

      var polygonsGroup = doc.createElementNS(SVG_NS, "g");
      polygonsGroup.setAttribute("class", "zce-polygons");
      svg.appendChild(polygonsGroup);

      var stoplinesGroup = doc.createElementNS(SVG_NS, "g");
      stoplinesGroup.setAttribute("class", "zce-stoplines");
      svg.appendChild(stoplinesGroup);

      var handlesGroup = doc.createElementNS(SVG_NS, "g");
      handlesGroup.setAttribute("class", "zce-handles");
      svg.appendChild(handlesGroup);

      var laneNames = Object.keys(st.lanes);
      for (var i = 0; i < laneNames.length; i += 1) {
        var laneName = laneNames[i];
        var pts = st.lanes[laneName];
        var color = LANE_PALETTE[i % LANE_PALETTE.length];
        var isActive = st.activeLane === laneName;

        var pointPairs = [];
        for (var p = 0; p < pts.length; p += 1) {
          pointPairs.push(
            (pts[p][0] * width).toFixed(2) + "," + (pts[p][1] * height).toFixed(2)
          );
        }

        var poly = doc.createElementNS(SVG_NS, "polygon");
        poly.setAttribute("class", isActive ? "zce-polygon is-active" : "zce-polygon");
        poly.setAttribute("data-lane", laneName);
        poly.setAttribute("points", pointPairs.join(" "));
        poly.setAttribute("fill", color);
        poly.setAttribute("fill-opacity", isActive ? "0.28" : "0.14");
        poly.setAttribute("stroke", color);
        poly.setAttribute("stroke-width", isActive ? "2.5" : "1.5");
        if (typeof poly.addEventListener === "function") {
          poly.addEventListener("click", makePolygonClickHandler(laneName));
        }
        polygonsGroup.appendChild(poly);

        for (var v = 0; v < pts.length; v += 1) {
          var vx = pts[v][0];
          var vy = pts[v][1];
          var circle = doc.createElementNS(SVG_NS, "circle");
          circle.setAttribute("class", isActive ? "zce-handle is-active" : "zce-handle");
          circle.setAttribute("role", "slider");
          circle.setAttribute("tabindex", "0");
          circle.setAttribute("data-lane", laneName);
          circle.setAttribute("data-vertex-index", String(v));
          circle.setAttribute("cx", (vx * width).toFixed(2));
          circle.setAttribute("cy", (vy * height).toFixed(2));
          circle.setAttribute("r", isActive ? "6" : "4.5");
          circle.setAttribute("fill", "#0f172a");
          circle.setAttribute("stroke", color);
          circle.setAttribute("stroke-width", "2");
          circle.setAttribute(
            "aria-label",
            "Lane " + laneName + " vertex " + (v + 1)
          );
          circle.setAttribute("aria-valuemin", "0");
          circle.setAttribute("aria-valuemax", "1");
          circle.setAttribute("aria-valuenow", String(roundCoord(vx)));
          circle.setAttribute(
            "aria-valuetext",
            "x=" + vx.toFixed(3) + ", y=" + vy.toFixed(3)
          );

          if (typeof circle.addEventListener === "function") {
            circle.addEventListener("pointerdown", makeHandlePointerDown(laneName, v));
            circle.addEventListener("mousedown", makeHandlePointerDown(laneName, v));
            circle.addEventListener("keydown", makeHandleKeyDown(laneName, v));
          }
          handlesGroup.appendChild(circle);
        }
      }

      var stopLanes = Object.keys(st.stoplines);
      for (var s = 0; s < stopLanes.length; s += 1) {
        var stopLane = stopLanes[s];
        var yNorm = st.stoplines[stopLane];
        var yPx = (yNorm * height).toFixed(2);
        var line = doc.createElementNS(SVG_NS, "line");
        line.setAttribute("class", "zce-stopline");
        line.setAttribute("data-stopline-lane", stopLane);
        line.setAttribute("x1", "0");
        line.setAttribute("x2", String(width));
        line.setAttribute("y1", yPx);
        line.setAttribute("y2", yPx);
        line.setAttribute("stroke", "#ef4444");
        line.setAttribute("stroke-width", "2");
        line.setAttribute("stroke-dasharray", "6 4");
        stoplinesGroup.appendChild(line);
      }
    }

    if (typeof svg.addEventListener === "function") {
      svg.addEventListener("pointermove", handlePointerMove);
      svg.addEventListener("mousemove", handlePointerMove);
      svg.addEventListener("pointerup", handlePointerUp);
      svg.addEventListener("mouseup", handlePointerUp);
    }

    container.appendChild(svg);
    render(editor.getState());
    var unsubscribe = editor.subscribe(render);

    function destroy() {
      unsubscribe();
      dragState = null;
      if (typeof svg.removeEventListener === "function") {
        svg.removeEventListener("pointermove", handlePointerMove);
        svg.removeEventListener("mousemove", handlePointerMove);
        svg.removeEventListener("pointerup", handlePointerUp);
        svg.removeEventListener("mouseup", handlePointerUp);
      }
      if (svg.parentNode && typeof svg.parentNode.removeChild === "function") {
        svg.parentNode.removeChild(svg);
      } else if (typeof container.removeChild === "function") {
        container.removeChild(svg);
      }
    }

    return {
      svg: svg,
      render: render,
      destroy: destroy,
    };
  }

  var api = {
    polygonArea: polygonArea,
    segmentsIntersect: segmentsIntersect,
    isSelfIntersecting: isSelfIntersecting,
    validateCalibration: validateCalibration,
    createZoneCalibrationEditor: createZoneCalibrationEditor,
    mountZoneCalibrationEditor: mountZoneCalibrationEditor,
  };

  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
  if (typeof window !== "undefined" && window) {
    window.TrafficZoneCalibrationEditor = api;
  } else if (root && typeof root === "object") {
    root.TrafficZoneCalibrationEditor = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
