/* Safety-critical live signal override confirmation workflow.
 * Strict CSP compliant (script-src 'self'), zero external dependencies.
 */
(function (root) {
  "use strict";

  var STATES = Object.freeze({
    CLOSED: "closed",
    EDITING: "editing",
    CONFIRMING: "confirming",
    SUBMITTING: "submitting",
  });

  var DEFAULT_MIN_DURATION = 5;
  var DEFAULT_MAX_DURATION = 120;
  var DEFAULT_MIN_REASON_LENGTH = 5;

  function normalizeAllowedLanes(allowedLanes) {
    if (Array.isArray(allowedLanes)) {
      return allowedLanes
        .filter(function (item) {
          return typeof item === "string" && item.trim().length > 0;
        })
        .map(function (item) {
          return item.trim();
        });
    }
    if (allowedLanes && typeof allowedLanes[Symbol.iterator] === "function" && typeof allowedLanes !== "string") {
      return Array.from(allowedLanes)
        .filter(function (item) {
          return typeof item === "string" && item.trim().length > 0;
        })
        .map(function (item) {
          return item.trim();
        });
    }
    return [];
  }

  function resolveBound(value, fallback) {
    return typeof value === "number" && Number.isFinite(value) ? value : fallback;
  }

  /**
   * Pure validator for a live signal override request.
   *
   * @param {object} params
   * @returns {{ valid: boolean, errors: { lane?: string, durationSeconds?: string, reason?: string }, normalized?: { lane: string, durationSeconds: number, reason: string } }}
   */
  function validateOverrideRequest(params) {
    var input = params && typeof params === "object" ? params : {};
    var lanes = normalizeAllowedLanes(input.allowedLanes);
    var minDuration = resolveBound(input.minDuration, DEFAULT_MIN_DURATION);
    var maxDuration = resolveBound(input.maxDuration, DEFAULT_MAX_DURATION);
    var minReasonLength = resolveBound(input.minReasonLength, DEFAULT_MIN_REASON_LENGTH);

    var errors = {};

    var rawLane = typeof input.lane === "string" ? input.lane.trim() : "";
    if (!rawLane) {
      errors.lane = "Select a lane to override.";
    } else if (lanes.indexOf(rawLane) === -1) {
      errors.lane = "Lane is not in the list of allowed lanes.";
    }

    var rawDuration = input.durationSeconds;
    if (
      typeof rawDuration !== "number" ||
      !Number.isFinite(rawDuration) ||
      !Number.isInteger(rawDuration)
    ) {
      errors.durationSeconds =
        "Duration must be a whole number between " + minDuration + " and " + maxDuration + " seconds.";
    } else if (rawDuration < minDuration || rawDuration > maxDuration) {
      errors.durationSeconds =
        "Duration must be between " + minDuration + " and " + maxDuration + " seconds.";
    }

    var rawReason = typeof input.reason === "string" ? input.reason.trim() : "";
    if (rawReason.length < minReasonLength) {
      errors.reason =
        "Audit reason must be at least " + minReasonLength + " characters.";
    }

    if (Object.keys(errors).length > 0) {
      return {
        valid: false,
        errors: errors,
      };
    }

    return {
      valid: true,
      errors: {},
      normalized: {
        lane: rawLane,
        durationSeconds: rawDuration,
        reason: rawReason,
      },
    };
  }

  function cloneErrors(errors) {
    var out = {};
    var keys = Object.keys(errors || {});
    for (var i = 0; i < keys.length; i += 1) {
      out[keys[i]] = errors[keys[i]];
    }
    return out;
  }

  function cloneNormalized(normalized) {
    if (!normalized) return null;
    return {
      lane: normalized.lane,
      durationSeconds: normalized.durationSeconds,
      reason: normalized.reason,
    };
  }

  function emptyDraft(defaultDuration) {
    return {
      lane: "",
      durationSeconds: defaultDuration,
      reason: "",
    };
  }

  /**
   * Stateful controller enforcing a two-step confirmation workflow for live signal overrides.
   *
   * State transitions:
   *   closed -> editing -> confirming -> submitting -> closed
   *
   * @param {object} options
   */
  function createOverrideConfirmController(options) {
    var opts = options && typeof options === "object" ? options : {};
    var allowedLanes = normalizeAllowedLanes(opts.allowedLanes);
    var minDuration = resolveBound(opts.minDuration, DEFAULT_MIN_DURATION);
    var maxDuration = resolveBound(opts.maxDuration, DEFAULT_MAX_DURATION);
    var minReasonLength = resolveBound(opts.minReasonLength, DEFAULT_MIN_REASON_LENGTH);
    var defaultDuration =
      typeof opts.defaultDuration === "number" &&
      Number.isInteger(opts.defaultDuration) &&
      opts.defaultDuration >= minDuration &&
      opts.defaultDuration <= maxDuration
        ? opts.defaultDuration
        : Math.min(Math.max(30, minDuration), maxDuration);

    var onConfirm = typeof opts.onConfirm === "function" ? opts.onConfirm : null;
    var onCancel = typeof opts.onCancel === "function" ? opts.onCancel : null;
    var onSubmit = typeof opts.onSubmit === "function" ? opts.onSubmit : null;

    var status = STATES.CLOSED;
    var draft = emptyDraft(defaultDuration);
    var errors = {};
    var normalized = null;
    var submitError = null;
    var listeners = [];

    function getState() {
      return {
        status: status,
        draft: {
          lane: draft.lane,
          durationSeconds: draft.durationSeconds,
          reason: draft.reason,
        },
        errors: cloneErrors(errors),
        normalized: cloneNormalized(normalized),
        submitError: submitError,
        isSubmitting: status === STATES.SUBMITTING,
        allowedLanes: allowedLanes.slice(),
        constraints: {
          minDuration: minDuration,
          maxDuration: maxDuration,
          minReasonLength: minReasonLength,
        },
      };
    }

    function notify() {
      var snapshot = getState();
      var currentListeners = listeners.slice();
      for (var i = 0; i < currentListeners.length; i += 1) {
        currentListeners[i](snapshot);
      }
    }

    function subscribe(listener) {
      if (typeof listener !== "function") {
        throw new TypeError("listener must be a function");
      }
      listeners.push(listener);
      return function unsubscribe() {
        var idx = listeners.indexOf(listener);
        if (idx !== -1) {
          listeners.splice(idx, 1);
        }
      };
    }

    function resetState() {
      status = STATES.CLOSED;
      draft = emptyDraft(defaultDuration);
      errors = {};
      normalized = null;
      submitError = null;
    }

    function open(initialDraft) {
      if (status === STATES.SUBMITTING) {
        return getState();
      }
      var init = initialDraft && typeof initialDraft === "object" ? initialDraft : {};
      status = STATES.EDITING;
      draft = {
        lane: typeof init.lane === "string" ? init.lane : "",
        durationSeconds:
          init.durationSeconds !== undefined ? init.durationSeconds : defaultDuration,
        reason: typeof init.reason === "string" ? init.reason : "",
      };
      errors = {};
      normalized = null;
      submitError = null;
      notify();
      return getState();
    }

    function update(patch) {
      if (status === STATES.CLOSED || status === STATES.SUBMITTING) {
        return getState();
      }
      if (!patch || typeof patch !== "object") {
        return getState();
      }
      if (Object.prototype.hasOwnProperty.call(patch, "lane")) {
        draft.lane = patch.lane;
      }
      if (Object.prototype.hasOwnProperty.call(patch, "durationSeconds")) {
        draft.durationSeconds = patch.durationSeconds;
      }
      if (Object.prototype.hasOwnProperty.call(patch, "reason")) {
        draft.reason = patch.reason;
      }
      if (status === STATES.CONFIRMING) {
        status = STATES.EDITING;
      }
      normalized = null;
      submitError = null;
      notify();
      return getState();
    }

    function requestConfirm() {
      if (status !== STATES.EDITING) {
        return {
          ok: false,
          errors: cloneErrors(errors),
          state: getState(),
        };
      }
      var validation = validateOverrideRequest({
        lane: draft.lane,
        durationSeconds: draft.durationSeconds,
        reason: draft.reason,
        allowedLanes: allowedLanes,
        minDuration: minDuration,
        maxDuration: maxDuration,
        minReasonLength: minReasonLength,
      });

      if (!validation.valid) {
        errors = cloneErrors(validation.errors);
        normalized = null;
        submitError = null;
        notify();
        return {
          ok: false,
          errors: cloneErrors(errors),
          state: getState(),
        };
      }

      errors = {};
      normalized = cloneNormalized(validation.normalized);
      submitError = null;
      status = STATES.CONFIRMING;
      if (onConfirm) {
        onConfirm(cloneNormalized(normalized));
      }
      notify();
      return {
        ok: true,
        normalized: cloneNormalized(normalized),
        state: getState(),
      };
    }

    function backToEdit() {
      if (status !== STATES.CONFIRMING) {
        return getState();
      }
      status = STATES.EDITING;
      submitError = null;
      notify();
      return getState();
    }

    function confirmSubmit() {
      if (status === STATES.SUBMITTING) {
        return Promise.resolve({
          ok: false,
          duplicate: true,
          state: getState(),
        });
      }
      if (status !== STATES.CONFIRMING || !normalized) {
        return Promise.resolve({
          ok: false,
          error: "Explicit confirmation is required before submitting an override.",
          state: getState(),
        });
      }

      var recheck = validateOverrideRequest({
        lane: normalized.lane,
        durationSeconds: normalized.durationSeconds,
        reason: normalized.reason,
        allowedLanes: allowedLanes,
        minDuration: minDuration,
        maxDuration: maxDuration,
        minReasonLength: minReasonLength,
      });
      if (!recheck.valid) {
        status = STATES.EDITING;
        errors = cloneErrors(recheck.errors);
        normalized = null;
        submitError = null;
        notify();
        return Promise.resolve({
          ok: false,
          errors: cloneErrors(errors),
          state: getState(),
        });
      }

      var payload = cloneNormalized(recheck.normalized);
      normalized = cloneNormalized(payload);
      status = STATES.SUBMITTING;
      submitError = null;
      notify();

      return Promise.resolve()
        .then(function () {
          return onSubmit ? onSubmit(cloneNormalized(payload)) : undefined;
        })
        .then(function (result) {
          resetState();
          notify();
          return {
            ok: true,
            result: result,
            state: getState(),
          };
        })
        .catch(function (err) {
          var message =
            err && typeof err === "object" && err.message
              ? String(err.message)
              : String(err || "Override submission failed.");
          status = STATES.CONFIRMING;
          submitError = message;
          notify();
          return {
            ok: false,
            error: message,
            state: getState(),
          };
        });
    }

    function cancel() {
      if (status === STATES.SUBMITTING) {
        return {
          ok: false,
          state: getState(),
        };
      }
      var wasOpen = status !== STATES.CLOSED;
      resetState();
      notify();
      if (wasOpen && onCancel) {
        onCancel();
      }
      return {
        ok: true,
        state: getState(),
      };
    }

    return {
      getState: getState,
      subscribe: subscribe,
      open: open,
      update: update,
      requestConfirm: requestConfirm,
      backToEdit: backToEdit,
      confirmSubmit: confirmSubmit,
      cancel: cancel,
    };
  }

  /**
   * Optional safe DOM binder using only createElement + textContent + ARIA attributes.
   *
   * @param {Element} container
   * @param {object} controller
   */
  function mountOverrideConfirm(container, controller) {
    var doc =
      (container && container.ownerDocument) ||
      (typeof document !== "undefined" ? document : null);
    if (!container || !doc || !controller) {
      throw new TypeError("mountOverrideConfirm requires a valid container, document, and controller.");
    }

    var idPrefix = "override-confirm";
    var titleId = idPrefix + "-title";
    var descId = idPrefix + "-desc";
    var laneId = idPrefix + "-lane";
    var durationId = idPrefix + "-duration";
    var reasonId = idPrefix + "-reason";

    var dialog = doc.createElement("div");
    dialog.className = "override-confirm-dialog";
    dialog.setAttribute("role", "alertdialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", titleId);
    dialog.setAttribute("aria-describedby", descId);

    var title = doc.createElement("h2");
    title.id = titleId;
    title.className = "override-confirm-title";
    title.textContent = "Live Signal Override";
    dialog.appendChild(title);

    var desc = doc.createElement("p");
    desc.id = descId;
    desc.className = "override-confirm-description";
    desc.textContent =
      "Specify lane, duration, and an operator audit reason. Confirmation is required before forcing a green signal.";
    dialog.appendChild(desc);

    var serverErrorEl = doc.createElement("div");
    serverErrorEl.className = "override-confirm-server-error";
    serverErrorEl.setAttribute("role", "alert");
    serverErrorEl.setAttribute("hidden", "");
    dialog.appendChild(serverErrorEl);

    var editSection = doc.createElement("div");
    editSection.className = "override-confirm-edit";

    // Lane field
    var laneGroup = doc.createElement("div");
    laneGroup.className = "override-confirm-field";
    var laneLabel = doc.createElement("label");
    laneLabel.setAttribute("for", laneId);
    laneLabel.textContent = "Target Lane";
    var laneSelect = doc.createElement("select");
    laneSelect.id = laneId;
    laneSelect.name = "lane";
    var placeholderOpt = doc.createElement("option");
    placeholderOpt.value = "";
    placeholderOpt.textContent = "Select a lane";
    laneSelect.appendChild(placeholderOpt);
    var initialState = controller.getState();
    for (var i = 0; i < initialState.allowedLanes.length; i += 1) {
      var laneName = initialState.allowedLanes[i];
      var opt = doc.createElement("option");
      opt.value = laneName;
      opt.textContent = laneName;
      laneSelect.appendChild(opt);
    }
    var laneErrorEl = doc.createElement("div");
    laneErrorEl.className = "override-confirm-error";
    laneErrorEl.setAttribute("role", "alert");
    laneGroup.appendChild(laneLabel);
    laneGroup.appendChild(laneSelect);
    laneGroup.appendChild(laneErrorEl);
    editSection.appendChild(laneGroup);

    // Duration field
    var durationGroup = doc.createElement("div");
    durationGroup.className = "override-confirm-field";
    var durationLabel = doc.createElement("label");
    durationLabel.setAttribute("for", durationId);
    durationLabel.textContent = "Duration (seconds)";
    var durationInput = doc.createElement("input");
    durationInput.id = durationId;
    durationInput.name = "durationSeconds";
    durationInput.setAttribute("type", "number");
    durationInput.setAttribute("step", "1");
    durationInput.setAttribute("min", String(initialState.constraints.minDuration));
    durationInput.setAttribute("max", String(initialState.constraints.maxDuration));
    var durationErrorEl = doc.createElement("div");
    durationErrorEl.className = "override-confirm-error";
    durationErrorEl.setAttribute("role", "alert");
    durationGroup.appendChild(durationLabel);
    durationGroup.appendChild(durationInput);
    durationGroup.appendChild(durationErrorEl);
    editSection.appendChild(durationGroup);

    // Reason field
    var reasonGroup = doc.createElement("div");
    reasonGroup.className = "override-confirm-field";
    var reasonLabel = doc.createElement("label");
    reasonLabel.setAttribute("for", reasonId);
    reasonLabel.textContent = "Operator Audit Reason";
    var reasonInput = doc.createElement("textarea");
    reasonInput.id = reasonId;
    reasonInput.name = "reason";
    reasonInput.setAttribute("rows", "3");
    var reasonErrorEl = doc.createElement("div");
    reasonErrorEl.className = "override-confirm-error";
    reasonErrorEl.setAttribute("role", "alert");
    reasonGroup.appendChild(reasonLabel);
    reasonGroup.appendChild(reasonInput);
    reasonGroup.appendChild(reasonErrorEl);
    editSection.appendChild(reasonGroup);

    dialog.appendChild(editSection);

    // Confirmation summary panel
    var confirmSection = doc.createElement("div");
    confirmSection.className = "override-confirm-summary";
    confirmSection.setAttribute("hidden", "");
    var confirmSummaryText = doc.createElement("p");
    confirmSummaryText.className = "override-confirm-summary-text";
    confirmSection.appendChild(confirmSummaryText);
    dialog.appendChild(confirmSection);

    // Action buttons
    var actions = doc.createElement("div");
    actions.className = "override-confirm-actions";

    var reviewBtn = doc.createElement("button");
    reviewBtn.setAttribute("type", "button");
    reviewBtn.className = "override-confirm-review";
    reviewBtn.textContent = "Review Override";

    var backBtn = doc.createElement("button");
    backBtn.setAttribute("type", "button");
    backBtn.className = "override-confirm-back";
    backBtn.textContent = "Back";

    var submitBtn = doc.createElement("button");
    submitBtn.setAttribute("type", "button");
    submitBtn.className = "override-confirm-submit";
    submitBtn.textContent = "Confirm & Apply Override";

    var cancelBtn = doc.createElement("button");
    cancelBtn.setAttribute("type", "button");
    cancelBtn.className = "override-confirm-cancel";
    cancelBtn.textContent = "Cancel";

    actions.appendChild(reviewBtn);
    actions.appendChild(backBtn);
    actions.appendChild(submitBtn);
    actions.appendChild(cancelBtn);
    dialog.appendChild(actions);

    function setHidden(el, hidden) {
      el.hidden = Boolean(hidden);
      if (hidden) {
        el.setAttribute("hidden", "");
      } else {
        el.removeAttribute("hidden");
      }
    }

    function setDisabled(el, disabled) {
      el.disabled = Boolean(disabled);
      if (disabled) {
        el.setAttribute("disabled", "");
      } else {
        el.removeAttribute("disabled");
      }
    }

    function render(state) {
      var s = state || controller.getState();
      var isClosed = s.status === STATES.CLOSED;
      var isEditing = s.status === STATES.EDITING;
      var isConfirming = s.status === STATES.CONFIRMING;
      var isSubmitting = s.status === STATES.SUBMITTING;

      dialog.setAttribute("data-state", s.status);
      setHidden(dialog, isClosed);

      if (s.submitError) {
        serverErrorEl.textContent = s.submitError;
        setHidden(serverErrorEl, false);
      } else {
        serverErrorEl.textContent = "";
        setHidden(serverErrorEl, true);
      }

      laneSelect.value = s.draft.lane != null ? String(s.draft.lane) : "";
      durationInput.value =
        s.draft.durationSeconds !== null && s.draft.durationSeconds !== undefined && !Number.isNaN(s.draft.durationSeconds)
          ? String(s.draft.durationSeconds)
          : "";
      reasonInput.value = s.draft.reason != null ? String(s.draft.reason) : "";

      laneErrorEl.textContent = s.errors.lane || "";
      durationErrorEl.textContent = s.errors.durationSeconds || "";
      reasonErrorEl.textContent = s.errors.reason || "";

      setHidden(editSection, !isEditing);
      setHidden(confirmSection, !(isConfirming || isSubmitting));

      if ((isConfirming || isSubmitting) && s.normalized) {
        confirmSummaryText.textContent =
          "Force green on lane " +
          s.normalized.lane +
          " for " +
          s.normalized.durationSeconds +
          "s. Reason: " +
          s.normalized.reason;
      } else {
        confirmSummaryText.textContent = "";
      }

      setHidden(reviewBtn, !isEditing);
      setHidden(backBtn, !(isConfirming || isSubmitting));
      setHidden(submitBtn, !(isConfirming || isSubmitting));

      setDisabled(reviewBtn, isSubmitting);
      setDisabled(backBtn, isSubmitting);
      setDisabled(submitBtn, isSubmitting);
      setDisabled(cancelBtn, isSubmitting);
      submitBtn.textContent = isSubmitting ? "Submitting..." : "Confirm & Apply Override";
    }

    function onLaneChange() {
      controller.update({ lane: laneSelect.value });
    }

    function onDurationInput() {
      var trimmed = String(durationInput.value || "").trim();
      var parsed = trimmed === "" ? NaN : Number(trimmed);
      controller.update({ durationSeconds: parsed });
    }

    function onReasonInput() {
      controller.update({ reason: reasonInput.value });
    }

    function onReviewClick() {
      controller.requestConfirm();
    }

    function onBackClick() {
      controller.backToEdit();
    }

    function onSubmitClick() {
      controller.confirmSubmit();
    }

    function onCancelClick() {
      controller.cancel();
    }

    function onKeyDown(evt) {
      if (evt && evt.key === "Escape") {
        controller.cancel();
      }
    }

    laneSelect.addEventListener("change", onLaneChange);
    durationInput.addEventListener("input", onDurationInput);
    reasonInput.addEventListener("input", onReasonInput);
    reviewBtn.addEventListener("click", onReviewClick);
    backBtn.addEventListener("click", onBackClick);
    submitBtn.addEventListener("click", onSubmitClick);
    cancelBtn.addEventListener("click", onCancelClick);
    dialog.addEventListener("keydown", onKeyDown);

    container.appendChild(dialog);
    var unsubscribe = controller.subscribe(render);
    render(controller.getState());

    function unmount() {
      unsubscribe();
      if (typeof laneSelect.removeEventListener === "function") {
        laneSelect.removeEventListener("change", onLaneChange);
        durationInput.removeEventListener("input", onDurationInput);
        reasonInput.removeEventListener("input", onReasonInput);
        reviewBtn.removeEventListener("click", onReviewClick);
        backBtn.removeEventListener("click", onBackClick);
        submitBtn.removeEventListener("click", onSubmitClick);
        cancelBtn.removeEventListener("click", onCancelClick);
        dialog.removeEventListener("keydown", onKeyDown);
      }
      if (typeof container.removeChild === "function") {
        container.removeChild(dialog);
      }
    }

    return {
      element: dialog,
      render: render,
      unmount: unmount,
    };
  }

  var api = {
    STATES: STATES,
    validateOverrideRequest: validateOverrideRequest,
    createOverrideConfirmController: createOverrideConfirmController,
    mountOverrideConfirm: mountOverrideConfirm,
  };

  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.TrafficOverrideConfirm = api;
  }
})(
  typeof window !== "undefined"
    ? window
    : typeof globalThis !== "undefined"
      ? globalThis
      : this
);
