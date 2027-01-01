/* Operator violation evidence gallery and triage workflow. */
(function (root) {
  'use strict';

  var STATUS = Object.freeze({
    PENDING: 'pending',
    CONFIRMED: 'confirmed',
    DISMISSED: 'dismissed',
  });

  var VALID_STATUSES = Object.freeze([
    STATUS.PENDING,
    STATUS.CONFIRMED,
    STATUS.DISMISSED,
  ]);

  var DECISION_STATUSES = Object.freeze([
    STATUS.CONFIRMED,
    STATUS.DISMISSED,
  ]);

  function normalizeStatus(value) {
    if (typeof value !== 'string') {
      return STATUS.PENDING;
    }
    var lower = value.trim().toLowerCase();
    if (lower === STATUS.CONFIRMED) {
      return STATUS.CONFIRMED;
    }
    if (lower === STATUS.DISMISSED) {
      return STATUS.DISMISSED;
    }
    return STATUS.PENDING;
  }

  function isDecisionStatus(value) {
    if (typeof value !== 'string') {
      return false;
    }
    var lower = value.trim().toLowerCase();
    return lower === STATUS.CONFIRMED || lower === STATUS.DISMISSED;
  }

  function isSafeEvidenceUrl(url) {
    if (typeof url !== 'string' || url.length === 0) {
      return false;
    }
    if (url !== url.trim()) {
      return false;
    }
    // Reject ASCII control characters.
    for (var i = 0; i < url.length; i += 1) {
      var code = url.charCodeAt(i);
      if (code < 0x20 || code === 0x7f) {
        return false;
      }
    }
    // Must be a relative root path starting with a single '/'.
    if (url.charAt(0) !== '/' || url.charAt(1) === '/') {
      return false;
    }
    // Reject backslashes which some browsers normalize into slashes.
    if (url.indexOf('\\') !== -1) {
      return false;
    }
    // Reject parent-directory traversal segments.
    var pathOnly = url.split(/[?#]/)[0];
    if (/(^|\/)\.\.(\/|$)/.test(pathOnly)) {
      return false;
    }
    return true;
  }

  function getLaneValue(item) {
    if (!item || typeof item !== 'object') {
      return '';
    }
    var raw = item.lane_id != null ? item.lane_id : item.lane;
    return raw == null ? '' : String(raw);
  }

  function getEvidenceUrl(item) {
    if (!item || typeof item !== 'object') {
      return '';
    }
    var candidates = [
      item.evidenceUrl,
      item.evidence_url,
      item.snapshot,
      item.imageUrl,
      item.image_url,
    ];
    for (var i = 0; i < candidates.length; i += 1) {
      if (typeof candidates[i] === 'string' && candidates[i].length > 0) {
        return candidates[i];
      }
    }
    return '';
  }

  function getTimestampRaw(item) {
    if (!item || typeof item !== 'object') {
      return null;
    }
    if (item.ts != null) return item.ts;
    if (item.timestamp != null) return item.timestamp;
    if (item.created_at != null) return item.created_at;
    if (item.createdAt != null) return item.createdAt;
    return null;
  }

  function parseTimestamp(item) {
    var raw = getTimestampRaw(item);
    if (raw == null || raw === '') {
      return NaN;
    }
    if (typeof raw === 'number') {
      return Number.isFinite(raw) ? raw : NaN;
    }
    var parsed = Date.parse(String(raw));
    return Number.isFinite(parsed) ? parsed : NaN;
  }

  function matchesFilterToken(filterValue, actualValue) {
    if (filterValue == null) {
      return true;
    }
    var expected = String(filterValue).trim().toLowerCase();
    if (!expected || expected === 'all') {
      return true;
    }
    var actual = actualValue == null ? '' : String(actualValue).trim().toLowerCase();
    return actual === expected;
  }

  function matchesSearch(item, search) {
    if (search == null) {
      return true;
    }
    var needle = String(search).trim().toLowerCase();
    if (!needle) {
      return true;
    }
    var haystackParts = [
      item.id,
      getLaneValue(item),
      item.type,
      item.vehicle_class,
      item.camera_id,
      item.details,
      item.reviewerNote,
      item.note,
      normalizeStatus(item.status),
      getTimestampRaw(item),
    ];
    for (var i = 0; i < haystackParts.length; i += 1) {
      var part = haystackParts[i];
      if (part != null && String(part).toLowerCase().indexOf(needle) !== -1) {
        return true;
      }
    }
    return false;
  }

  function filterViolations(items, filters) {
    if (!Array.isArray(items) || items.length === 0) {
      return [];
    }
    var criteria = filters && typeof filters === 'object' ? filters : {};
    var indexed = [];

    for (var i = 0; i < items.length; i += 1) {
      var item = items[i];
      if (!item || typeof item !== 'object') {
        continue;
      }
      var status = normalizeStatus(item.status);
      if (!matchesFilterToken(criteria.status, status)) {
        continue;
      }
      if (!matchesFilterToken(criteria.lane, getLaneValue(item))) {
        continue;
      }
      if (!matchesFilterToken(criteria.type, item.type)) {
        continue;
      }
      if (!matchesSearch(item, criteria.search)) {
        continue;
      }
      indexed.push({
        item: item,
        ts: parseTimestamp(item),
        index: i,
      });
    }

    indexed.sort(function (a, b) {
      var aValid = Number.isFinite(a.ts);
      var bValid = Number.isFinite(b.ts);
      if (aValid && bValid && b.ts !== a.ts) {
        return b.ts - a.ts;
      }
      if (aValid !== bValid) {
        return aValid ? -1 : 1;
      }
      var aId = Number(a.item.id);
      var bId = Number(b.item.id);
      if (Number.isFinite(aId) && Number.isFinite(bId) && bId !== aId) {
        return bId - aId;
      }
      return a.index - b.index;
    });

    return indexed.map(function (entry) {
      return entry.item;
    });
  }

  function computeTriageCounts(items) {
    var counts = {
      total: 0,
      pending: 0,
      confirmed: 0,
      dismissed: 0,
    };
    if (!Array.isArray(items)) {
      return counts;
    }
    for (var i = 0; i < items.length; i += 1) {
      var item = items[i];
      if (!item || typeof item !== 'object') {
        continue;
      }
      counts.total += 1;
      var status = normalizeStatus(item.status);
      if (status === STATUS.CONFIRMED) {
        counts.confirmed += 1;
      } else if (status === STATUS.DISMISSED) {
        counts.dismissed += 1;
      } else {
        counts.pending += 1;
      }
    }
    return counts;
  }

  function cloneViolation(item) {
    var copy = Object.assign({}, item);
    copy.status = normalizeStatus(copy.status);
    copy.reviewerNote = typeof copy.reviewerNote === 'string'
      ? copy.reviewerNote
      : (typeof copy.note === 'string' ? copy.note : '');
    copy.reviewedAt = copy.reviewedAt || null;
    return copy;
  }

  function createViolationTriageController(options) {
    var opts = options && typeof options === 'object' ? options : {};
    var onDecision = typeof opts.onDecision === 'function' ? opts.onDecision : null;
    var items = Array.isArray(opts.items)
      ? opts.items.filter(function (v) { return v && typeof v === 'object'; }).map(cloneViolation)
      : [];
    var filters = {
      status: '',
      lane: '',
      type: '',
      search: '',
    };
    var subscribers = [];
    var selectedIndex = filterViolations(items, filters).length > 0 ? 0 : -1;

    function notify() {
      var snapshot = getState();
      var currentListeners = subscribers.slice();
      for (var i = 0; i < currentListeners.length; i += 1) {
        currentListeners[i](snapshot);
      }
    }

    function reconcileSelection(preferredId) {
      var filtered = filterViolations(items, filters);
      if (filtered.length === 0) {
        selectedIndex = -1;
        return filtered;
      }
      if (preferredId != null) {
        for (var i = 0; i < filtered.length; i += 1) {
          if (filtered[i].id === preferredId || String(filtered[i].id) === String(preferredId)) {
            selectedIndex = i;
            return filtered;
          }
        }
      }
      if (selectedIndex < 0) {
        selectedIndex = 0;
      } else if (selectedIndex >= filtered.length) {
        selectedIndex = filtered.length - 1;
      }
      return filtered;
    }

    function getItems() {
      return items.map(function (item) {
        return Object.assign({}, item);
      });
    }

    function getFilteredItems() {
      return filterViolations(items, filters).map(function (item) {
        return Object.assign({}, item);
      });
    }

    function getCounts() {
      return computeTriageCounts(items);
    }

    function getFilters() {
      return Object.assign({}, filters);
    }

    function getSelectedIndex() {
      return selectedIndex;
    }

    function getSelectedItem() {
      var filtered = filterViolations(items, filters);
      if (selectedIndex < 0 || selectedIndex >= filtered.length) {
        return null;
      }
      return Object.assign({}, filtered[selectedIndex]);
    }

    function setFilters(partial) {
      var prevSelected = getSelectedItem();
      var prevId = prevSelected ? prevSelected.id : null;
      if (partial && typeof partial === 'object') {
        if (Object.prototype.hasOwnProperty.call(partial, 'status')) {
          filters.status = partial.status == null ? '' : String(partial.status);
        }
        if (Object.prototype.hasOwnProperty.call(partial, 'lane')) {
          filters.lane = partial.lane == null ? '' : String(partial.lane);
        }
        if (Object.prototype.hasOwnProperty.call(partial, 'type')) {
          filters.type = partial.type == null ? '' : String(partial.type);
        }
        if (Object.prototype.hasOwnProperty.call(partial, 'search')) {
          filters.search = partial.search == null ? '' : String(partial.search);
        }
      }
      reconcileSelection(prevId);
      notify();
      return getFilteredItems();
    }

    function selectIndex(index) {
      var filtered = filterViolations(items, filters);
      if (filtered.length === 0) {
        selectedIndex = -1;
        notify();
        return null;
      }
      var num = Number(index);
      if (!Number.isFinite(num)) {
        return getSelectedItem();
      }
      var clamped = Math.max(0, Math.min(filtered.length - 1, Math.floor(num)));
      selectedIndex = clamped;
      notify();
      return Object.assign({}, filtered[selectedIndex]);
    }

    function selectById(violationId) {
      var filtered = filterViolations(items, filters);
      for (var i = 0; i < filtered.length; i += 1) {
        if (filtered[i].id === violationId || String(filtered[i].id) === String(violationId)) {
          selectedIndex = i;
          notify();
          return Object.assign({}, filtered[i]);
        }
      }
      return null;
    }

    function selectNext() {
      var filtered = filterViolations(items, filters);
      if (filtered.length === 0) {
        selectedIndex = -1;
        return null;
      }
      if (selectedIndex < 0) {
        selectedIndex = 0;
      } else if (selectedIndex < filtered.length - 1) {
        selectedIndex += 1;
      }
      notify();
      return Object.assign({}, filtered[selectedIndex]);
    }

    function selectPrev() {
      var filtered = filterViolations(items, filters);
      if (filtered.length === 0) {
        selectedIndex = -1;
        return null;
      }
      if (selectedIndex < 0) {
        selectedIndex = 0;
      } else if (selectedIndex > 0) {
        selectedIndex -= 1;
      }
      notify();
      return Object.assign({}, filtered[selectedIndex]);
    }

    function decide(violationId, status, note) {
      if (!isDecisionStatus(status)) {
        throw new Error('Invalid triage status: must be "confirmed" or "dismissed"');
      }
      var normalized = status.trim().toLowerCase();
      var trimmedNote = typeof note === 'string' ? note.trim() : '';
      if (normalized === STATUS.DISMISSED && trimmedNote.length === 0) {
        throw new Error('A non-empty reviewer note is required when dismissing a violation');
      }

      var target = null;
      for (var i = 0; i < items.length; i += 1) {
        if (items[i].id === violationId || String(items[i].id) === String(violationId)) {
          target = items[i];
          break;
        }
      }
      if (!target) {
        throw new Error('Violation not found: ' + String(violationId));
      }

      var reviewedAt = new Date().toISOString();
      target.status = normalized;
      target.reviewerNote = trimmedNote;
      target.reviewedAt = reviewedAt;

      reconcileSelection(target.id);

      var decision = {
        violationId: target.id,
        status: normalized,
        note: trimmedNote,
        reviewedAt: reviewedAt,
      };

      if (onDecision) {
        onDecision(decision);
      }
      notify();
      return decision;
    }

    function setItems(nextItems) {
      var prevSelected = getSelectedItem();
      var prevId = prevSelected ? prevSelected.id : null;
      items = Array.isArray(nextItems)
        ? nextItems.filter(function (v) { return v && typeof v === 'object'; }).map(cloneViolation)
        : [];
      reconcileSelection(prevId);
      notify();
      return getItems();
    }

    function subscribe(listener) {
      if (typeof listener !== 'function') {
        throw new Error('Subscriber must be a function');
      }
      subscribers.push(listener);
      return function unsubscribe() {
        var idx = subscribers.indexOf(listener);
        if (idx !== -1) {
          subscribers.splice(idx, 1);
        }
      };
    }

    function getState() {
      var filtered = getFilteredItems();
      var currentItem = (selectedIndex >= 0 && selectedIndex < filtered.length)
        ? filtered[selectedIndex]
        : null;
      return {
        items: getItems(),
        filteredItems: filtered,
        counts: getCounts(),
        filters: getFilters(),
        selectedIndex: selectedIndex,
        selectedItem: currentItem,
      };
    }

    return {
      getItems: getItems,
      getFilteredItems: getFilteredItems,
      getCounts: getCounts,
      getFilters: getFilters,
      setFilters: setFilters,
      getSelectedIndex: getSelectedIndex,
      getSelectedItem: getSelectedItem,
      selectIndex: selectIndex,
      selectById: selectById,
      selectNext: selectNext,
      selectPrev: selectPrev,
      decide: decide,
      setItems: setItems,
      subscribe: subscribe,
      getState: getState,
    };
  }

  function clearElement(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function createEl(doc, tag, attrs, text) {
    var el = doc.createElement(tag);
    if (attrs) {
      var keys = Object.keys(attrs);
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        var val = attrs[key];
        if (val == null) continue;
        if (key === 'className') {
          el.className = String(val);
        } else {
          el.setAttribute(key, String(val));
        }
      }
    }
    if (text != null) {
      el.textContent = String(text);
    }
    return el;
  }

  function isEditableTarget(target) {
    if (!target || !target.tagName) {
      return false;
    }
    var tag = String(target.tagName).toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  }

  function buildEvidenceNode(doc, item, className) {
    var url = getEvidenceUrl(item);
    var labelParts = [
      item.type || 'Violation',
      getLaneValue(item) ? ('lane ' + getLaneValue(item)) : '',
    ].filter(Boolean);
    var altText = 'Evidence snapshot: ' + labelParts.join(', ');

    if (isSafeEvidenceUrl(url)) {
      return createEl(doc, 'img', {
        className: className,
        src: url,
        alt: altText,
        loading: 'lazy',
      });
    }
    return createEl(
      doc,
      'div',
      {
        className: className + ' triage-evidence-fallback',
        role: 'img',
        'aria-label': 'Evidence image unavailable',
      },
      'Evidence image unavailable'
    );
  }

  function mountViolationTriage(container, controller) {
    if (!container || typeof container.appendChild !== 'function') {
      throw new Error('A valid DOM container element is required');
    }
    if (!controller || typeof controller.getState !== 'function') {
      throw new Error('A valid violation triage controller is required');
    }

    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      throw new Error('Document object is unavailable');
    }

    clearElement(container);

    var rootSection = createEl(doc, 'section', {
      className: 'violation-triage',
      'aria-label': 'Violation Triage Workspace',
      tabindex: '0',
    });

    // Summary counts bar.
    var summaryBar = createEl(doc, 'div', {
      className: 'triage-summary',
      role: 'status',
      'aria-live': 'polite',
      'aria-label': 'Violation triage counts',
    });
    var countTotal = createEl(doc, 'span', { className: 'triage-count triage-count-total', 'data-count': 'total' }, 'Total: 0');
    var countPending = createEl(doc, 'span', { className: 'triage-count triage-count-pending', 'data-count': 'pending' }, 'Pending: 0');
    var countConfirmed = createEl(doc, 'span', { className: 'triage-count triage-count-confirmed', 'data-count': 'confirmed' }, 'Confirmed: 0');
    var countDismissed = createEl(doc, 'span', { className: 'triage-count triage-count-dismissed', 'data-count': 'dismissed' }, 'Dismissed: 0');
    summaryBar.appendChild(countTotal);
    summaryBar.appendChild(countPending);
    summaryBar.appendChild(countConfirmed);
    summaryBar.appendChild(countDismissed);

    // Filter toolbar.
    var filterBar = createEl(doc, 'div', {
      className: 'triage-filters',
      role: 'region',
      'aria-label': 'Filter violations',
    });

    var statusLabel = createEl(doc, 'label', { className: 'triage-filter-field' }, 'Status');
    var statusSelect = createEl(doc, 'select', {
      className: 'triage-filter-status',
      'aria-label': 'Filter by status',
      name: 'status',
    });
    ['all', STATUS.PENDING, STATUS.CONFIRMED, STATUS.DISMISSED].forEach(function (optVal) {
      statusSelect.appendChild(createEl(doc, 'option', { value: optVal }, optVal));
    });
    statusLabel.appendChild(statusSelect);

    var laneLabel = createEl(doc, 'label', { className: 'triage-filter-field' }, 'Lane');
    var laneInput = createEl(doc, 'input', {
      type: 'text',
      className: 'triage-filter-lane',
      'aria-label': 'Filter by lane',
      name: 'lane',
      placeholder: 'All lanes',
    });
    laneLabel.appendChild(laneInput);

    var typeLabel = createEl(doc, 'label', { className: 'triage-filter-field' }, 'Type');
    var typeInput = createEl(doc, 'input', {
      type: 'text',
      className: 'triage-filter-type',
      'aria-label': 'Filter by violation type',
      name: 'type',
      placeholder: 'All types',
    });
    typeLabel.appendChild(typeInput);

    var searchLabel = createEl(doc, 'label', { className: 'triage-filter-field' }, 'Search');
    var searchInput = createEl(doc, 'input', {
      type: 'search',
      className: 'triage-filter-search',
      'aria-label': 'Search violations',
      name: 'search',
      placeholder: 'Search violations...',
    });
    searchLabel.appendChild(searchInput);

    filterBar.appendChild(statusLabel);
    filterBar.appendChild(laneLabel);
    filterBar.appendChild(typeLabel);
    filterBar.appendChild(searchLabel);

    // Main two-pane workspace.
    var workspace = createEl(doc, 'div', { className: 'triage-workspace' });
    var galleryPane = createEl(doc, 'div', {
      className: 'triage-gallery',
      role: 'listbox',
      'aria-label': 'Violation evidence gallery',
    });
    var detailPane = createEl(doc, 'div', {
      className: 'triage-detail',
      role: 'region',
      'aria-label': 'Violation review details',
    });
    workspace.appendChild(galleryPane);
    workspace.appendChild(detailPane);

    rootSection.appendChild(summaryBar);
    rootSection.appendChild(filterBar);
    rootSection.appendChild(workspace);
    container.appendChild(rootSection);

    function handleStatusChange(event) {
      var val = event && event.target ? event.target.value : statusSelect.value;
      controller.setFilters({ status: val === 'all' ? '' : val });
    }

    function handleLaneInput(event) {
      var val = event && event.target ? event.target.value : laneInput.value;
      controller.setFilters({ lane: val });
    }

    function handleTypeInput(event) {
      var val = event && event.target ? event.target.value : typeInput.value;
      controller.setFilters({ type: val });
    }

    function handleSearchInput(event) {
      var val = event && event.target ? event.target.value : searchInput.value;
      controller.setFilters({ search: val });
    }

    function handleKeyDown(event) {
      if (!event || isEditableTarget(event.target)) {
        return;
      }
      var key = event.key;
      if (key === 'j' || key === 'J' || key === 'ArrowDown' || key === 'ArrowRight') {
        if (typeof event.preventDefault === 'function') {
          event.preventDefault();
        }
        controller.selectNext();
      } else if (key === 'k' || key === 'K' || key === 'ArrowUp' || key === 'ArrowLeft') {
        if (typeof event.preventDefault === 'function') {
          event.preventDefault();
        }
        controller.selectPrev();
      }
    }

    statusSelect.addEventListener('change', handleStatusChange);
    laneInput.addEventListener('input', handleLaneInput);
    typeInput.addEventListener('input', handleTypeInput);
    searchInput.addEventListener('input', handleSearchInput);
    rootSection.addEventListener('keydown', handleKeyDown);

    function renderDetail(item) {
      clearElement(detailPane);
      if (!item) {
        detailPane.appendChild(
          createEl(doc, 'p', { className: 'triage-empty-detail' }, 'No violation selected.')
        );
        return;
      }

      var header = createEl(doc, 'div', { className: 'triage-detail-header' });
      header.appendChild(
        createEl(doc, 'h3', { className: 'triage-detail-title' }, 'Violation #' + String(item.id != null ? item.id : '—'))
      );
      header.appendChild(
        createEl(
          doc,
          'span',
          {
            className: 'triage-status-badge status-' + normalizeStatus(item.status),
            'data-status': normalizeStatus(item.status),
          },
          normalizeStatus(item.status)
        )
      );
      detailPane.appendChild(header);

      detailPane.appendChild(buildEvidenceNode(doc, item, 'triage-detail-image'));

      var metaList = createEl(doc, 'dl', { className: 'triage-meta-list' });
      var fields = [
        ['Type', item.type || '—'],
        ['Lane', getLaneValue(item) || '—'],
        ['Vehicle', item.vehicle_class || '—'],
        ['Confidence', item.confidence != null && Number.isFinite(Number(item.confidence)) ? Number(item.confidence).toFixed(2) : '—'],
        ['Timestamp', getTimestampRaw(item) != null ? String(getTimestampRaw(item)) : '—'],
        ['Details', item.details || '—'],
        ['Reviewer Note', item.reviewerNote || '—'],
        ['Reviewed At', item.reviewedAt || '—'],
      ];
      for (var i = 0; i < fields.length; i += 1) {
        metaList.appendChild(createEl(doc, 'dt', { className: 'triage-meta-term' }, fields[i][0]));
        metaList.appendChild(createEl(doc, 'dd', { className: 'triage-meta-value' }, fields[i][1]));
      }
      detailPane.appendChild(metaList);

      var controls = createEl(doc, 'div', { className: 'triage-controls' });
      var noteLabel = createEl(doc, 'label', { className: 'triage-note-label' }, 'Reviewer note (required to dismiss)');
      var noteField = createEl(doc, 'textarea', {
        className: 'triage-note-input',
        name: 'reviewer-note',
        'aria-label': 'Reviewer note',
        rows: '3',
      });
      noteField.value = item.reviewerNote || '';
      noteLabel.appendChild(noteField);
      controls.appendChild(noteLabel);

      var errorAlert = createEl(doc, 'div', {
        className: 'triage-error',
        role: 'alert',
        'aria-live': 'assertive',
      }, '');
      controls.appendChild(errorAlert);

      var actionsRow = createEl(doc, 'div', { className: 'triage-actions' });
      var prevBtn = createEl(doc, 'button', {
        type: 'button',
        className: 'triage-btn triage-btn-prev',
        'data-action': 'prev',
        'aria-label': 'Previous violation',
      }, 'Previous');
      var nextBtn = createEl(doc, 'button', {
        type: 'button',
        className: 'triage-btn triage-btn-next',
        'data-action': 'next',
        'aria-label': 'Next violation',
      }, 'Next');
      var confirmBtn = createEl(doc, 'button', {
        type: 'button',
        className: 'triage-btn triage-btn-confirm',
        'data-action': 'confirm',
      }, 'Confirm');
      var dismissBtn = createEl(doc, 'button', {
        type: 'button',
        className: 'triage-btn triage-btn-dismiss',
        'data-action': 'dismiss',
      }, 'Dismiss');

      prevBtn.addEventListener('click', function () {
        controller.selectPrev();
      });
      nextBtn.addEventListener('click', function () {
        controller.selectNext();
      });
      confirmBtn.addEventListener('click', function () {
        try {
          errorAlert.textContent = '';
          controller.decide(item.id, STATUS.CONFIRMED, noteField.value || '');
        } catch (err) {
          errorAlert.textContent = err && err.message ? err.message : 'Unable to confirm violation';
        }
      });
      dismissBtn.addEventListener('click', function () {
        try {
          errorAlert.textContent = '';
          controller.decide(item.id, STATUS.DISMISSED, noteField.value || '');
        } catch (err) {
          errorAlert.textContent = err && err.message ? err.message : 'Unable to dismiss violation';
        }
      });

      actionsRow.appendChild(prevBtn);
      actionsRow.appendChild(nextBtn);
      actionsRow.appendChild(confirmBtn);
      actionsRow.appendChild(dismissBtn);
      controls.appendChild(actionsRow);
      detailPane.appendChild(controls);
    }

    function render() {
      var state = controller.getState();
      var counts = state.counts;
      countTotal.textContent = 'Total: ' + counts.total;
      countPending.textContent = 'Pending: ' + counts.pending;
      countConfirmed.textContent = 'Confirmed: ' + counts.confirmed;
      countDismissed.textContent = 'Dismissed: ' + counts.dismissed;

      clearElement(galleryPane);
      if (state.filteredItems.length === 0) {
        galleryPane.appendChild(
          createEl(doc, 'p', { className: 'triage-empty-gallery' }, 'No violations match the current filters.')
        );
      } else {
        for (var i = 0; i < state.filteredItems.length; i += 1) {
          (function (entry, idx) {
            var isSelected = idx === state.selectedIndex;
            var card = createEl(doc, 'button', {
              type: 'button',
              className: 'triage-card' + (isSelected ? ' is-selected' : ''),
              role: 'option',
              'aria-selected': isSelected ? 'true' : 'false',
              'data-violation-id': entry.id != null ? String(entry.id) : '',
            });
            card.appendChild(buildEvidenceNode(doc, entry, 'triage-thumb'));
            var info = createEl(doc, 'div', { className: 'triage-card-info' });
            info.appendChild(createEl(doc, 'span', { className: 'triage-card-type' }, entry.type || 'unknown'));
            info.appendChild(createEl(doc, 'span', { className: 'triage-card-lane' }, getLaneValue(entry) || '—'));
            info.appendChild(createEl(doc, 'span', { className: 'triage-card-status' }, normalizeStatus(entry.status)));
            card.appendChild(info);
            card.addEventListener('click', function () {
              controller.selectIndex(idx);
            });
            galleryPane.appendChild(card);
          })(state.filteredItems[i], i);
        }
      }

      renderDetail(state.selectedItem);
    }

    var unsubscribe = controller.subscribe(render);
    render();

    return {
      render: render,
      destroy: function destroy() {
        unsubscribe();
        if (typeof rootSection.removeEventListener === 'function') {
          rootSection.removeEventListener('keydown', handleKeyDown);
        }
        if (typeof statusSelect.removeEventListener === 'function') {
          statusSelect.removeEventListener('change', handleStatusChange);
        }
        if (typeof laneInput.removeEventListener === 'function') {
          laneInput.removeEventListener('input', handleLaneInput);
        }
        if (typeof typeInput.removeEventListener === 'function') {
          typeInput.removeEventListener('input', handleTypeInput);
        }
        if (typeof searchInput.removeEventListener === 'function') {
          searchInput.removeEventListener('input', handleSearchInput);
        }
        clearElement(container);
      },
    };
  }

  var api = Object.freeze({
    STATUS: STATUS,
    VALID_STATUSES: VALID_STATUSES,
    DECISION_STATUSES: DECISION_STATUSES,
    normalizeStatus: normalizeStatus,
    isSafeEvidenceUrl: isSafeEvidenceUrl,
    filterViolations: filterViolations,
    computeTriageCounts: computeTriageCounts,
    createViolationTriageController: createViolationTriageController,
    mountViolationTriage: mountViolationTriage,
  });

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.TrafficViolationTriage = api;
  }
  if (typeof window !== 'undefined' && window && typeof window === 'object') {
    window.TrafficViolationTriage = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this));
