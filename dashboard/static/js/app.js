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

  function dateTime(iso, options) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const fmt = {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    };
    if (options && options.includeYear) {
      fmt.year = "numeric";
    }
    return d.toLocaleString([], fmt);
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

  function setMeterValue(trackEl, fillEl, value, max, valueText) {
    const safeMax = Number(max) > 0 ? Number(max) : 100;
    const numericValue = Number(value);
    const safeValue = Number.isFinite(numericValue) ? Math.max(0, numericValue) : 0;
    const pct = Math.min(100, Math.max(0, (safeValue / safeMax) * 100));
    if (fillEl) {
      fillEl.style.width = pct + "%";
    }
    if (trackEl) {
      if (!trackEl.hasAttribute("aria-valuemin")) {
        trackEl.setAttribute("aria-valuemin", "0");
      }
      trackEl.setAttribute("aria-valuemax", String(safeMax));
      trackEl.setAttribute("aria-valuenow", String(safeValue));
      trackEl.setAttribute(
        "aria-valuetext",
        valueText != null ? String(valueText) : Math.round(pct) + "%"
      );
    }
  }

  window.Traffic = {
    csrf: csrf,
    fetchJSON: fetchJSON,
    esc: esc,
    time: time,
    dateTime: dateTime,
    announce: announce,
    setMeterValue: setMeterValue,
  };
})();
