/* Traffic Analytics Panel: pure summary computation and safe DOM/SVG renderer.
 * Zero external dependencies; strict Content-Security-Policy compatible.
 */
(function (root) {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";
  var VALID_WINDOWS = ["24h", "7d", "30d"];
  var DEFAULT_WINDOW = "24h";

  function toFiniteNumber(value, fallback) {
    if (value === null || value === undefined || value === "" || typeof value === "boolean") {
      return fallback;
    }
    var num = Number(value);
    return Number.isFinite(num) ? num : fallback;
  }

  function roundTo(value, decimals) {
    var factor = Math.pow(10, decimals);
    var rounded = Math.round(value * factor) / factor;
    return Object.is(rounded, -0) ? 0 : rounded;
  }

  function formatHourLabel(rawLabel, index) {
    if (typeof rawLabel === "number" && Number.isFinite(rawLabel)) {
      var hr = Math.max(0, Math.floor(rawLabel)) % 24;
      return (hr < 10 ? "0" : "") + String(hr) + ":00";
    }
    if (typeof rawLabel === "string") {
      var trimmed = rawLabel.trim();
      if (trimmed.length > 0) {
        return trimmed;
      }
    }
    return "H" + String(index + 1);
  }

  function normalizeEntry(entry, index) {
    if (!entry || typeof entry !== "object") {
      return { label: "H" + String(index + 1), count: 0 };
    }
    var rawLabel =
      entry.label !== undefined
        ? entry.label
        : entry.hour !== undefined
          ? entry.hour
          : entry.bucket !== undefined
            ? entry.bucket
            : entry.time;
    var rawCount =
      entry.count !== undefined
        ? entry.count
        : entry.vehicles !== undefined
          ? entry.vehicles
          : entry.total !== undefined
            ? entry.total
            : entry.value;
    var numericCount = toFiniteNumber(rawCount, 0);
    return {
      label: formatHourLabel(rawLabel, index),
      count: numericCount > 0 ? numericCount : 0,
    };
  }

  function scoreToGrade(score) {
    var num = toFiniteNumber(score, null);
    if (num === null) {
      return "N/A";
    }
    var clamped = Math.min(100, Math.max(0, num));
    if (clamped >= 90) return "A";
    if (clamped >= 80) return "B";
    if (clamped >= 70) return "C";
    if (clamped >= 60) return "D";
    return "F";
  }

  function findPeak(entries) {
    if (!entries || entries.length === 0) {
      return { label: "—", count: 0 };
    }
    var best = entries[0];
    for (var i = 1; i < entries.length; i += 1) {
      if (entries[i].count > best.count) {
        best = entries[i];
      }
    }
    return { label: best.label, count: best.count };
  }

  function computeComparison(comparison) {
    if (!comparison || typeof comparison !== "object") {
      return { deltaPct: null, deltaLabel: "—", trend: "flat" };
    }

    var precomputed = toFiniteNumber(
      comparison.deltaPct !== undefined ? comparison.deltaPct : comparison.deltaPercent,
      null
    );
    var current = toFiniteNumber(
      comparison.current !== undefined
        ? comparison.current
        : comparison.currentVehicles !== undefined
          ? comparison.currentVehicles
          : comparison.currentTotal,
      null
    );
    var previous = toFiniteNumber(
      comparison.previous !== undefined
        ? comparison.previous
        : comparison.previousVehicles !== undefined
          ? comparison.previousVehicles
          : comparison.previousTotal,
      null
    );

    if (current !== null && previous !== null) {
      if (previous <= 0) {
        if (current === previous || (previous === 0 && current === 0)) {
          return { deltaPct: 0, deltaLabel: "0.0%", trend: "flat" };
        }
        if (current > previous) {
          return { deltaPct: null, deltaLabel: "New", trend: "up" };
        }
        return { deltaPct: null, deltaLabel: "—", trend: "down" };
      }
      var pct = roundTo(((current - previous) / previous) * 100, 1);
      var trend = pct > 0 ? "up" : pct < 0 ? "down" : "flat";
      var label = pct > 0 ? "+" + pct.toFixed(1) + "%" : pct.toFixed(1) + "%";
      return { deltaPct: pct, deltaLabel: label, trend: trend };
    }

    if (precomputed !== null) {
      var rounded = roundTo(precomputed, 1);
      var preTrend = rounded > 0 ? "up" : rounded < 0 ? "down" : "flat";
      var preLabel = rounded > 0 ? "+" + rounded.toFixed(1) + "%" : rounded.toFixed(1) + "%";
      return { deltaPct: rounded, deltaLabel: preLabel, trend: preTrend };
    }

    return { deltaPct: null, deltaLabel: "—", trend: "flat" };
  }

  function computeAnalyticsSummary(input) {
    var payload = input && typeof input === "object" ? input : {};
    var rawHourly = Array.isArray(payload.hourly) ? payload.hourly : [];
    var rawPeakHours = Array.isArray(payload.peakHours) ? payload.peakHours : [];

    var hourly = [];
    var totalVehicles = 0;
    for (var i = 0; i < rawHourly.length; i += 1) {
      var item = normalizeEntry(rawHourly[i], i);
      hourly.push(item);
      totalVehicles += item.count;
    }

    var peakCandidates = [];
    for (var j = 0; j < rawPeakHours.length; j += 1) {
      peakCandidates.push(normalizeEntry(rawPeakHours[j], j));
    }

    var peakHour = peakCandidates.length > 0 ? findPeak(peakCandidates) : findPeak(hourly);
    var averageHourlyThroughput =
      hourly.length > 0 ? roundTo(totalVehicles / hourly.length, 2) : 0;

    var rawScore =
      payload.healthScore && typeof payload.healthScore === "object"
        ? payload.healthScore.score
        : payload.healthScore;
    var numericScore = toFiniteNumber(rawScore, null);
    var healthScore =
      numericScore !== null ? roundTo(Math.min(100, Math.max(0, numericScore)), 1) : null;
    var healthGrade = scoreToGrade(healthScore);

    var comp = computeComparison(payload.comparison);

    return {
      totalVehicles: roundTo(totalVehicles, 2),
      averageHourlyThroughput: averageHourlyThroughput,
      bucketCount: hourly.length,
      peakHour: { label: peakHour.label, count: peakHour.count },
      peakHourLabel: peakHour.label,
      peakHourCount: peakHour.count,
      healthScore: healthScore,
      healthGrade: healthGrade,
      deltaPct: comp.deltaPct,
      deltaLabel: comp.deltaLabel,
      trend: comp.trend,
      hourly: hourly,
    };
  }

  function clearChildren(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function createSvgEl(doc, tag, attrs) {
    var el = doc.createElementNS(SVG_NS, tag);
    if (attrs) {
      var keys = Object.keys(attrs);
      for (var i = 0; i < keys.length; i += 1) {
        el.setAttribute(keys[i], String(attrs[keys[i]]));
      }
    }
    return el;
  }

  function cloneSummary(summary) {
    var hourlyCopy = [];
    for (var i = 0; i < summary.hourly.length; i += 1) {
      hourlyCopy.push({
        label: summary.hourly[i].label,
        count: summary.hourly[i].count,
      });
    }
    return {
      totalVehicles: summary.totalVehicles,
      averageHourlyThroughput: summary.averageHourlyThroughput,
      bucketCount: summary.bucketCount,
      peakHour: { label: summary.peakHour.label, count: summary.peakHour.count },
      peakHourLabel: summary.peakHourLabel,
      peakHourCount: summary.peakHourCount,
      healthScore: summary.healthScore,
      healthGrade: summary.healthGrade,
      deltaPct: summary.deltaPct,
      deltaLabel: summary.deltaLabel,
      trend: summary.trend,
      hourly: hourlyCopy,
    };
  }

  function createAnalyticsPanel(container, options) {
    if (!container || typeof container.appendChild !== "function") {
      throw new TypeError("createAnalyticsPanel requires a valid DOM container element");
    }

    var opts = options && typeof options === "object" ? options : {};
    var onWindowChange = typeof opts.onWindowChange === "function" ? opts.onWindowChange : null;
    var doc =
      opts.document ||
      container.ownerDocument ||
      (typeof document !== "undefined" ? document : null);

    if (!doc || typeof doc.createElement !== "function") {
      throw new TypeError("createAnalyticsPanel requires a valid document instance");
    }

    var activeWindow =
      VALID_WINDOWS.indexOf(opts.initialWindow) !== -1 ? opts.initialWindow : DEFAULT_WINDOW;
    var currentSummary = computeAnalyticsSummary({});
    var destroyed = false;
    var listeners = [];

    function addManagedListener(target, type, handler) {
      target.addEventListener(type, handler);
      listeners.push({ target: target, type: type, handler: handler });
    }

    var section = doc.createElement("section");
    section.className = "analytics-panel panel";
    section.setAttribute("role", "region");
    section.setAttribute("aria-label", "Traffic Analytics");
    section.setAttribute("data-window", activeWindow);

    var header = doc.createElement("div");
    header.className = "analytics-header";

    var title = doc.createElement("h2");
    title.className = "analytics-title";
    title.textContent = "Traffic Analytics";
    header.appendChild(title);

    var windowGroup = doc.createElement("div");
    windowGroup.className = "analytics-window-group";
    windowGroup.setAttribute("role", "group");
    windowGroup.setAttribute("aria-label", "Time window");

    var windowButtons = {};
    for (var w = 0; w < VALID_WINDOWS.length; w += 1) {
      (function (winKey) {
        var btn = doc.createElement("button");
        btn.setAttribute("type", "button");
        btn.setAttribute("data-window", winKey);
        btn.setAttribute("aria-pressed", winKey === activeWindow ? "true" : "false");
        btn.className =
          "btn btn-small analytics-window-btn" + (winKey === activeWindow ? " is-active" : "");
        btn.textContent = winKey;
        addManagedListener(btn, "click", function () {
          setWindow(winKey);
        });
        windowButtons[winKey] = btn;
        windowGroup.appendChild(btn);
      })(VALID_WINDOWS[w]);
    }
    header.appendChild(windowGroup);
    section.appendChild(header);

    var kpiGrid = doc.createElement("div");
    kpiGrid.className = "analytics-kpi-grid";

    function buildKpiCard(key, labelText) {
      var card = doc.createElement("article");
      card.className = "analytics-kpi-card";
      card.setAttribute("data-kpi", key);

      var labelEl = doc.createElement("span");
      labelEl.className = "analytics-kpi-label";
      labelEl.textContent = labelText;

      var valueEl = doc.createElement("strong");
      valueEl.className = "analytics-kpi-value";
      valueEl.textContent = "—";

      var metaEl = doc.createElement("span");
      metaEl.className = "analytics-kpi-meta";
      metaEl.textContent = "";

      card.appendChild(labelEl);
      card.appendChild(valueEl);
      card.appendChild(metaEl);
      kpiGrid.appendChild(card);

      return { card: card, label: labelEl, value: valueEl, meta: metaEl };
    }

    var totalCard = buildKpiCard("total-vehicles", "Total Vehicles");
    var peakCard = buildKpiCard("peak-hour", "Peak Hour");
    var healthCard = buildKpiCard("health-score", "Health Score");
    var deltaCard = buildKpiCard("period-delta", "Period Delta");

    var gradeBadge = doc.createElement("span");
    gradeBadge.className = "analytics-grade-badge";
    gradeBadge.setAttribute("data-grade", "N/A");
    gradeBadge.textContent = "N/A";
    healthCard.meta.appendChild(gradeBadge);

    var trendBadge = doc.createElement("span");
    trendBadge.className = "analytics-trend-badge";
    trendBadge.setAttribute("data-trend", "flat");
    trendBadge.textContent = "flat";
    deltaCard.meta.appendChild(trendBadge);

    section.appendChild(kpiGrid);

    var chartWrap = doc.createElement("div");
    chartWrap.className = "analytics-chart-wrap";

    var chartTitle = doc.createElement("h3");
    chartTitle.className = "analytics-chart-title";
    chartTitle.textContent = "Hourly Throughput";
    chartWrap.appendChild(chartTitle);

    var svg = createSvgEl(doc, "svg", {
      viewBox: "0 0 600 200",
      width: "100%",
      role: "img",
      "aria-label": "Hourly vehicle throughput bar chart",
      class: "analytics-bar-chart",
    });
    chartWrap.appendChild(svg);
    section.appendChild(chartWrap);

    container.appendChild(section);

    function renderChart(summary) {
      clearChildren(svg);

      var items = summary.hourly;
      var chartWidth = 600;
      var chartHeight = 200;
      var padLeft = 24;
      var padRight = 24;
      var padTop = 20;
      var padBottom = 34;
      var plotWidth = chartWidth - padLeft - padRight;
      var plotHeight = chartHeight - padTop - padBottom;

      var baseline = createSvgEl(doc, "line", {
        x1: padLeft,
        y1: padTop + plotHeight,
        x2: chartWidth - padRight,
        y2: padTop + plotHeight,
        stroke: "#647ea6",
        "stroke-width": "1",
        class: "analytics-chart-axis",
      });
      svg.appendChild(baseline);

      if (!items || items.length === 0) {
        var emptyText = createSvgEl(doc, "text", {
          x: chartWidth / 2,
          y: padTop + plotHeight / 2,
          "text-anchor": "middle",
          fill: "#8ba0bf",
          "font-size": "13",
          class: "analytics-chart-empty",
        });
        emptyText.textContent = "No hourly data available";
        svg.appendChild(emptyText);
        svg.setAttribute("aria-label", "Hourly vehicle throughput bar chart: no data");
        return;
      }

      var maxCount = 0;
      for (var i = 0; i < items.length; i += 1) {
        if (items[i].count > maxCount) {
          maxCount = items[i].count;
        }
      }

      var step = plotWidth / items.length;
      var barWidth = Math.max(4, Math.min(36, step * 0.68));
      var labelEvery = items.length > 12 ? Math.ceil(items.length / 8) : 1;

      for (var idx = 0; idx < items.length; idx += 1) {
        var point = items[idx];
        var ratio = maxCount > 0 ? point.count / maxCount : 0;
        var barHeight = Math.max(point.count > 0 ? 2 : 0, roundTo(ratio * plotHeight, 2));
        var x = roundTo(padLeft + idx * step + (step - barWidth) / 2, 2);
        var y = roundTo(padTop + plotHeight - barHeight, 2);
        var isPeak = maxCount > 0 && point.count === maxCount;

        var rect = createSvgEl(doc, "rect", {
          x: x,
          y: y,
          width: roundTo(barWidth, 2),
          height: barHeight,
          rx: "3",
          fill: isPeak ? "#38bdf8" : "#2dd4bf",
          class: isPeak ? "analytics-bar analytics-bar-peak" : "analytics-bar",
          "data-hour": point.label,
          "data-count": point.count,
        });

        var tip = createSvgEl(doc, "title");
        tip.textContent = point.label + ": " + String(point.count) + " vehicles";
        rect.appendChild(tip);
        svg.appendChild(rect);

        if (idx % labelEvery === 0 || idx === items.length - 1) {
          var lbl = createSvgEl(doc, "text", {
            x: roundTo(x + barWidth / 2, 2),
            y: chartHeight - 10,
            "text-anchor": "middle",
            fill: "#8ba0bf",
            "font-size": "11",
            class: "analytics-chart-label",
          });
          lbl.textContent = point.label;
          svg.appendChild(lbl);
        }
      }

      svg.setAttribute(
        "aria-label",
        "Hourly vehicle throughput bar chart: " +
          String(items.length) +
          " buckets, total " +
          String(summary.totalVehicles) +
          " vehicles, peak " +
          summary.peakHourLabel
      );
    }

    function renderSummary(summary) {
      totalCard.value.textContent = String(summary.totalVehicles);
      totalCard.meta.textContent = "Avg " + String(summary.averageHourlyThroughput) + "/hr";

      peakCard.value.textContent = summary.peakHourLabel;
      peakCard.meta.textContent = String(summary.peakHourCount) + " vehicles";

      healthCard.value.textContent =
        summary.healthScore !== null ? String(summary.healthScore) + " / 100" : "—";
      gradeBadge.setAttribute("data-grade", summary.healthGrade);
      gradeBadge.textContent = "Grade " + summary.healthGrade;

      deltaCard.value.textContent = summary.deltaLabel;
      trendBadge.setAttribute("data-trend", summary.trend);
      trendBadge.textContent = summary.trend;

      renderChart(summary);
    }

    function update(payload) {
      if (destroyed) {
        return cloneSummary(currentSummary);
      }
      currentSummary = computeAnalyticsSummary(payload);
      renderSummary(currentSummary);
      return cloneSummary(currentSummary);
    }

    function setWindow(windowKey) {
      if (destroyed || VALID_WINDOWS.indexOf(windowKey) === -1) {
        return false;
      }
      var changed = windowKey !== activeWindow;
      activeWindow = windowKey;
      section.setAttribute("data-window", activeWindow);

      for (var i = 0; i < VALID_WINDOWS.length; i += 1) {
        var key = VALID_WINDOWS[i];
        var btn = windowButtons[key];
        var isActive = key === activeWindow;
        btn.setAttribute("aria-pressed", isActive ? "true" : "false");
        btn.className = "btn btn-small analytics-window-btn" + (isActive ? " is-active" : "");
      }

      if (changed && onWindowChange) {
        onWindowChange(activeWindow);
      }
      return true;
    }

    function getSummary() {
      return cloneSummary(currentSummary);
    }

    function getWindow() {
      return activeWindow;
    }

    function destroy() {
      if (destroyed) {
        return;
      }
      destroyed = true;
      for (var i = 0; i < listeners.length; i += 1) {
        var item = listeners[i];
        if (item.target && typeof item.target.removeEventListener === "function") {
          item.target.removeEventListener(item.type, item.handler);
        }
      }
      listeners.length = 0;
      if (section.parentNode && typeof section.parentNode.removeChild === "function") {
        section.parentNode.removeChild(section);
      }
    }

    renderSummary(currentSummary);

    return {
      element: section,
      update: update,
      setWindow: setWindow,
      getSummary: getSummary,
      getWindow: getWindow,
      destroy: destroy,
    };
  }

  var api = {
    VALID_WINDOWS: VALID_WINDOWS.slice(),
    scoreToGrade: scoreToGrade,
    computeAnalyticsSummary: computeAnalyticsSummary,
    createAnalyticsPanel: createAnalyticsPanel,
  };

  if (typeof window !== "undefined") {
    window.TrafficAnalyticsPanel = api;
  } else if (root && typeof root === "object") {
    root.TrafficAnalyticsPanel = api;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : typeof globalThis !== "undefined" ? globalThis : this);
