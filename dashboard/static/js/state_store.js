/* Command-center reactive state store (zero dependencies, strict CSP). */
(function (root) {
  'use strict';

  var MAX_ALERTS = 50;

  var ACTIONS = Object.freeze({
    TELEMETRY_UPDATE: 'TELEMETRY_UPDATE',
    CONNECTION_STATUS: 'CONNECTION_STATUS',
    ADD_ALERT: 'ADD_ALERT',
    DISMISS_ALERT: 'DISMISS_ALERT',
    SET_INTERSECTION: 'SET_INTERSECTION',
    RESET: 'RESET',
  });

  function isPlainObject(value) {
    if (value === null || typeof value !== 'object') {
      return false;
    }
    if (Array.isArray(value) || value instanceof Date) {
      return false;
    }
    var proto = Object.getPrototypeOf(value);
    return proto === Object.prototype || proto === null;
  }

  function isSafeKey(key) {
    return key !== '__proto__' && key !== 'constructor' && key !== 'prototype';
  }

  function deepClone(value) {
    if (value === null || typeof value !== 'object') {
      return value;
    }
    if (value instanceof Date) {
      return new Date(value.getTime());
    }
    if (Array.isArray(value)) {
      var arrCopy = new Array(value.length);
      for (var i = 0; i < value.length; i += 1) {
        arrCopy[i] = deepClone(value[i]);
      }
      return arrCopy;
    }
    var objCopy = {};
    var keys = Object.keys(value);
    for (var j = 0; j < keys.length; j += 1) {
      var key = keys[j];
      if (isSafeKey(key)) {
        objCopy[key] = deepClone(value[key]);
      }
    }
    return objCopy;
  }

  function deepFreeze(value) {
    if (value === null || typeof value !== 'object') {
      return value;
    }
    if (Array.isArray(value)) {
      for (var i = 0; i < value.length; i += 1) {
        deepFreeze(value[i]);
      }
      return Object.freeze(value);
    }
    var keys = Object.keys(value);
    for (var j = 0; j < keys.length; j += 1) {
      deepFreeze(value[keys[j]]);
    }
    return Object.freeze(value);
  }

  function deepEqual(a, b) {
    if (a === b) {
      return true;
    }
    if (typeof a === 'number' && typeof b === 'number' && isNaN(a) && isNaN(b)) {
      return true;
    }
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
      return false;
    }
    if (a instanceof Date || b instanceof Date) {
      if (!(a instanceof Date) || !(b instanceof Date)) {
        return false;
      }
      var ta = a.getTime();
      var tb = b.getTime();
      return ta === tb || (isNaN(ta) && isNaN(tb));
    }
    var aIsArray = Array.isArray(a);
    var bIsArray = Array.isArray(b);
    if (aIsArray !== bIsArray) {
      return false;
    }
    if (aIsArray) {
      if (a.length !== b.length) {
        return false;
      }
      for (var i = 0; i < a.length; i += 1) {
        if (!deepEqual(a[i], b[i])) {
          return false;
        }
      }
      return true;
    }
    var keysA = Object.keys(a);
    var keysB = Object.keys(b);
    if (keysA.length !== keysB.length) {
      return false;
    }
    for (var j = 0; j < keysA.length; j += 1) {
      var key = keysA[j];
      if (!Object.prototype.hasOwnProperty.call(b, key)) {
        return false;
      }
      if (!deepEqual(a[key], b[key])) {
        return false;
      }
    }
    return true;
  }

  function createDefaultState() {
    return {
      connection: 'connecting',
      intersectionId: 'default',
      lanes: {},
      signal: {
        activeLane: null,
        phase: 'RED',
        remainingSeconds: 0,
        emergency: false,
      },
      alerts: [],
      fps: 0,
      lastUpdated: null,
    };
  }

  function boundAlerts(alerts) {
    if (!Array.isArray(alerts)) {
      return [];
    }
    var slice = alerts.length > MAX_ALERTS
      ? alerts.slice(alerts.length - MAX_ALERTS)
      : alerts;
    return deepClone(slice);
  }

  function mergeWithDefaults(initialState) {
    var base = createDefaultState();
    if (!isPlainObject(initialState)) {
      return base;
    }
    var keys = Object.keys(initialState);
    for (var i = 0; i < keys.length; i += 1) {
      var key = keys[i];
      if (!isSafeKey(key)) {
        continue;
      }
      var val = initialState[key];
      if (key === 'signal' && isPlainObject(val)) {
        base.signal = Object.assign({}, base.signal, deepClone(val));
      } else if (key === 'alerts' && Array.isArray(val)) {
        base.alerts = boundAlerts(val);
      } else if (key === 'lanes' && isPlainObject(val)) {
        base.lanes = deepClone(val);
      } else if (val !== undefined) {
        base[key] = deepClone(val);
      }
    }
    return base;
  }

  function createStateStore(initialState) {
    var baselineState = mergeWithDefaults(initialState);
    var state = deepClone(baselineState);
    var listeners = [];
    var alertCounter = 0;

    function getState() {
      return deepClone(state);
    }

    function notify(nextSnapshot, prevSnapshot) {
      var activeListeners = listeners.slice();
      for (var i = 0; i < activeListeners.length; i += 1) {
        try {
          activeListeners[i](deepClone(nextSnapshot), deepClone(prevSnapshot));
        } catch (_err) {
          // Isolate subscriber errors so remaining listeners still run.
        }
      }
    }

    function applyPatch(patch) {
      if (!isPlainObject(patch)) {
        return getState();
      }
      var nextState = deepClone(state);
      var keys = Object.keys(patch);
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        if (!isSafeKey(key)) {
          continue;
        }
        var val = patch[key];
        if (val === undefined) {
          continue;
        }
        if (key === 'signal' && isPlainObject(val)) {
          nextState.signal = Object.assign({}, nextState.signal, deepClone(val));
        } else if (key === 'alerts' && Array.isArray(val)) {
          nextState.alerts = boundAlerts(val);
        } else {
          nextState[key] = deepClone(val);
        }
      }

      if (deepEqual(state, nextState)) {
        return getState();
      }

      var prevState = state;
      state = nextState;
      notify(state, prevState);
      return getState();
    }

    function setState(partialOrUpdater) {
      var patch;
      if (typeof partialOrUpdater === 'function') {
        patch = partialOrUpdater(getState());
      } else {
        patch = partialOrUpdater;
      }
      return applyPatch(patch);
    }

    function subscribe(listener) {
      if (typeof listener !== 'function') {
        throw new TypeError('subscribe listener must be a function');
      }
      listeners.push(listener);
      var unsubscribed = false;

      return function unsubscribe() {
        if (unsubscribed) {
          return;
        }
        unsubscribed = true;
        var idx = listeners.indexOf(listener);
        if (idx !== -1) {
          listeners.splice(idx, 1);
        }
      };
    }

    function select(selectorFn, listener) {
      if (typeof selectorFn !== 'function') {
        throw new TypeError('select selectorFn must be a function');
      }
      if (typeof listener !== 'function') {
        throw new TypeError('select listener must be a function');
      }

      var hasPrevious = false;
      var previousSlice;
      try {
        previousSlice = deepClone(selectorFn(getState()));
        hasPrevious = true;
      } catch (_err) {
        hasPrevious = false;
      }

      return subscribe(function (nextState) {
        var nextSlice;
        try {
          nextSlice = selectorFn(nextState);
        } catch (_err) {
          return;
        }
        if (hasPrevious && deepEqual(previousSlice, nextSlice)) {
          return;
        }
        var oldSlice = hasPrevious ? deepClone(previousSlice) : undefined;
        previousSlice = deepClone(nextSlice);
        hasPrevious = true;
        try {
          listener(deepClone(nextSlice), oldSlice);
        } catch (_err) {
          // Isolate selector listener errors.
        }
      });
    }

    function normalizeAlert(payload) {
      alertCounter += 1;
      if (typeof payload === 'string') {
        return {
          id: 'alert-' + alertCounter,
          message: payload,
          level: 'info',
          timestamp: new Date().toISOString(),
        };
      }
      var alertObj = isPlainObject(payload) ? deepClone(payload) : {};
      if (alertObj.id === undefined || alertObj.id === null || alertObj.id === '') {
        alertObj.id = 'alert-' + alertCounter;
      }
      if (alertObj.level === undefined) {
        alertObj.level = 'info';
      }
      if (alertObj.timestamp === undefined) {
        alertObj.timestamp = new Date().toISOString();
      }
      return alertObj;
    }

    function dispatch(action) {
      if (!isPlainObject(action) || typeof action.type !== 'string') {
        return getState();
      }

      var payload = action.payload;

      switch (action.type) {
        case ACTIONS.TELEMETRY_UPDATE: {
          if (!isPlainObject(payload)) {
            return getState();
          }
          var update = {};
          if (isPlainObject(payload.lanes)) {
            update.lanes = deepClone(payload.lanes);
          }
          if (isPlainObject(payload.signal)) {
            update.signal = deepClone(payload.signal);
          }
          if (typeof payload.fps === 'number' && isFinite(payload.fps)) {
            update.fps = payload.fps;
          }
          if (typeof payload.connection === 'string') {
            update.connection = payload.connection;
          }
          if (typeof payload.intersectionId === 'string') {
            update.intersectionId = payload.intersectionId;
          }
          if (Array.isArray(payload.alerts)) {
            update.alerts = boundAlerts(payload.alerts);
          }
          if (payload.lastUpdated !== undefined) {
            update.lastUpdated = payload.lastUpdated;
          } else if (payload.timestamp !== undefined) {
            update.lastUpdated = payload.timestamp;
          } else if (Object.keys(update).length > 0) {
            update.lastUpdated = new Date().toISOString();
          }
          return applyPatch(update);
        }

        case ACTIONS.CONNECTION_STATUS: {
          var status = typeof payload === 'string'
            ? payload
            : (isPlainObject(payload) && typeof payload.status === 'string'
              ? payload.status
              : (typeof action.status === 'string' ? action.status : null));
          if (status === null) {
            return getState();
          }
          return applyPatch({ connection: status });
        }

        case ACTIONS.ADD_ALERT: {
          if (payload === undefined || payload === null) {
            return getState();
          }
          var nextAlerts = state.alerts.slice();
          nextAlerts.push(normalizeAlert(payload));
          return applyPatch({ alerts: boundAlerts(nextAlerts) });
        }

        case ACTIONS.DISMISS_ALERT: {
          var targetId = isPlainObject(payload)
            ? payload.id
            : (payload !== undefined ? payload : action.id);
          if (targetId === undefined || targetId === null) {
            return getState();
          }
          var filtered = [];
          for (var i = 0; i < state.alerts.length; i += 1) {
            if (state.alerts[i].id !== targetId) {
              filtered.push(state.alerts[i]);
            }
          }
          if (filtered.length === state.alerts.length) {
            return getState();
          }
          return applyPatch({ alerts: filtered });
        }

        case ACTIONS.SET_INTERSECTION: {
          var intersectionId = typeof payload === 'string'
            ? payload
            : (isPlainObject(payload) && typeof payload.intersectionId === 'string'
              ? payload.intersectionId
              : (isPlainObject(payload) && typeof payload.id === 'string'
                ? payload.id
                : (typeof action.intersectionId === 'string' ? action.intersectionId : null)));
          if (intersectionId === null || intersectionId === '') {
            return getState();
          }
          return applyPatch({ intersectionId: intersectionId });
        }

        case ACTIONS.RESET: {
          var resetTarget = isPlainObject(payload)
            ? mergeWithDefaults(payload)
            : deepClone(baselineState);
          if (deepEqual(state, resetTarget)) {
            return getState();
          }
          var prevState = state;
          state = resetTarget;
          notify(state, prevState);
          return getState();
        }

        default:
          return getState();
      }
    }

    return {
      getState: getState,
      setState: setState,
      subscribe: subscribe,
      select: select,
      dispatch: dispatch,
    };
  }

  var api = Object.freeze({
    createStateStore: createStateStore,
    ACTIONS: ACTIONS,
    MAX_ALERTS: MAX_ALERTS,
    DEFAULT_STATE: deepFreeze(createDefaultState()),
  });

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (typeof window !== 'undefined' && window) {
    window.TrafficStateStore = api;
  } else if (root && typeof root === 'object') {
    root.TrafficStateStore = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof self !== 'undefined' ? self : this));
