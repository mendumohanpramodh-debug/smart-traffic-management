/* Operator active-sessions and API key management UI controller. */
(function () {
  "use strict";

  var ALLOWED_ROLES = Object.freeze(["viewer", "operator", "admin"]);
  var MIN_KEY_NAME_LEN = 3;
  var MAX_KEY_NAME_LEN = 64;
  var CONTROL_CHARS_RE = /[\x00-\x1f\x7f]/;

  function toTrimmedString(value) {
    if (value === null || value === undefined) return "";
    return String(value).trim();
  }

  function maskSessionId(sessionId) {
    var raw = toTrimmedString(sessionId);
    if (!raw) return "—";
    if (raw.length <= 4) return "••••";
    if (raw.length <= 10) {
      return "••••" + raw.slice(-4);
    }
    var sepMatch = /^([A-Za-z0-9]{2,5}[_-])/.exec(raw);
    var prefix = sepMatch ? sepMatch[1] : raw.slice(0, 4);
    var suffix = raw.slice(-4);
    return prefix + "••••" + suffix;
  }

  function summarizeUserAgent(userAgent) {
    var ua = toTrimmedString(userAgent);
    if (!ua) return "Unknown client";

    var browser = "";
    if (/Edg\//i.test(ua)) browser = "Edge";
    else if (/OPR\/|Opera/i.test(ua)) browser = "Opera";
    else if (/Chrome\//i.test(ua) && !/Chromium\//i.test(ua)) browser = "Chrome";
    else if (/Chromium\//i.test(ua)) browser = "Chromium";
    else if (/Firefox\//i.test(ua)) browser = "Firefox";
    else if (/Safari\//i.test(ua) && !/Chrome\//i.test(ua)) browser = "Safari";
    else if (/curl\//i.test(ua)) browser = "curl";
    else if (/python-requests|httpx|urllib/i.test(ua)) browser = "Python HTTP";

    var os = "";
    if (/Windows/i.test(ua)) os = "Windows";
    else if (/iPhone|iPad|iPod/i.test(ua)) os = "iOS";
    else if (/Android/i.test(ua)) os = "Android";
    else if (/Mac OS X|Macintosh/i.test(ua)) os = "macOS";
    else if (/Linux/i.test(ua)) os = "Linux";

    if (browser && os) return browser + " / " + os;
    if (browser) return browser;
    if (os) return os;
    return ua.length > 48 ? ua.slice(0, 45) + "..." : ua;
  }

  function formatTimestamp(value) {
    if (value === null || value === undefined || value === "") return "—";
    var date;
    if (typeof value === "number" && Number.isFinite(value)) {
      var ms = value < 1e12 ? value * 1000 : value;
      date = new Date(ms);
    } else {
      date = new Date(String(value));
    }
    if (Number.isNaN(date.getTime())) {
      return toTrimmedString(value) || "—";
    }
    return date.toISOString().replace("T", " ").slice(0, 19) + " UTC";
  }

  function formatSessionRow(session) {
    var src = session && typeof session === "object" ? session : {};
    var id = toTrimmedString(src.id || src.sessionId || src.session_id);
    var isCurrent = Boolean(src.isCurrent || src.is_current || src.current);
    var ip = toTrimmedString(src.ip || src.ipAddress || src.ip_address) || "Unknown IP";
    var userAgentSummary = summarizeUserAgent(src.userAgent || src.user_agent);
    var lastSeen = formatTimestamp(
      src.lastSeen !== undefined
        ? src.lastSeen
        : src.last_seen !== undefined
          ? src.last_seen
          : src.lastActive !== undefined
            ? src.lastActive
            : src.last_active
    );
    var createdAt = formatTimestamp(
      src.createdAt !== undefined ? src.createdAt : src.created_at
    );

    return {
      id: id,
      maskedId: maskSessionId(id),
      isCurrent: isCurrent,
      statusLabel: isCurrent ? "Current session" : "Active",
      ip: ip,
      userAgentSummary: userAgentSummary,
      clientSummary: ip + " · " + userAgentSummary,
      lastSeen: lastSeen,
      createdAt: createdAt,
      canRevoke: !isCurrent,
    };
  }

  function normalizeScopes(rawScopes) {
    var list;
    if (Array.isArray(rawScopes)) {
      list = rawScopes;
    } else if (typeof rawScopes === "string") {
      list = rawScopes.split(",");
    } else {
      return [];
    }

    var seen = Object.create(null);
    var result = [];
    for (var i = 0; i < list.length; i += 1) {
      if (typeof list[i] !== "string") continue;
      var trimmed = list[i].trim();
      if (!trimmed || CONTROL_CHARS_RE.test(trimmed)) continue;
      if (!seen[trimmed]) {
        seen[trimmed] = true;
        result.push(trimmed);
      }
    }
    return result;
  }

  function validateApiKeyRequest(request) {
    var input = request && typeof request === "object" ? request : {};
    var errors = [];

    var rawName = typeof input.name === "string" ? input.name : "";
    var name = rawName.trim();
    if (!name) {
      errors.push("API key name is required.");
    } else if (name.length < MIN_KEY_NAME_LEN || name.length > MAX_KEY_NAME_LEN) {
      errors.push(
        "API key name must be between " +
          MIN_KEY_NAME_LEN +
          " and " +
          MAX_KEY_NAME_LEN +
          " characters."
      );
    } else if (CONTROL_CHARS_RE.test(name)) {
      errors.push("API key name contains invalid control characters.");
    }

    var role = typeof input.role === "string" ? input.role.trim().toLowerCase() : "";
    if (ALLOWED_ROLES.indexOf(role) === -1) {
      errors.push("Role must be one of: " + ALLOWED_ROLES.join(", ") + ".");
    }

    var scopes = normalizeScopes(input.scopes);
    if (scopes.length === 0) {
      errors.push("At least one non-empty scope is required.");
    }

    var valid = errors.length === 0;
    return {
      valid: valid,
      errors: errors,
      normalized: valid ? { name: name, role: role, scopes: scopes } : null,
    };
  }

  function clearElement(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function createEl(doc, tag, className, text) {
    var el = doc.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function setHidden(el, hidden) {
    if (!el) return;
    if (el.classList && typeof el.classList.toggle === "function") {
      el.classList.toggle("hidden", Boolean(hidden));
    } else {
      var parts = (el.className || "").split(/\s+/).filter(Boolean);
      var idx = parts.indexOf("hidden");
      if (hidden && idx === -1) parts.push("hidden");
      if (!hidden && idx !== -1) parts.splice(idx, 1);
      el.className = parts.join(" ");
    }
    if (hidden) {
      el.setAttribute("hidden", "hidden");
    } else if (typeof el.removeAttribute === "function") {
      el.removeAttribute("hidden");
    }
  }

  function createSessionManagerUI(container, callbacks) {
    if (!container || typeof container.appendChild !== "function") {
      throw new Error("A valid DOM container element is required.");
    }

    var opts = callbacks && typeof callbacks === "object" ? callbacks : {};
    var onRevokeSession =
      typeof opts.onRevokeSession === "function" ? opts.onRevokeSession : function () {};
    var onRevokeOthers =
      typeof opts.onRevokeOthers === "function" ? opts.onRevokeOthers : function () {};
    var onCreateKey =
      typeof opts.onCreateKey === "function" ? opts.onCreateKey : function () {};
    var onRevokeKey =
      typeof opts.onRevokeKey === "function" ? opts.onRevokeKey : function () {};

    var doc = container.ownerDocument || (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElement !== "function") {
      throw new Error("A document with createElement is required.");
    }

    var activeSecret = null;
    var currentSessions = [];
    var currentKeys = [];

    clearElement(container);

    var root = createEl(doc, "section", "session-manager-ui");
    root.setAttribute("aria-label", "Session and API Key Manager");

    // 1. One-time secret display banner
    var secretBanner = createEl(doc, "div", "sm-secret-banner hidden");
    secretBanner.setAttribute("role", "status");
    secretBanner.setAttribute("aria-live", "polite");
    secretBanner.setAttribute("data-testid", "secret-key-banner");
    secretBanner.setAttribute("hidden", "hidden");

    var secretWarning = createEl(
      doc,
      "p",
      "sm-secret-warning",
      "Copy this API key now. It will only be shown once and cannot be retrieved after dismissal."
    );
    var secretCode = createEl(doc, "code", "sm-secret-value", "");
    secretCode.setAttribute("data-testid", "secret-key-value");

    var secretStatus = createEl(doc, "span", "sm-secret-status small muted", "");
    secretStatus.setAttribute("data-testid", "secret-key-status");

    var secretActions = createEl(doc, "div", "sm-secret-actions");
    var copyBtn = createEl(doc, "button", "btn btn-small", "Copy");
    copyBtn.setAttribute("type", "button");
    copyBtn.setAttribute("data-action", "copy-secret");

    var dismissBtn = createEl(doc, "button", "btn btn-small btn-ghost", "Dismiss");
    dismissBtn.setAttribute("type", "button");
    dismissBtn.setAttribute("data-action", "dismiss-secret");

    secretActions.appendChild(copyBtn);
    secretActions.appendChild(dismissBtn);
    secretActions.appendChild(secretStatus);

    secretBanner.appendChild(secretWarning);
    secretBanner.appendChild(secretCode);
    secretBanner.appendChild(secretActions);
    root.appendChild(secretBanner);

    function dismissCreatedKey() {
      activeSecret = null;
      clearElement(secretCode);
      secretCode.textContent = "";
      secretStatus.textContent = "";
      setHidden(secretBanner, true);
    }

    function showCreatedKeyOnce(secretKey) {
      var trimmed = toTrimmedString(secretKey);
      if (!trimmed) {
        dismissCreatedKey();
        return;
      }
      activeSecret = trimmed;
      clearElement(secretCode);
      secretCode.textContent = activeSecret;
      secretStatus.textContent = "";
      setHidden(secretBanner, false);
    }

    copyBtn.addEventListener("click", function () {
      if (!activeSecret) return;
      var nav = typeof navigator !== "undefined" ? navigator : null;
      if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
        try {
          var res = nav.clipboard.writeText(activeSecret);
          if (res && typeof res.then === "function") {
            res.then(
              function () {
                if (activeSecret !== null) {
                  secretStatus.textContent = "Copied to clipboard";
                }
              },
              function () {
                if (activeSecret !== null) {
                  secretStatus.textContent = "Copy failed";
                }
              }
            );
          } else {
            secretStatus.textContent = "Copied to clipboard";
          }
        } catch (_err) {
          secretStatus.textContent = "Copy failed";
        }
      } else {
        secretStatus.textContent = "Clipboard unavailable";
      }
    });

    dismissBtn.addEventListener("click", function () {
      dismissCreatedKey();
    });

    // 2. Active sessions panel
    var sessionsPanel = createEl(doc, "div", "panel sm-sessions-panel");
    var sessionsHeader = createEl(doc, "div", "sm-section-header");
    var sessionsTitle = createEl(doc, "h2", "sm-section-title", "Active Sessions");
    var revokeOthersBtn = createEl(
      doc,
      "button",
      "btn btn-small btn-ghost",
      "Revoke All Other Sessions"
    );
    revokeOthersBtn.setAttribute("type", "button");
    revokeOthersBtn.setAttribute("data-action", "revoke-others");
    revokeOthersBtn.disabled = true;
    revokeOthersBtn.setAttribute("disabled", "disabled");

    revokeOthersBtn.addEventListener("click", function () {
      if (revokeOthersBtn.disabled) return;
      onRevokeOthers();
    });

    sessionsHeader.appendChild(sessionsTitle);
    sessionsHeader.appendChild(revokeOthersBtn);

    var sessionList = createEl(doc, "ul", "sm-session-list");
    sessionList.setAttribute("data-testid", "session-list");

    sessionsPanel.appendChild(sessionsHeader);
    sessionsPanel.appendChild(sessionList);
    root.appendChild(sessionsPanel);

    // 3. API keys panel
    var keysPanel = createEl(doc, "div", "panel sm-keys-panel");
    var keysHeader = createEl(doc, "div", "sm-section-header");
    var keysTitle = createEl(doc, "h2", "sm-section-title", "API Keys");
    keysHeader.appendChild(keysTitle);

    var createForm = createEl(doc, "form", "sm-key-form");
    createForm.setAttribute("data-testid", "create-key-form");

    var nameInput = createEl(doc, "input", "sm-input");
    nameInput.setAttribute("type", "text");
    nameInput.setAttribute("name", "name");
    nameInput.setAttribute("placeholder", "Key name (3-64 chars)");
    nameInput.setAttribute("aria-label", "API key name");
    nameInput.value = "";

    var roleSelect = createEl(doc, "select", "sm-select");
    roleSelect.setAttribute("name", "role");
    roleSelect.setAttribute("aria-label", "API key role");
    for (var r = 0; r < ALLOWED_ROLES.length; r += 1) {
      var roleOpt = createEl(doc, "option", "", ALLOWED_ROLES[r]);
      roleOpt.setAttribute("value", ALLOWED_ROLES[r]);
      roleOpt.value = ALLOWED_ROLES[r];
      roleSelect.appendChild(roleOpt);
    }
    roleSelect.value = ALLOWED_ROLES[0];

    var scopesInput = createEl(doc, "input", "sm-input");
    scopesInput.setAttribute("type", "text");
    scopesInput.setAttribute("name", "scopes");
    scopesInput.setAttribute("placeholder", "Scopes (comma-separated, e.g. read:status)");
    scopesInput.setAttribute("aria-label", "API key scopes");
    scopesInput.value = "";

    var createKeyBtn = createEl(doc, "button", "btn btn-small", "Create API Key");
    createKeyBtn.setAttribute("type", "submit");
    createKeyBtn.setAttribute("data-action", "create-key");

    var formError = createEl(doc, "div", "sm-form-error hidden", "");
    formError.setAttribute("role", "alert");
    formError.setAttribute("data-testid", "key-form-error");
    formError.setAttribute("hidden", "hidden");

    createForm.appendChild(nameInput);
    createForm.appendChild(roleSelect);
    createForm.appendChild(scopesInput);
    createForm.appendChild(createKeyBtn);
    createForm.appendChild(formError);

    function handleCreateResult(result) {
      if (!result) return;
      if (typeof result === "string") {
        showCreatedKeyOnce(result);
        return;
      }
      if (typeof result === "object") {
        var secret = result.secretKey || result.secret || result.plaintextKey || result.key;
        if (typeof secret === "string" && secret.trim()) {
          showCreatedKeyOnce(secret);
        }
      }
    }

    createForm.addEventListener("submit", function (event) {
      if (event && typeof event.preventDefault === "function") {
        event.preventDefault();
      }
      var check = validateApiKeyRequest({
        name: nameInput.value,
        role: roleSelect.value,
        scopes: scopesInput.value,
      });
      if (!check.valid) {
        formError.textContent = check.errors.join(" ");
        setHidden(formError, false);
        return;
      }
      formError.textContent = "";
      setHidden(formError, true);

      var maybePromise = onCreateKey(check.normalized);
      if (maybePromise && typeof maybePromise.then === "function") {
        maybePromise.then(handleCreateResult, function () {});
      } else {
        handleCreateResult(maybePromise);
      }
    });

    var keyList = createEl(doc, "ul", "sm-key-list");
    keyList.setAttribute("data-testid", "api-key-list");

    keysPanel.appendChild(keysHeader);
    keysPanel.appendChild(createForm);
    keysPanel.appendChild(keyList);
    root.appendChild(keysPanel);

    container.appendChild(root);

    function renderSessions(sessions) {
      currentSessions = Array.isArray(sessions) ? sessions.slice() : [];
      clearElement(sessionList);

      var otherCount = 0;
      if (currentSessions.length === 0) {
        var emptyItem = createEl(doc, "li", "sm-empty muted", "No active sessions.");
        sessionList.appendChild(emptyItem);
      } else {
        for (var i = 0; i < currentSessions.length; i += 1) {
          (function (rawSession) {
            var formatted = formatSessionRow(rawSession);
            if (formatted.canRevoke) otherCount += 1;

            var item = createEl(
              doc,
              "li",
              formatted.isCurrent ? "sm-session-row sm-session-current" : "sm-session-row"
            );
            item.setAttribute("data-current", formatted.isCurrent ? "true" : "false");

            var mainInfo = createEl(doc, "div", "sm-session-info");
            var topLine = createEl(doc, "div", "sm-session-top");
            var idBadge = createEl(doc, "code", "sm-session-id", formatted.maskedId);
            topLine.appendChild(idBadge);

            if (formatted.isCurrent) {
              var currentTag = createEl(doc, "span", "tag sm-current-badge", formatted.statusLabel);
              topLine.appendChild(currentTag);
            }

            var clientLine = createEl(doc, "div", "sm-session-client small", formatted.clientSummary);
            var seenLine = createEl(
              doc,
              "div",
              "sm-session-seen small muted",
              "Last seen: " + formatted.lastSeen
            );

            mainInfo.appendChild(topLine);
            mainInfo.appendChild(clientLine);
            mainInfo.appendChild(seenLine);

            var revokeBtn = createEl(
              doc,
              "button",
              "btn btn-small btn-ghost",
              formatted.isCurrent ? "Current Session" : "Revoke"
            );
            revokeBtn.setAttribute("type", "button");
            revokeBtn.setAttribute("data-action", "revoke-session");

            if (!formatted.canRevoke) {
              revokeBtn.disabled = true;
              revokeBtn.setAttribute("disabled", "disabled");
              revokeBtn.setAttribute("aria-disabled", "true");
            } else {
              revokeBtn.disabled = false;
              revokeBtn.addEventListener("click", function () {
                onRevokeSession(formatted.id, rawSession);
              });
            }

            item.appendChild(mainInfo);
            item.appendChild(revokeBtn);
            sessionList.appendChild(item);
          })(currentSessions[i]);
        }
      }

      revokeOthersBtn.disabled = otherCount === 0;
      if (otherCount === 0) {
        revokeOthersBtn.setAttribute("disabled", "disabled");
        revokeOthersBtn.setAttribute("aria-disabled", "true");
      } else if (typeof revokeOthersBtn.removeAttribute === "function") {
        revokeOthersBtn.removeAttribute("disabled");
        revokeOthersBtn.removeAttribute("aria-disabled");
      }
    }

    function renderApiKeys(keys) {
      currentKeys = Array.isArray(keys) ? keys.slice() : [];
      clearElement(keyList);

      if (currentKeys.length === 0) {
        var emptyItem = createEl(doc, "li", "sm-empty muted", "No API keys configured.");
        keyList.appendChild(emptyItem);
        return;
      }

      for (var i = 0; i < currentKeys.length; i += 1) {
        (function (rawKey) {
          var keyObj = rawKey && typeof rawKey === "object" ? rawKey : {};
          var keyId = toTrimmedString(keyObj.id || keyObj.keyId || keyObj.key_id);
          var keyName = toTrimmedString(keyObj.name) || "Unnamed key";
          var keyRole = toTrimmedString(keyObj.role).toLowerCase() || "viewer";
          var keyScopes = normalizeScopes(keyObj.scopes);
          var isRevoked = Boolean(keyObj.revoked);
          var maskedPrefix = keyObj.prefix
            ? toTrimmedString(keyObj.prefix) + "••••"
            : maskSessionId(keyId);

          var item = createEl(
            doc,
            "li",
            isRevoked ? "sm-key-row sm-key-revoked" : "sm-key-row"
          );

          var info = createEl(doc, "div", "sm-key-info");
          var topLine = createEl(doc, "div", "sm-key-top");
          var nameEl = createEl(doc, "strong", "sm-key-name", keyName);
          var roleBadge = createEl(doc, "span", "role role-" + keyRole, keyRole);
          var idEl = createEl(doc, "code", "sm-key-id small muted", maskedPrefix);

          topLine.appendChild(nameEl);
          topLine.appendChild(roleBadge);
          topLine.appendChild(idEl);

          var scopesText = keyScopes.length ? "Scopes: " + keyScopes.join(", ") : "Scopes: none";
          var scopesEl = createEl(doc, "div", "sm-key-scopes small muted", scopesText);

          info.appendChild(topLine);
          info.appendChild(scopesEl);

          var revokeBtn = createEl(
            doc,
            "button",
            "btn btn-small btn-ghost",
            isRevoked ? "Revoked" : "Revoke"
          );
          revokeBtn.setAttribute("type", "button");
          revokeBtn.setAttribute("data-action", "revoke-key");

          if (isRevoked) {
            revokeBtn.disabled = true;
            revokeBtn.setAttribute("disabled", "disabled");
            revokeBtn.setAttribute("aria-disabled", "true");
          } else {
            revokeBtn.disabled = false;
            revokeBtn.addEventListener("click", function () {
              onRevokeKey(keyId, rawKey);
            });
          }

          item.appendChild(info);
          item.appendChild(revokeBtn);
          keyList.appendChild(item);
        })(currentKeys[i]);
      }
    }

    function render(data) {
      var payload = data && typeof data === "object" ? data : {};
      if (payload.sessions !== undefined) {
        renderSessions(payload.sessions);
      }
      if (payload.apiKeys !== undefined) {
        renderApiKeys(payload.apiKeys);
      }
    }

    function hasActiveSecret() {
      return activeSecret !== null;
    }

    function destroy() {
      dismissCreatedKey();
      currentSessions = [];
      currentKeys = [];
      clearElement(container);
    }

    return {
      renderSessions: renderSessions,
      renderApiKeys: renderApiKeys,
      render: render,
      showCreatedKeyOnce: showCreatedKeyOnce,
      dismissCreatedKey: dismissCreatedKey,
      hasActiveSecret: hasActiveSecret,
      destroy: destroy,
    };
  }

  var api = {
    ALLOWED_ROLES: ALLOWED_ROLES,
    maskSessionId: maskSessionId,
    summarizeUserAgent: summarizeUserAgent,
    formatSessionRow: formatSessionRow,
    validateApiKeyRequest: validateApiKeyRequest,
    createSessionManagerUI: createSessionManagerUI,
  };

  if (typeof window !== "undefined") {
    window.TrafficSessionManagerUI = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
