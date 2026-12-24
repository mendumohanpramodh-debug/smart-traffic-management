/* Command-center incident feed component: pure filtering/sorting and safe DOM renderer. */
(function (root) {
  'use strict';

  var DEFAULT_LIMIT = 100;
  var VALID_KINDS = Object.freeze(['violation', 'signal', 'emergency', 'system']);
  var VALID_SEVERITIES = Object.freeze(['info', 'warning', 'high', 'critical']);

  function normalizeText(value) {
    if (value === null || value === undefined) {
      return '';
    }
    return String(value).trim();
  }

  function normalizeFilterValue(value) {
    var text = normalizeText(value).toLowerCase();
    if (!text || text === 'all') {
      return '';
    }
    return text;
  }

  function sanitizeToken(value, fallback) {
    var cleaned = normalizeText(value).toLowerCase().replace(/[^a-z0-9_-]/g, '');
    return cleaned || fallback;
  }

  function parseTimestamp(value) {
    if (value === null || value === undefined || value === '') {
      return NaN;
    }
    if (value instanceof Date) {
      var dateMs = value.getTime();
      return Number.isFinite(dateMs) ? dateMs : NaN;
    }
    if (typeof value === 'number') {
      return Number.isFinite(value) ? value : NaN;
    }
    if (typeof value === 'string') {
      var trimmed = value.trim();
      if (!trimmed) {
        return NaN;
      }
      if (/^-?\d+(\.\d+)?$/.test(trimmed)) {
        var numeric = Number(trimmed);
        return Number.isFinite(numeric) ? numeric : NaN;
      }
      var parsed = Date.parse(trimmed);
      return Number.isFinite(parsed) ? parsed : NaN;
    }
    return NaN;
  }

  function formatTimestamp(value) {
    if (value === null || value === undefined || value === '') {
      return '—';
    }
    if (value instanceof Date) {
      return Number.isNaN(value.getTime()) ? '—' : value.toISOString();
    }
    return String(value);
  }

  function resolveLimit(limit, fallback) {
    var defaultVal = typeof fallback === 'number' && Number.isFinite(fallback) && fallback >= 0
      ? Math.floor(fallback)
      : DEFAULT_LIMIT;
    if (limit === null || limit === undefined || limit === '') {
      return defaultVal;
    }
    var numeric = Number(limit);
    if (!Number.isFinite(numeric) || numeric < 0) {
      return defaultVal;
    }
    return Math.floor(numeric);
  }

  function filterIncidents(incidents, filters) {
    if (!Array.isArray(incidents)) {
      return [];
    }

    var opts = filters && typeof filters === 'object' ? filters : {};
    var kindFilter = normalizeFilterValue(opts.kind);
    var severityFilter = normalizeFilterValue(opts.severity);
    var laneFilter = normalizeFilterValue(opts.lane);
    var searchFilter = normalizeText(opts.search).toLowerCase();
    var limit = resolveLimit(opts.limit, DEFAULT_LIMIT);

    if (limit === 0) {
      return [];
    }

    var matched = [];
    for (var i = 0; i < incidents.length; i += 1) {
      var item = incidents[i];
      if (!item || typeof item !== 'object') {
        continue;
      }

      if (kindFilter) {
        var itemKind = normalizeText(item.kind).toLowerCase();
        if (itemKind !== kindFilter) {
          continue;
        }
      }

      if (severityFilter) {
        var itemSeverity = normalizeText(item.severity).toLowerCase();
        if (itemSeverity !== severityFilter) {
          continue;
        }
      }

      if (laneFilter) {
        var itemLane = normalizeText(item.lane).toLowerCase();
        if (itemLane !== laneFilter) {
          continue;
        }
      }

      if (searchFilter) {
        var titleText = normalizeText(item.title).toLowerCase();
        var messageText = normalizeText(item.message).toLowerCase();
        var laneText = normalizeText(item.lane).toLowerCase();
        if (
          titleText.indexOf(searchFilter) === -1 &&
          messageText.indexOf(searchFilter) === -1 &&
          laneText.indexOf(searchFilter) === -1
        ) {
          continue;
        }
      }

      matched.push({
        item: item,
        ts: parseTimestamp(item.timestamp),
        index: i,
      });
    }

    matched.sort(function (a, b) {
      var aValid = Number.isFinite(a.ts);
      var bValid = Number.isFinite(b.ts);
      if (aValid && bValid) {
        if (b.ts !== a.ts) {
          return b.ts - a.ts;
        }
        return a.index - b.index;
      }
      if (aValid && !bValid) {
        return -1;
      }
      if (!aValid && bValid) {
        return 1;
      }
      return a.index - b.index;
    });

    var result = [];
    var count = Math.min(matched.length, limit);
    for (var j = 0; j < count; j += 1) {
      result.push(matched[j].item);
    }
    return result;
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function hasValidId(item) {
    return Boolean(item && item.id !== undefined && item.id !== null && String(item.id).trim() !== '');
  }

  function createIncidentFeed(container, options) {
    if (!container || typeof container.appendChild !== 'function') {
      throw new TypeError('createIncidentFeed requires a valid DOM container element');
    }

    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      throw new TypeError('createIncidentFeed requires a document with createElement');
    }

    var opts = options && typeof options === 'object' ? options : {};
    var maxItems = resolveLimit(opts.maxItems, DEFAULT_LIMIT);
    var onSelect = typeof opts.onSelect === 'function' ? opts.onSelect : null;

    var incidents = [];
    var filters = {};

    var listEl = doc.createElement('ul');
    listEl.className = 'incident-feed-list';
    listEl.setAttribute('role', 'log');
    listEl.setAttribute('aria-live', 'polite');
    listEl.setAttribute('aria-relevant', 'additions text');

    clearChildren(container);
    container.appendChild(listEl);

    function upsertIncident(item) {
      if (!item || typeof item !== 'object') {
        return;
      }
      if (hasValidId(item)) {
        var targetId = String(item.id);
        for (var i = 0; i < incidents.length; i += 1) {
          if (hasValidId(incidents[i]) && String(incidents[i].id) === targetId) {
            incidents[i] = item;
            return;
          }
        }
      }
      incidents.push(item);
    }

    function getFilteredIncidents() {
      var effectiveFilters = {
        kind: filters.kind,
        severity: filters.severity,
        lane: filters.lane,
        search: filters.search,
        limit: filters.limit !== undefined && filters.limit !== null ? filters.limit : maxItems,
      };
      return filterIncidents(incidents, effectiveFilters);
    }

    function createIncidentItemElement(incident) {
      var li = doc.createElement('li');
      li.className = 'incident-feed-item';
      li.setAttribute('tabindex', '0');

      var severityRaw = normalizeText(incident.severity) || 'info';
      var severityClass = sanitizeToken(severityRaw, 'info');
      var kindRaw = normalizeText(incident.kind) || 'system';
      var kindClass = sanitizeToken(kindRaw, 'system');
      var laneRaw = normalizeText(incident.lane) || '—';
      var titleRaw = normalizeText(incident.title);
      var messageRaw = normalizeText(incident.message);
      var timestampText = formatTimestamp(incident.timestamp);

      li.setAttribute('data-severity', severityClass);
      li.setAttribute('data-kind', kindClass);
      if (hasValidId(incident)) {
        li.setAttribute('data-incident-id', String(incident.id));
      }

      var header = doc.createElement('div');
      header.className = 'incident-feed-item-header';

      var severityBadge = doc.createElement('span');
      severityBadge.className = 'incident-severity-badge incident-severity--' + severityClass;
      severityBadge.textContent = severityRaw.toUpperCase();
      header.appendChild(severityBadge);

      var kindEl = doc.createElement('span');
      kindEl.className = 'incident-kind';
      kindEl.textContent = kindRaw;
      header.appendChild(kindEl);

      var laneEl = doc.createElement('span');
      laneEl.className = 'incident-lane';
      laneEl.textContent = laneRaw;
      header.appendChild(laneEl);

      var timeEl = doc.createElement('time');
      timeEl.className = 'incident-timestamp';
      if (typeof incident.timestamp === 'string' && incident.timestamp.trim()) {
        timeEl.setAttribute('datetime', incident.timestamp.trim());
      }
      timeEl.textContent = timestampText;
      header.appendChild(timeEl);

      li.appendChild(header);

      if (titleRaw) {
        var titleEl = doc.createElement('div');
        titleEl.className = 'incident-title';
        titleEl.textContent = titleRaw;
        li.appendChild(titleEl);
      }

      var messageEl = doc.createElement('p');
      messageEl.className = 'incident-message';
      messageEl.textContent = messageRaw;
      li.appendChild(messageEl);

      if (onSelect) {
        li.addEventListener('click', function () {
          onSelect(incident);
        });
        li.addEventListener('keydown', function (event) {
          if (event && (event.key === 'Enter' || event.keyCode === 13)) {
            if (typeof event.preventDefault === 'function') {
              event.preventDefault();
            }
            onSelect(incident);
          }
        });
      }

      return li;
    }

    function render() {
      clearChildren(listEl);
      var visible = getFilteredIncidents();

      if (visible.length === 0) {
        var emptyItem = doc.createElement('li');
        emptyItem.className = 'incident-feed-empty';
        emptyItem.setAttribute('data-empty-state', 'true');
        emptyItem.textContent = 'No incidents match the current filters.';
        listEl.appendChild(emptyItem);
        return visible;
      }

      for (var i = 0; i < visible.length; i += 1) {
        listEl.appendChild(createIncidentItemElement(visible[i]));
      }
      return visible;
    }

    function setIncidents(list) {
      incidents = [];
      if (Array.isArray(list)) {
        for (var i = 0; i < list.length; i += 1) {
          upsertIncident(list[i]);
        }
      }
      return render();
    }

    function addIncident(item) {
      upsertIncident(item);
      return render();
    }

    function setFilters(partialFilters) {
      if (partialFilters && typeof partialFilters === 'object') {
        var keys = Object.keys(partialFilters);
        for (var i = 0; i < keys.length; i += 1) {
          filters[keys[i]] = partialFilters[keys[i]];
        }
      }
      return render();
    }

    render();

    return {
      listElement: listEl,
      setIncidents: setIncidents,
      addIncident: addIncident,
      setFilters: setFilters,
      getFilteredIncidents: getFilteredIncidents,
      render: render,
    };
  }

  var api = {
    DEFAULT_LIMIT: DEFAULT_LIMIT,
    VALID_KINDS: VALID_KINDS,
    VALID_SEVERITIES: VALID_SEVERITIES,
    filterIncidents: filterIncidents,
    createIncidentFeed: createIncidentFeed,
  };

  if (typeof window !== 'undefined') {
    window.TrafficIncidentFeed = api;
  } else if (root && typeof root === 'object') {
    root.TrafficIncidentFeed = api;
  }

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this));
