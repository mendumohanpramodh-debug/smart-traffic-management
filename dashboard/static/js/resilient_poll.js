/* Resilient live-polling, connection-status helper, and accessible toast manager.
 * Zero external dependencies; strict CSP (script-src 'self') compliant.
 */
(function (root) {
  "use strict";

  const VALID_TOAST_LEVELS = Object.freeze(["info", "success", "warning", "error"]);
  const STATUS_STATES = Object.freeze(["online", "reconnecting", "offline"]);

  const DEFAULT_INTERVAL_MS = 2000;
  const DEFAULT_MAX_BACKOFF_MS = 30000;
  const DEFAULT_JITTER_RATIO = 0.2;
  const DEFAULT_OFFLINE_AFTER = 3;
  const DEFAULT_TOAST_DURATION_MS = 5000;
  const DEFAULT_MAX_TOASTS = 5;

  function toPositiveNumber(value, fallback) {
    const num = Number(value);
    return Number.isFinite(num) && num > 0 ? num : fallback;
  }

  /**
   * Computes an exponential backoff delay with bounded random jitter.
   *
   * @param {number} intervalMs Base polling interval in ms.
   * @param {number} maxBackoffMs Maximum backoff ceiling in ms.
   * @param {number} attempt 1-based consecutive failure count.
   * @param {number} [jitterRatio=0.2] Fractional jitter spread (0..0.5).
   * @param {Function} [randomFn=Math.random] PRNG returning [0, 1).
   * @returns {number} Delay in milliseconds, clamped to [intervalMs, maxBackoffMs].
   */
  function computeBackoffDelay(intervalMs, maxBackoffMs, attempt, jitterRatio, randomFn) {
    const baseMs = toPositiveNumber(intervalMs, DEFAULT_INTERVAL_MS);
    const maxMs = Math.max(baseMs, toPositiveNumber(maxBackoffMs, DEFAULT_MAX_BACKOFF_MS));
    const safeAttempt = Math.max(1, Math.floor(Number(attempt) || 1));
    const ratio = Number.isFinite(Number(jitterRatio))
      ? Math.min(0.5, Math.max(0, Number(jitterRatio)))
      : DEFAULT_JITTER_RATIO;
    const rand = typeof randomFn === "function" ? randomFn : Math.random;

    const exponential = Math.min(maxMs, baseMs * Math.pow(2, safeAttempt));
    const spread = exponential * ratio;
    const offset = (rand() * 2 - 1) * spread;
    return Math.round(Math.min(maxMs, Math.max(baseMs, exponential + offset)));
  }

  /**
   * Creates a resilient JSON poller with exponential backoff + jitter,
   * automatic recovery to the base interval on success, AbortController
   * cancellation, and document.visibilityState pause/resume awareness.
   *
   * @param {Object} options
   * @param {string} options.url Endpoint URL to poll.
   * @param {number} [options.intervalMs=2000] Base polling interval in ms.
   * @param {number} [options.maxBackoffMs=30000] Max backoff interval in ms.
   * @param {Function} [options.onData] Callback invoked with parsed JSON data.
   * @param {Function} [options.onStatusChange] Callback invoked with (status, meta).
   * @param {Function} [options.onError] Optional error callback invoked with (err, meta).
   * @param {Function} [options.fetchImpl] Custom fetch implementation.
   * @param {Object} [options.fetchOptions] Extra fetch RequestInit options.
   * @param {number} [options.offlineAfterFailures=3] Consecutive failures before "offline".
   * @param {number} [options.jitterRatio=0.2] Backoff jitter ratio (0..0.5).
   * @param {Function} [options.randomImpl] Optional PRNG for deterministic tests.
   * @param {Document} [options.doc] Optional Document reference for visibility awareness.
   */
  function createResilientPoller(options) {
    const opts = options || {};
    if (typeof opts.url !== "string" || !opts.url.trim()) {
      throw new TypeError("createResilientPoller requires a non-empty url string");
    }

    const url = opts.url;
    const intervalMs = toPositiveNumber(opts.intervalMs, DEFAULT_INTERVAL_MS);
    const maxBackoffMs = Math.max(
      intervalMs,
      toPositiveNumber(opts.maxBackoffMs, DEFAULT_MAX_BACKOFF_MS)
    );
    const offlineAfterFailures = Math.max(
      1,
      Math.floor(toPositiveNumber(opts.offlineAfterFailures, DEFAULT_OFFLINE_AFTER))
    );
    const jitterRatio = Number.isFinite(Number(opts.jitterRatio))
      ? Math.min(0.5, Math.max(0, Number(opts.jitterRatio)))
      : DEFAULT_JITTER_RATIO;
    const randomImpl = typeof opts.randomImpl === "function" ? opts.randomImpl : Math.random;
    const onData = typeof opts.onData === "function" ? opts.onData : function () {};
    const onStatusChange =
      typeof opts.onStatusChange === "function" ? opts.onStatusChange : function () {};
    const onError = typeof opts.onError === "function" ? opts.onError : function () {};
    const fetchOptions = opts.fetchOptions || {};
    const doc =
      opts.doc !== undefined
        ? opts.doc
        : typeof document !== "undefined"
          ? document
          : null;

    const fetchFn =
      typeof opts.fetchImpl === "function"
        ? opts.fetchImpl
        : typeof fetch === "function"
          ? fetch.bind(root)
          : null;

    if (!fetchFn) {
      throw new TypeError("createResilientPoller requires a fetch implementation");
    }

    let running = false;
    let paused = false;
    let status = "online";
    let hasEmittedStatus = false;
    let failureCount = 0;
    let currentDelayMs = intervalMs;
    let timerId = null;
    let activeController = null;
    let requestSeq = 0;

    function isDocumentHidden() {
      return Boolean(doc && doc.visibilityState === "hidden");
    }

    function clearTimer() {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }

    function abortInFlight() {
      if (activeController) {
        const controller = activeController;
        activeController = null;
        try {
          controller.abort();
        } catch (_err) {
          // Ignore abort errors from custom controllers.
        }
      }
    }

    function emitStatus(nextStatus, meta) {
      if (!hasEmittedStatus || status !== nextStatus) {
        status = nextStatus;
        hasEmittedStatus = true;
        onStatusChange(status, Object.assign({
          status: status,
          failureCount: failureCount,
          nextDelayMs: currentDelayMs,
        }, meta || {}));
      }
    }

    function scheduleNext(delayMs) {
      clearTimer();
      if (!running || paused || isDocumentHidden()) {
        return;
      }
      currentDelayMs = delayMs;
      timerId = setTimeout(function () {
        timerId = null;
        executePoll();
      }, delayMs);
    }

    async function executePoll() {
      if (!running || paused || isDocumentHidden()) {
        return null;
      }

      clearTimer();
      abortInFlight();

      const seq = ++requestSeq;
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      activeController = controller;

      const reqInit = Object.assign({}, fetchOptions);
      reqInit.headers = Object.assign({ Accept: "application/json" }, fetchOptions.headers || {});
      if (controller) {
        reqInit.signal = controller.signal;
      }

      try {
        const response = await fetchFn(url, reqInit);

        // Ignore stale or aborted responses.
        if (seq !== requestSeq || !running || paused || isDocumentHidden()) {
          return null;
        }

        if (activeController === controller) {
          activeController = null;
        }

        if (!response || !response.ok) {
          const httpStatus = response && typeof response.status === "number" ? response.status : 0;
          const httpError = new Error("HTTP " + (httpStatus || "error"));
          httpError.status = httpStatus;
          httpError.isServerError = httpStatus >= 500;
          throw httpError;
        }

        const data = typeof response.json === "function" ? await response.json() : response;

        if (seq !== requestSeq || !running || paused || isDocumentHidden()) {
          return null;
        }

        failureCount = 0;
        currentDelayMs = intervalMs;
        emitStatus("online", { failureCount: 0, nextDelayMs: intervalMs });
        onData(data);
        scheduleNext(intervalMs);
        return data;
      } catch (err) {
        if (activeController === controller) {
          activeController = null;
        }

        const isIntentionalAbort =
          seq !== requestSeq ||
          !running ||
          paused ||
          isDocumentHidden() ||
          (controller && controller.signal && controller.signal.aborted) ||
          (err && err.name === "AbortError");

        if (isIntentionalAbort) {
          return null;
        }

        failureCount += 1;
        const backoffMs = computeBackoffDelay(
          intervalMs,
          maxBackoffMs,
          failureCount,
          jitterRatio,
          randomImpl
        );
        currentDelayMs = backoffMs;

        const nextStatus = failureCount >= offlineAfterFailures ? "offline" : "reconnecting";
        emitStatus(nextStatus, {
          failureCount: failureCount,
          nextDelayMs: backoffMs,
          error: err,
        });
        onError(err, {
          status: nextStatus,
          failureCount: failureCount,
          nextDelayMs: backoffMs,
        });
        scheduleNext(backoffMs);
        return null;
      }
    }

    function handleVisibilityChange() {
      if (!running || paused) {
        return;
      }
      if (isDocumentHidden()) {
        clearTimer();
        abortInFlight();
      } else {
        executePoll();
      }
    }

    function start() {
      if (running) {
        return api;
      }
      running = true;
      paused = false;
      if (doc && typeof doc.addEventListener === "function") {
        doc.addEventListener("visibilitychange", handleVisibilityChange);
      }
      if (!isDocumentHidden()) {
        executePoll();
      }
      return api;
    }

    function stop() {
      if (!running && !activeController && timerId === null) {
        return api;
      }
      running = false;
      paused = false;
      requestSeq += 1;
      clearTimer();
      abortInFlight();
      if (doc && typeof doc.removeEventListener === "function") {
        doc.removeEventListener("visibilitychange", handleVisibilityChange);
      }
      return api;
    }

    function pause() {
      if (!running || paused) {
        return api;
      }
      paused = true;
      requestSeq += 1;
      clearTimer();
      abortInFlight();
      return api;
    }

    function resume() {
      if (!running || !paused) {
        return api;
      }
      paused = false;
      if (!isDocumentHidden()) {
        executePoll();
      }
      return api;
    }

    function pollNow() {
      if (!running || paused || isDocumentHidden()) {
        return Promise.resolve(null);
      }
      return executePoll();
    }

    function getState() {
      return {
        running: running,
        paused: paused,
        hidden: isDocumentHidden(),
        status: status,
        failureCount: failureCount,
        currentDelayMs: currentDelayMs,
      };
    }

    const api = {
      start: start,
      stop: stop,
      pause: pause,
      resume: resume,
      pollNow: pollNow,
      getState: getState,
    };

    return api;
  }

  /**
   * Accessible toast notification manager using safe DOM APIs (textContent only).
   */
  class ToastManager {
    constructor(options) {
      const opts = options || {};
      this.doc =
        opts.doc !== undefined
          ? opts.doc
          : typeof document !== "undefined"
            ? document
            : null;
      this._container = opts.container || null;
      this.maxToasts = Math.max(1, Math.floor(toPositiveNumber(opts.maxToasts, DEFAULT_MAX_TOASTS)));
      this.defaultDurationMs =
        opts.defaultDurationMs === 0 || opts.defaultDurationMs === null
          ? 0
          : toPositiveNumber(opts.defaultDurationMs, DEFAULT_TOAST_DURATION_MS);
      this._toasts = new Map();
      this._seq = 0;
    }

    _resolveContainer() {
      if (this._container) {
        return this._container;
      }
      if (this.doc && typeof this.doc.querySelector === "function") {
        this._container =
          this.doc.getElementById("toast-container") ||
          this.doc.querySelector("[data-toast-container]") ||
          null;
      }
      return this._container;
    }

    showToast(options) {
      const opts = typeof options === "string" ? { message: options } : options || {};
      const text = String(opts.message == null ? "" : opts.message).trim();
      if (!text) {
        return null;
      }

      const container = this._resolveContainer();
      if (!container || !this.doc || typeof this.doc.createElement !== "function") {
        return null;
      }

      const rawLevel = String(opts.level || "info").toLowerCase();
      const level = VALID_TOAST_LEVELS.indexOf(rawLevel) !== -1 ? rawLevel : "info";
      const durationMs =
        opts.durationMs === 0 || opts.durationMs === null
          ? 0
          : opts.durationMs !== undefined
            ? toPositiveNumber(opts.durationMs, this.defaultDurationMs)
            : this.defaultDurationMs;

      while (this._toasts.size >= this.maxToasts) {
        const oldestKey = this._toasts.keys().next().value;
        this.dismiss(oldestKey);
      }

      const id = "toast-" + ++this._seq;
      const toastEl = this.doc.createElement("div");
      toastEl.className = "toast toast--" + level;
      toastEl.setAttribute("data-toast-id", id);
      toastEl.setAttribute("data-toast-level", level);
      toastEl.setAttribute("role", level === "error" ? "alert" : "status");
      toastEl.setAttribute("aria-live", level === "error" ? "assertive" : "polite");
      toastEl.setAttribute("aria-atomic", "true");

      const bodyEl = this.doc.createElement("span");
      bodyEl.className = "toast__body";
      bodyEl.textContent = text;

      const dismissBtn = this.doc.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.className = "toast__dismiss";
      dismissBtn.setAttribute("aria-label", "Dismiss notification");
      dismissBtn.textContent = "\u00d7";

      const self = this;
      dismissBtn.addEventListener("click", function () {
        self.dismiss(id);
      });

      toastEl.appendChild(bodyEl);
      toastEl.appendChild(dismissBtn);
      container.appendChild(toastEl);

      let timerId = null;
      if (durationMs > 0) {
        timerId = setTimeout(function () {
          self.dismiss(id);
        }, durationMs);
      }

      this._toasts.set(id, {
        id: id,
        element: toastEl,
        timerId: timerId,
      });

      return {
        id: id,
        element: toastEl,
        dismiss: function () {
          self.dismiss(id);
        },
      };
    }

    dismiss(id) {
      const entry = this._toasts.get(id);
      if (!entry) {
        return false;
      }
      if (entry.timerId !== null) {
        clearTimeout(entry.timerId);
      }
      this._toasts.delete(id);
      if (entry.element && entry.element.parentNode) {
        entry.element.parentNode.removeChild(entry.element);
      }
      return true;
    }

    clear() {
      const ids = Array.from(this._toasts.keys());
      for (let i = 0; i < ids.length; i += 1) {
        this.dismiss(ids[i]);
      }
    }

    get count() {
      return this._toasts.size;
    }
  }

  /**
   * Safely updates a connection-status banner element using textContent only.
   *
   * @param {Element|null} bannerEl Banner root element.
   * @param {"online"|"reconnecting"|"offline"} status Connection status.
   * @param {string} [detail] Optional secondary detail text.
   */
  function updateConnectionBanner(bannerEl, status, detail) {
    if (!bannerEl) {
      return;
    }
    const normalized = STATUS_STATES.indexOf(status) !== -1 ? status : "offline";
    for (let i = 0; i < STATUS_STATES.length; i += 1) {
      const stateName = STATUS_STATES[i];
      if (bannerEl.classList && typeof bannerEl.classList.toggle === "function") {
        bannerEl.classList.toggle("connection-banner--" + stateName, stateName === normalized);
      }
    }
    bannerEl.setAttribute("data-connection-status", normalized);

    const labels = {
      online: "Live updates connected",
      reconnecting: "Connection interrupted \u2014 reconnecting\u2026",
      offline: "Connection lost \u2014 retrying in background",
    };

    const msgEl =
      typeof bannerEl.querySelector === "function"
        ? bannerEl.querySelector("[data-connection-message]")
        : null;
    if (msgEl) {
      msgEl.textContent = labels[normalized];
    }

    const detailEl =
      typeof bannerEl.querySelector === "function"
        ? bannerEl.querySelector("[data-connection-detail]")
        : null;
    if (detailEl) {
      detailEl.textContent = detail ? String(detail) : "";
    }
  }

  const exported = {
    createResilientPoller: createResilientPoller,
    ToastManager: ToastManager,
    computeBackoffDelay: computeBackoffDelay,
    updateConnectionBanner: updateConnectionBanner,
    VALID_TOAST_LEVELS: VALID_TOAST_LEVELS,
    STATUS_STATES: STATUS_STATES,
  };

  if (typeof window !== "undefined") {
    window.TrafficResilientPoll = exported;
  } else if (root) {
    root.TrafficResilientPoll = exported;
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
