/* Accessible 4-way intersection SVG schematic component (zero dependencies, strict CSP). */
(function (root) {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';

  const APPROACHES = Object.freeze([
    { id: 'lane_1', direction: 'North', shortDir: 'N', tag: 'NORTH · L1' },
    { id: 'lane_2', direction: 'East', shortDir: 'E', tag: 'EAST · L2' },
    { id: 'lane_3', direction: 'South', shortDir: 'S', tag: 'SOUTH · L3' },
    { id: 'lane_4', direction: 'West', shortDir: 'W', tag: 'WEST · L4' },
  ]);

  const APPROACH_IDS = Object.freeze(APPROACHES.map(function (a) { return a.id; }));

  const SIGNAL_STYLES = Object.freeze({
    GREEN: Object.freeze({
      signal: 'GREEN',
      color: '#22c55e',
      bgTint: 'rgba(34, 197, 94, 0.14)',
      stroke: '#22c55e',
      shape: 'triangle',
      code: 'G',
      label: 'GREEN',
      symbol: 'GO',
    }),
    YELLOW: Object.freeze({
      signal: 'YELLOW',
      color: '#f59e0b',
      bgTint: 'rgba(245, 158, 11, 0.16)',
      stroke: '#f59e0b',
      shape: 'diamond',
      code: 'Y',
      label: 'YELLOW',
      symbol: 'WAIT',
    }),
    RED: Object.freeze({
      signal: 'RED',
      color: '#ef4444',
      bgTint: 'rgba(239, 68, 68, 0.06)',
      stroke: '#334155',
      shape: 'octagon',
      code: 'R',
      label: 'RED',
      symbol: 'STOP',
    }),
  });

  const DENSITY_COLORS = Object.freeze({
    CLEAR: '#22c55e',
    LOW: '#38bdf8',
    MODERATE: '#f59e0b',
    HIGH: '#fb923c',
    CONGESTED: '#ef4444',
    CRITICAL: '#ef4444',
  });

  const APPROACH_LAYOUT = Object.freeze({
    lane_1: {
      hit: { x: 172, y: 44, width: 116, height: 120 },
      stopLine: { x1: 174, y1: 166, x2: 286, y2: 166 },
      title: { x: 230, y: 60 },
      badgeRect: { x: 176, y: 68, width: 108, height: 24 },
      badgeText: { x: 230, y: 84 },
      housing: { x: 182, y: 102, width: 96, height: 44 },
      lamp: { cx: 202, cy: 124, r: 12 },
      signalText: { x: 244, y: 128 },
    },
    lane_2: {
      hit: { x: 296, y: 172, width: 120, height: 116 },
      stopLine: { x1: 294, y1: 174, x2: 294, y2: 286 },
      title: { x: 356, y: 190 },
      housing: { x: 308, y: 198, width: 96, height: 44 },
      lamp: { cx: 328, cy: 220, r: 12 },
      signalText: { x: 370, y: 224 },
      badgeRect: { x: 302, y: 252, width: 108, height: 24 },
      badgeText: { x: 356, y: 268 },
    },
    lane_3: {
      hit: { x: 172, y: 296, width: 116, height: 120 },
      stopLine: { x1: 174, y1: 294, x2: 286, y2: 294 },
      housing: { x: 182, y: 310, width: 96, height: 44 },
      lamp: { cx: 202, cy: 332, r: 12 },
      signalText: { x: 244, y: 336 },
      badgeRect: { x: 176, y: 364, width: 108, height: 24 },
      badgeText: { x: 230, y: 380 },
      title: { x: 230, y: 406 },
    },
    lane_4: {
      hit: { x: 44, y: 172, width: 120, height: 116 },
      stopLine: { x1: 166, y1: 174, x2: 166, y2: 286 },
      title: { x: 104, y: 190 },
      housing: { x: 56, y: 198, width: 96, height: 44 },
      lamp: { cx: 76, cy: 220, r: 12 },
      signalText: { x: 118, y: 224 },
      badgeRect: { x: 50, y: 252, width: 108, height: 24 },
      badgeText: { x: 104, y: 268 },
    },
  });

  function isKnownLane(laneId) {
    return typeof laneId === 'string' && APPROACH_IDS.indexOf(laneId) !== -1;
  }

  function normalizeCount(value) {
    const num = Number(value);
    if (!Number.isFinite(num) || num < 0) return 0;
    return Math.floor(num);
  }

  function normalizeDensity(value) {
    if (typeof value !== 'string' || !value.trim()) return 'CLEAR';
    return value.trim().toUpperCase();
  }

  function normalizePhase(phase) {
    if (typeof phase !== 'string' || !phase.trim()) return 'ALL_RED';
    const upper = phase.trim().toUpperCase();
    if (upper === 'GREEN' || upper === 'YELLOW' || upper === 'ALL_RED' || upper === 'RED') {
      return upper;
    }
    return 'ALL_RED';
  }

  function normalizeRemaining(value) {
    if (value == null || value === '') return null;
    const num = Number(value);
    if (!Number.isFinite(num)) return null;
    return Math.max(0, Math.ceil(num));
  }

  function shapePoints(shape, cx, cy, r) {
    if (shape === 'triangle') {
      const topY = cy - r;
      const botY = cy + r * 0.78;
      const halfW = r * 0.92;
      return (
        cx + ',' + topY.toFixed(1) + ' ' +
        (cx + halfW).toFixed(1) + ',' + botY.toFixed(1) + ' ' +
        (cx - halfW).toFixed(1) + ',' + botY.toFixed(1)
      );
    }
    if (shape === 'diamond') {
      return (
        cx + ',' + (cy - r).toFixed(1) + ' ' +
        (cx + r).toFixed(1) + ',' + cy + ' ' +
        cx + ',' + (cy + r).toFixed(1) + ' ' +
        (cx - r).toFixed(1) + ',' + cy
      );
    }
    // Octagon for RED (distinct from triangle and diamond)
    const d = r * 0.42;
    return (
      (cx - d).toFixed(1) + ',' + (cy - r).toFixed(1) + ' ' +
      (cx + d).toFixed(1) + ',' + (cy - r).toFixed(1) + ' ' +
      (cx + r).toFixed(1) + ',' + (cy - d).toFixed(1) + ' ' +
      (cx + r).toFixed(1) + ',' + (cy + d).toFixed(1) + ' ' +
      (cx + d).toFixed(1) + ',' + (cy + r).toFixed(1) + ' ' +
      (cx - d).toFixed(1) + ',' + (cy + r).toFixed(1) + ' ' +
      (cx - r).toFixed(1) + ',' + (cy + d).toFixed(1) + ' ' +
      (cx - r).toFixed(1) + ',' + (cy - d).toFixed(1)
    );
  }

  function buildAriaLabel(summary) {
    const parts = [];
    const activeApproach = summary.activeLane ? summary.approaches[summary.activeLane] : null;

    if (summary.emergency) {
      const emApproach = summary.emergencyLane ? summary.approaches[summary.emergencyLane] : null;
      parts.push(
        emApproach
          ? 'Emergency corridor active on ' + emApproach.direction + ' (' + emApproach.id + ')'
          : 'Emergency corridor active'
      );
    }

    if (activeApproach && (summary.phase === 'GREEN' || summary.phase === 'YELLOW')) {
      parts.push(
        'Phase ' + summary.phase + ' on ' + activeApproach.direction + ' (' + activeApproach.id + ')'
      );
    } else {
      parts.push('Phase ' + summary.phase + ', all approaches RED');
    }

    if (summary.remainingSeconds != null) {
      parts.push(summary.remainingSeconds + 's remaining');
    }

    const laneCounts = APPROACHES.map(function (a) {
      const item = summary.approaches[a.id];
      return a.direction + ' ' + item.count;
    }).join(', ');

    parts.push('Vehicles: ' + summary.totalVehicles + ' total (' + laneCounts + ')');
    return '4-way intersection map. ' + parts.join('. ') + '.';
  }

  /**
   * Pure helper computing deterministic lamp states, colors, colorblind-safe shapes,
   * labels, vehicle counts, and emergency highlight state for all 4 approaches.
   */
  function computeApproachVisuals(state) {
    const s = state && typeof state === 'object' ? state : {};
    const lanesData = s.lanes && typeof s.lanes === 'object' ? s.lanes : {};

    const emergency = Boolean(s.emergency);
    const rawActiveLane = isKnownLane(s.activeLane) ? s.activeLane : null;
    const emergencyLane = emergency
      ? (isKnownLane(s.emergencyLane) ? s.emergencyLane : rawActiveLane)
      : null;

    const phase = s.phase != null
      ? normalizePhase(s.phase)
      : (emergency && emergencyLane ? 'GREEN' : 'ALL_RED');

    const effectiveActiveLane = emergency && emergencyLane ? emergencyLane : rawActiveLane;
    const remainingSeconds = normalizeRemaining(s.remainingSeconds);

    const approaches = {};
    let totalVehicles = 0;

    APPROACHES.forEach(function (meta) {
      const laneInfo = lanesData[meta.id] && typeof lanesData[meta.id] === 'object'
        ? lanesData[meta.id]
        : {};
      const count = normalizeCount(laneInfo.count);
      const density = normalizeDensity(laneInfo.density);
      const densityColor = DENSITY_COLORS[density] || '#8ba0bf';
      totalVehicles += count;

      let signal = 'RED';
      if (effectiveActiveLane === meta.id && (phase === 'GREEN' || phase === 'YELLOW')) {
        signal = phase;
      }

      const style = SIGNAL_STYLES[signal];
      const isEmergency = emergency && emergencyLane === meta.id;
      const isActive = signal === 'GREEN' || signal === 'YELLOW';

      const vehicleWord = count === 1 ? 'vehicle' : 'vehicles';
      const approachAria =
        meta.direction + ' approach (' + meta.id + '): ' +
        style.label + ', ' + count + ' ' + vehicleWord + ', ' + density + ' density' +
        (isEmergency ? ', emergency priority' : '');

      approaches[meta.id] = {
        id: meta.id,
        direction: meta.direction,
        shortDir: meta.shortDir,
        tag: meta.tag,
        signal: style.signal,
        color: style.color,
        bgTint: style.bgTint,
        stroke: isEmergency ? '#ef4444' : style.stroke,
        shape: style.shape,
        code: style.code,
        label: style.label,
        symbol: style.symbol,
        count: count,
        density: density,
        densityColor: densityColor,
        isActive: isActive,
        isEmergency: isEmergency,
        ariaLabel: approachAria,
      };
    });

    const result = {
      phase: phase,
      activeLane: effectiveActiveLane,
      remainingSeconds: remainingSeconds,
      emergency: emergency,
      emergencyLane: emergencyLane,
      totalVehicles: totalVehicles,
      approaches: approaches,
      ariaLabel: '',
    };

    result.ariaLabel = buildAriaLabel(result);
    return result;
  }

  function setAttrs(el, attrs) {
    Object.keys(attrs).forEach(function (key) {
      el.setAttribute(key, String(attrs[key]));
    });
    return el;
  }

  function svgEl(doc, tag, attrs, text) {
    const el = doc.createElementNS(SVG_NS, tag);
    if (attrs) setAttrs(el, attrs);
    if (text != null) el.textContent = String(text);
    return el;
  }

  /**
   * Creates an accessible 4-way intersection SVG schematic inside `container`.
   */
  function createIntersectionMap(container, options) {
    if (!container || typeof container.appendChild !== 'function') {
      throw new TypeError('createIntersectionMap requires a valid DOM container element');
    }

    const opts = options && typeof options === 'object' ? options : {};
    const doc = opts.document || container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElementNS !== 'function') {
      throw new Error('A DOM document supporting createElementNS is required');
    }

    const onLaneSelect = typeof opts.onLaneSelect === 'function' ? opts.onLaneSelect : null;
    const titleText = typeof opts.title === 'string' && opts.title.trim()
      ? opts.title.trim()
      : '4-Way Intersection Signal Map';

    const svgAttrs = {
      viewBox: '0 0 460 460',
      role: 'img',
      'aria-label': titleText,
      'class': 'intersection-map-svg',
    };
    if (opts.width != null) svgAttrs.width = String(opts.width);
    if (opts.height != null) svgAttrs.height = String(opts.height);

    const svg = svgEl(doc, 'svg', svgAttrs);
    const titleEl = svgEl(doc, 'title', null, titleText);
    svg.appendChild(titleEl);

    // Outer frame
    svg.appendChild(svgEl(doc, 'rect', {
      x: 4,
      y: 4,
      width: 452,
      height: 452,
      rx: 16,
      fill: '#0b1220',
      stroke: '#263854',
      'stroke-width': 2,
    }));

    // Road geometry
    const roadsGroup = svgEl(doc, 'g', { 'data-role': 'road-geometry', 'aria-hidden': 'true' });
    roadsGroup.appendChild(svgEl(doc, 'rect', {
      x: 170, y: 42, width: 120, height: 376, rx: 8, fill: '#1c2940', stroke: '#324766', 'stroke-width': 1.5,
    }));
    roadsGroup.appendChild(svgEl(doc, 'rect', {
      x: 42, y: 170, width: 376, height: 120, rx: 8, fill: '#1c2940', stroke: '#324766', 'stroke-width': 1.5,
    }));
    roadsGroup.appendChild(svgEl(doc, 'rect', {
      x: 170, y: 170, width: 120, height: 120, fill: '#22324d',
    }));

    // Dashed lane center dividers
    const dividers = [
      { x1: 230, y1: 48, x2: 230, y2: 162 },
      { x1: 230, y1: 298, x2: 230, y2: 412 },
      { x1: 48, y1: 230, x2: 162, y2: 230 },
      { x1: 298, y1: 230, x2: 412, y2: 230 },
    ];
    dividers.forEach(function (d) {
      roadsGroup.appendChild(svgEl(doc, 'line', {
        x1: d.x1,
        y1: d.y1,
        x2: d.x2,
        y2: d.y2,
        stroke: '#475e80',
        'stroke-width': 2,
        'stroke-dasharray': '8 6',
      }));
    });
    svg.appendChild(roadsGroup);

    // Emergency banner at top (hidden by default)
    const emergencyBanner = svgEl(doc, 'g', {
      'data-role': 'emergency-banner',
      display: 'none',
      visibility: 'hidden',
      opacity: '0',
    });
    emergencyBanner.appendChild(svgEl(doc, 'rect', {
      x: 70,
      y: 10,
      width: 320,
      height: 24,
      rx: 12,
      fill: '#7f1d1d',
      stroke: '#ef4444',
      'stroke-width': 1.5,
    }));
    const emergencyBannerText = svgEl(doc, 'text', {
      x: 230,
      y: 26,
      'text-anchor': 'middle',
      fill: '#fee2e2',
      'font-size': 11,
      'font-weight': '700',
      'font-family': 'system-ui, sans-serif',
      'data-role': 'emergency-banner-text',
    }, 'EMERGENCY CORRIDOR ACTIVE');
    emergencyBanner.appendChild(emergencyBannerText);
    svg.appendChild(emergencyBanner);

    // Interactive approach groups
    const laneNodes = {};
    const listeners = [];
    let selectedLane = null;

    function updateSelectionVisuals() {
      APPROACH_IDS.forEach(function (laneId) {
        const node = laneNodes[laneId];
        const isSelected = selectedLane === laneId;
        node.group.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
        node.group.setAttribute('data-selected', isSelected ? 'true' : 'false');
        node.selectionRing.setAttribute('stroke', isSelected ? '#2dd4bf' : 'none');
      });
    }

    function selectLane(laneId) {
      selectedLane = laneId;
      updateSelectionVisuals();
      if (onLaneSelect) {
        onLaneSelect(laneId);
      }
    }

    APPROACHES.forEach(function (meta) {
      const layout = APPROACH_LAYOUT[meta.id];
      const group = svgEl(doc, 'g', {
        'data-lane': meta.id,
        'data-direction': meta.direction,
        'data-signal': 'RED',
        role: 'button',
        tabindex: '0',
        'aria-label': meta.direction + ' approach (' + meta.id + '): RED, 0 vehicles, CLEAR density',
        'aria-pressed': 'false',
        cursor: 'pointer',
      });

      const hitRect = svgEl(doc, 'rect', {
        x: layout.hit.x,
        y: layout.hit.y,
        width: layout.hit.width,
        height: layout.hit.height,
        rx: 6,
        fill: SIGNAL_STYLES.RED.bgTint,
        stroke: 'none',
        'data-role': 'approach-bg',
      });
      group.appendChild(hitRect);

      const selectionRing = svgEl(doc, 'rect', {
        x: layout.hit.x + 1,
        y: layout.hit.y + 1,
        width: layout.hit.width - 2,
        height: layout.hit.height - 2,
        rx: 6,
        fill: 'none',
        stroke: 'none',
        'stroke-width': 2.5,
        'data-role': 'selection-ring',
      });
      group.appendChild(selectionRing);

      const emergencyApproachRing = svgEl(doc, 'rect', {
        x: layout.hit.x - 2,
        y: layout.hit.y - 2,
        width: layout.hit.width + 4,
        height: layout.hit.height + 4,
        rx: 8,
        fill: 'none',
        stroke: '#ef4444',
        'stroke-width': 3,
        'stroke-dasharray': '8 4',
        display: 'none',
        visibility: 'hidden',
        'data-role': 'approach-emergency-ring',
      });
      group.appendChild(emergencyApproachRing);

      const stopLine = svgEl(doc, 'line', {
        x1: layout.stopLine.x1,
        y1: layout.stopLine.y1,
        x2: layout.stopLine.x2,
        y2: layout.stopLine.y2,
        stroke: '#e6edf7',
        'stroke-width': 4,
        'stroke-linecap': 'round',
        'data-role': 'stop-line',
      });
      group.appendChild(stopLine);

      const dirLabel = svgEl(doc, 'text', {
        x: layout.title.x,
        y: layout.title.y,
        'text-anchor': 'middle',
        fill: '#cbd5e1',
        'font-size': 10,
        'font-weight': '700',
        'letter-spacing': '0.06em',
        'font-family': 'system-ui, sans-serif',
      }, meta.tag);
      group.appendChild(dirLabel);

      // Signal housing + lamp + colorblind shape + text
      const housing = svgEl(doc, 'rect', {
        x: layout.housing.x,
        y: layout.housing.y,
        width: layout.housing.width,
        height: layout.housing.height,
        rx: 10,
        fill: '#0f172a',
        stroke: '#334155',
        'stroke-width': 1.5,
        'data-role': 'signal-housing',
      });
      group.appendChild(housing);

      const lamp = svgEl(doc, 'circle', {
        cx: layout.lamp.cx,
        cy: layout.lamp.cy,
        r: layout.lamp.r,
        fill: SIGNAL_STYLES.RED.color,
        stroke: '#0b1220',
        'stroke-width': 1.5,
        'data-role': 'signal-lamp',
      });
      group.appendChild(lamp);

      const shape = svgEl(doc, 'polygon', {
        points: shapePoints('octagon', layout.lamp.cx, layout.lamp.cy, 6.2),
        fill: '#0b1220',
        'data-role': 'signal-shape',
        'data-shape': 'octagon',
        'aria-hidden': 'true',
      });
      group.appendChild(shape);

      const signalText = svgEl(doc, 'text', {
        x: layout.signalText.x,
        y: layout.signalText.y,
        'text-anchor': 'middle',
        fill: '#e6edf7',
        'font-size': 11,
        'font-weight': '700',
        'font-family': 'system-ui, sans-serif',
        'data-role': 'signal-text',
      }, 'RED');
      group.appendChild(signalText);

      // Vehicle count & density badge
      const badgeRect = svgEl(doc, 'rect', {
        x: layout.badgeRect.x,
        y: layout.badgeRect.y,
        width: layout.badgeRect.width,
        height: layout.badgeRect.height,
        rx: 12,
        fill: '#131f35',
        stroke: DENSITY_COLORS.CLEAR,
        'stroke-width': 1.5,
        'data-role': 'count-badge',
      });
      group.appendChild(badgeRect);

      const badgeText = svgEl(doc, 'text', {
        x: layout.badgeText.x,
        y: layout.badgeText.y,
        'text-anchor': 'middle',
        fill: '#e6edf7',
        'font-size': 9.5,
        'font-weight': '600',
        'font-family': 'system-ui, sans-serif',
        'data-role': 'count-text',
      }, '0 · CLEAR');
      group.appendChild(badgeText);

      const clickHandler = function () {
        selectLane(meta.id);
      };
      const keydownHandler = function (event) {
        const key = event && event.key;
        if (key === 'Enter' || key === ' ' || key === 'Space' || key === 'Spacebar') {
          if (event && typeof event.preventDefault === 'function') {
            event.preventDefault();
          }
          selectLane(meta.id);
        }
      };

      if (typeof group.addEventListener === 'function') {
        group.addEventListener('click', clickHandler);
        group.addEventListener('keydown', keydownHandler);
        listeners.push({ el: group, type: 'click', fn: clickHandler });
        listeners.push({ el: group, type: 'keydown', fn: keydownHandler });
      }

      laneNodes[meta.id] = {
        group: group,
        hitRect: hitRect,
        selectionRing: selectionRing,
        emergencyApproachRing: emergencyApproachRing,
        stopLine: stopLine,
        housing: housing,
        lamp: lamp,
        shape: shape,
        signalText: signalText,
        badgeRect: badgeRect,
        badgeText: badgeText,
        layout: layout,
      };

      svg.appendChild(group);
    });

    // Central intersection hub & emergency corridor highlight ring
    const centerGroup = svgEl(doc, 'g', { 'data-role': 'center-hub' });

    const emergencyRing = svgEl(doc, 'circle', {
      cx: 230,
      cy: 230,
      r: 54,
      fill: 'none',
      stroke: '#ef4444',
      'stroke-width': 4,
      'stroke-dasharray': '10 6',
      display: 'none',
      visibility: 'hidden',
      opacity: '0',
      'data-role': 'emergency-ring',
    });
    centerGroup.appendChild(emergencyRing);

    const hubCircle = svgEl(doc, 'circle', {
      cx: 230,
      cy: 230,
      r: 42,
      fill: '#131f35',
      stroke: '#647ea6',
      'stroke-width': 2,
      'data-role': 'hub-circle',
    });
    centerGroup.appendChild(hubCircle);

    const phaseText = svgEl(doc, 'text', {
      x: 230,
      y: 224,
      'text-anchor': 'middle',
      fill: '#e6edf7',
      'font-size': 11,
      'font-weight': '700',
      'font-family': 'system-ui, sans-serif',
      'data-role': 'phase-text',
    }, 'ALL_RED');
    centerGroup.appendChild(phaseText);

    const timerText = svgEl(doc, 'text', {
      x: 230,
      y: 244,
      'text-anchor': 'middle',
      fill: '#8ba0bf',
      'font-size': 13,
      'font-weight': '700',
      'font-family': 'system-ui, sans-serif',
      'data-role': 'timer-text',
    }, '--');
    centerGroup.appendChild(timerText);

    svg.appendChild(centerGroup);

    // Colorblind-safe legend at bottom
    const legend = svgEl(doc, 'text', {
      x: 230,
      y: 442,
      'text-anchor': 'middle',
      fill: '#8ba0bf',
      'font-size': 10,
      'font-family': 'system-ui, sans-serif',
      'aria-hidden': 'true',
      'data-role': 'legend',
    }, '▲ GREEN (GO)   ◆ YELLOW (WAIT)   ⬣ RED (STOP)');
    svg.appendChild(legend);

    container.appendChild(svg);

    function render(state) {
      const visuals = computeApproachVisuals(state);

      svg.setAttribute('aria-label', visuals.ariaLabel);
      svg.setAttribute('data-phase', visuals.phase);
      svg.setAttribute('data-emergency', visuals.emergency ? 'true' : 'false');

      // Update center hub
      phaseText.textContent = visuals.phase;
      timerText.textContent = visuals.remainingSeconds != null
        ? visuals.remainingSeconds + 's'
        : '--';

      const hubStroke = visuals.emergency
        ? '#ef4444'
        : (visuals.phase === 'GREEN' ? '#22c55e' : (visuals.phase === 'YELLOW' ? '#f59e0b' : '#647ea6'));
      hubCircle.setAttribute('stroke', hubStroke);

      // Update emergency corridor highlight ring & banner
      if (visuals.emergency) {
        emergencyRing.setAttribute('display', 'inline');
        emergencyRing.setAttribute('visibility', 'visible');
        emergencyRing.setAttribute('opacity', '1');
        emergencyBanner.setAttribute('display', 'inline');
        emergencyBanner.setAttribute('visibility', 'visible');
        emergencyBanner.setAttribute('opacity', '1');
        const emApproach = visuals.emergencyLane ? visuals.approaches[visuals.emergencyLane] : null;
        emergencyBannerText.textContent = emApproach
          ? 'EMERGENCY CORRIDOR: ' + emApproach.direction.toUpperCase() + ' (' + emApproach.id + ')'
          : 'EMERGENCY CORRIDOR ACTIVE';
      } else {
        emergencyRing.setAttribute('display', 'none');
        emergencyRing.setAttribute('visibility', 'hidden');
        emergencyRing.setAttribute('opacity', '0');
        emergencyBanner.setAttribute('display', 'none');
        emergencyBanner.setAttribute('visibility', 'hidden');
        emergencyBanner.setAttribute('opacity', '0');
      }

      // Update each approach in place
      APPROACH_IDS.forEach(function (laneId) {
        const v = visuals.approaches[laneId];
        const node = laneNodes[laneId];

        node.group.setAttribute('data-signal', v.signal);
        node.group.setAttribute('data-emergency', v.isEmergency ? 'true' : 'false');
        node.group.setAttribute('aria-label', v.ariaLabel);

        node.hitRect.setAttribute('fill', v.bgTint);
        node.housing.setAttribute('stroke', v.stroke);
        node.lamp.setAttribute('fill', v.color);

        node.shape.setAttribute(
          'points',
          shapePoints(v.shape, node.layout.lamp.cx, node.layout.lamp.cy, 6.2)
        );
        node.shape.setAttribute('data-shape', v.shape);

        node.signalText.textContent = v.label;
        node.signalText.setAttribute('fill', v.isActive ? v.color : '#e6edf7');

        node.stopLine.setAttribute('stroke', v.isActive ? v.color : '#e6edf7');

        node.badgeRect.setAttribute('stroke', v.densityColor);
        node.badgeText.textContent = v.count + ' · ' + v.density;

        if (v.isEmergency) {
          node.emergencyApproachRing.setAttribute('display', 'inline');
          node.emergencyApproachRing.setAttribute('visibility', 'visible');
        } else {
          node.emergencyApproachRing.setAttribute('display', 'none');
          node.emergencyApproachRing.setAttribute('visibility', 'hidden');
        }
      });

      return visuals;
    }

    function destroy() {
      listeners.forEach(function (item) {
        if (typeof item.el.removeEventListener === 'function') {
          item.el.removeEventListener(item.type, item.fn);
        }
      });
      listeners.length = 0;
      if (svg.parentNode && typeof svg.parentNode.removeChild === 'function') {
        svg.parentNode.removeChild(svg);
      } else if (typeof container.removeChild === 'function') {
        try {
          container.removeChild(svg);
        } catch (_err) {
          // Ignore if already detached
        }
      }
    }

    // Perform initial render with safe default state
    render(opts.initialState || null);

    return {
      svg: svg,
      render: render,
      getSelectedLane: function () { return selectedLane; },
      destroy: destroy,
    };
  }

  const api = {
    SVG_NS: SVG_NS,
    APPROACHES: APPROACHES,
    SIGNAL_STYLES: SIGNAL_STYLES,
    DENSITY_COLORS: DENSITY_COLORS,
    computeApproachVisuals: computeApproachVisuals,
    buildAriaLabel: buildAriaLabel,
    createIntersectionMap: createIntersectionMap,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.TrafficIntersectionMap = api;
  }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));
