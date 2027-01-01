/* System Diagnostics & Runtime Health Modal/Panel Controller.
 * Zero external dependencies, strict CSP compliant (script-src 'self').
 */
(function (root) {
  'use strict';

  function isPlainObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }

  function asNonEmptyString(value) {
    if (typeof value === 'string') {
      var trimmed = value.trim();
      return trimmed.length > 0 ? trimmed : null;
    }
    if (typeof value === 'number' && Number.isFinite(value)) {
      return String(value);
    }
    return null;
  }

  function asBooleanOrNull(value) {
    if (typeof value === 'boolean') {
      return value;
    }
    return null;
  }

  function pad2(num) {
    return num < 10 ? '0' + String(num) : String(num);
  }

  /**
   * Formats an uptime duration in seconds into a compact human-readable string
   * (e.g. 8104 -> "2h 15m 04s").
   */
  function formatUptime(seconds) {
    if (seconds === null || seconds === undefined || seconds === '') {
      return 'unknown';
    }
    var num = Number(seconds);
    if (!Number.isFinite(num) || num < 0) {
      return 'unknown';
    }
    var totalSeconds = Math.floor(num);
    var days = Math.floor(totalSeconds / 86400);
    var hours = Math.floor((totalSeconds % 86400) / 3600);
    var minutes = Math.floor((totalSeconds % 3600) / 60);
    var secs = totalSeconds % 60;

    if (days > 0) {
      return days + 'd ' + pad2(hours) + 'h ' + pad2(minutes) + 'm ' + pad2(secs) + 's';
    }
    if (hours > 0) {
      return hours + 'h ' + pad2(minutes) + 'm ' + pad2(secs) + 's';
    }
    if (minutes > 0) {
      return minutes + 'm ' + pad2(secs) + 's';
    }
    return secs + 's';
  }

  /**
   * Defense-in-depth client-side URL credential redaction.
   * Strips any user:pass@ or user@ userinfo from URLs while preserving host/path.
   */
  function redactCameraSource(rawSource) {
    var str = asNonEmptyString(rawSource);
    if (!str) {
      return 'unknown';
    }
    var redacted = str.replace(
      /([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^\/\s?#]+)/g,
      function (match, scheme, authority) {
        var atIndex = authority.lastIndexOf('@');
        if (atIndex === -1) {
          return match;
        }
        return scheme + '[REDACTED]@' + authority.slice(atIndex + 1);
      }
    );
    // Also redact bare scheme-less user:pass@host strings if present.
    redacted = redacted.replace(
      /(^|[\s,])([^\/\s:@,]+:[^\/\s@,]+)@([^\s,]+)/g,
      '$1[REDACTED]@$3'
    );
    return redacted;
  }

  function extractDatabase(statusObj) {
    var rawDb = isPlainObject(statusObj.database)
      ? statusObj.database
      : (isPlainObject(statusObj.db) ? statusObj.db : statusObj.database);

    if (typeof rawDb === 'boolean') {
      return { reachable: rawDb, integrityOk: rawDb };
    }
    if (!isPlainObject(rawDb)) {
      return { reachable: null, integrityOk: null };
    }

    var reachable = asBooleanOrNull(rawDb.reachable);
    if (reachable === null) {
      reachable = asBooleanOrNull(rawDb.ok);
    }
    if (reachable === null) {
      reachable = asBooleanOrNull(rawDb.ping);
    }

    var integrityOk = asBooleanOrNull(rawDb.integrityOk);
    if (integrityOk === null) {
      integrityOk = asBooleanOrNull(rawDb.integrity_ok);
    }
    if (integrityOk === null && typeof rawDb.integrity === 'string') {
      var integrityStr = rawDb.integrity.trim().toLowerCase();
      if (integrityStr === 'ok' || integrityStr === 'passed') {
        integrityOk = true;
      } else if (integrityStr) {
        integrityOk = false;
      }
    }

    return {
      reachable: reachable,
      integrityOk: integrityOk
    };
  }

  function extractWorker(statusObj) {
    var rawWorker = statusObj.worker;
    if (typeof rawWorker === 'boolean') {
      return {
        running: rawWorker,
        mode: asNonEmptyString(statusObj.mode) || (rawWorker ? 'live' : 'stopped')
      };
    }
    if (!isPlainObject(rawWorker)) {
      return {
        running: null,
        mode: asNonEmptyString(statusObj.mode) || 'unknown'
      };
    }

    var running = asBooleanOrNull(rawWorker.running);
    var mode = asNonEmptyString(rawWorker.mode) || asNonEmptyString(statusObj.mode);
    if (!mode) {
      if (running === true) {
        mode = 'live';
      } else if (running === false) {
        mode = 'stopped';
      } else {
        mode = 'unknown';
      }
    }

    return {
      running: running,
      mode: mode
    };
  }

  function extractActiveLanesCount(statusObj) {
    var direct = statusObj.activeLanesCount !== undefined
      ? statusObj.activeLanesCount
      : statusObj.active_lanes_count;
    if (typeof direct === 'number' && Number.isFinite(direct) && direct >= 0) {
      return Math.floor(direct);
    }

    var activeLanes = statusObj.activeLanes !== undefined
      ? statusObj.activeLanes
      : statusObj.active_lanes;
    if (Array.isArray(activeLanes)) {
      return activeLanes.length;
    }
    if (typeof activeLanes === 'number' && Number.isFinite(activeLanes) && activeLanes >= 0) {
      return Math.floor(activeLanes);
    }

    if (isPlainObject(statusObj.signals) && isPlainObject(statusObj.signals.signals)) {
      return Object.keys(statusObj.signals.signals).length;
    }

    if (Array.isArray(statusObj.lanes)) {
      return statusObj.lanes.length;
    }
    if (typeof statusObj.lanes === 'number' && Number.isFinite(statusObj.lanes) && statusObj.lanes >= 0) {
      return Math.floor(statusObj.lanes);
    }

    return 0;
  }

  function extractUptimeSeconds(statusObj, versionObj) {
    var candidates = [
      statusObj.uptime_seconds,
      statusObj.uptimeSeconds,
      statusObj.uptime,
      isPlainObject(statusObj.worker) ? statusObj.worker.uptime_seconds : undefined,
      isPlainObject(statusObj.worker) ? statusObj.worker.uptimeSeconds : undefined,
      versionObj.uptime_seconds,
      versionObj.uptimeSeconds
    ];
    for (var i = 0; i < candidates.length; i += 1) {
      if (candidates[i] !== undefined && candidates[i] !== null && candidates[i] !== '') {
        var parsed = Number(candidates[i]);
        if (Number.isFinite(parsed) && parsed >= 0) {
          return parsed;
        }
      }
    }
    return null;
  }

  function resolveOverallStatus(statusObj, database, worker) {
    var rawStatus = asNonEmptyString(statusObj.status)
      || asNonEmptyString(statusObj.overall_status)
      || asNonEmptyString(statusObj.health);
    var normalizedRaw = rawStatus ? rawStatus.toLowerCase() : null;

    var hasFailingCheck = (
      database.reachable === false ||
      database.integrityOk === false ||
      worker.running === false
    );

    if (hasFailingCheck) {
      return 'degraded';
    }

    if (
      normalizedRaw === 'degraded' ||
      normalizedRaw === 'not_ready' ||
      normalizedRaw === 'unhealthy' ||
      normalizedRaw === 'error' ||
      normalizedRaw === 'down' ||
      normalizedRaw === 'warning' ||
      normalizedRaw === 'idle'
    ) {
      return 'degraded';
    }

    if (
      normalizedRaw === 'ok' ||
      normalizedRaw === 'healthy' ||
      normalizedRaw === 'ready' ||
      normalizedRaw === 'running' ||
      normalizedRaw === 'up'
    ) {
      return 'ok';
    }

    var hasAnyKnownCheck = (
      database.reachable !== null ||
      database.integrityOk !== null ||
      worker.running !== null
    );
    if (hasAnyKnownCheck) {
      return 'ok';
    }

    return 'unknown';
  }

  /**
   * Pure normalizer for status and version payloads.
   */
  function normalizeDiagnosticsPayload(statusPayload, versionPayload) {
    var statusObj = isPlainObject(statusPayload) ? statusPayload : {};
    var versionObj = isPlainObject(versionPayload) ? versionPayload : {};

    var version = asNonEmptyString(versionObj.version)
      || asNonEmptyString(versionObj.app_version)
      || asNonEmptyString(statusObj.version)
      || asNonEmptyString(statusObj.app_version)
      || 'unknown';

    var pythonVersion = asNonEmptyString(versionObj.python_version)
      || asNonEmptyString(versionObj.pythonVersion)
      || asNonEmptyString(versionObj.python)
      || asNonEmptyString(statusObj.python_version)
      || asNonEmptyString(statusObj.pythonVersion)
      || (isPlainObject(statusObj.runtime) ? asNonEmptyString(statusObj.runtime.python_version) : null)
      || 'unknown';

    var uptimeSeconds = extractUptimeSeconds(statusObj, versionObj);
    var uptimeFormatted = formatUptime(uptimeSeconds);

    var database = extractDatabase(statusObj);
    var worker = extractWorker(statusObj);
    var activeLanesCount = extractActiveLanesCount(statusObj);

    var rawCameraSource = statusObj.camera_source !== undefined
      ? statusObj.camera_source
      : (statusObj.cameraSource !== undefined
        ? statusObj.cameraSource
        : (isPlainObject(statusObj.worker) && statusObj.worker.camera_source !== undefined
          ? statusObj.worker.camera_source
          : (isPlainObject(statusObj.worker) && statusObj.worker.source !== undefined
            ? statusObj.worker.source
            : statusObj.source)));
    var cameraSource = redactCameraSource(rawCameraSource);

    var overallStatus = resolveOverallStatus(statusObj, database, worker);

    var checks = [
      {
        name: 'Database Reachable',
        ok: database.reachable === true,
        detail: database.reachable === true
          ? 'Connected'
          : (database.reachable === false ? 'Unreachable' : 'Unknown')
      },
      {
        name: 'Database Integrity',
        ok: database.integrityOk === true,
        detail: database.integrityOk === true
          ? 'Verified'
          : (database.integrityOk === false ? 'Integrity check failed' : 'Unknown')
      },
      {
        name: 'Video Worker',
        ok: worker.running === true,
        detail: worker.running === true
          ? 'Running (' + worker.mode + ')'
          : (worker.running === false ? 'Stopped (' + worker.mode + ')' : 'Unknown')
      },
      {
        name: 'Active Lanes',
        ok: activeLanesCount > 0,
        detail: activeLanesCount + (activeLanesCount === 1 ? ' lane configured' : ' lanes configured')
      }
    ];

    var bundleObject = {
      status: overallStatus,
      version: version,
      pythonVersion: pythonVersion,
      uptimeFormatted: uptimeFormatted,
      database: {
        reachable: database.reachable,
        integrityOk: database.integrityOk
      },
      worker: {
        running: worker.running,
        mode: worker.mode
      },
      activeLanesCount: activeLanesCount,
      cameraSource: cameraSource,
      checks: checks
    };

    return {
      status: overallStatus,
      version: version,
      pythonVersion: pythonVersion,
      uptimeFormatted: uptimeFormatted,
      database: bundleObject.database,
      worker: bundleObject.worker,
      activeLanesCount: activeLanesCount,
      cameraSource: cameraSource,
      checks: checks,
      copyableBundle: JSON.stringify(bundleObject, null, 2)
    };
  }

  function clearChildren(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function statusLabel(status) {
    if (status === 'ok') {
      return 'HEALTHY';
    }
    if (status === 'degraded') {
      return 'DEGRADED';
    }
    return 'UNKNOWN';
  }

  /**
   * Creates an accessible, CSP-safe diagnostics view controller inside `container`.
   */
  function createDiagnosticsView(container, options) {
    if (!container || typeof container.appendChild !== 'function') {
      throw new TypeError('createDiagnosticsView requires a valid DOM container element');
    }

    var opts = isPlainObject(options) ? options : {};
    var onRefresh = typeof opts.onRefresh === 'function' ? opts.onRefresh : null;
    var onCopy = typeof opts.onCopy === 'function' ? opts.onCopy : null;

    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      throw new Error('DOM document with createElement is required');
    }

    var state = {
      loading: false,
      error: '',
      latest: null,
      copyFeedback: ''
    };

    clearChildren(container);

    var region = doc.createElement('section');
    region.className = 'diagnostics-panel';
    region.setAttribute('role', 'region');
    region.setAttribute('aria-label', 'System Diagnostics');
    region.setAttribute('aria-busy', 'false');

    // Header: title, status badge, actions
    var header = doc.createElement('div');
    header.className = 'diagnostics-header';

    var titleGroup = doc.createElement('div');
    titleGroup.className = 'diagnostics-title-group';

    var heading = doc.createElement('h2');
    heading.className = 'diagnostics-title';
    heading.textContent = 'System Diagnostics';

    var statusBadge = doc.createElement('span');
    statusBadge.className = 'diagnostics-badge diagnostics-badge--unknown';
    statusBadge.setAttribute('data-status', 'unknown');
    statusBadge.textContent = 'UNKNOWN';

    titleGroup.appendChild(heading);
    titleGroup.appendChild(statusBadge);

    var actions = doc.createElement('div');
    actions.className = 'diagnostics-actions';

    var refreshBtn = doc.createElement('button');
    refreshBtn.type = 'button';
    refreshBtn.className = 'btn btn-ghost diagnostics-refresh-btn';
    refreshBtn.setAttribute('data-action', 'refresh');
    refreshBtn.textContent = 'Refresh';

    var copyBtn = doc.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btn btn-primary diagnostics-copy-btn';
    copyBtn.setAttribute('data-action', 'copy');
    copyBtn.disabled = true;
    copyBtn.textContent = 'Copy Diagnostics';

    actions.appendChild(refreshBtn);
    actions.appendChild(copyBtn);

    header.appendChild(titleGroup);
    header.appendChild(actions);

    // Loading status indicator
    var loadingBanner = doc.createElement('div');
    loadingBanner.className = 'diagnostics-loading';
    loadingBanner.setAttribute('role', 'status');
    loadingBanner.setAttribute('aria-live', 'polite');
    loadingBanner.hidden = true;
    loadingBanner.textContent = '';

    // Error alert banner
    var errorBanner = doc.createElement('div');
    errorBanner.className = 'diagnostics-error';
    errorBanner.setAttribute('role', 'alert');
    errorBanner.hidden = true;
    errorBanner.textContent = '';

    // Copy feedback status
    var feedbackBanner = doc.createElement('div');
    feedbackBanner.className = 'diagnostics-feedback';
    feedbackBanner.setAttribute('role', 'status');
    feedbackBanner.setAttribute('aria-live', 'polite');
    feedbackBanner.hidden = true;
    feedbackBanner.textContent = '';

    // Runtime metadata list
    var metaList = doc.createElement('dl');
    metaList.className = 'diagnostics-meta';

    // Health checks list
    var checksHeading = doc.createElement('h3');
    checksHeading.className = 'diagnostics-subheading';
    checksHeading.textContent = 'Health Checks';

    var checksList = doc.createElement('ul');
    checksList.className = 'diagnostics-checks';

    region.appendChild(header);
    region.appendChild(loadingBanner);
    region.appendChild(errorBanner);
    region.appendChild(feedbackBanner);
    region.appendChild(metaList);
    region.appendChild(checksHeading);
    region.appendChild(checksList);
    container.appendChild(region);

    function appendMetaRow(label, value) {
      var row = doc.createElement('div');
      row.className = 'diagnostics-meta-row';

      var dt = doc.createElement('dt');
      dt.className = 'diagnostics-meta-label';
      dt.textContent = label;

      var dd = doc.createElement('dd');
      dd.className = 'diagnostics-meta-value';
      dd.textContent = value;

      row.appendChild(dt);
      row.appendChild(dd);
      metaList.appendChild(row);
    }

    function renderData(normalized) {
      statusBadge.className = 'diagnostics-badge diagnostics-badge--' + normalized.status;
      statusBadge.setAttribute('data-status', normalized.status);
      statusBadge.textContent = statusLabel(normalized.status);

      clearChildren(metaList);
      appendMetaRow('App Version', normalized.version);
      appendMetaRow('Python Version', normalized.pythonVersion);
      appendMetaRow('Uptime', normalized.uptimeFormatted);
      appendMetaRow('Worker Mode', normalized.worker.mode);
      appendMetaRow('Active Lanes', String(normalized.activeLanesCount));
      appendMetaRow('Camera Source', normalized.cameraSource);

      clearChildren(checksList);
      for (var i = 0; i < normalized.checks.length; i += 1) {
        var check = normalized.checks[i];
        var item = doc.createElement('li');
        item.className = 'diagnostics-check-item ' + (check.ok ? 'diagnostics-check--ok' : 'diagnostics-check--fail');
        item.setAttribute('data-check-ok', check.ok ? 'true' : 'false');

        var badge = doc.createElement('span');
        badge.className = 'diagnostics-check-badge';
        badge.textContent = check.ok ? 'PASS' : 'FAIL';

        var nameSpan = doc.createElement('span');
        nameSpan.className = 'diagnostics-check-name';
        nameSpan.textContent = check.name;

        var detailSpan = doc.createElement('span');
        detailSpan.className = 'diagnostics-check-detail';
        detailSpan.textContent = check.detail;

        item.appendChild(badge);
        item.appendChild(nameSpan);
        item.appendChild(detailSpan);
        checksList.appendChild(item);
      }

      copyBtn.disabled = false;
    }

    refreshBtn.addEventListener('click', function () {
      if (state.loading || refreshBtn.disabled) {
        return;
      }
      if (onRefresh) {
        onRefresh();
      }
    });

    copyBtn.addEventListener('click', function () {
      if (!state.latest || copyBtn.disabled) {
        return;
      }
      var bundle = state.latest.copyableBundle;
      if (onCopy) {
        onCopy(bundle);
      } else if (
        typeof navigator !== 'undefined' &&
        navigator &&
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === 'function'
      ) {
        navigator.clipboard.writeText(bundle);
      }
      state.copyFeedback = 'Diagnostics bundle copied.';
      feedbackBanner.textContent = state.copyFeedback;
      feedbackBanner.hidden = false;
    });

    function setLoading(isLoading) {
      state.loading = Boolean(isLoading);
      region.setAttribute('aria-busy', state.loading ? 'true' : 'false');
      refreshBtn.disabled = state.loading;
      loadingBanner.hidden = !state.loading;
      loadingBanner.textContent = state.loading ? 'Refreshing diagnostics...' : '';
    }

    function setError(message) {
      var text = message === null || message === undefined ? '' : String(message).trim();
      state.error = text;
      if (text) {
        errorBanner.textContent = text;
        errorBanner.hidden = false;
      } else {
        errorBanner.textContent = '';
        errorBanner.hidden = true;
      }
    }

    function update(statusPayload, versionPayload) {
      var normalized = normalizeDiagnosticsPayload(statusPayload, versionPayload);
      state.latest = normalized;
      setLoading(false);
      setError('');
      feedbackBanner.hidden = true;
      feedbackBanner.textContent = '';
      renderData(normalized);
      return normalized;
    }

    function getLatestBundle() {
      return state.latest ? state.latest.copyableBundle : null;
    }

    return {
      update: update,
      setLoading: setLoading,
      setError: setError,
      getLatestBundle: getLatestBundle
    };
  }

  var api = {
    normalizeDiagnosticsPayload: normalizeDiagnosticsPayload,
    createDiagnosticsView: createDiagnosticsView,
    formatUptime: formatUptime,
    redactCameraSource: redactCameraSource
  };

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (typeof window !== 'undefined' && window) {
    window.TrafficDiagnosticsModal = api;
  } else if (root && typeof root === 'object') {
    root.TrafficDiagnosticsModal = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this));
