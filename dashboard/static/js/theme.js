/* Zero-CDN, CSP-compliant Dark/Light theme controller for Smart Traffic Management. */
(function (root, factory) {
  var api = factory(root);
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.TrafficTheme = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  "use strict";

  var STORAGE_KEY = "stm_theme";
  var LIGHT_QUERY = "(prefers-color-scheme: light)";
  var VALID_THEMES = { dark: true, light: true };
  var mediaListenerBound = false;
  var explicitThemeApplied = false;

  function normalizeTheme(value) {
    return value && VALID_THEMES[value] ? value : null;
  }

  function readStoredTheme() {
    try {
      if (root && root.localStorage) {
        return normalizeTheme(root.localStorage.getItem(STORAGE_KEY));
      }
    } catch (_err) {
      /* Storage may be unavailable in private browsing or restricted contexts. */
    }
    return null;
  }

  function writeStoredTheme(theme) {
    try {
      if (root && root.localStorage) {
        root.localStorage.setItem(STORAGE_KEY, theme);
      }
    } catch (_err) {
      /* Ignore storage quota or security errors. */
    }
  }

  function getPreferredSystemTheme() {
    try {
      if (root && typeof root.matchMedia === "function") {
        var mql = root.matchMedia(LIGHT_QUERY);
        if (mql && mql.matches) {
          return "light";
        }
      }
    } catch (_err) {
      /* Ignore matchMedia errors in non-browser environments. */
    }
    return "dark";
  }

  function resolveInitialTheme() {
    return readStoredTheme() || getPreferredSystemTheme() || "dark";
  }

  function getDocument() {
    return root && root.document ? root.document : null;
  }

  function updateToggleButtons(theme) {
    var doc = getDocument();
    if (!doc || typeof doc.querySelectorAll !== "function") {
      return;
    }
    var isLight = theme === "light";
    var nextTheme = isLight ? "dark" : "light";
    var label = "Toggle color theme (switch to " + nextTheme + " mode)";
    var buttons = doc.querySelectorAll("[data-theme-toggle]");
    for (var i = 0; i < buttons.length; i += 1) {
      var btn = buttons[i];
      btn.setAttribute("aria-pressed", isLight ? "true" : "false");
      btn.setAttribute("aria-label", label);
      var labelNode =
        typeof btn.querySelector === "function"
          ? btn.querySelector("[data-theme-label]")
          : null;
      if (labelNode) {
        labelNode.textContent = isLight ? "Light" : "Dark";
      }
    }
  }

  function dispatchThemeChange(theme) {
    var doc = getDocument();
    if (
      doc &&
      typeof doc.dispatchEvent === "function" &&
      root &&
      typeof root.CustomEvent === "function"
    ) {
      doc.dispatchEvent(
        new root.CustomEvent("traffic:themechange", {
          detail: { theme: theme },
        })
      );
    }
  }

  function getTheme() {
    var doc = getDocument();
    if (doc && doc.documentElement && doc.documentElement.dataset) {
      var current = normalizeTheme(doc.documentElement.dataset.theme);
      if (current) {
        return current;
      }
    }
    return resolveInitialTheme();
  }

  function setTheme(theme, options) {
    var next = normalizeTheme(theme) || "dark";
    var persist = !options || options.persist !== false;
    var isInternal = Boolean(options && options._internal);
    if (!isInternal) {
      explicitThemeApplied = true;
    }
    var doc = getDocument();
    if (doc && doc.documentElement && doc.documentElement.dataset) {
      doc.documentElement.dataset.theme = next;
    }
    if (persist) {
      writeStoredTheme(next);
    }
    updateToggleButtons(next);
    dispatchThemeChange(next);
    return next;
  }

  function toggleTheme() {
    var current = getTheme();
    return setTheme(current === "light" ? "dark" : "light", { persist: true });
  }

  function handleToggleClick() {
    toggleTheme();
  }

  function bindToggleButtons() {
    var doc = getDocument();
    if (!doc || typeof doc.querySelectorAll !== "function") {
      return;
    }
    var buttons = doc.querySelectorAll("[data-theme-toggle]");
    for (var i = 0; i < buttons.length; i += 1) {
      var btn = buttons[i];
      if (btn.dataset && btn.dataset.themeBound === "true") {
        continue;
      }
      if (typeof btn.addEventListener === "function") {
        btn.addEventListener("click", handleToggleClick);
        if (btn.dataset) {
          btn.dataset.themeBound = "true";
        }
      }
    }
  }

  function bindSystemPreferenceListener() {
    if (mediaListenerBound || !root || typeof root.matchMedia !== "function") {
      return;
    }
    try {
      var mql = root.matchMedia(LIGHT_QUERY);
      if (!mql) {
        return;
      }
      var onChange = function (event) {
        if (readStoredTheme()) {
          return;
        }
        setTheme(event && event.matches ? "light" : "dark", { persist: false });
      };
      if (typeof mql.addEventListener === "function") {
        mql.addEventListener("change", onChange);
        mediaListenerBound = true;
      } else if (typeof mql.addListener === "function") {
        mql.addListener(onChange);
        mediaListenerBound = true;
      }
    } catch (_err) {
      /* Ignore media listener registration errors. */
    }
  }

  function initTheme() {
    var initial = resolveInitialTheme();
    setTheme(initial, { persist: false, _internal: true });
    bindToggleButtons();
    bindSystemPreferenceListener();
    return initial;
  }

  /* Auto-initialize in browser contexts without relying on inline scripts. */
  var doc = getDocument();
  if (doc) {
    if (doc.documentElement && doc.documentElement.dataset && !doc.documentElement.dataset.theme) {
      doc.documentElement.dataset.theme = resolveInitialTheme();
    }
    if (doc.readyState === "loading" && typeof doc.addEventListener === "function") {
      doc.addEventListener("DOMContentLoaded", function () {
        if (explicitThemeApplied) {
          updateToggleButtons(getTheme());
          bindToggleButtons();
          bindSystemPreferenceListener();
        } else {
          initTheme();
        }
      });
    } else if (doc.readyState) {
      initTheme();
    }
  }

  return {
    getTheme: getTheme,
    setTheme: setTheme,
    toggleTheme: toggleTheme,
    initTheme: initTheme,
  };
});
