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

  function dateTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return d.toLocaleString([], {
      year: "numeric",
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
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

  const dataset = (document.body && document.body.dataset) || {};
  const fallbackRole = dataset.role || "";
  const capabilities = {
    canOperate:
      dataset.canOperate !== undefined
        ? dataset.canOperate === "true"
        : fallbackRole === "operator" || fallbackRole === "admin",
    canAdmin:
      dataset.canAdmin !== undefined
        ? dataset.canAdmin === "true"
        : fallbackRole === "admin",
  };

  const activeToasts = [];

  function restoreFocusAfterToast(triggerEl) {
    if (activeToasts.length > 0) {
      const nextClose = activeToasts[activeToasts.length - 1].closeButton;
      if (nextClose && nextClose.isConnected) {
        nextClose.focus();
        return;
      }
    }
    if (triggerEl && triggerEl.isConnected && typeof triggerEl.focus === "function") {
      triggerEl.focus();
      return;
    }
    const main = document.getElementById("main-content");
    if (main && typeof main.focus === "function") {
      main.focus();
    }
  }

  function notify(message, variant, options) {
    const text = String(message == null ? "" : message).trim();
    if (!text) return null;

    const kind = variant === "error" || variant === "success" || variant === "info" ? variant : "info";
    const opts = options && typeof options === "object" ? options : {};
    const persistent = typeof opts.persistent === "boolean" ? opts.persistent : kind === "error";
    const duration = Number(opts.duration) > 0 ? Number(opts.duration) : 5000;

    announce(text, kind === "error" ? "assertive" : "polite", { force: true });

    const region = document.getElementById("toast-region");
    if (!region) return null;

    const activeEl = document.activeElement;
    const triggerEl =
      activeEl &&
      activeEl !== document.body &&
      activeEl !== document.documentElement &&
      !region.contains(activeEl)
        ? activeEl
        : null;

    const toast = document.createElement("div");
    toast.className = "toast alert alert-" + kind;
    toast.setAttribute("role", kind === "error" ? "alert" : "status");
    toast.setAttribute("aria-live", "off");

    const messageEl = document.createElement("span");
    messageEl.className = "toast-message";
    messageEl.textContent = text;

    const closeButton = document.createElement("button");
    closeButton.type = "button";
    closeButton.className = "btn btn-small btn-ghost toast-close";
    closeButton.setAttribute("aria-label", "Dismiss notification");
    closeButton.textContent = "×";

    toast.appendChild(messageEl);
    toast.appendChild(closeButton);
    region.appendChild(toast);

    let timerId = null;
    const entry = {
      element: toast,
      closeButton: closeButton,
      dismiss: dismiss,
    };

    function dismiss() {
      if (!toast.isConnected) return;
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
      const hadFocus = toast.contains(document.activeElement);
      const idx = activeToasts.indexOf(entry);
      if (idx !== -1) {
        activeToasts.splice(idx, 1);
      }
      toast.remove();
      if (hadFocus) {
        restoreFocusAfterToast(triggerEl);
      }
    }

    closeButton.addEventListener("click", dismiss);
    activeToasts.push(entry);

    if (!persistent) {
      timerId = setTimeout(dismiss, duration);
    }

    return {
      element: toast,
      dismiss: dismiss,
    };
  }

  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape" || activeToasts.length === 0) return;
      const focusedToast = activeToasts.find(function (entry) {
        return entry.element.contains(document.activeElement);
      });
      const target = focusedToast || activeToasts[activeToasts.length - 1];
      if (target) {
        event.preventDefault();
        target.dismiss();
      }
    });
  }

  function initPasswordDialog() {
    const dialog = document.getElementById("password-dialog");
    const trigger = document.getElementById("password-dialog-trigger");
    if (!dialog || !trigger || typeof dialog.showModal !== "function") return;

    const closeBtn = document.getElementById("password-dialog-close");
    const cancelBtn = document.getElementById("password-dialog-cancel");
    const firstInput = dialog.querySelector('input[name="current_password"]');

    function openDialog() {
      if (!dialog.open) {
        dialog.showModal();
      }
      if (firstInput) {
        firstInput.focus();
      }
    }

    function closeDialog() {
      if (dialog.open) {
        dialog.close();
      }
    }

    trigger.addEventListener("click", openDialog);
    if (closeBtn) closeBtn.addEventListener("click", closeDialog);
    if (cancelBtn) cancelBtn.addEventListener("click", closeDialog);

    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) {
        closeDialog();
      }
    });

    dialog.addEventListener("close", function () {
      if (trigger && trigger.isConnected) {
        trigger.focus();
      }
    });

    const params = new URLSearchParams(window.location.search);
    const pwStatus = params.get("password");
    if (pwStatus === "wrong" || pwStatus === "invalid") {
      openDialog();
    }
  }

  initPasswordDialog();
  window.Traffic = {
    csrf: csrf,
    capabilities: capabilities,
    fetchJSON: fetchJSON,
    esc: esc,
    time: time,
    dateTime: dateTime,
    announce: announce,
    notify: notify,
    setMeterValue: setMeterValue,
  };
})();
