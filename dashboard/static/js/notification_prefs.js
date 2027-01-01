/* Operator notification preferences & zero-asset Web Audio chime controller. */
(function (root) {
  'use strict';

  var DEFAULT_STORAGE_KEY = 'smart_traffic_notif_prefs';
  var SEVERITIES = Object.freeze(['info', 'warning', 'high', 'critical']);

  var DEFAULT_PREFS = Object.freeze({
    soundEnabled: false,
    volume: 0.5,
    severities: Object.freeze({
      info: false,
      warning: true,
      high: true,
      critical: true,
    }),
    quietHours: Object.freeze({
      enabled: false,
      startHour: 22,
      endHour: 6,
    }),
    desktopNotifications: false,
  });

  var CHIME_PROFILES = Object.freeze({
    info: Object.freeze({ frequency: 440, duration: 0.12, type: 'sine' }),
    warning: Object.freeze({ frequency: 587.33, duration: 0.16, type: 'triangle' }),
    high: Object.freeze({ frequency: 783.99, duration: 0.22, type: 'sawtooth' }),
    critical: Object.freeze({ frequency: 1046.5, duration: 0.3, type: 'square' }),
  });

  function isPlainObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }

  function toFiniteNumber(value) {
    if (typeof value === 'number') {
      return Number.isFinite(value) ? value : null;
    }
    if (typeof value === 'string' && value.trim() !== '') {
      var parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
  }

  function clampVolume(value, fallback) {
    var num = toFiniteNumber(value);
    if (num === null) {
      return fallback;
    }
    if (num < 0) return 0;
    if (num > 1) return 1;
    return num;
  }

  function clampHour(value, fallback) {
    var num = toFiniteNumber(value);
    if (num === null) {
      return fallback;
    }
    var rounded = Math.trunc(num);
    if (rounded < 0) return 0;
    if (rounded > 23) return 23;
    return rounded;
  }

  function normalizeSeverity(severity) {
    if (typeof severity !== 'string') {
      return '';
    }
    var key = severity.trim().toLowerCase();
    return SEVERITIES.indexOf(key) !== -1 ? key : '';
  }

  function cloneDefaultPrefs() {
    return {
      soundEnabled: DEFAULT_PREFS.soundEnabled,
      volume: DEFAULT_PREFS.volume,
      severities: {
        info: DEFAULT_PREFS.severities.info,
        warning: DEFAULT_PREFS.severities.warning,
        high: DEFAULT_PREFS.severities.high,
        critical: DEFAULT_PREFS.severities.critical,
      },
      quietHours: {
        enabled: DEFAULT_PREFS.quietHours.enabled,
        startHour: DEFAULT_PREFS.quietHours.startHour,
        endHour: DEFAULT_PREFS.quietHours.endHour,
      },
      desktopNotifications: DEFAULT_PREFS.desktopNotifications,
    };
  }

  function clonePrefs(prefs) {
    var base = isPlainObject(prefs) ? prefs : DEFAULT_PREFS;
    var sev = isPlainObject(base.severities) ? base.severities : DEFAULT_PREFS.severities;
    var qh = isPlainObject(base.quietHours) ? base.quietHours : DEFAULT_PREFS.quietHours;
    var copy = {
      soundEnabled: Boolean(base.soundEnabled),
      volume: clampVolume(base.volume, DEFAULT_PREFS.volume),
      severities: {
        info: Boolean(sev.info),
        warning: Boolean(sev.warning),
        high: Boolean(sev.high),
        critical: Boolean(sev.critical),
      },
      quietHours: {
        enabled: Boolean(qh.enabled),
        startHour: clampHour(qh.startHour, DEFAULT_PREFS.quietHours.startHour),
        endHour: clampHour(qh.endHour, DEFAULT_PREFS.quietHours.endHour),
      },
      desktopNotifications: Boolean(base.desktopNotifications),
    };
    if (typeof qh.allowCriticalInQuietHours === 'boolean') {
      copy.quietHours.allowCriticalInQuietHours = qh.allowCriticalInQuietHours;
    }
    if (typeof base.allowCriticalInQuietHours === 'boolean') {
      copy.allowCriticalInQuietHours = base.allowCriticalInQuietHours;
    }
    return copy;
  }

  function normalizePrefs(raw, base) {
    var seed = base ? clonePrefs(base) : cloneDefaultPrefs();
    if (!isPlainObject(raw)) {
      return seed;
    }

    var next = clonePrefs(seed);

    if (typeof raw.soundEnabled === 'boolean') {
      next.soundEnabled = raw.soundEnabled;
    }
    if (Object.prototype.hasOwnProperty.call(raw, 'volume')) {
      next.volume = clampVolume(raw.volume, seed.volume);
    }
    if (typeof raw.desktopNotifications === 'boolean') {
      next.desktopNotifications = raw.desktopNotifications;
    }
    if (typeof raw.allowCriticalInQuietHours === 'boolean') {
      next.allowCriticalInQuietHours = raw.allowCriticalInQuietHours;
    }

    if (isPlainObject(raw.severities)) {
      for (var i = 0; i < SEVERITIES.length; i += 1) {
        var key = SEVERITIES[i];
        if (typeof raw.severities[key] === 'boolean') {
          next.severities[key] = raw.severities[key];
        }
      }
    }

    if (isPlainObject(raw.quietHours)) {
      var qh = raw.quietHours;
      if (typeof qh.enabled === 'boolean') {
        next.quietHours.enabled = qh.enabled;
      }
      if (Object.prototype.hasOwnProperty.call(qh, 'startHour')) {
        next.quietHours.startHour = clampHour(qh.startHour, seed.quietHours.startHour);
      }
      if (Object.prototype.hasOwnProperty.call(qh, 'endHour')) {
        next.quietHours.endHour = clampHour(qh.endHour, seed.quietHours.endHour);
      }
      if (typeof qh.allowCriticalInQuietHours === 'boolean') {
        next.quietHours.allowCriticalInQuietHours = qh.allowCriticalInQuietHours;
      }
    }

    return next;
  }

  function isInQuietHours(hourOfDay, startHour, endHour) {
    var hourNum = toFiniteNumber(hourOfDay);
    if (hourNum === null) {
      return false;
    }
    var hour = ((hourNum % 24) + 24) % 24;
    var start = clampHour(startHour, DEFAULT_PREFS.quietHours.startHour);
    var end = clampHour(endHour, DEFAULT_PREFS.quietHours.endHour);

    if (start === end) {
      return false;
    }
    if (start < end) {
      return hour >= start && hour < end;
    }
    return hour >= start || hour < end;
  }

  function shouldNotify(prefs, event) {
    var normalized = normalizePrefs(prefs);
    var payload = isPlainObject(event) ? event : {};
    var severity = normalizeSeverity(payload.severity);

    if (!severity || !normalized.severities[severity]) {
      return false;
    }

    if (!normalized.quietHours.enabled) {
      return true;
    }

    var hourOfDay =
      payload.hourOfDay !== undefined && payload.hourOfDay !== null
        ? payload.hourOfDay
        : new Date().getHours();

    if (!isInQuietHours(hourOfDay, normalized.quietHours.startHour, normalized.quietHours.endHour)) {
      return true;
    }

    var allowCritical = true;
    if (payload.allowCriticalInQuietHours === false) {
      allowCritical = false;
    } else if (normalized.allowCriticalInQuietHours === false) {
      allowCritical = false;
    } else if (normalized.quietHours.allowCriticalInQuietHours === false) {
      allowCritical = false;
    }

    return severity === 'critical' && allowCritical;
  }

  function resolveAudioContext(audioContextFactory) {
    try {
      if (typeof audioContextFactory === 'function') {
        return audioContextFactory();
      }
      if (
        audioContextFactory &&
        typeof audioContextFactory === 'object' &&
        typeof audioContextFactory.createOscillator === 'function'
      ) {
        return audioContextFactory;
      }
      if (typeof window !== 'undefined' && window) {
        var Ctor = window.AudioContext || window.webkitAudioContext;
        if (typeof Ctor === 'function') {
          return new Ctor();
        }
      }
    } catch (_err) {
      return null;
    }
    return null;
  }

  function playAlertChime(severity, prefs, audioContextFactory) {
    var normalized = normalizePrefs(prefs);
    var sev = normalizeSeverity(severity);

    if (!sev || !normalized.soundEnabled || normalized.volume <= 0) {
      return false;
    }
    if (!normalized.severities[sev]) {
      return false;
    }

    var profile = CHIME_PROFILES[sev];
    if (!profile) {
      return false;
    }

    var ctx = resolveAudioContext(audioContextFactory);
    if (
      !ctx ||
      typeof ctx.createOscillator !== 'function' ||
      typeof ctx.createGain !== 'function'
    ) {
      return false;
    }

    try {
      if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
        var resumed = ctx.resume();
        if (resumed && typeof resumed.catch === 'function') {
          resumed.catch(function () {});
        }
      }

      var now = typeof ctx.currentTime === 'number' && Number.isFinite(ctx.currentTime)
        ? ctx.currentTime
        : 0;
      var duration = profile.duration;
      var oscillator = ctx.createOscillator();
      var gainNode = ctx.createGain();

      oscillator.type = profile.type;
      if (oscillator.frequency) {
        if (typeof oscillator.frequency.setValueAtTime === 'function') {
          oscillator.frequency.setValueAtTime(profile.frequency, now);
        } else {
          oscillator.frequency.value = profile.frequency;
        }
      }

      var peakGain = clampVolume(normalized.volume, DEFAULT_PREFS.volume);
      if (gainNode.gain) {
        if (typeof gainNode.gain.setValueAtTime === 'function') {
          gainNode.gain.setValueAtTime(peakGain, now);
          if (typeof gainNode.gain.exponentialRampToValueAtTime === 'function') {
            gainNode.gain.exponentialRampToValueAtTime(0.001, now + duration);
          } else if (typeof gainNode.gain.linearRampToValueAtTime === 'function') {
            gainNode.gain.linearRampToValueAtTime(0, now + duration);
          }
        } else {
          gainNode.gain.value = peakGain;
        }
      }

      oscillator.connect(gainNode);
      gainNode.connect(ctx.destination);
      oscillator.start(now);
      oscillator.stop(now + duration);
      return true;
    } catch (_err) {
      return false;
    }
  }

  function loadFromStorage(storage, storageKey) {
    if (!storage || typeof storage.getItem !== 'function') {
      return cloneDefaultPrefs();
    }
    try {
      var raw = storage.getItem(storageKey);
      if (typeof raw !== 'string' || raw.trim() === '') {
        return cloneDefaultPrefs();
      }
      var parsed = JSON.parse(raw);
      return normalizePrefs(parsed);
    } catch (_err) {
      return cloneDefaultPrefs();
    }
  }

  function saveToStorage(storage, storageKey, state) {
    if (!storage || typeof storage.setItem !== 'function') {
      return false;
    }
    try {
      storage.setItem(storageKey, JSON.stringify(state));
      return true;
    } catch (_err) {
      return false;
    }
  }

  function createNotificationPrefsStore(options) {
    var opts = isPlainObject(options) ? options : {};
    var storage = opts.storage !== undefined ? opts.storage : null;
    var storageKey =
      typeof opts.storageKey === 'string' && opts.storageKey.trim() !== ''
        ? opts.storageKey
        : DEFAULT_STORAGE_KEY;

    var state = loadFromStorage(storage, storageKey);
    var subscribers = [];

    function notifySubscribers() {
      var list = subscribers.slice();
      for (var i = 0; i < list.length; i += 1) {
        try {
          list[i](clonePrefs(state));
        } catch (_err) {
          // Isolate faulty subscribers so remaining listeners still receive updates.
        }
      }
    }

    function get() {
      return clonePrefs(state);
    }

    function update(patch) {
      state = normalizePrefs(patch, state);
      saveToStorage(storage, storageKey, state);
      notifySubscribers();
      return clonePrefs(state);
    }

    function reset() {
      state = cloneDefaultPrefs();
      saveToStorage(storage, storageKey, state);
      notifySubscribers();
      return clonePrefs(state);
    }

    function subscribe(listener) {
      if (typeof listener !== 'function') {
        return function noop() {};
      }
      subscribers.push(listener);
      var active = true;
      return function unsubscribe() {
        if (!active) return;
        active = false;
        var idx = subscribers.indexOf(listener);
        if (idx !== -1) {
          subscribers.splice(idx, 1);
        }
      };
    }

    return {
      get: get,
      set: update,
      update: update,
      reset: reset,
      subscribe: subscribe,
      shouldNotify: function (event) {
        return shouldNotify(state, event);
      },
      playAlertChime: function (severity, audioContextFactory) {
        return playAlertChime(severity, state, audioContextFactory);
      },
    };
  }

  var api = Object.freeze({
    DEFAULT_PREFS: DEFAULT_PREFS,
    DEFAULT_STORAGE_KEY: DEFAULT_STORAGE_KEY,
    SEVERITIES: SEVERITIES,
    CHIME_PROFILES: CHIME_PROFILES,
    cloneDefaultPrefs: cloneDefaultPrefs,
    normalizePrefs: normalizePrefs,
    isInQuietHours: isInQuietHours,
    shouldNotify: shouldNotify,
    createNotificationPrefsStore: createNotificationPrefsStore,
    playAlertChime: playAlertChime,
  });

  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = api;
  }
  if (typeof window !== 'undefined' && window) {
    window.TrafficNotificationPrefs = api;
  } else if (root && typeof root === 'object') {
    root.TrafficNotificationPrefs = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : typeof self !== 'undefined' ? self : this);
