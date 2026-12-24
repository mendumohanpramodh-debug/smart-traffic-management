/* Keyboard-first operator command palette (Ctrl+K / Cmd+K).
 * Zero external dependencies, strict CSP compliant, WAI-ARIA combobox + listbox.
 */
(function () {
  "use strict";

  var paletteCounter = 0;

  var FIELD_WEIGHT = {
    title: 4,
    keywords: 3,
    category: 2,
    shortcut: 1,
  };

  function normalizeText(value) {
    if (value == null) return "";
    return String(value).trim();
  }

  function extractKeywords(keywords) {
    if (Array.isArray(keywords)) {
      var out = [];
      for (var i = 0; i < keywords.length; i += 1) {
        var kw = normalizeText(keywords[i]);
        if (kw) out.push(kw);
      }
      return out;
    }
    var raw = normalizeText(keywords);
    if (!raw) return [];
    return raw
      .split(/[\s,]+/)
      .map(function (part) {
        return part.trim();
      })
      .filter(Boolean);
  }

  function matchSubsequence(text, query) {
    var qi = 0;
    var firstIdx = -1;
    var lastIdx = -1;
    for (var ti = 0; ti < text.length && qi < query.length; ti += 1) {
      if (text.charAt(ti) === query.charAt(qi)) {
        if (firstIdx === -1) firstIdx = ti;
        lastIdx = ti;
        qi += 1;
      }
    }
    if (qi !== query.length) return null;
    return {
      firstIdx: firstIdx,
      span: lastIdx - firstIdx + 1,
    };
  }

  function scoreField(value, queryLower, fieldWeight) {
    var text = normalizeText(value);
    if (!text) return -1;
    var lower = text.toLowerCase();

    var idx = lower.indexOf(queryLower);
    if (idx === 0) {
      var exactBonus = lower.length === queryLower.length ? 50 : 0;
      var lengthPenalty = Math.min(40, lower.length - queryLower.length);
      return 30000 + fieldWeight * 100 + exactBonus + (40 - lengthPenalty);
    }
    if (idx > 0) {
      var posBonus = Math.max(0, 50 - idx);
      return 20000 + fieldWeight * 100 + posBonus;
    }

    var sub = matchSubsequence(lower, queryLower);
    if (sub) {
      var gapPenalty = Math.min(40, sub.span - queryLower.length);
      var startPenalty = Math.min(10, sub.firstIdx);
      return 10000 + fieldWeight * 100 + Math.max(0, 50 - gapPenalty - startPenalty);
    }

    return -1;
  }

  function scoreCommand(cmd, queryLower) {
    var best = -1;
    var titleScore = scoreField(cmd.title, queryLower, FIELD_WEIGHT.title);
    if (titleScore > best) best = titleScore;

    var keywords = extractKeywords(cmd.keywords);
    for (var i = 0; i < keywords.length; i += 1) {
      var kwScore = scoreField(keywords[i], queryLower, FIELD_WEIGHT.keywords);
      if (kwScore > best) best = kwScore;
    }

    var categoryScore = scoreField(cmd.category, queryLower, FIELD_WEIGHT.category);
    if (categoryScore > best) best = categoryScore;

    var shortcutScore = scoreField(cmd.shortcut, queryLower, FIELD_WEIGHT.shortcut);
    if (shortcutScore > best) best = shortcutScore;

    return best;
  }

  function shouldSkipDisabled(options) {
    if (!options || typeof options !== "object") return false;
    if (options.skipDisabled === true) return true;
    if (options.excludeDisabled === true) return true;
    if (options.includeDisabled === false) return true;
    return false;
  }

  /**
   * Pure search and ranking function for operator commands.
   * Ranks exact prefix matches > substring matches > subsequence matches
   * across title, keywords, category, and shortcut (case-insensitive).
   */
  function searchCommands(commands, query, options) {
    if (!Array.isArray(commands) || commands.length === 0) return [];

    var skipDisabled = shouldSkipDisabled(options);
    var queryLower = normalizeText(query).toLowerCase();

    var filtered = [];
    for (var i = 0; i < commands.length; i += 1) {
      var cmd = commands[i];
      if (!cmd || typeof cmd !== "object") continue;
      if (skipDisabled && Boolean(cmd.disabled)) continue;
      filtered.push({ cmd: cmd, index: i });
    }

    if (!queryLower) {
      return filtered.map(function (entry) {
        return entry.cmd;
      });
    }

    var scored = [];
    for (var j = 0; j < filtered.length; j += 1) {
      var item = filtered[j];
      var score = scoreCommand(item.cmd, queryLower);
      if (score >= 0) {
        scored.push({ cmd: item.cmd, score: score, index: item.index });
      }
    }

    scored.sort(function (a, b) {
      if (b.score !== a.score) return b.score - a.score;
      return a.index - b.index;
    });

    return scored.map(function (entry) {
      return entry.cmd;
    });
  }

  /**
   * Stateful controller for the operator command palette.
   */
  function createCommandPalette(config) {
    var opts = config && typeof config === "object" ? config : {};
    var onExecute = typeof opts.onExecute === "function" ? opts.onExecute : null;
    var onClose = typeof opts.onClose === "function" ? opts.onClose : null;
    var skipDisabled = shouldSkipDisabled(opts);

    var registry = [];
    var open = false;
    var query = "";
    var activeIndex = -1;
    var listeners = [];

    function syncActiveIndex(resetToFirst) {
      var results = getResults();
      if (results.length === 0) {
        activeIndex = -1;
        return;
      }
      if (resetToFirst || activeIndex < 0) {
        activeIndex = 0;
      } else if (activeIndex >= results.length) {
        activeIndex = results.length - 1;
      }
    }

    function notify() {
      var snapshot = getState();
      for (var i = 0; i < listeners.length; i += 1) {
        listeners[i](snapshot);
      }
    }

    function registerCommand(cmd) {
      if (!cmd || typeof cmd !== "object" || !normalizeText(cmd.id)) {
        throw new Error("Command must be an object with a non-empty id");
      }
      var id = String(cmd.id);
      var replaced = false;
      for (var i = 0; i < registry.length; i += 1) {
        if (String(registry[i].id) === id) {
          registry[i] = cmd;
          replaced = true;
          break;
        }
      }
      if (!replaced) {
        registry.push(cmd);
      }
      syncActiveIndex(false);
      notify();
      return cmd;
    }

    function unregisterCommand(id) {
      var target = String(id);
      for (var i = 0; i < registry.length; i += 1) {
        if (String(registry[i].id) === target) {
          registry.splice(i, 1);
          syncActiveIndex(false);
          notify();
          return true;
        }
      }
      return false;
    }

    function getResults() {
      return searchCommands(registry, query, { skipDisabled: skipDisabled });
    }

    function getState() {
      var results = getResults();
      var activeCommand =
        activeIndex >= 0 && activeIndex < results.length ? results[activeIndex] : null;
      return {
        open: open,
        query: query,
        activeIndex: activeIndex,
        results: results,
        activeCommand: activeCommand,
      };
    }

    function isOpen() {
      return open;
    }

    function openPalette() {
      if (open) return;
      open = true;
      syncActiveIndex(true);
      notify();
    }

    function closePalette() {
      if (!open) return;
      open = false;
      query = "";
      syncActiveIndex(true);
      notify();
      if (onClose) {
        onClose();
      }
    }

    function togglePalette() {
      if (open) {
        closePalette();
      } else {
        openPalette();
      }
    }

    function setQuery(nextQuery) {
      query = nextQuery == null ? "" : String(nextQuery);
      syncActiveIndex(true);
      notify();
      return getResults();
    }

    function getActiveIndex() {
      return activeIndex;
    }

    function setActiveIndex(index) {
      var results = getResults();
      if (results.length === 0) {
        activeIndex = -1;
      } else {
        var n = Number(index);
        if (!Number.isFinite(n)) return activeIndex;
        var wrapped = ((Math.trunc(n) % results.length) + results.length) % results.length;
        activeIndex = wrapped;
      }
      notify();
      return activeIndex;
    }

    function moveNext() {
      var results = getResults();
      if (results.length === 0) {
        activeIndex = -1;
      } else if (activeIndex < 0) {
        activeIndex = 0;
      } else {
        activeIndex = (activeIndex + 1) % results.length;
      }
      notify();
      return activeIndex;
    }

    function movePrev() {
      var results = getResults();
      if (results.length === 0) {
        activeIndex = -1;
      } else if (activeIndex < 0) {
        activeIndex = results.length - 1;
      } else {
        activeIndex = (activeIndex - 1 + results.length) % results.length;
      }
      notify();
      return activeIndex;
    }

    function executeCommand(cmd) {
      if (!cmd || Boolean(cmd.disabled)) {
        return null;
      }
      closePalette();
      if (typeof cmd.action === "function") {
        cmd.action(cmd);
      }
      if (onExecute) {
        onExecute(cmd);
      }
      return cmd;
    }

    function executeSelected() {
      var results = getResults();
      if (activeIndex < 0 || activeIndex >= results.length) {
        return null;
      }
      return executeCommand(results[activeIndex]);
    }

    function executeById(id) {
      var target = String(id);
      for (var i = 0; i < registry.length; i += 1) {
        if (String(registry[i].id) === target) {
          return executeCommand(registry[i]);
        }
      }
      return null;
    }

    function handleKeyDown(event) {
      if (!event || typeof event !== "object") return false;
      var key = event.key;
      if (key === "ArrowDown") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        moveNext();
        return true;
      }
      if (key === "ArrowUp") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        movePrev();
        return true;
      }
      if (key === "Enter") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        executeSelected();
        return true;
      }
      if (key === "Escape") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        closePalette();
        return true;
      }
      if (key === "Home") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        setActiveIndex(0);
        return true;
      }
      if (key === "End") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        var results = getResults();
        if (results.length > 0) setActiveIndex(results.length - 1);
        return true;
      }
      return false;
    }

    function subscribe(listener) {
      if (typeof listener !== "function") {
        return function () {};
      }
      listeners.push(listener);
      return function () {
        var idx = listeners.indexOf(listener);
        if (idx !== -1) listeners.splice(idx, 1);
      };
    }

    if (Array.isArray(opts.commands)) {
      for (var i = 0; i < opts.commands.length; i += 1) {
        registerCommand(opts.commands[i]);
      }
    }
    syncActiveIndex(true);

    return {
      open: openPalette,
      close: closePalette,
      toggle: togglePalette,
      isOpen: isOpen,
      getState: getState,
      registerCommand: registerCommand,
      unregisterCommand: unregisterCommand,
      setQuery: setQuery,
      getResults: getResults,
      getActiveIndex: getActiveIndex,
      setActiveIndex: setActiveIndex,
      moveNext: moveNext,
      movePrev: movePrev,
      executeSelected: executeSelected,
      executeById: executeById,
      handleKeyDown: handleKeyDown,
      subscribe: subscribe,
    };
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  /**
   * Mounts an accessible WAI-ARIA dialog + combobox + listbox UI into container
   * using strictly createElement + textContent, and binds Ctrl+K / Cmd+K.
   */
  function mountCommandPalette(container, palette, options) {
    if (!container) {
      throw new Error("A container element is required to mount the command palette");
    }
    if (!palette || typeof palette.getState !== "function") {
      throw new Error("A valid command palette instance is required");
    }

    var opts = options && typeof options === "object" ? options : {};
    var doc =
      opts.document ||
      container.ownerDocument ||
      (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElement !== "function") {
      throw new Error("A DOM document with createElement is required");
    }

    var win =
      opts.window ||
      doc.defaultView ||
      (typeof window !== "undefined" ? window : doc);

    paletteCounter += 1;
    var prefix = "traffic-cp-" + paletteCounter;
    var listboxId = prefix + "-listbox";

    var dialog = doc.createElement("div");
    dialog.className = "cp-dialog";
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-label", opts.label || "Command palette");
    dialog.setAttribute("hidden", "");
    dialog.hidden = true;

    var panel = doc.createElement("div");
    panel.className = "cp-panel";

    var input = doc.createElement("input");
    input.setAttribute("type", "text");
    input.className = "cp-input";
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", listboxId);
    input.setAttribute("aria-label", opts.inputLabel || "Search commands");
    input.setAttribute("placeholder", opts.placeholder || "Type a command...");
    input.setAttribute("autocomplete", "off");

    var listbox = doc.createElement("ul");
    listbox.id = listboxId;
    listbox.setAttribute("id", listboxId);
    listbox.className = "cp-list";
    listbox.setAttribute("role", "listbox");
    listbox.setAttribute("aria-label", opts.listLabel || "Commands");

    panel.appendChild(input);
    panel.appendChild(listbox);
    dialog.appendChild(panel);
    container.appendChild(dialog);

    function createOptionClickHandler(index, cmd) {
      return function () {
        if (cmd && Boolean(cmd.disabled)) return;
        palette.setActiveIndex(index);
        palette.executeSelected();
      };
    }

    function render(state) {
      var current = state || palette.getState();

      if (current.open) {
        dialog.hidden = false;
        if (typeof dialog.removeAttribute === "function") {
          dialog.removeAttribute("hidden");
        }
        input.setAttribute("aria-expanded", "true");
      } else {
        dialog.hidden = true;
        dialog.setAttribute("hidden", "");
        input.setAttribute("aria-expanded", "false");
      }

      if (input.value !== current.query) {
        input.value = current.query;
      }

      clearChildren(listbox);

      var results = current.results || [];
      if (results.length === 0) {
        var emptyItem = doc.createElement("li");
        emptyItem.className = "cp-empty";
        emptyItem.setAttribute("role", "presentation");
        emptyItem.textContent = "No matching commands";
        listbox.appendChild(emptyItem);
        if (typeof input.removeAttribute === "function") {
          input.removeAttribute("aria-activedescendant");
        }
        return;
      }

      var activeOptionId = "";
      for (var i = 0; i < results.length; i += 1) {
        var cmd = results[i];
        var optId = prefix + "-option-" + i;
        var isSelected = i === current.activeIndex;

        var li = doc.createElement("li");
        li.id = optId;
        li.setAttribute("id", optId);
        li.className = isSelected ? "cp-option cp-option-active" : "cp-option";
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", isSelected ? "true" : "false");
        if (cmd.disabled) {
          li.setAttribute("aria-disabled", "true");
        }

        var titleSpan = doc.createElement("span");
        titleSpan.className = "cp-option-title";
        titleSpan.textContent = normalizeText(cmd.title);
        li.appendChild(titleSpan);

        var categoryText = normalizeText(cmd.category);
        if (categoryText) {
          var catSpan = doc.createElement("span");
          catSpan.className = "cp-option-category";
          catSpan.textContent = categoryText;
          li.appendChild(catSpan);
        }

        var shortcutText = normalizeText(cmd.shortcut);
        if (shortcutText) {
          var kbd = doc.createElement("kbd");
          kbd.className = "cp-option-shortcut";
          kbd.textContent = shortcutText;
          li.appendChild(kbd);
        }

        if (typeof li.addEventListener === "function") {
          li.addEventListener("click", createOptionClickHandler(i, cmd));
        }

        listbox.appendChild(li);

        if (isSelected) {
          activeOptionId = optId;
        }
      }

      if (current.open && activeOptionId) {
        input.setAttribute("aria-activedescendant", activeOptionId);
      } else if (typeof input.removeAttribute === "function") {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function onInput() {
      palette.setQuery(input.value);
    }

    function onInputKeyDown(event) {
      palette.handleKeyDown(event);
    }

    function onGlobalKeyDown(event) {
      if (!event) return;
      var key = String(event.key || "").toLowerCase();
      if ((event.ctrlKey || event.metaKey) && !event.altKey && key === "k") {
        if (typeof event.preventDefault === "function") event.preventDefault();
        palette.toggle();
        if (palette.isOpen() && typeof input.focus === "function") {
          input.focus();
        }
        return;
      }
      if (key === "escape" && palette.isOpen()) {
        if (typeof event.preventDefault === "function") event.preventDefault();
        palette.close();
      }
    }

    if (typeof input.addEventListener === "function") {
      input.addEventListener("input", onInput);
      input.addEventListener("keydown", onInputKeyDown);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("keydown", onGlobalKeyDown);
    }

    var unsubscribe = palette.subscribe(render);
    render(palette.getState());

    function destroy() {
      unsubscribe();
      if (typeof input.removeEventListener === "function") {
        input.removeEventListener("input", onInput);
        input.removeEventListener("keydown", onInputKeyDown);
      }
      if (win && typeof win.removeEventListener === "function") {
        win.removeEventListener("keydown", onGlobalKeyDown);
      }
      if (dialog.parentNode && typeof dialog.parentNode.removeChild === "function") {
        dialog.parentNode.removeChild(dialog);
      }
    }

    return {
      element: dialog,
      input: input,
      listbox: listbox,
      render: render,
      destroy: destroy,
    };
  }

  var api = {
    searchCommands: searchCommands,
    createCommandPalette: createCommandPalette,
    mountCommandPalette: mountCommandPalette,
  };

  if (typeof window !== "undefined" && window) {
    window.TrafficCommandPalette = api;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
})();
