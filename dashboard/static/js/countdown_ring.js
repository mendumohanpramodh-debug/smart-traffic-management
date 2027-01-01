/* Server-synced signal-phase SVG countdown ring component.
 * Zero external dependencies, strict CSP compatible (script-src 'self').
 */
(function (root) {
  'use strict';

  var SVG_NS = 'http://www.w3.org/2000/svg';
  var DEFAULT_RADIUS = 36;
  var DEFAULT_STROKE_WIDTH = 6;

  var PHASE_CLASS_MAP = {
    GREEN: 'phase-green',
    YELLOW: 'phase-yellow',
    AMBER: 'phase-yellow',
    RED: 'phase-red',
    ALL_RED: 'phase-red',
    EMERGENCY: 'phase-emergency',
    PREEMPT: 'phase-emergency',
    PREEMPTION: 'phase-emergency',
  };

  function toFiniteNumber(value, fallback) {
    var num = Number(value);
    return Number.isFinite(num) ? num : fallback;
  }

  function normalizePhase(phase, emergency) {
    if (emergency === true) {
      return 'EMERGENCY';
    }
    var raw = typeof phase === 'string' ? phase.trim().toUpperCase() : '';
    if (raw === 'AMBER') {
      return 'YELLOW';
    }
    if (raw === 'PREEMPT' || raw === 'PREEMPTION') {
      return 'EMERGENCY';
    }
    if (Object.prototype.hasOwnProperty.call(PHASE_CLASS_MAP, raw)) {
      return raw === 'ALL_RED' ? 'RED' : raw;
    }
    return 'RED';
  }

  function resolvePhaseClass(phase, emergency) {
    var normalized = normalizePhase(phase, emergency);
    return PHASE_CLASS_MAP[normalized] || 'phase-red';
  }

  function formatSeconds(seconds) {
    var safe = toFiniteNumber(seconds, 0);
    var whole = Math.max(0, Math.ceil(safe));
    var text = String(whole);
    if (text.length < 2) {
      text = '0' + text;
    }
    return text + 's';
  }

  function formatAriaNumber(value) {
    var rounded = Math.round(toFiniteNumber(value, 0) * 100) / 100;
    return String(rounded);
  }

  /**
   * Pure math helper computing SVG ring geometry and display metadata.
   *
   * @param {Object} [params]
   * @param {number} [params.remainingSeconds=0]
   * @param {number} [params.totalSeconds=0]
   * @param {string} [params.phase='RED']
   * @param {number} [params.radius=36]
   * @param {boolean} [params.emergency=false]
   * @returns {Object}
   */
  function computeRingState(params) {
    var opts = params || {};
    var rawRadius = toFiniteNumber(opts.radius, DEFAULT_RADIUS);
    var safeRadius = rawRadius > 0 ? rawRadius : DEFAULT_RADIUS;

    var rawTotal = toFiniteNumber(opts.totalSeconds, 0);
    var safeTotal = rawTotal > 0 ? rawTotal : 0;

    var rawRemaining = toFiniteNumber(opts.remainingSeconds, 0);
    var clampedRemaining = safeTotal > 0
      ? Math.min(safeTotal, Math.max(0, rawRemaining))
      : 0;

    var progress = safeTotal > 0 ? clampedRemaining / safeTotal : 0;
    if (!Number.isFinite(progress)) {
      progress = 0;
    }
    progress = Math.min(1, Math.max(0, progress));

    var circumference = 2 * Math.PI * safeRadius;
    var strokeDashoffset = circumference * (1 - progress);

    var isEmergency = Boolean(opts.emergency) ||
      normalizePhase(opts.phase, false) === 'EMERGENCY';
    var normalizedPhase = normalizePhase(opts.phase, isEmergency);
    var phaseClass = resolvePhaseClass(normalizedPhase, isEmergency);
    var label = formatSeconds(clampedRemaining);

    return {
      remainingSeconds: clampedRemaining,
      totalSeconds: safeTotal,
      phase: normalizedPhase,
      radius: safeRadius,
      circumference: circumference,
      progress: progress,
      strokeDasharray: circumference,
      strokeDashoffset: strokeDashoffset,
      label: label,
      phaseClass: phaseClass,
      emergency: isEmergency,
    };
  }

  function buildAriaLabel(lane, phase, label) {
    var trimmedLane = typeof lane === 'string' ? lane.trim() : '';
    if (trimmedLane) {
      return trimmedLane + ' lane ' + phase + ' phase countdown: ' + label;
    }
    return phase + ' phase countdown: ' + label;
  }

  /**
   * Creates a server-synced SVG countdown ring mounted inside `container`.
   *
   * @param {Element} container
   * @param {Object} [options]
   * @param {number} [options.radius=36]
   * @param {number} [options.strokeWidth=6]
   * @param {Function} [options.nowFn=Date.now]
   * @returns {{ syncFromServer: Function, tick: Function, getSnapshot: Function, destroy: Function }}
   */
  function createCountdownRing(container, options) {
    if (!container || typeof container.appendChild !== 'function') {
      throw new TypeError('createCountdownRing requires a valid DOM container element');
    }

    var opts = options || {};
    var rawRadius = toFiniteNumber(opts.radius, DEFAULT_RADIUS);
    var radius = rawRadius > 0 ? rawRadius : DEFAULT_RADIUS;

    var rawStroke = toFiniteNumber(opts.strokeWidth, DEFAULT_STROKE_WIDTH);
    var strokeWidth = rawStroke > 0 ? rawStroke : DEFAULT_STROKE_WIDTH;

    var nowFn = typeof opts.nowFn === 'function' ? opts.nowFn : Date.now;

    var doc = container.ownerDocument || (typeof document !== 'undefined' ? document : null);
    if (!doc || typeof doc.createElement !== 'function' || typeof doc.createElementNS !== 'function') {
      throw new TypeError('createCountdownRing requires a DOM document with createElement and createElementNS');
    }

    var size = (radius + strokeWidth) * 2;
    var center = size / 2;

    var wrapper = doc.createElement('div');
    wrapper.setAttribute('class', 'countdown-ring phase-red');
    wrapper.setAttribute('role', 'progressbar');
    wrapper.setAttribute('aria-valuemin', '0');
    wrapper.setAttribute('aria-valuemax', '0');
    wrapper.setAttribute('aria-valuenow', '0');
    wrapper.setAttribute('aria-valuetext', '00s');
    wrapper.setAttribute('aria-label', 'RED phase countdown: 00s');

    var svg = doc.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'countdown-ring-svg');
    svg.setAttribute('viewBox', '0 0 ' + size + ' ' + size);
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');

    var trackCircle = doc.createElementNS(SVG_NS, 'circle');
    trackCircle.setAttribute('class', 'countdown-ring-track');
    trackCircle.setAttribute('cx', String(center));
    trackCircle.setAttribute('cy', String(center));
    trackCircle.setAttribute('r', String(radius));
    trackCircle.setAttribute('fill', 'none');
    trackCircle.setAttribute('stroke-width', String(strokeWidth));

    var progressCircle = doc.createElementNS(SVG_NS, 'circle');
    progressCircle.setAttribute('class', 'countdown-ring-progress');
    progressCircle.setAttribute('cx', String(center));
    progressCircle.setAttribute('cy', String(center));
    progressCircle.setAttribute('r', String(radius));
    progressCircle.setAttribute('fill', 'none');
    progressCircle.setAttribute('stroke-width', String(strokeWidth));
    progressCircle.setAttribute('stroke-linecap', 'round');
    progressCircle.setAttribute('transform', 'rotate(-90 ' + center + ' ' + center + ')');

    var labelEl = doc.createElement('span');
    labelEl.setAttribute('class', 'countdown-ring-label');
    labelEl.textContent = '00s';

    svg.appendChild(trackCircle);
    svg.appendChild(progressCircle);
    wrapper.appendChild(svg);
    wrapper.appendChild(labelEl);

    while (container.firstChild) {
      container.removeChild(container.firstChild);
    }
    container.appendChild(wrapper);

    var state = {
      anchorRemaining: 0,
      anchorTimestampMs: null,
      totalSeconds: 0,
      phase: 'RED',
      lane: '',
      emergency: false,
      computed: computeRingState({
        remainingSeconds: 0,
        totalSeconds: 0,
        phase: 'RED',
        radius: radius,
        emergency: false,
      }),
    };

    function render(computed) {
      state.computed = computed;

      wrapper.setAttribute('class', 'countdown-ring ' + computed.phaseClass);
      wrapper.setAttribute('aria-valuemin', '0');
      wrapper.setAttribute('aria-valuemax', formatAriaNumber(computed.totalSeconds));
      wrapper.setAttribute('aria-valuenow', formatAriaNumber(computed.remainingSeconds));
      wrapper.setAttribute('aria-valuetext', computed.label);
      wrapper.setAttribute('aria-label', buildAriaLabel(state.lane, computed.phase, computed.label));

      progressCircle.setAttribute('stroke-dasharray', String(computed.strokeDasharray));
      progressCircle.setAttribute('stroke-dashoffset', String(computed.strokeDashoffset));
      labelEl.textContent = computed.label;
    }

    function getSnapshot() {
      return {
        remainingSeconds: state.computed.remainingSeconds,
        totalSeconds: state.computed.totalSeconds,
        phase: state.computed.phase,
        radius: state.computed.radius,
        circumference: state.computed.circumference,
        progress: state.computed.progress,
        strokeDasharray: state.computed.strokeDasharray,
        strokeDashoffset: state.computed.strokeDashoffset,
        label: state.computed.label,
        phaseClass: state.computed.phaseClass,
        emergency: state.computed.emergency,
        lane: state.lane,
        anchorTimestampMs: state.anchorTimestampMs,
      };
    }

    function syncFromServer(payload) {
      var data = payload || {};
      var nowMs = toFiniteNumber(nowFn(), 0);

      var computed = computeRingState({
        remainingSeconds: data.remainingSeconds,
        totalSeconds: data.totalSeconds,
        phase: data.phase,
        radius: radius,
        emergency: data.emergency,
      });

      state.anchorRemaining = computed.remainingSeconds;
      state.anchorTimestampMs = nowMs;
      state.totalSeconds = computed.totalSeconds;
      state.phase = computed.phase;
      state.emergency = computed.emergency;
      if (data.lane !== undefined) {
        state.lane = data.lane == null ? '' : String(data.lane);
      }

      render(computed);
      return getSnapshot();
    }

    function tick(nowMs) {
      var currentMs = typeof nowMs === 'number' && Number.isFinite(nowMs)
        ? nowMs
        : toFiniteNumber(nowFn(), 0);

      var elapsedSeconds = 0;
      if (state.anchorTimestampMs !== null) {
        elapsedSeconds = Math.max(0, (currentMs - state.anchorTimestampMs) / 1000);
      }

      var remaining = Math.max(0, state.anchorRemaining - elapsedSeconds);
      var computed = computeRingState({
        remainingSeconds: remaining,
        totalSeconds: state.totalSeconds,
        phase: state.phase,
        radius: radius,
        emergency: state.emergency,
      });

      render(computed);
      return getSnapshot();
    }

    function destroy() {
      if (wrapper.parentNode === container && typeof container.removeChild === 'function') {
        container.removeChild(wrapper);
      }
    }

    render(state.computed);

    return {
      syncFromServer: syncFromServer,
      tick: tick,
      getSnapshot: getSnapshot,
      destroy: destroy,
    };
  }

  var api = {
    computeRingState: computeRingState,
    createCountdownRing: createCountdownRing,
    resolvePhaseClass: resolvePhaseClass,
    formatSeconds: formatSeconds,
  };

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (typeof window !== 'undefined' && window) {
    window.TrafficCountdownRing = api;
  } else if (root && typeof root === 'object') {
    root.TrafficCountdownRing = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this));
