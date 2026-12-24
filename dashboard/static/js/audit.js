/* Dedicated audit trail page: polls /api/audit and renders the table. */
(function () {
  const T = window.Traffic;
  const auditBody = document.getElementById("audit-body");
  if (!auditBody) return;

  let lastAuditKey = null;

  function rowsKey(items) {
    if (!items || !items.length) return "0";
    return items.length + ":" + items.map(function (item) {
      return item && item.id != null ? item.id : (item && item.ts ? item.ts : "");
    }).join(",");
  }

  async function refreshAudit() {
    try {
      const data = await T.fetchJSON("/api/audit?limit=100");
      const rows = (data.recent || []).slice(0, 100);
      const key = rowsKey(rows);
      if (key === lastAuditKey) return;
      lastAuditKey = key;
      auditBody.innerHTML = rows.length ? rows.map(function (a) {
        return '<tr><td>' + T.esc(T.time(a.ts)) + '</td><td>' + T.esc(a.username || "—") + '</td>' +
          '<td>' + T.esc(a.action) + '</td><td>' + T.esc(a.detail || "") + '</td><td>' + T.esc(a.ip || "") + '</td></tr>';
      }).join("") : '<tr><td colspan="5" class="muted">No audit entries.</td></tr>';
    } catch (err) {
      if (lastAuditKey === null) {
        auditBody.innerHTML = '<tr><td colspan="5" class="muted">Unable to load audit entries.</td></tr>';
      }
    }
  }

  function createPoller(fn, intervalMs) {
    let timerId = null;
    let inFlight = false;
    let rerun = false;

    function clearTimer() {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }

    function schedule() {
      clearTimer();
      if (document.hidden) return;
      timerId = setTimeout(tick, intervalMs);
    }

    async function tick() {
      if (document.hidden) return;
      if (inFlight) {
        rerun = true;
        return;
      }
      clearTimer();
      inFlight = true;
      try {
        await fn();
      } finally {
        inFlight = false;
        if (rerun && !document.hidden) {
          rerun = false;
          tick();
        } else {
          rerun = false;
          schedule();
        }
      }
    }

    return {
      start: function () {
        if (!document.hidden) tick();
      },
      pause: function () {
        rerun = false;
        clearTimer();
      },
      resume: function () {
        if (!document.hidden) tick();
      },
    };
  }

  const auditPoller = createPoller(refreshAudit, 5000);

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      auditPoller.pause();
    } else {
      auditPoller.resume();
    }
  });

  auditPoller.start();
})();
