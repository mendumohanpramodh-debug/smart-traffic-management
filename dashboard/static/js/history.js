/* Historical analytics panel: trend chart (zero-dependency inline SVG), peak-hour summary,
 * signal transition history table, and CSV/JSON export controls.
 */
(function () {
  const T = window.Traffic;
  const panel = document.getElementById("history-panel");
  if (!panel || !T) return;

  const configuredLanes = JSON.parse(panel.dataset.lanes || "[]");
  const LANE_COLORS = [
    "#2dd4bf",
    "#38bdf8",
    "#f59e0b",
    "#f472b6",
    "#a78bfa",
    "#4ade80",
    "#fb923c",
    "#f87171",
  ];

  const el = {
    rangeBadge: document.getElementById("history-range-badge"),
    rangeButtons: Array.from(panel.querySelectorAll(".history-range-btn")),
    exportMetricsCsv: document.getElementById("export-metrics-csv"),
    exportMetricsJson: document.getElementById("export-metrics-json"),
    exportSignalsCsv: document.getElementById("export-signals-csv"),
    exportSignalsJson: document.getElementById("export-signals-json"),
    peakHour: document.getElementById("history-peak-hour"),
    peakDetail: document.getElementById("history-peak-detail"),
    busiestLane: document.getElementById("history-busiest-lane"),
    busiestDetail: document.getElementById("history-busiest-detail"),
    avgVolume: document.getElementById("history-avg-volume"),
    samplesDetail: document.getElementById("history-samples-detail"),
    signalTotal: document.getElementById("history-signal-total"),
    windowDetail: document.getElementById("history-window-detail"),
    laneCards: document.getElementById("history-lane-cards"),
    legend: document.getElementById("history-legend"),
    chart: document.getElementById("history-chart"),
    signalsCount: document.getElementById("history-signals-count"),
    signalsBody: document.getElementById("signals-history-body"),
  };

  let activeRange = "24h";
  let requestSeq = 0;

  function laneColor(index) {
    return LANE_COLORS[index % LANE_COLORS.length];
  }

  function formatHourLabel(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return d.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatAxisTick(iso, range) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso.slice(11, 16);
    if (range === "7d") {
      return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit" });
    }
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function formatTimestamp(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return d.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatDuration(val) {
    if (val == null || val === "") return "—";
    const n = Number(val);
    if (!Number.isFinite(n)) return String(val);
    return n.toFixed(1) + "s";
  }

  function updateControls(range) {
    activeRange = range;
    if (el.rangeBadge) el.rangeBadge.textContent = range;
    if (el.windowDetail) el.windowDetail.textContent = "Last " + range;
    el.rangeButtons.forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.dataset.range === range ? "true" : "false");
    });
    const q = encodeURIComponent(range);
    if (el.exportMetricsCsv) el.exportMetricsCsv.href = "/api/metrics/export.csv?range=" + q;
    if (el.exportMetricsJson) el.exportMetricsJson.href = "/api/metrics/history?range=" + q + "&download=1";
    if (el.exportSignalsCsv) el.exportSignalsCsv.href = "/api/signals/export.csv?range=" + q;
    if (el.exportSignalsJson) el.exportSignalsJson.href = "/api/signals?range=" + q + "&download=1";
  }

  function renderSummary(data, signalTotal) {
    const summary = (data && data.summary) || {};
    const peak = summary.peak_hour || null;
    const byLane = summary.by_lane || {};
    const lanes = (data && data.lanes && data.lanes.length ? data.lanes : configuredLanes) || [];

    if (el.peakHour) {
      el.peakHour.textContent = peak ? formatHourLabel(peak.hour) : "—";
    }
    if (el.peakDetail) {
      el.peakDetail.textContent = peak
        ? peak.avg_total + " avg · " + peak.max_total + " peak vehicles"
        : "No samples in window";
    }

    let busiestName = null;
    let busiestInfo = null;
    Object.keys(byLane).forEach(function (lane) {
      const info = byLane[lane];
      if (!busiestInfo || info.avg_count > busiestInfo.avg_count) {
        busiestName = lane;
        busiestInfo = info;
      }
    });

    if (el.busiestLane) {
      el.busiestLane.textContent = busiestName ? busiestName.toUpperCase() : "—";
    }
    if (el.busiestDetail) {
      el.busiestDetail.textContent = busiestInfo
        ? busiestInfo.avg_count + " avg · max " + busiestInfo.max_count
        : "No lane data";
    }

    const totalAvg = Object.keys(byLane).reduce(function (acc, lane) {
      return acc + (Number(byLane[lane].avg_count) || 0);
    }, 0);
    if (el.avgVolume) {
      el.avgVolume.textContent = summary.total_samples ? totalAvg.toFixed(1) : "0";
    }
    if (el.samplesDetail) {
      const n = summary.total_samples || 0;
      el.samplesDetail.textContent = n + (n === 1 ? " sample" : " samples");
    }
    if (el.signalTotal) {
      el.signalTotal.textContent = String(signalTotal != null ? signalTotal : 0);
    }

    if (el.laneCards) {
      if (!lanes.length || !Object.keys(byLane).length) {
        el.laneCards.innerHTML = "";
      } else {
        el.laneCards.innerHTML = lanes
          .map(function (lane, idx) {
            const info = byLane[lane];
            if (!info) return "";
            const color = laneColor(idx);
            return (
              '<div class="history-lane-card">' +
              '<div class="history-lane-card-top">' +
              '<span class="history-lane-dot" style="background:' + T.esc(color) + '" aria-hidden="true"></span>' +
              '<span class="history-lane-name">' + T.esc(lane) + "</span>" +
              '<strong class="history-lane-avg">' + T.esc(info.avg_count) + " avg</strong>" +
              "</div>" +
              '<div class="muted small">Peak ' +
              T.esc(info.peak_hour_avg) +
              " at " +
              T.esc(formatHourLabel(info.peak_hour)) +
              " · Max " +
              T.esc(info.max_count) +
              "</div>" +
              "</div>"
            );
          })
          .join("");
      }
    }
  }

  function renderLegend(lanes) {
    if (!el.legend) return;
    if (!lanes || !lanes.length) {
      el.legend.innerHTML = "";
      return;
    }
    el.legend.innerHTML = lanes
      .map(function (lane, idx) {
        return (
          '<span class="history-legend-item">' +
          '<i class="swatch" style="background:' +
          T.esc(laneColor(idx)) +
          '" aria-hidden="true"></i>' +
          T.esc(lane) +
          "</span>"
        );
      })
      .join("");
  }

  function renderChart(data) {
    if (!el.chart) return;
    const lanes = (data && data.lanes && data.lanes.length ? data.lanes : configuredLanes) || [];
    const buckets = (data && data.buckets) || [];
    renderLegend(lanes);

    if (!buckets.length) {
      el.chart.innerHTML =
        '<p class="muted small history-empty">No historical lane metrics recorded for the selected time range yet.</p>';
      return;
    }

    const width = 800;
    const height = 260;
    const pad = { top: 18, right: 36, bottom: 40, left: 46 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    let maxVal = 0;
    buckets.forEach(function (b) {
      lanes.forEach(function (lane) {
        const v = Number((b.counts && b.counts[lane]) || 0);
        if (v > maxVal) maxVal = v;
      });
    });
    const yMax = Math.max(4, Math.ceil(maxVal * 1.15));
    const yTicks = 4;

    function xFor(idx) {
      if (buckets.length === 1) return pad.left + plotW / 2;
      return pad.left + (idx / (buckets.length - 1)) * plotW;
    }

    function yFor(val) {
      return pad.top + plotH - (Math.max(0, val) / yMax) * plotH;
    }

    const parts = [];
    const titleId = "history-chart-title";
    const descId = "history-chart-desc";
    parts.push(
      '<svg class="trend-svg" viewBox="0 0 ' +
        width +
        " " +
        height +
        '" role="img" aria-labelledby="' +
        titleId +
        " " +
        descId +
        '">'
    );
    parts.push(
      "<title id=\"" +
        titleId +
        "\">Lane vehicle volume trend for the last " +
        T.esc(activeRange) +
        "</title>"
    );
    parts.push(
      "<desc id=\"" +
        descId +
        "\">Multi-lane line chart showing average vehicle counts across " +
        T.esc(buckets.length) +
        " time buckets for lanes: " +
        T.esc(lanes.join(", ")) +
        ".</desc>"
    );

    // Horizontal gridlines & Y-axis labels
    for (let i = 0; i <= yTicks; i++) {
      const val = (yMax / yTicks) * i;
      const y = yFor(val);
      parts.push(
        '<line class="chart-grid" x1="' +
          pad.left +
          '" y1="' +
          y.toFixed(1) +
          '" x2="' +
          (width - pad.right) +
          '" y2="' +
          y.toFixed(1) +
          '" />'
      );
      parts.push(
        '<text class="chart-axis-label" x="' +
          (pad.left - 8) +
          '" y="' +
          (y + 4).toFixed(1) +
          '" text-anchor="end">' +
          T.esc(Math.round(val)) +
          "</text>"
      );
    }

    // X-axis baseline & labels (up to 6 evenly spaced labels)
    parts.push(
      '<line class="chart-axis" x1="' +
        pad.left +
        '" y1="' +
        (pad.top + plotH) +
        '" x2="' +
        (width - pad.right) +
        '" y2="' +
        (pad.top + plotH) +
        '" />'
    );
    const maxLabels = Math.min(6, buckets.length);
    const labelIndices = [];
    if (maxLabels === 1) {
      labelIndices.push(0);
    } else {
      for (let i = 0; i < maxLabels; i++) {
        const idx = Math.round((i * (buckets.length - 1)) / (maxLabels - 1));
        if (labelIndices.indexOf(idx) === -1) labelIndices.push(idx);
      }
    }
    labelIndices.forEach(function (idx) {
      const x = xFor(idx);
      parts.push(
        '<text class="chart-axis-label" x="' +
          x.toFixed(1) +
          '" y="' +
          (height - 12) +
          '" text-anchor="middle">' +
          T.esc(formatAxisTick(buckets[idx].ts, activeRange)) +
          "</text>"
      );
    });

    // Series polylines & data points
    const showDots = buckets.length <= 40;
    lanes.forEach(function (lane, laneIdx) {
      const color = laneColor(laneIdx);
      const pts = buckets.map(function (b, idx) {
        const val = Number((b.counts && b.counts[lane]) || 0);
        return xFor(idx).toFixed(1) + "," + yFor(val).toFixed(1);
      });
      if (pts.length > 1) {
        parts.push(
          '<polyline class="chart-line" fill="none" stroke="' +
            T.esc(color) +
            '" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round" points="' +
            pts.join(" ") +
            '" />'
        );
      }
      if (showDots) {
        buckets.forEach(function (b, idx) {
          const val = Number((b.counts && b.counts[lane]) || 0);
          parts.push(
            '<circle class="chart-point" cx="' +
              xFor(idx).toFixed(1) +
              '" cy="' +
              yFor(val).toFixed(1) +
              '" r="3.4" fill="' +
              T.esc(color) +
              '"><title>' +
              T.esc(lane + ": " + val + " avg vehicles at " + formatHourLabel(b.ts)) +
              "</title></circle>"
          );
        });
      }
    });

    parts.push("</svg>");
    el.chart.innerHTML = parts.join("");
  }

  function renderSignalsHistory(items, total) {
    if (!el.signalsBody) return;
    const list = items || [];
    if (el.signalsCount) {
      el.signalsCount.textContent = String(total != null ? total : list.length);
    }
    if (!list.length) {
      el.signalsBody.innerHTML =
        '<tr><td colspan="6" class="muted">No signal transitions recorded in this time range.</td></tr>';
      return;
    }
    el.signalsBody.innerHTML = list
      .map(function (ev) {
        const prevState = ev.previous_state || "—";
        const newState = ev.new_state || "—";
        return (
          "<tr>" +
          "<td>" + T.esc(formatTimestamp(ev.ts)) + "</td>" +
          "<td>" + T.esc(ev.lane_id || "—") + "</td>" +
          '<td><span class="signal-state ' + T.esc(prevState) + '">' + T.esc(prevState) + "</span></td>" +
          '<td><span class="signal-state ' + T.esc(newState) + '">' + T.esc(newState) + "</span></td>" +
          "<td>" + T.esc(ev.reason || "—") + "</td>" +
          "<td>" + T.esc(formatDuration(ev.duration)) + "</td>" +
          "</tr>"
        );
      })
      .join("");
  }

  async function loadRange(range, announceChange) {
    updateControls(range);
    const seq = ++requestSeq;
    try {
      const q = encodeURIComponent(range);
      const results = await Promise.all([
        T.fetchJSON("/api/metrics/history?range=" + q),
        T.fetchJSON("/api/signals?range=" + q + "&limit=50"),
      ]);
      if (seq !== requestSeq) return;
      const historyData = results[0];
      const signalsData = results[1];
      const signalTotal =
        signalsData && signalsData.total != null
          ? signalsData.total
          : (signalsData && signalsData.recent && signalsData.recent.length) || 0;
      renderSummary(historyData, signalTotal);
      renderChart(historyData);
      renderSignalsHistory((signalsData && signalsData.recent) || [], signalTotal);
      if (announceChange) {
        T.announce("Historical analytics updated for the last " + range + ".", "polite");
      }
    } catch (err) {
      if (seq !== requestSeq) return;
      if (el.chart) {
        el.chart.innerHTML =
          '<p class="muted small history-empty">Unable to load historical metrics: ' +
          T.esc(err && err.message ? err.message : "request failed") +
          "</p>";
      }
    }
  }

  el.rangeButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      const nextRange = btn.dataset.range || "24h";
      if (nextRange !== activeRange) {
        loadRange(nextRange, true);
      }
    });
  });

  loadRange(activeRange, false);
})();
