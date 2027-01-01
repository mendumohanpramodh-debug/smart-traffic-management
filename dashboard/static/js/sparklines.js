/* Zero-dependency, strict-CSP SVG sparkline and mini bar chart helpers. */
(function () {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";

  function round2(value) {
    return Math.round(value * 100) / 100;
  }

  function toPositiveNumber(value, fallback) {
    var n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : fallback;
  }

  function toNonNegativeNumber(value, fallback) {
    var n = Number(value);
    return Number.isFinite(n) && n >= 0 ? n : fallback;
  }

  function toFiniteNumberOrNull(value) {
    if (value === null || value === undefined || typeof value === "boolean") {
      return null;
    }
    if (typeof value === "string" && value.trim() === "") {
      return null;
    }
    var n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  function clamp01(value) {
    if (value < 0) return 0;
    if (value > 1) return 1;
    return value;
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function getDocument(container) {
    if (container && container.ownerDocument) {
      return container.ownerDocument;
    }
    if (typeof document !== "undefined") {
      return document;
    }
    return null;
  }

  function createSvgEl(doc, tag, attrs) {
    var el = doc.createElementNS(SVG_NS, tag);
    if (attrs) {
      var keys = Object.keys(attrs);
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        if (attrs[key] !== undefined && attrs[key] !== null) {
          el.setAttribute(key, String(attrs[key]));
        }
      }
    }
    return el;
  }

  /**
   * Normalize a numeric series into SVG coordinates for a sparkline.
   *
   * @param {Array<number>} values
   * @param {Object} [options]
   * @param {number} [options.width=160]
   * @param {number} [options.height=40]
   * @param {number} [options.padding=4]
   * @param {number} [options.min]
   * @param {number} [options.max]
   * @returns {{points: Array<{x:number,y:number,value:number}>, polyline: string, areaPath: string, min: (number|null), max: (number|null), latest: (number|null)}}
   */
  function computeSparklinePoints(values, options) {
    var opts = options || {};
    var width = toPositiveNumber(opts.width, 160);
    var height = toPositiveNumber(opts.height, 40);
    var rawPadding = toNonNegativeNumber(opts.padding, 4);
    var maxPadding = Math.min(width, height) / 2;
    var padding = Math.min(rawPadding, maxPadding);

    var clean = [];
    if (Array.isArray(values)) {
      for (var i = 0; i < values.length; i += 1) {
        var num = toFiniteNumberOrNull(values[i]);
        if (num !== null) {
          clean.push(num);
        }
      }
    }

    if (clean.length === 0) {
      return {
        points: [],
        polyline: "",
        areaPath: "",
        min: null,
        max: null,
        latest: null,
      };
    }

    var dataMin = clean[0];
    var dataMax = clean[0];
    for (var j = 1; j < clean.length; j += 1) {
      if (clean[j] < dataMin) dataMin = clean[j];
      if (clean[j] > dataMax) dataMax = clean[j];
    }

    var customMin = toFiniteNumberOrNull(opts.min);
    var customMax = toFiniteNumberOrNull(opts.max);
    var lo = customMin !== null ? customMin : dataMin;
    var hi = customMax !== null ? customMax : dataMax;
    if (lo > hi) {
      var tmp = lo;
      lo = hi;
      hi = tmp;
    }

    var innerW = Math.max(0, width - 2 * padding);
    var innerH = Math.max(0, height - 2 * padding);
    var span = hi - lo;
    var count = clean.length;
    var points = [];
    var polylineParts = [];

    for (var k = 0; k < count; k += 1) {
      var val = clean[k];
      var x = count === 1
        ? padding + innerW / 2
        : padding + (k / (count - 1)) * innerW;
      var y;
      if (span === 0) {
        y = padding + innerH / 2;
      } else {
        var norm = clamp01((val - lo) / span);
        y = padding + (1 - norm) * innerH;
      }
      var rx = round2(x);
      var ry = round2(y);
      points.push({ x: rx, y: ry, value: val });
      polylineParts.push(rx + "," + ry);
    }

    var polyline = polylineParts.join(" ");
    var areaPath = "";
    if (points.length >= 2) {
      var baseline = round2(height - padding);
      var segments = ["M " + points[0].x + "," + points[0].y];
      for (var m = 1; m < points.length; m += 1) {
        segments.push("L " + points[m].x + "," + points[m].y);
      }
      segments.push("L " + points[points.length - 1].x + "," + baseline);
      segments.push("L " + points[0].x + "," + baseline);
      segments.push("Z");
      areaPath = segments.join(" ");
    }

    return {
      points: points,
      polyline: polyline,
      areaPath: areaPath,
      min: lo,
      max: hi,
      latest: clean[clean.length - 1],
    };
  }

  /**
   * Render or update an accessible SVG sparkline inside container.
   *
   * @param {Element} container
   * @param {Array<number>} values
   * @param {Object} [options]
   * @returns {SVGElement|null}
   */
  function renderSparkline(container, values, options) {
    if (!container) return null;
    var doc = getDocument(container);
    if (!doc || typeof doc.createElementNS !== "function") return null;

    var opts = options || {};
    var width = toPositiveNumber(opts.width, 160);
    var height = toPositiveNumber(opts.height, 40);
    var stroke = opts.stroke || "#2dd4bf";
    var strokeWidth = toPositiveNumber(opts.strokeWidth, 2);
    var showArea = opts.showArea !== false;
    var areaFill = opts.areaFill || "rgba(45, 212, 191, 0.16)";
    var showDot = opts.showDot !== false;
    var dotRadius = toPositiveNumber(opts.dotRadius, 3);
    var dotFill = opts.dotFill || stroke;

    var geo = computeSparklinePoints(values, opts);
    var defaultLabel = geo.points.length > 0
      ? "Sparkline: " + geo.points.length + " points, latest " + geo.latest +
        ", range " + geo.min + " to " + geo.max
      : "Sparkline: no data";
    var ariaLabel = opts.ariaLabel || opts.label || defaultLabel;

    var svg = createSvgEl(doc, "svg", {
      viewBox: "0 0 " + width + " " + height,
      width: width,
      height: height,
      role: "img",
      "aria-label": ariaLabel,
      class: opts.className || "traffic-sparkline",
    });

    var title = createSvgEl(doc, "title");
    title.textContent = ariaLabel;
    svg.appendChild(title);

    if (geo.points.length > 0) {
      if (showArea && geo.areaPath) {
        svg.appendChild(
          createSvgEl(doc, "path", {
            d: geo.areaPath,
            fill: areaFill,
            stroke: "none",
          })
        );
      }

      svg.appendChild(
        createSvgEl(doc, "polyline", {
          points: geo.polyline,
          fill: "none",
          stroke: stroke,
          "stroke-width": strokeWidth,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        })
      );

      if (showDot) {
        var last = geo.points[geo.points.length - 1];
        svg.appendChild(
          createSvgEl(doc, "circle", {
            cx: last.x,
            cy: last.y,
            r: dotRadius,
            fill: dotFill,
          })
        );
      }
    }

    clearChildren(container);
    container.appendChild(svg);
    return svg;
  }

  /**
   * Compute bar chart geometry for per-lane counts or density comparisons.
   *
   * @param {Array<{label:string,value:number,color?:string}>} items
   * @param {Object} [options]
   * @param {number} [options.width=200]
   * @param {number} [options.height=60]
   * @param {number} [options.gap=4]
   * @param {number} [options.padding=0]
   * @param {number} [options.max]
   * @returns {Array<{label:string,value:number,x:number,y:number,width:number,height:number,ratio:number}>}
   */
  function computeBarSeries(items, options) {
    if (!Array.isArray(items) || items.length === 0) {
      return [];
    }

    var opts = options || {};
    var width = toPositiveNumber(opts.width, 200);
    var height = toPositiveNumber(opts.height, 60);
    var rawGap = toNonNegativeNumber(opts.gap, 4);
    var rawPadding = toNonNegativeNumber(opts.padding, 0);
    var maxPadding = Math.min(width, height) / 2;
    var padding = Math.min(rawPadding, maxPadding);

    var innerW = Math.max(0, width - 2 * padding);
    var innerH = Math.max(0, height - 2 * padding);
    var count = items.length;

    var sanitized = [];
    var dataMax = 0;
    for (var i = 0; i < count; i += 1) {
      var item = items[i] && typeof items[i] === "object" ? items[i] : {};
      var label = item.label !== undefined && item.label !== null && String(item.label).trim() !== ""
        ? String(item.label)
        : "Item " + (i + 1);
      var parsed = toFiniteNumberOrNull(item.value);
      var val = parsed !== null && parsed > 0 ? parsed : 0;
      if (val > dataMax) dataMax = val;
      sanitized.push({ label: label, value: val });
    }

    var customMax = toFiniteNumberOrNull(opts.max);
    var scaleMax = customMax !== null && customMax > 0 ? customMax : dataMax;

    var gapCount = Math.max(0, count - 1);
    var effectiveGap = gapCount > 0 ? Math.min(rawGap, innerW / gapCount) : 0;
    var barWidth = Math.max(0, (innerW - effectiveGap * gapCount) / count);

    var bars = [];
    for (var j = 0; j < count; j += 1) {
      var entry = sanitized[j];
      var ratio = scaleMax > 0 ? clamp01(entry.value / scaleMax) : 0;
      var barH = ratio * innerH;
      var x = padding + j * (barWidth + effectiveGap);
      var y = padding + (innerH - barH);

      bars.push({
        label: entry.label,
        value: entry.value,
        x: round2(x),
        y: round2(y),
        width: round2(barWidth),
        height: round2(barH),
        ratio: round2(ratio),
      });
    }

    return bars;
  }

  /**
   * Render an accessible SVG bar chart with per-bar <title> tooltips.
   *
   * @param {Element} container
   * @param {Array<{label:string,value:number,color?:string}>} items
   * @param {Object} [options]
   * @returns {SVGElement|null}
   */
  function renderBarChart(container, items, options) {
    if (!container) return null;
    var doc = getDocument(container);
    if (!doc || typeof doc.createElementNS !== "function") return null;

    var opts = options || {};
    var width = toPositiveNumber(opts.width, 200);
    var height = toPositiveNumber(opts.height, 60);
    var barFill = opts.barFill || "#38bdf8";
    var cornerRadius = toNonNegativeNumber(opts.rx, 2);

    var bars = computeBarSeries(items, opts);
    var summaryParts = [];
    for (var i = 0; i < bars.length; i += 1) {
      summaryParts.push(bars[i].label + ": " + bars[i].value);
    }
    var defaultLabel = bars.length > 0
      ? "Bar chart: " + summaryParts.join(", ")
      : "Bar chart: no data";
    var ariaLabel = opts.ariaLabel || opts.label || defaultLabel;

    var svg = createSvgEl(doc, "svg", {
      viewBox: "0 0 " + width + " " + height,
      width: width,
      height: height,
      role: "img",
      "aria-label": ariaLabel,
      class: opts.className || "traffic-barchart",
    });

    var chartTitle = createSvgEl(doc, "title");
    chartTitle.textContent = ariaLabel;
    svg.appendChild(chartTitle);

    for (var j = 0; j < bars.length; j += 1) {
      var bar = bars[j];
      var sourceItem = Array.isArray(items) && items[j] ? items[j] : null;
      var fill = sourceItem && sourceItem.color ? sourceItem.color : barFill;

      var rect = createSvgEl(doc, "rect", {
        x: bar.x,
        y: bar.y,
        width: bar.width,
        height: bar.height,
        rx: cornerRadius,
        fill: fill,
        "data-label": bar.label,
        "data-value": bar.value,
      });

      var tip = createSvgEl(doc, "title");
      tip.textContent = bar.label + ": " + bar.value;
      rect.appendChild(tip);

      svg.appendChild(rect);
    }

    clearChildren(container);
    container.appendChild(svg);
    return svg;
  }

  var api = {
    computeSparklinePoints: computeSparklinePoints,
    renderSparkline: renderSparkline,
    computeBarSeries: computeBarSeries,
    renderBarChart: renderBarChart,
  };

  if (typeof window !== "undefined" && window) {
    window.TrafficSparklines = api;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
})();
