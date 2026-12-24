/* Camera fleet status and live FPS/latency badge bar component. */
(function (global) {
  'use strict';

  var DEFAULT_MIN_FPS = 5;
  var DEFAULT_MAX_LATENCY_MS = 500;

  var OFFLINE_STATUSES = {
    offline: true,
    disconnected: true,
    down: true,
    error: true,
    lost: true,
    stopped: true,
  };

  var DEGRADED_STATUSES = {
    degraded: true,
    warning: true,
    warn: true,
    unstable: true,
    reconnecting: true,
    stale: true,
  };

  var ONLINE_STATUSES = {
    online: true,
    ok: true,
    healthy: true,
    connected: true,
    active: true,
    live: true,
    running: true,
  };

  var LEVEL_LABELS = {
    online: 'Online',
    degraded: 'Degraded',
    offline: 'Offline',
    unknown: 'Unknown',
  };

  function toNonNegativeFinite(value) {
    if (typeof value !== 'number') {
      return null;
    }
    if (!Number.isFinite(value) || value < 0) {
      return null;
    }
    return value;
  }

  function resolveThreshold(value, fallback) {
    var parsed = toNonNegativeFinite(value);
    return parsed === null ? fallback : parsed;
  }

  function formatFps(fps) {
    return fps === null ? '-- fps' : fps.toFixed(1) + ' fps';
  }

  function formatLatency(latencyMs) {
    return latencyMs === null ? '-- ms' : Math.round(latencyMs) + ' ms';
  }

  function normalizeStatus(status) {
    if (typeof status !== 'string') {
      return '';
    }
    return status.trim().toLowerCase();
  }

  function classifyCameraBadge(input) {
    var opts = input && typeof input === 'object' ? input : {};
    var status = normalizeStatus(opts.status);
    var minFps = resolveThreshold(opts.minFps, DEFAULT_MIN_FPS);
    var maxLatencyMs = resolveThreshold(opts.maxLatencyMs, DEFAULT_MAX_LATENCY_MS);
    var fps = toNonNegativeFinite(opts.fps);
    var latencyMs = toNonNegativeFinite(opts.latencyMs);
    var blackFrame = Boolean(opts.blackFrame);
    var frozen = Boolean(opts.frozen);

    var warnings = [];
    if (fps !== null && fps < minFps) {
      warnings.push('Low FPS');
    }
    if (latencyMs !== null && latencyMs > maxLatencyMs) {
      warnings.push('High latency');
    }
    if (blackFrame) {
      warnings.push('Black frame');
    }
    if (frozen) {
      warnings.push('Frozen');
    }

    var level;
    if (OFFLINE_STATUSES[status]) {
      level = 'offline';
    } else if (DEGRADED_STATUSES[status]) {
      level = 'degraded';
    } else if (ONLINE_STATUSES[status]) {
      level = warnings.length > 0 ? 'degraded' : 'online';
    } else if (!status || status === 'unknown') {
      level = warnings.length > 0 ? 'degraded' : 'unknown';
    } else {
      level = warnings.length > 0 ? 'degraded' : 'unknown';
    }

    return {
      level: level,
      label: LEVEL_LABELS[level],
      fpsText: formatFps(fps),
      latencyText: formatLatency(latencyMs),
      warnings: warnings,
    };
  }

  function summarizeFleet(badges) {
    var items = Array.isArray(badges) ? badges : [];
    var counts = {
      total: items.length,
      online: 0,
      degraded: 0,
      offline: 0,
      unknown: 0,
    };

    for (var i = 0; i < items.length; i += 1) {
      var level = items[i] && items[i].level;
      if (level === 'online') {
        counts.online += 1;
      } else if (level === 'degraded') {
        counts.degraded += 1;
      } else if (level === 'offline') {
        counts.offline += 1;
      } else {
        counts.unknown += 1;
      }
    }

    var parts = [counts.online + '/' + counts.total + ' Online'];
    if (counts.degraded > 0) {
      parts.push(counts.degraded + ' Degraded');
    }
    if (counts.offline > 0) {
      parts.push(counts.offline + ' Offline');
    }
    if (counts.unknown > 0) {
      parts.push(counts.unknown + ' Unknown');
    }

    return {
      total: counts.total,
      online: counts.online,
      degraded: counts.degraded,
      offline: counts.offline,
      unknown: counts.unknown,
      text: parts.join(' \u00b7 '),
    };
  }

  function clearChildren(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function addClassName(el, token) {
    if (!el || !token) {
      return;
    }
    if (el.classList && typeof el.classList.add === 'function') {
      el.classList.add(token);
      return;
    }
    var current = typeof el.className === 'string' ? el.className.trim() : '';
    var tokens = current ? current.split(/\s+/) : [];
    if (tokens.indexOf(token) === -1) {
      tokens.push(token);
      el.className = tokens.join(' ');
    }
  }

  function toggleClassName(el, token, enabled) {
    if (!el || !token) {
      return;
    }
    if (el.classList && typeof el.classList.toggle === 'function') {
      el.classList.toggle(token, Boolean(enabled));
      return;
    }
    var current = typeof el.className === 'string' ? el.className.trim() : '';
    var tokens = current ? current.split(/\s+/) : [];
    var idx = tokens.indexOf(token);
    if (enabled && idx === -1) {
      tokens.push(token);
    } else if (!enabled && idx !== -1) {
      tokens.splice(idx, 1);
    }
    el.className = tokens.join(' ');
  }

  function resolveCameraId(camera, index) {
    if (camera && typeof camera === 'object') {
      if (camera.id != null && String(camera.id) !== '') {
        return String(camera.id);
      }
      if (camera.cameraId != null && String(camera.cameraId) !== '') {
        return String(camera.cameraId);
      }
      if (camera.camera_id != null && String(camera.camera_id) !== '') {
        return String(camera.camera_id);
      }
    }
    return 'camera-' + (index + 1);
  }

  function createCameraStatusBar(container, options) {
    if (!container || typeof container.appendChild !== 'function' || typeof container.setAttribute !== 'function') {
      throw new TypeError('createCameraStatusBar requires a valid DOM container element');
    }

    var opts = options && typeof options === 'object' ? options : {};
    var onCameraSelect = typeof opts.onCameraSelect === 'function' ? opts.onCameraSelect : null;
    var defaultMinFps = opts.minFps;
    var defaultMaxLatencyMs = opts.maxLatencyMs;
    var selectedCameraId = opts.selectedCameraId != null ? String(opts.selectedCameraId) : null;

    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      throw new TypeError('createCameraStatusBar requires a document with createElement');
    }

    container.setAttribute('role', 'region');
    container.setAttribute('aria-label', 'Camera status');
    addClassName(container, 'camera-status-bar');
    clearChildren(container);

    var summaryEl = doc.createElement('div');
    summaryEl.className = 'camera-status-summary';
    summaryEl.setAttribute('aria-live', 'polite');
    summaryEl.setAttribute('aria-atomic', 'true');
    summaryEl.setAttribute('data-role', 'fleet-summary');
    summaryEl.textContent = '0/0 Online';

    var listEl = doc.createElement('div');
    listEl.className = 'camera-status-list';
    listEl.setAttribute('role', 'list');
    listEl.setAttribute('aria-label', 'Cameras');

    container.appendChild(summaryEl);
    container.appendChild(listEl);

    var renderedButtons = [];

    function syncSelectedState() {
      for (var i = 0; i < renderedButtons.length; i += 1) {
        var entry = renderedButtons[i];
        var active = selectedCameraId !== null && entry.id === selectedCameraId;
        entry.button.setAttribute('aria-pressed', active ? 'true' : 'false');
        toggleClassName(entry.button, 'is-selected', active);
      }
    }

    function handleSelect(cameraId, cameraRecord) {
      selectedCameraId = cameraId;
      syncSelectedState();
      if (onCameraSelect) {
        onCameraSelect(cameraId, cameraRecord);
      }
    }

    function buildPillElement(cameraRecord, cameraId, badge) {
      var itemEl = doc.createElement('div');
      itemEl.className = 'camera-status-item';
      itemEl.setAttribute('role', 'listitem');

      var btn = doc.createElement('button');
      btn.setAttribute('type', 'button');
      btn.className = 'camera-status-pill camera-status-pill--' + badge.level;
      btn.setAttribute('data-camera-id', cameraId);
      btn.setAttribute('data-status-level', badge.level);

      var isSelected = selectedCameraId !== null && selectedCameraId === cameraId;
      btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
      if (isSelected) {
        addClassName(btn, 'is-selected');
      }

      var ariaParts = [cameraId, badge.label, badge.fpsText, badge.latencyText];
      if (badge.warnings.length > 0) {
        ariaParts.push(badge.warnings.join(', '));
      }
      btn.setAttribute('aria-label', ariaParts.join(', '));

      var dotEl = doc.createElement('span');
      dotEl.className = 'camera-status-dot camera-status-dot--' + badge.level;
      dotEl.setAttribute('aria-hidden', 'true');
      btn.appendChild(dotEl);

      var idEl = doc.createElement('span');
      idEl.className = 'camera-status-id';
      idEl.textContent = cameraId;
      btn.appendChild(idEl);

      var labelEl = doc.createElement('span');
      labelEl.className = 'camera-status-label';
      labelEl.textContent = badge.label;
      btn.appendChild(labelEl);

      var fpsEl = doc.createElement('span');
      fpsEl.className = 'camera-status-fps';
      fpsEl.textContent = badge.fpsText;
      btn.appendChild(fpsEl);

      var latencyEl = doc.createElement('span');
      latencyEl.className = 'camera-status-latency';
      latencyEl.textContent = badge.latencyText;
      btn.appendChild(latencyEl);

      if (badge.warnings.length > 0) {
        var warningsEl = doc.createElement('span');
        warningsEl.className = 'camera-status-warnings';
        for (var w = 0; w < badge.warnings.length; w += 1) {
          var warnBadge = doc.createElement('span');
          warnBadge.className = 'camera-status-warning';
          warnBadge.textContent = badge.warnings[w];
          warningsEl.appendChild(warnBadge);
        }
        btn.appendChild(warningsEl);
      }

      if (typeof btn.addEventListener === 'function') {
        btn.addEventListener('click', function () {
          handleSelect(cameraId, cameraRecord);
        });
        btn.addEventListener('keydown', function (evt) {
          var key = evt && evt.key;
          if (key === 'Enter' || key === ' ' || key === 'Spacebar') {
            if (typeof evt.preventDefault === 'function') {
              evt.preventDefault();
            }
            handleSelect(cameraId, cameraRecord);
          }
        });
      }

      itemEl.appendChild(btn);
      renderedButtons.push({ id: cameraId, button: btn });
      return itemEl;
    }

    function update(cameras) {
      var list = Array.isArray(cameras) ? cameras : [];
      clearChildren(listEl);
      renderedButtons = [];

      var badges = [];
      for (var i = 0; i < list.length; i += 1) {
        var cam = list[i] && typeof list[i] === 'object' ? list[i] : {};
        var camId = resolveCameraId(cam, i);
        var badge = classifyCameraBadge({
          status: cam.status,
          fps: cam.fps,
          minFps: cam.minFps !== undefined ? cam.minFps : defaultMinFps,
          latencyMs: cam.latencyMs !== undefined ? cam.latencyMs : cam.latency_ms,
          maxLatencyMs: cam.maxLatencyMs !== undefined ? cam.maxLatencyMs : defaultMaxLatencyMs,
          blackFrame: cam.blackFrame !== undefined ? cam.blackFrame : cam.black_frame,
          frozen: cam.frozen,
        });
        badges.push(badge);
        listEl.appendChild(buildPillElement(cam, camId, badge));
      }

      var summary = summarizeFleet(badges);
      summaryEl.textContent = summary.text;

      if (list.length === 0) {
        var emptyEl = doc.createElement('div');
        emptyEl.className = 'camera-status-empty';
        emptyEl.textContent = 'No cameras available';
        listEl.appendChild(emptyEl);
      }

      return summary;
    }

    function setSelectedCameraId(cameraId) {
      selectedCameraId = cameraId != null ? String(cameraId) : null;
      syncSelectedState();
    }

    function getSelectedCameraId() {
      return selectedCameraId;
    }

    function destroy() {
      renderedButtons = [];
      clearChildren(container);
    }

    return {
      update: update,
      setSelectedCameraId: setSelectedCameraId,
      getSelectedCameraId: getSelectedCameraId,
      destroy: destroy,
    };
  }

  var api = {
    DEFAULT_MIN_FPS: DEFAULT_MIN_FPS,
    DEFAULT_MAX_LATENCY_MS: DEFAULT_MAX_LATENCY_MS,
    classifyCameraBadge: classifyCameraBadge,
    summarizeFleet: summarizeFleet,
    createCameraStatusBar: createCameraStatusBar,
  };

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (global && typeof global === 'object') {
    global.TrafficCameraStatusBar = api;
  }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));
