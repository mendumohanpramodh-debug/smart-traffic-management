/* Operator command toolbar: time-window selector, allowlisted export URLs,
 * and accessible keyboard shortcuts. Strict CSP (script-src 'self'), zero CDN.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.TrafficOperatorControls = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  var STORAGE_KEY = "stm_time_window";
  var DEFAULT_WINDOW = "24h";
  var DEFAULT_HOURS = 24;

  var TIME_WINDOWS = Object.freeze({
    "1h": 1,
    "6h": 6,
    "24h": 24,
    "7d": 168,
  });

  var ALLOWED_HOURS = Object.freeze([1, 6, 24, 168]);
  var ALLOWED_DATASETS = Object.freeze(["violations", "signals", "metrics"]);
  var ALLOWED_FORMATS = Object.freeze(["csv", "json"]);

  var HOURS_TO_WINDOW = Object.freeze({
    1: "1h",
    6: "6h",
    24: "24h",
    168: "7d",
  });

  function resolveHours(value) {
    if (typeof value === "number" && Number.isInteger(value)) {
      return ALLOWED_HOURS.indexOf(value) !== -1 ? value : null;
    }
    if (typeof value === "string") {
      if (Object.prototype.hasOwnProperty.call(TIME_WINDOWS, value)) {
        return TIME_WINDOWS[value];
      }
      if (/^\d+$/.test(value)) {
        var parsed = Number(value);
        return ALLOWED_HOURS.indexOf(parsed) !== -1 ? parsed : null;
      }
    }
    return null;
  }

  function resolveWindowKey(value) {
    var hours = resolveHours(value);
    if (hours === null) {
      return null;
    }
    return HOURS_TO_WINDOW[hours] || null;
  }

  function buildExportUrl(dataset, format, hours) {
    if (typeof dataset !== "string" || ALLOWED_DATASETS.indexOf(dataset) === -1) {
      throw new RangeError(
        "Unsupported export dataset: " + String(dataset) + ". Allowed: " + ALLOWED_DATASETS.join(", ")
      );
    }
    if (typeof format !== "string" || ALLOWED_FORMATS.indexOf(format) === -1) {
      throw new RangeError(
        "Unsupported export format: " + String(format) + ". Allowed: " + ALLOWED_FORMATS.join(", ")
      );
    }
    var resolvedHours = hours === undefined ? DEFAULT_HOURS : resolveHours(hours);
    if (resolvedHours === null) {
      throw new RangeError(
        "Unsupported export time window: " + String(hours) + ". Allowed hours: " + ALLOWED_HOURS.join(", ")
      );
    }
    return "/api/export/" + dataset + "?format=" + format + "&hours=" + String(resolvedHours);
  }

  function safeReadStorage(storage, key) {
    if (!storage || typeof storage.getItem !== "function") {
      return null;
    }
    try {
      return storage.getItem(key);
    } catch (_err) {
      return null;
    }
  }

  function safeWriteStorage(storage, key, value) {
    if (!storage || typeof storage.setItem !== "function") {
      return false;
    }
    try {
      storage.setItem(key, value);
      return true;
    } catch (_err) {
      return false;
    }
  }

  function createCustomEvent(name, detail) {
    if (typeof CustomEvent === "function") {
      return new CustomEvent(name, { detail: detail, bubbles: true });
    }
    return { type: name, detail: detail, bubbles: true };
  }

  function dispatchEventSafe(target, name, detail) {
    if (!target || typeof target.dispatchEvent !== "function") {
      return false;
    }
    target.dispatchEvent(createCustomEvent(name, detail));
    return true;
  }

  function announceStatus(message) {
    if (
      typeof window !== "undefined" &&
      window.Traffic &&
      typeof window.Traffic.announce === "function"
    ) {
      window.Traffic.announce(message, "polite");
    }
  }

  function isEditableTarget(target) {
    if (!target || typeof target !== "object") {
      return false;
    }
    var tag = typeof target.tagName === "string" ? target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
      return true;
    }
    if (target.isContentEditable === true) {
      return true;
    }
    if (typeof target.contentEditable === "string") {
      var ce = target.contentEditable.toLowerCase();
      if (ce === "true" || ce === "" || ce === "plaintext-only") {
        return true;
      }
    }
    if (typeof target.getAttribute === "function") {
      var attr = target.getAttribute("contenteditable");
      if (attr !== null && attr.toLowerCase() !== "false") {
        return true;
      }
    }
    if (typeof target.closest === "function") {
      var editableAncestor = target.closest(
        'input, textarea, select, [contenteditable=""], [contenteditable="true"], [contenteditable="plaintext-only"]'
      );
      if (editableAncestor) {
        return true;
      }
    }
    return false;
  }

  function createTimeWindowController(options) {
    var opts = options || {};
    var storage =
      opts.storage !== undefined
        ? opts.storage
        : typeof window !== "undefined"
          ? window.localStorage
          : null;
    var eventTarget =
      opts.eventTarget !== undefined
        ? opts.eventTarget
        : typeof document !== "undefined"
          ? document
          : null;
    var container = opts.container || null;
    var statusEl = opts.statusEl || null;

    var saved = safeReadStorage(storage, STORAGE_KEY);
    var currentWindow = resolveWindowKey(saved) || resolveWindowKey(opts.defaultWindow) || DEFAULT_WINDOW;
    var currentHours = TIME_WINDOWS[currentWindow];

    function syncDom() {
      if (container && typeof container.querySelectorAll === "function") {
        var buttons = container.querySelectorAll("[data-window], [data-hours]");
        for (var i = 0; i < buttons.length; i += 1) {
          var btn = buttons[i];
          var btnHours = resolveHours(btn.getAttribute("data-hours") || btn.getAttribute("data-window"));
          var active = btnHours === currentHours;
          btn.setAttribute("aria-pressed", active ? "true" : "false");
          if (btn.classList) {
            btn.classList.toggle("is-active", active);
          }
        }
        var exportLinks = container.querySelectorAll("[data-export-dataset][data-export-format]");
        for (var j = 0; j < exportLinks.length; j += 1) {
          var link = exportLinks[j];
          var ds = link.getAttribute("data-export-dataset");
          var fmt = link.getAttribute("data-export-format");
          try {
            var url = buildExportUrl(ds, fmt, currentHours);
            link.setAttribute("href", url);
            link.setAttribute("data-export-hours", String(currentHours));
          } catch (_err) {
            // Skip invalid markup attributes safely.
          }
        }
      }
      if (statusEl) {
        statusEl.textContent = "Window: " + currentWindow;
      }
    }

    function setWindow(windowOrHours, emit) {
      var nextKey = resolveWindowKey(windowOrHours);
      if (!nextKey) {
        throw new RangeError("Unsupported time window: " + String(windowOrHours));
      }
      currentWindow = nextKey;
      currentHours = TIME_WINDOWS[nextKey];
      safeWriteStorage(storage, STORAGE_KEY, currentWindow);
      syncDom();
      if (emit !== false) {
        dispatchEventSafe(eventTarget, "stm:window-change", {
          hours: currentHours,
          window: currentWindow,
        });
        announceStatus("Time window set to " + currentWindow + ".");
      }
      return currentHours;
    }

    syncDom();

    return {
      getWindow: function () {
        return currentWindow;
      },
      getHours: function () {
        return currentHours;
      },
      setWindow: setWindow,
      syncDom: syncDom,
    };
  }

  function isDialogOpen(dialogEl) {
    if (!dialogEl) {
      return false;
    }
    return Boolean(dialogEl.open || dialogEl.hasAttribute("open"));
  }

  function openDialog(dialogEl, triggerEl) {
    if (!dialogEl) {
      return false;
    }
    if (typeof dialogEl.showModal === "function") {
      if (!dialogEl.open) {
        dialogEl.showModal();
      }
    } else {
      dialogEl.setAttribute("open", "");
      dialogEl.hidden = false;
    }
    if (triggerEl && typeof triggerEl.setAttribute === "function") {
      triggerEl.setAttribute("aria-expanded", "true");
    }
    return true;
  }

  function closeDialog(dialogEl, triggerEl, restoreFocusEl) {
    if (!dialogEl || !isDialogOpen(dialogEl)) {
      return false;
    }
    if (typeof dialogEl.close === "function") {
      dialogEl.close();
    } else {
      dialogEl.removeAttribute("open");
      dialogEl.hidden = true;
    }
    if (triggerEl && typeof triggerEl.setAttribute === "function") {
      triggerEl.setAttribute("aria-expanded", "false");
    }
    var focusTarget = restoreFocusEl || triggerEl;
    if (focusTarget && typeof focusTarget.focus === "function") {
      focusTarget.focus();
    }
    return true;
  }

  function focusLaneCard(index, doc) {
    var rootDoc = doc || (typeof document !== "undefined" ? document : null);
    if (!rootDoc || typeof rootDoc.querySelectorAll !== "function") {
      return null;
    }
    var cards = rootDoc.querySelectorAll(".signal-card, [data-lane-card]");
    var card = cards[index];
    if (!card) {
      return null;
    }
    if (!card.hasAttribute("tabindex")) {
      card.setAttribute("tabindex", "-1");
    }
    if (typeof card.focus === "function") {
      card.focus();
    }
    var laneNameEl = typeof card.querySelector === "function" ? card.querySelector(".signal-lane") : null;
    var laneName = laneNameEl ? laneNameEl.textContent.trim() : "Lane " + String(index + 1);
    dispatchEventSafe(rootDoc, "stm:lane-focus", { index: index, lane: laneName });
    announceStatus("Focused " + laneName + " lane card.");
    return card;
  }

  function createShortcutManager(options) {
    var opts = options || {};
    var doc = opts.document || (typeof document !== "undefined" ? document : null);
    var eventTarget = opts.eventTarget || doc;
    var dialogEl = opts.dialogEl || null;
    var helpTriggerEl = opts.helpTriggerEl || null;
    var onEscape = typeof opts.onEscape === "function" ? opts.onEscape : null;
    var lastFocused = null;

    function toggleHelpDialog() {
      if (!dialogEl) {
        return false;
      }
      if (isDialogOpen(dialogEl)) {
        closeDialog(dialogEl, helpTriggerEl, lastFocused);
        lastFocused = null;
        return false;
      }
      lastFocused = doc && doc.activeElement ? doc.activeElement : helpTriggerEl;
      openDialog(dialogEl, helpTriggerEl);
      return true;
    }

    function handleKeydown(event) {
      if (!event) {
        return false;
      }
      var key = event.key;
      if (key === "Escape") {
        var handledEsc = false;
        if (dialogEl && isDialogOpen(dialogEl)) {
          closeDialog(dialogEl, helpTriggerEl, lastFocused);
          lastFocused = null;
          handledEsc = true;
        }
        if (onEscape && onEscape()) {
          handledEsc = true;
        }
        if (handledEsc && typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        return handledEsc;
      }

      if (event.ctrlKey || event.metaKey || event.altKey) {
        return false;
      }

      if (isEditableTarget(event.target)) {
        return false;
      }

      if (key === "1" || key === "2" || key === "3" || key === "4") {
        var card = focusLaneCard(Number(key) - 1, doc);
        if (card && typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        return Boolean(card);
      }

      if (key === "r" && !event.shiftKey) {
        if (typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        dispatchEventSafe(eventTarget, "stm:refresh", { source: "keyboard" });
        announceStatus("Refreshing dashboard telemetry.");
        return true;
      }

      if (key === "?") {
        if (typeof event.preventDefault === "function") {
          event.preventDefault();
        }
        toggleHelpDialog();
        return true;
      }

      return false;
    }

    function attach() {
      if (doc && typeof doc.addEventListener === "function") {
        doc.addEventListener("keydown", handleKeydown);
      }
    }

    function detach() {
      if (doc && typeof doc.removeEventListener === "function") {
        doc.removeEventListener("keydown", handleKeydown);
      }
    }

    return {
      handleKeydown: handleKeydown,
      toggleHelpDialog: toggleHelpDialog,
      attach: attach,
      detach: detach,
    };
  }

  function initOperatorControls(root) {
    if (typeof document === "undefined") {
      return null;
    }
    var toolbar =
      root ||
      document.querySelector("[data-operator-toolbar]");
    if (!toolbar) {
      return null;
    }
    if (toolbar.getAttribute("data-operator-initialized") === "true") {
      return null;
    }
    toolbar.setAttribute("data-operator-initialized", "true");

    var statusEl = toolbar.querySelector("[data-window-status]");
    var exportToggle = toolbar.querySelector("[data-export-toggle]");
    var exportMenu = toolbar.querySelector("[data-export-menu]");
    var refreshBtn = toolbar.querySelector('[data-action="refresh"]');
    var helpTrigger = toolbar.querySelector('[data-action="toggle-shortcuts"]');
    var dialogEl =
      document.getElementById("operator-shortcuts-dialog") ||
      document.querySelector("[data-shortcuts-dialog]");
    var closeDialogBtn = dialogEl
      ? dialogEl.querySelector('[data-action="close-shortcuts"]')
      : null;

    var windowController = createTimeWindowController({
      container: toolbar,
      statusEl: statusEl,
      eventTarget: document,
    });

    function closeExportMenu() {
      if (!exportMenu || exportMenu.hidden) {
        return false;
      }
      exportMenu.hidden = true;
      if (exportToggle) {
        exportToggle.setAttribute("aria-expanded", "false");
      }
      return true;
    }

    function toggleExportMenu() {
      if (!exportMenu) {
        return;
      }
      var nextHidden = !exportMenu.hidden;
      exportMenu.hidden = nextHidden;
      if (exportToggle) {
        exportToggle.setAttribute("aria-expanded", nextHidden ? "false" : "true");
      }
    }

    var windowButtons = toolbar.querySelectorAll("[data-window], [data-hours]");
    for (var i = 0; i < windowButtons.length; i += 1) {
      (function (btn) {
        btn.addEventListener("click", function () {
          var target = btn.getAttribute("data-window") || btn.getAttribute("data-hours");
          windowController.setWindow(target, true);
        });
      })(windowButtons[i]);
    }

    if (exportToggle) {
      exportToggle.addEventListener("click", function (event) {
        event.stopPropagation();
        toggleExportMenu();
      });
    }

    function onDocumentClick(event) {
      if (
        exportMenu &&
        !exportMenu.hidden &&
        !exportMenu.contains(event.target) &&
        (!exportToggle || !exportToggle.contains(event.target))
      ) {
        closeExportMenu();
      }
    }
    document.addEventListener("click", onDocumentClick);

    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        dispatchEventSafe(document, "stm:refresh", { source: "toolbar" });
        announceStatus("Refreshing dashboard telemetry.");
      });
    }

    var shortcuts = createShortcutManager({
      document: document,
      eventTarget: document,
      dialogEl: dialogEl,
      helpTriggerEl: helpTrigger,
      onEscape: closeExportMenu,
    });
    shortcuts.attach();

    if (helpTrigger) {
      helpTrigger.addEventListener("click", function () {
        shortcuts.toggleHelpDialog();
      });
    }

    if (closeDialogBtn && dialogEl) {
      closeDialogBtn.addEventListener("click", function () {
        closeDialog(dialogEl, helpTrigger, helpTrigger);
      });
    }

    if (dialogEl) {
      dialogEl.addEventListener("close", function () {
        if (helpTrigger) {
          helpTrigger.setAttribute("aria-expanded", "false");
        }
      });
      dialogEl.addEventListener("click", function (event) {
        if (event.target === dialogEl) {
          closeDialog(dialogEl, helpTrigger, helpTrigger);
        }
      });
    }

    return {
      windowController: windowController,
      shortcuts: shortcuts,
      closeExportMenu: closeExportMenu,
      destroy: function () {
        shortcuts.detach();
        document.removeEventListener("click", onDocumentClick);
        toolbar.removeAttribute("data-operator-initialized");
      },
    };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        initOperatorControls();
      });
    } else {
      initOperatorControls();
    }
  }

  return {
    STORAGE_KEY: STORAGE_KEY,
    DEFAULT_WINDOW: DEFAULT_WINDOW,
    DEFAULT_HOURS: DEFAULT_HOURS,
    TIME_WINDOWS: TIME_WINDOWS,
    ALLOWED_HOURS: ALLOWED_HOURS,
    ALLOWED_DATASETS: ALLOWED_DATASETS,
    ALLOWED_FORMATS: ALLOWED_FORMATS,
    resolveHours: resolveHours,
    resolveWindowKey: resolveWindowKey,
    buildExportUrl: buildExportUrl,
    isEditableTarget: isEditableTarget,
    createTimeWindowController: createTimeWindowController,
    createShortcutManager: createShortcutManager,
    focusLaneCard: focusLaneCard,
    init: initOperatorControls,
  };
});
