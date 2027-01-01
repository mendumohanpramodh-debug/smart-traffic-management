/* Printable shift-handover report builder for traffic operations centers. */
(function (root) {
  'use strict';

  var DEFAULT_INTERSECTION = 'Main Intersection';
  var DEFAULT_OPERATOR = 'Unknown Operator';
  var CSV_FORMULA_PREFIX_RE = /^[=+\-@\t\r]/;
  var CSV_NEEDS_QUOTES_RE = /[",\r\n]/;

  function toTrimmedString(value, fallback) {
    if (value == null) {
      return fallback || '';
    }
    var trimmed = String(value).trim();
    return trimmed.length > 0 ? trimmed : (fallback || '');
  }

  function toNonNegativeInt(value, fallback) {
    var num = Number(value);
    if (!Number.isFinite(num) || num < 0) {
      return fallback;
    }
    return Math.round(num);
  }

  function toNonNegativeFloat(value, fallback, decimals) {
    var num = Number(value);
    if (!Number.isFinite(num) || num < 0) {
      return fallback;
    }
    var factor = Math.pow(10, decimals);
    return Math.round(num * factor) / factor;
  }

  function parseTimestamp(value) {
    if (value == null || value === '') {
      return { iso: '', epochMs: null };
    }
    if (value instanceof Date) {
      var ms = value.getTime();
      return Number.isFinite(ms)
        ? { iso: value.toISOString(), epochMs: ms }
        : { iso: '', epochMs: null };
    }
    if (typeof value === 'number') {
      if (!Number.isFinite(value)) {
        return { iso: '', epochMs: null };
      }
      var fromNum = new Date(value);
      return Number.isFinite(fromNum.getTime())
        ? { iso: fromNum.toISOString(), epochMs: fromNum.getTime() }
        : { iso: String(value), epochMs: null };
    }
    var str = String(value).trim();
    if (!str) {
      return { iso: '', epochMs: null };
    }
    var parsed = new Date(str);
    if (Number.isFinite(parsed.getTime())) {
      return { iso: parsed.toISOString(), epochMs: parsed.getTime() };
    }
    return { iso: str, epochMs: null };
  }

  function firstDefined(obj, keys) {
    if (!obj || typeof obj !== 'object') {
      return undefined;
    }
    for (var i = 0; i < keys.length; i += 1) {
      var key = keys[i];
      if (obj[key] !== undefined && obj[key] !== null) {
        return obj[key];
      }
    }
    return undefined;
  }

  function normalizeEvent(item, category, index) {
    var entry = item && typeof item === 'object' ? item : {};
    var rawTs = firstDefined(entry, ['timestamp', 'ts', 'time', 'createdAt', 'created_at']);
    var ts = parseTimestamp(rawTs);
    var lane = toTrimmedString(firstDefined(entry, ['lane', 'approach']), '');
    var details = toTrimmedString(
      firstDefined(entry, ['details', 'reason', 'description', 'note', 'message']),
      ''
    );

    var summary = toTrimmedString(entry.summary, '');
    if (!summary) {
      if (category === 'override') {
        var duration = firstDefined(entry, ['duration', 'durationSeconds', 'duration_seconds']);
        var durPart = duration != null && Number.isFinite(Number(duration))
          ? ' (' + Math.round(Number(duration)) + 's)'
          : '';
        var lanePart = lane ? ' on ' + lane : '';
        summary = 'Manual override' + lanePart + durPart;
      } else if (category === 'emergency') {
        var emType = toTrimmedString(
          firstDefined(entry, ['type', 'vehicleType', 'vehicle_type', 'kind']),
          'vehicle'
        );
        var emLane = lane ? ' on ' + lane : '';
        summary = 'Emergency (' + emType + ')' + emLane;
      } else {
        var vType = toTrimmedString(
          firstDefined(entry, ['type', 'violationType', 'violation_type', 'kind']),
          'traffic'
        );
        var vLane = lane ? ' on ' + lane : '';
        summary = 'Violation (' + vType + ')' + vLane;
      }
    }

    return {
      timestamp: ts.iso,
      category: category,
      lane: lane,
      summary: summary,
      details: details,
      _epochMs: ts.epochMs,
      _index: index
    };
  }

  function compareEvents(a, b) {
    var aHasTime = a._epochMs !== null;
    var bHasTime = b._epochMs !== null;
    if (aHasTime && bHasTime && a._epochMs !== b._epochMs) {
      return a._epochMs - b._epochMs;
    }
    if (aHasTime !== bHasTime) {
      return aHasTime ? -1 : 1;
    }
    if (a.timestamp !== b.timestamp) {
      return a.timestamp < b.timestamp ? -1 : 1;
    }
    if (a.category !== b.category) {
      return a.category < b.category ? -1 : 1;
    }
    if (a.lane !== b.lane) {
      return a.lane < b.lane ? -1 : 1;
    }
    if (a.summary !== b.summary) {
      return a.summary < b.summary ? -1 : 1;
    }
    return a._index - b._index;
  }

  function stripInternalFields(event) {
    return {
      timestamp: event.timestamp,
      category: event.category,
      lane: event.lane,
      summary: event.summary,
      details: event.details
    };
  }

  function buildShiftReport(input) {
    var opts = input && typeof input === 'object' ? input : {};
    var stats = opts.stats && typeof opts.stats === 'object' ? opts.stats : {};
    var overrides = Array.isArray(opts.overrides) ? opts.overrides : [];
    var emergencies = Array.isArray(opts.emergencies) ? opts.emergencies : [];
    var violations = Array.isArray(opts.violations) ? opts.violations : [];

    var operatorName = toTrimmedString(opts.operatorName, DEFAULT_OPERATOR);
    var intersectionName = toTrimmedString(opts.intersectionName, DEFAULT_INTERSECTION);
    var startTs = parseTimestamp(opts.shiftStart);
    var endTs = parseTimestamp(opts.shiftEnd);

    var durationMinutes = null;
    if (startTs.epochMs !== null && endTs.epochMs !== null && endTs.epochMs >= startTs.epochMs) {
      durationMinutes = Math.round(((endTs.epochMs - startTs.epochMs) / 60000) * 100) / 100;
    }

    var rawEvents = [];
    var idx = 0;
    for (var i = 0; i < overrides.length; i += 1) {
      if (overrides[i] && typeof overrides[i] === 'object') {
        rawEvents.push(normalizeEvent(overrides[i], 'override', idx));
        idx += 1;
      }
    }
    for (var j = 0; j < emergencies.length; j += 1) {
      if (emergencies[j] && typeof emergencies[j] === 'object') {
        rawEvents.push(normalizeEvent(emergencies[j], 'emergency', idx));
        idx += 1;
      }
    }
    for (var k = 0; k < violations.length; k += 1) {
      if (violations[k] && typeof violations[k] === 'object') {
        rawEvents.push(normalizeEvent(violations[k], 'violation', idx));
        idx += 1;
      }
    }

    rawEvents.sort(compareEvents);
    var events = rawEvents.map(stripInternalFields);

    var validOverridesCount = overrides.filter(function (x) { return x && typeof x === 'object'; }).length;
    var validEmergenciesCount = emergencies.filter(function (x) { return x && typeof x === 'object'; }).length;
    var validViolationsCount = violations.filter(function (x) { return x && typeof x === 'object'; }).length;

    var rawTotalVehicles = firstDefined(stats, [
      'totalVehicles', 'total_vehicles', 'uniqueVehicles', 'unique_vehicles', 'vehicles'
    ]);
    var rawTotalViolations = firstDefined(stats, ['totalViolations', 'total_violations']);
    var rawOverrideCount = firstDefined(stats, ['overrideCount', 'override_count']);
    var rawEmergencyCount = firstDefined(stats, ['emergencyCount', 'emergency_count']);
    var rawAvgFps = firstDefined(stats, ['avgFps', 'avg_fps', 'fps']);

    var summary = {
      totalVehicles: toNonNegativeInt(rawTotalVehicles, 0),
      totalViolations: rawTotalViolations !== undefined
        ? toNonNegativeInt(rawTotalViolations, validViolationsCount)
        : validViolationsCount,
      overrideCount: rawOverrideCount !== undefined
        ? toNonNegativeInt(rawOverrideCount, validOverridesCount)
        : validOverridesCount,
      emergencyCount: rawEmergencyCount !== undefined
        ? toNonNegativeInt(rawEmergencyCount, validEmergenciesCount)
        : validEmergenciesCount,
      avgFps: toNonNegativeFloat(rawAvgFps, 0, 2)
    };

    var notes = toTrimmedString(opts.notes, '');

    return {
      metadata: {
        operatorName: operatorName,
        intersectionName: intersectionName,
        shiftStart: startTs.iso,
        shiftEnd: endTs.iso,
        durationMinutes: durationMinutes
      },
      summary: summary,
      events: events,
      notes: notes
    };
  }

  function ensureReport(report) {
    if (report && typeof report === 'object' && report.metadata && report.summary && Array.isArray(report.events)) {
      return report;
    }
    return buildShiftReport(report || {});
  }

  function formatShiftReportText(report) {
    var r = ensureReport(report);
    var meta = r.metadata;
    var s = r.summary;
    var lines = [];

    lines.push('# Shift Handover Report — ' + meta.intersectionName);
    lines.push('');
    lines.push('Operator: ' + meta.operatorName);
    var shiftWindow = (meta.shiftStart || 'N/A') + ' to ' + (meta.shiftEnd || 'N/A');
    if (meta.durationMinutes !== null && meta.durationMinutes !== undefined) {
      shiftWindow += ' (' + meta.durationMinutes + ' min)';
    }
    lines.push('Shift: ' + shiftWindow);
    lines.push('');
    lines.push('## KPI Summary');
    lines.push('- Total Vehicles: ' + s.totalVehicles);
    lines.push('- Total Violations: ' + s.totalViolations);
    lines.push('- Manual Overrides: ' + s.overrideCount);
    lines.push('- Emergency Events: ' + s.emergencyCount);
    lines.push('- Average FPS: ' + Number(s.avgFps).toFixed(2));
    lines.push('');
    lines.push('## Key Events (' + r.events.length + ')');
    if (r.events.length === 0) {
      lines.push('No key events recorded during this shift.');
    } else {
      for (var i = 0; i < r.events.length; i += 1) {
        var ev = r.events[i];
        var tsLabel = ev.timestamp || 'N/A';
        var catLabel = String(ev.category || 'event').toUpperCase();
        var lanePrefix = ev.lane ? '[' + ev.lane + '] ' : '';
        var detailSuffix = ev.details ? ' — ' + ev.details : '';
        lines.push('- [' + tsLabel + '] [' + catLabel + '] ' + lanePrefix + ev.summary + detailSuffix);
      }
    }
    lines.push('');
    lines.push('## Operator Handover Notes');
    lines.push(r.notes ? r.notes : 'None.');

    return lines.join('\n');
  }

  function sanitizeCsvCell(value) {
    var str = value == null ? '' : String(value);
    if (CSV_FORMULA_PREFIX_RE.test(str)) {
      return "'" + str;
    }
    return str;
  }

  function escapeCsvCell(value) {
    var safe = sanitizeCsvCell(value);
    if (CSV_NEEDS_QUOTES_RE.test(safe)) {
      return '"' + safe.replace(/"/g, '""') + '"';
    }
    return safe;
  }

  function csvRow(cells) {
    var encoded = [];
    for (var i = 0; i < cells.length; i += 1) {
      encoded.push(escapeCsvCell(cells[i]));
    }
    return encoded.join(',');
  }

  function formatShiftReportCsv(report) {
    var r = ensureReport(report);
    var meta = r.metadata;
    var s = r.summary;
    var rows = [];

    rows.push(csvRow(['section', 'timestamp', 'category', 'lane', 'metric_or_summary', 'value_or_details']));

    rows.push(csvRow(['metadata', '', 'info', '', 'intersection_name', meta.intersectionName]));
    rows.push(csvRow(['metadata', '', 'info', '', 'operator_name', meta.operatorName]));
    rows.push(csvRow(['metadata', '', 'info', '', 'shift_start', meta.shiftStart]));
    rows.push(csvRow(['metadata', '', 'info', '', 'shift_end', meta.shiftEnd]));
    if (meta.durationMinutes !== null && meta.durationMinutes !== undefined) {
      rows.push(csvRow(['metadata', '', 'info', '', 'duration_minutes', String(meta.durationMinutes)]));
    }

    rows.push(csvRow(['kpi', '', 'summary', '', 'total_vehicles', String(s.totalVehicles)]));
    rows.push(csvRow(['kpi', '', 'summary', '', 'total_violations', String(s.totalViolations)]));
    rows.push(csvRow(['kpi', '', 'summary', '', 'override_count', String(s.overrideCount)]));
    rows.push(csvRow(['kpi', '', 'summary', '', 'emergency_count', String(s.emergencyCount)]));
    rows.push(csvRow(['kpi', '', 'summary', '', 'avg_fps', Number(s.avgFps).toFixed(2)]));

    for (var i = 0; i < r.events.length; i += 1) {
      var ev = r.events[i];
      rows.push(csvRow(['event', ev.timestamp, ev.category, ev.lane, ev.summary, ev.details]));
    }

    rows.push(csvRow(['notes', '', 'handover', '', 'operator_notes', r.notes]));

    return rows.join('\r\n');
  }

  function createEl(doc, tag, className, text) {
    var el = doc.createElement(tag);
    if (className) {
      el.className = className;
    }
    if (text !== undefined && text !== null) {
      el.textContent = String(text);
    }
    return el;
  }

  function clearContainer(container) {
    while (container.firstChild) {
      container.removeChild(container.firstChild);
    }
  }

  function renderShiftReport(container, report, options) {
    if (!container) {
      return null;
    }
    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function') {
      return null;
    }

    var r = ensureReport(report);
    var opts = options && typeof options === 'object' ? options : {};
    var meta = r.metadata;
    var s = r.summary;

    clearContainer(container);

    var section = createEl(doc, 'section', 'shift-report');
    section.setAttribute('role', 'region');
    section.setAttribute('aria-label', 'Shift Handover Report');

    // Header
    var header = createEl(doc, 'header', 'shift-report-header');
    var titleGroup = createEl(doc, 'div', 'shift-report-title-group');
    titleGroup.appendChild(createEl(doc, 'h2', 'shift-report-title', 'Shift Handover Report — ' + meta.intersectionName));

    var metaList = createEl(doc, 'dl', 'shift-report-meta');
    var metaPairs = [
      ['Operator', meta.operatorName],
      ['Shift Start', meta.shiftStart || 'N/A'],
      ['Shift End', meta.shiftEnd || 'N/A']
    ];
    if (meta.durationMinutes !== null && meta.durationMinutes !== undefined) {
      metaPairs.push(['Duration', meta.durationMinutes + ' min']);
    }
    for (var m = 0; m < metaPairs.length; m += 1) {
      var metaItem = createEl(doc, 'div', 'shift-report-meta-item');
      metaItem.appendChild(createEl(doc, 'dt', 'shift-report-meta-label', metaPairs[m][0]));
      metaItem.appendChild(createEl(doc, 'dd', 'shift-report-meta-value', metaPairs[m][1]));
      metaList.appendChild(metaItem);
    }
    titleGroup.appendChild(metaList);
    header.appendChild(titleGroup);

    var actions = createEl(doc, 'div', 'shift-report-actions');
    var printBtn = createEl(doc, 'button', 'btn shift-report-print-btn', 'Print Report');
    printBtn.setAttribute('type', 'button');
    printBtn.setAttribute('aria-label', 'Print Shift Handover Report');
    printBtn.addEventListener('click', function () {
      if (typeof opts.onPrint === 'function') {
        opts.onPrint(r);
      } else if (typeof window !== 'undefined' && typeof window.print === 'function') {
        window.print();
      }
    });
    actions.appendChild(printBtn);
    header.appendChild(actions);
    section.appendChild(header);

    // KPI Summary
    var kpiSection = createEl(doc, 'div', 'shift-report-kpis');
    kpiSection.setAttribute('aria-label', 'KPI Summary');
    var kpis = [
      ['Total Vehicles', String(s.totalVehicles)],
      ['Total Violations', String(s.totalViolations)],
      ['Manual Overrides', String(s.overrideCount)],
      ['Emergency Events', String(s.emergencyCount)],
      ['Average FPS', Number(s.avgFps).toFixed(2)]
    ];
    for (var i = 0; i < kpis.length; i += 1) {
      var card = createEl(doc, 'div', 'shift-report-kpi-card');
      card.appendChild(createEl(doc, 'span', 'shift-report-kpi-label', kpis[i][0]));
      card.appendChild(createEl(doc, 'strong', 'shift-report-kpi-value', kpis[i][1]));
      kpiSection.appendChild(card);
    }
    section.appendChild(kpiSection);

    // Key Events
    var eventsSection = createEl(doc, 'div', 'shift-report-events');
    eventsSection.appendChild(createEl(doc, 'h3', 'shift-report-section-title', 'Key Events (' + r.events.length + ')'));

    if (r.events.length === 0) {
      eventsSection.appendChild(createEl(doc, 'p', 'shift-report-empty', 'No key events recorded during this shift.'));
    } else {
      var table = createEl(doc, 'table', 'shift-report-table');
      var thead = createEl(doc, 'thead', '');
      var headRow = createEl(doc, 'tr', '');
      var headers = ['Timestamp', 'Category', 'Lane', 'Summary', 'Details'];
      for (var h = 0; h < headers.length; h += 1) {
        var th = createEl(doc, 'th', '', headers[h]);
        th.setAttribute('scope', 'col');
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      var tbody = createEl(doc, 'tbody', '');
      for (var e = 0; e < r.events.length; e += 1) {
        var ev = r.events[e];
        var tr = createEl(doc, 'tr', 'shift-report-event-row');
        tr.appendChild(createEl(doc, 'td', 'shift-report-cell-ts', ev.timestamp || 'N/A'));
        tr.appendChild(createEl(doc, 'td', 'shift-report-cell-category', ev.category));
        tr.appendChild(createEl(doc, 'td', 'shift-report-cell-lane', ev.lane || '—'));
        tr.appendChild(createEl(doc, 'td', 'shift-report-cell-summary', ev.summary));
        tr.appendChild(createEl(doc, 'td', 'shift-report-cell-details', ev.details || '—'));
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      eventsSection.appendChild(table);
    }
    section.appendChild(eventsSection);

    // Notes
    var notesSection = createEl(doc, 'div', 'shift-report-notes');
    notesSection.appendChild(createEl(doc, 'h3', 'shift-report-section-title', 'Operator Handover Notes'));
    notesSection.appendChild(createEl(doc, 'p', 'shift-report-notes-body', r.notes || 'None.'));
    section.appendChild(notesSection);

    container.appendChild(section);
    return section;
  }

  var api = {
    buildShiftReport: buildShiftReport,
    formatShiftReportText: formatShiftReportText,
    formatShiftReportCsv: formatShiftReportCsv,
    renderShiftReport: renderShiftReport
  };

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.TrafficShiftReport = api;
  }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));
