/* Persistent video upload & analysis job history store and accessible UI panel. */
(function (root) {
  'use strict';

  var DEFAULT_STORAGE_KEY = 'smart_traffic_upload_history';
  var DEFAULT_MAX_ENTRIES = 50;
  var VALID_STATUSES = ['queued', 'processing', 'completed', 'failed'];

  var STATUS_LABELS = {
    queued: 'Queued',
    processing: 'Processing',
    completed: 'Completed',
    failed: 'Failed',
  };

  function isValidStatus(value) {
    return VALID_STATUSES.indexOf(value) !== -1;
  }

  function clampProgress(value, fallback) {
    var base = typeof fallback === 'number' && isFinite(fallback) ? fallback : 0;
    if (value === undefined || value === null || value === '') {
      return Math.min(100, Math.max(0, Math.round(base)));
    }
    var num = Number(value);
    if (num === Infinity) return 100;
    if (num === -Infinity) return 0;
    if (isNaN(num)) {
      return Math.min(100, Math.max(0, Math.round(base)));
    }
    return Math.min(100, Math.max(0, Math.round(num)));
  }

  function cloneValue(value) {
    if (value === null || value === undefined || typeof value !== 'object') {
      return value;
    }
    if (Array.isArray(value)) {
      return value.map(cloneValue);
    }
    var out = {};
    var keys = Object.keys(value);
    for (var i = 0; i < keys.length; i += 1) {
      out[keys[i]] = cloneValue(value[keys[i]]);
    }
    return out;
  }

  function cloneEntry(entry) {
    return {
      jobId: entry.jobId,
      filename: entry.filename,
      status: entry.status,
      progress: entry.progress,
      uploadedAt: entry.uploadedAt,
      summary: cloneValue(entry.summary),
      error: entry.error,
    };
  }

  function normalizeJob(input, existing) {
    if (!input || typeof input !== 'object') {
      throw new TypeError('Upload history job must be an object');
    }
    var rawId = input.jobId !== undefined && input.jobId !== null
      ? String(input.jobId).trim()
      : (existing ? existing.jobId : '');
    if (!rawId) {
      throw new TypeError('Upload history job requires a non-empty jobId');
    }

    var status;
    if (input.status !== undefined && input.status !== null) {
      status = isValidStatus(input.status)
        ? input.status
        : (existing ? existing.status : 'queued');
    } else {
      status = existing ? existing.status : 'queued';
    }

    var defaultProgress = existing
      ? existing.progress
      : (status === 'completed' ? 100 : 0);
    var progress = input.progress !== undefined
      ? clampProgress(input.progress, defaultProgress)
      : clampProgress(defaultProgress, 0);

    var filename;
    if (input.filename !== undefined && input.filename !== null) {
      filename = String(input.filename);
    } else if (existing) {
      filename = existing.filename;
    } else {
      filename = 'Untitled video';
    }

    var uploadedAt;
    if (input.uploadedAt !== undefined && input.uploadedAt !== null) {
      uploadedAt = String(input.uploadedAt);
    } else if (existing) {
      uploadedAt = existing.uploadedAt;
    } else {
      uploadedAt = new Date().toISOString();
    }

    var summary;
    if (input.summary !== undefined) {
      summary = input.summary === null ? null : cloneValue(input.summary);
    } else if (existing) {
      summary = cloneValue(existing.summary);
    } else {
      summary = null;
    }

    var error;
    if (input.error !== undefined) {
      error = input.error === null ? null : String(input.error);
    } else if (existing) {
      error = existing.error;
    } else {
      error = null;
    }

    return {
      jobId: rawId,
      filename: filename,
      status: status,
      progress: progress,
      uploadedAt: uploadedAt,
      summary: summary,
      error: error,
    };
  }

  function normalizeMaxEntries(value) {
    var num = Number(value);
    if (!isFinite(num) || num < 1) {
      return DEFAULT_MAX_ENTRIES;
    }
    return Math.floor(num);
  }

  function hasStorageApi(storage) {
    return Boolean(
      storage &&
      typeof storage.getItem === 'function' &&
      typeof storage.setItem === 'function'
    );
  }

  function createUploadHistoryStore(options) {
    var opts = options && typeof options === 'object' ? options : {};
    var storage = hasStorageApi(opts.storage) ? opts.storage : null;
    var storageKey = typeof opts.storageKey === 'string' && opts.storageKey.trim()
      ? opts.storageKey
      : DEFAULT_STORAGE_KEY;
    var maxEntries = normalizeMaxEntries(
      opts.maxEntries !== undefined ? opts.maxEntries : DEFAULT_MAX_ENTRIES
    );

    var entries = [];
    var listeners = [];

    function loadFromStorage() {
      if (!storage) {
        return [];
      }
      var raw = null;
      try {
        raw = storage.getItem(storageKey);
      } catch (_readErr) {
        return [];
      }
      if (!raw || typeof raw !== 'string') {
        return [];
      }
      var parsed;
      try {
        parsed = JSON.parse(raw);
      } catch (_parseErr) {
        return [];
      }
      if (!Array.isArray(parsed)) {
        return [];
      }
      var loaded = [];
      var seen = Object.create(null);
      for (var i = 0; i < parsed.length && loaded.length < maxEntries; i += 1) {
        try {
          var item = normalizeJob(parsed[i], null);
          if (!seen[item.jobId]) {
            seen[item.jobId] = true;
            loaded.push(item);
          }
        } catch (_itemErr) {
          /* Skip malformed stored record. */
        }
      }
      return loaded;
    }

    function persist() {
      if (!storage) {
        return false;
      }
      try {
        storage.setItem(storageKey, JSON.stringify(entries));
        return true;
      } catch (_writeErr) {
        /* Graceful fallback to in-memory on QuotaExceededError or security errors. */
        return false;
      }
    }

    function clearStorage() {
      if (!storage) {
        return false;
      }
      try {
        if (typeof storage.removeItem === 'function') {
          storage.removeItem(storageKey);
        } else {
          storage.setItem(storageKey, '[]');
        }
        return true;
      } catch (_removeErr) {
        return false;
      }
    }

    function notify() {
      var snapshot = getAll();
      var currentListeners = listeners.slice();
      for (var i = 0; i < currentListeners.length; i += 1) {
        currentListeners[i](snapshot);
      }
    }

    function findIndexById(jobId) {
      var id = String(jobId == null ? '' : jobId).trim();
      if (!id) return -1;
      for (var i = 0; i < entries.length; i += 1) {
        if (entries[i].jobId === id) {
          return i;
        }
      }
      return -1;
    }

    function getAll() {
      return entries.map(cloneEntry);
    }

    function getById(jobId) {
      var idx = findIndexById(jobId);
      return idx === -1 ? null : cloneEntry(entries[idx]);
    }

    function upsert(job) {
      if (!job || typeof job !== 'object') {
        throw new TypeError('Upload history job must be an object');
      }
      var idx = findIndexById(job.jobId);
      var existing = idx === -1 ? null : entries[idx];
      var normalized = normalizeJob(job, existing);
      if (idx !== -1) {
        entries[idx] = normalized;
      } else {
        entries.unshift(normalized);
        if (entries.length > maxEntries) {
          entries = entries.slice(0, maxEntries);
        }
      }
      persist();
      notify();
      return cloneEntry(normalized);
    }

    function remove(jobId) {
      var idx = findIndexById(jobId);
      if (idx === -1) {
        return false;
      }
      entries.splice(idx, 1);
      persist();
      notify();
      return true;
    }

    function clear() {
      entries = [];
      clearStorage();
      notify();
    }

    function subscribe(fn) {
      if (typeof fn !== 'function') {
        return function () {};
      }
      listeners.push(fn);
      var active = true;
      return function unsubscribe() {
        if (!active) return;
        active = false;
        var idx = listeners.indexOf(fn);
        if (idx !== -1) {
          listeners.splice(idx, 1);
        }
      };
    }

    entries = loadFromStorage();

    return {
      upsert: upsert,
      getAll: getAll,
      getById: getById,
      remove: remove,
      clear: clear,
      subscribe: subscribe,
    };
  }

  function formatSummary(summary) {
    if (summary === null || summary === undefined) {
      return '';
    }
    if (typeof summary === 'string') {
      return summary;
    }
    if (typeof summary === 'object') {
      var parts = [];
      if (summary.frames_processed !== undefined) {
        parts.push(String(summary.frames_processed) + ' frames');
      }
      if (summary.detections_total !== undefined) {
        parts.push(String(summary.detections_total) + ' detections');
      }
      if (summary.violations_total !== undefined) {
        parts.push(String(summary.violations_total) + ' violations');
      }
      if (parts.length > 0) {
        return parts.join(' \u00b7 ');
      }
      var keys = Object.keys(summary);
      for (var i = 0; i < keys.length; i += 1) {
        parts.push(keys[i] + ': ' + String(summary[keys[i]]));
      }
      return parts.join(' \u00b7 ');
    }
    return String(summary);
  }

  function formatTimestamp(iso) {
    if (!iso) return '\u2014';
    var parsed = new Date(iso);
    if (isNaN(parsed.getTime())) {
      return String(iso);
    }
    try {
      return parsed.toLocaleTimeString([], {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      });
    } catch (_err) {
      return String(iso);
    }
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function createUploadHistoryPanel(container, store, options) {
    if (!container) {
      throw new TypeError('Upload history panel requires a container element');
    }
    if (!store || typeof store.getAll !== 'function') {
      throw new TypeError('Upload history panel requires a valid store');
    }
    var opts = options && typeof options === 'object' ? options : {};
    var onInspect = typeof opts.onInspect === 'function' ? opts.onInspect : null;
    var onRetry = typeof opts.onRetry === 'function' ? opts.onRetry : null;
    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      throw new TypeError('Upload history panel requires a document with createElement');
    }

    function createTextEl(tag, className, text) {
      var el = doc.createElement(tag);
      if (className) {
        el.className = className;
      }
      if (text !== undefined && text !== null) {
        el.textContent = String(text);
      }
      return el;
    }

    function statusBadgeClass(status) {
      var base = 'badge upload-history-status status-' + status;
      if (status === 'completed') return base + ' badge-live';
      if (status === 'processing') return base + ' badge-paused';
      return base;
    }

    function render(jobs) {
      var items = Array.isArray(jobs) ? jobs : store.getAll();
      clearChildren(container);

      var region = doc.createElement('section');
      region.className = 'upload-history-panel';
      region.setAttribute('role', 'region');
      region.setAttribute('aria-label', 'Upload History');

      var head = createTextEl('div', 'panel-head', null);
      var title = createTextEl('h2', null, 'Upload History');
      var countText = items.length === 1 ? '1 job' : String(items.length) + ' jobs';
      var countBadge = createTextEl('span', 'badge upload-history-count', countText);
      head.appendChild(title);
      head.appendChild(countBadge);
      region.appendChild(head);

      if (items.length === 0) {
        var empty = createTextEl(
          'p',
          'muted upload-history-empty',
          'No upload jobs recorded yet.'
        );
        region.appendChild(empty);
        container.appendChild(region);
        return region;
      }

      var wrap = createTextEl('div', 'table-wrap', null);
      var table = createTextEl('table', 'data-table upload-history-table', null);

      var thead = doc.createElement('thead');
      var headRow = doc.createElement('tr');
      var headers = ['File', 'Status', 'Progress', 'Uploaded', 'Actions'];
      for (var h = 0; h < headers.length; h += 1) {
        var th = createTextEl('th', null, headers[h]);
        th.setAttribute('scope', 'col');
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      var tbody = doc.createElement('tbody');
      for (var i = 0; i < items.length; i += 1) {
        (function (job) {
          var tr = doc.createElement('tr');
          tr.setAttribute('data-job-id', job.jobId);

          /* File cell */
          var fileTd = doc.createElement('td');
          var nameEl = createTextEl('span', 'upload-history-filename', job.filename);
          fileTd.appendChild(nameEl);
          var summaryText = formatSummary(job.summary);
          if (summaryText) {
            fileTd.appendChild(createTextEl('div', 'small muted upload-history-summary', summaryText));
          }
          if (job.error) {
            fileTd.appendChild(createTextEl('div', 'small upload-history-error', job.error));
          }
          tr.appendChild(fileTd);

          /* Status badge cell */
          var statusTd = doc.createElement('td');
          var badge = createTextEl(
            'span',
            statusBadgeClass(job.status),
            STATUS_LABELS[job.status] || job.status
          );
          badge.setAttribute('data-status', job.status);
          statusTd.appendChild(badge);
          tr.appendChild(statusTd);

          /* Progressbar cell */
          var progressTd = doc.createElement('td');
          var track = createTextEl('div', 'progress upload-history-progress', null);
          track.setAttribute('role', 'progressbar');
          track.setAttribute('aria-label', 'Upload progress for ' + job.filename);
          track.setAttribute('aria-valuemin', '0');
          track.setAttribute('aria-valuemax', '100');
          track.setAttribute('aria-valuenow', String(job.progress));
          track.setAttribute('aria-valuetext', String(job.progress) + '%');

          var fill = createTextEl('div', 'progress-bar', null);
          if (fill.style) {
            fill.style.width = String(job.progress) + '%';
          }
          track.appendChild(fill);
          progressTd.appendChild(track);
          progressTd.appendChild(
            createTextEl('span', 'small muted upload-history-progress-text', String(job.progress) + '%')
          );
          tr.appendChild(progressTd);

          /* Uploaded timestamp cell */
          var timeTd = doc.createElement('td');
          timeTd.appendChild(
            createTextEl('span', 'small muted upload-history-time', formatTimestamp(job.uploadedAt))
          );
          tr.appendChild(timeTd);

          /* Actions cell */
          var actionsTd = doc.createElement('td');
          var actionsWrap = createTextEl('div', 'upload-history-actions', null);

          var inspectBtn = createTextEl('button', 'btn btn-small upload-history-inspect', 'Inspect');
          inspectBtn.setAttribute('type', 'button');
          inspectBtn.setAttribute('data-action', 'inspect');
          inspectBtn.setAttribute('data-job-id', job.jobId);
          inspectBtn.setAttribute('aria-label', 'Inspect ' + job.filename);
          inspectBtn.addEventListener('click', function () {
            if (onInspect) {
              onInspect(cloneEntry(job));
            }
          });
          actionsWrap.appendChild(inspectBtn);

          var retryBtn = createTextEl('button', 'btn btn-small btn-ghost upload-history-retry', 'Retry');
          retryBtn.setAttribute('type', 'button');
          retryBtn.setAttribute('data-action', 'retry');
          retryBtn.setAttribute('data-job-id', job.jobId);
          retryBtn.setAttribute('aria-label', 'Retry ' + job.filename);
          retryBtn.addEventListener('click', function () {
            if (onRetry) {
              onRetry(cloneEntry(job));
            }
          });
          actionsWrap.appendChild(retryBtn);

          actionsTd.appendChild(actionsWrap);
          tr.appendChild(actionsTd);

          tbody.appendChild(tr);
        })(items[i]);
      }

      table.appendChild(tbody);
      wrap.appendChild(table);
      region.appendChild(wrap);
      container.appendChild(region);
      return region;
    }

    var unsubscribe = typeof store.subscribe === 'function'
      ? store.subscribe(function (jobs) { render(jobs); })
      : function () {};

    render(store.getAll());

    return {
      render: function () {
        return render(store.getAll());
      },
      destroy: function () {
        unsubscribe();
        clearChildren(container);
      },
    };
  }

  var api = {
    DEFAULT_STORAGE_KEY: DEFAULT_STORAGE_KEY,
    DEFAULT_MAX_ENTRIES: DEFAULT_MAX_ENTRIES,
    VALID_STATUSES: VALID_STATUSES.slice(),
    createUploadHistoryStore: createUploadHistoryStore,
    createUploadHistoryPanel: createUploadHistoryPanel,
  };

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.TrafficUploadHistory = api;
  }
})(typeof window !== 'undefined' ? window : typeof globalThis !== 'undefined' ? globalThis : this);
