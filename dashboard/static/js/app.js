/* Shared helpers for the dashboard. */
(function () {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const csrf = meta ? meta.content : "";

  async function fetchJSON(url, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
    if (opts.method && opts.method !== "GET") {
      opts.headers["X-CSRF-Token"] = csrf;
    }
    const res = await fetch(url, opts);
    if (res.status === 401) {
      window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
      throw new Error("unauthorised");
    }
    const data = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
    return data;
  }

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function time(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function setProgress(el, value, max) {
    if (!el) return;
    const resolvedMax = Number(max);
    const safeMax = Number.isFinite(resolvedMax) && resolvedMax > 0
      ? resolvedMax
      : (Number(el.max) > 0 ? Number(el.max) : 100);
    const numValue = Number(value);
    const clamped = Math.max(0, Math.min(safeMax, Number.isFinite(numValue) ? numValue : 0));
    el.max = safeMax;
    el.value = clamped;
    el.setAttribute("max", String(safeMax));
    el.setAttribute("value", String(clamped));
  }

  function updateDensityMeter(meter, count, max, level) {
    if (!meter) return;
    const resolvedMax = Number(max);
    const safeMax = Number.isFinite(resolvedMax) && resolvedMax > 0 ? resolvedMax : 20;
    const resolvedCount = Number(count);
    const safeCount = Number.isFinite(resolvedCount) && resolvedCount >= 0 ? resolvedCount : 0;
    const clamped = Math.min(safeMax, safeCount);
    const safeLevel = String(level || "CLEAR").trim() || "CLEAR";
    meter.className = "density-meter " + safeLevel;
    meter.min = 0;
    meter.max = safeMax;
    meter.value = clamped;
    meter.setAttribute("min", "0");
    meter.setAttribute("max", String(safeMax));
    meter.setAttribute("value", String(clamped));
    meter.setAttribute(
      "aria-valuetext",
      safeCount + (safeCount === 1 ? " vehicle, " : " vehicles, ") + safeLevel
    );
  }

  function createDensityMeter(lane, max) {
    const meter = document.createElement("meter");
    meter.setAttribute("aria-label", lane + " lane density");
    updateDensityMeter(meter, 0, max || 20, "CLEAR");
    return meter;
  }

  const lastAnnounced = { polite: "", assertive: "" };
  const announceTimers = { polite: null, assertive: null };

  function announce(message, priority, options) {
    const text = String(message == null ? "" : message).trim();
    if (!text) return;
    const level = priority === "assertive" ? "assertive" : "polite";
    const force = Boolean(options === true || (options && options.force));
    const region = document.getElementById(
      level === "assertive" ? "live-region-assertive" : "live-region-polite"
    );
    if (!region) return;
    if (!force && lastAnnounced[level] === text) return;
    lastAnnounced[level] = text;
    if (announceTimers[level] !== null) {
      clearTimeout(announceTimers[level]);
    }
    region.textContent = "";
    announceTimers[level] = setTimeout(function () {
      region.textContent = text;
      announceTimers[level] = null;
    }, 30);
  }

  window.Traffic = {
    csrf: csrf,
    fetchJSON: fetchJSON,
    esc: esc,
    time: time,
    setProgress: setProgress,
    createDensityMeter: createDensityMeter,
    updateDensityMeter: updateDensityMeter,
    announce: announce,
  };
})();
