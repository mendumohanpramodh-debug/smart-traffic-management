/* Video upload, persistent job tracking, cancellation, inline playback, and history. */
(function () {
  const T = window.Traffic;
  const form = document.getElementById("upload-form");
  if (!form) return;

  const input = document.getElementById("video-input");
  const dropzone = document.getElementById("dropzone");
  const dropzoneBar = dropzone ? dropzone.closest(".dropzone-bar") : null;
  const fileName = document.getElementById("file-name");
  const button = document.getElementById("upload-button");
  const activeJobBar = document.getElementById("active-job-bar");
  const statusDot = document.getElementById("job-status-dot");
  const status = document.getElementById("upload-status");
  const progressPct = document.getElementById("progress-pct");
  const cancelBtn = document.getElementById("cancel-job-btn");
  const progressWrap = document.getElementById("progress-wrap");
  const progressBar = document.getElementById("progress-bar");
  const errorBox = document.getElementById("upload-error");

  const analysisEmpty = document.getElementById("analysis-empty");
  const resultPanel = document.getElementById("result-panel");
  const resHeading = document.getElementById("res-heading");
  const resClipName = document.getElementById("res-clip-name");
  const resFrames = document.getElementById("res-frames");
  const resProcessed = document.getElementById("res-processed");
  const resDetections = document.getElementById("res-detections");
  const resViolations = document.getElementById("res-violations");
  const peakBars = document.getElementById("peak-lane-bars");
  const resultCsvLink = document.getElementById("result-csv-link");
  const resultLink = document.getElementById("result-link");
  const resultUnavailable = document.getElementById("result-unavailable");

  const resultVideo = document.getElementById("result-video");
  const videoPlaceholder = document.getElementById("video-placeholder");
  const reviewBadge = document.getElementById("review-badge");
  const reviewMeta = document.getElementById("review-meta");
  const codecWarning = document.getElementById("codec-warning");

  const uploadsCount = document.getElementById("uploads-count");
  const uploadsTbody = document.getElementById("uploads-tbody") || document.getElementById("recent-jobs-body");

  const MAX_POLL_RETRIES = 5;
  const BASE_POLL_MS = 1000;
  const MAX_POLL_MS = 16000;

  let activeJobId = null;
  let pollTimer = null;
  let pollFailureCount = 0;
  let selectedUploadId = null;
  let cachedJobs = [];
  let cachedUploads = [];

  function fmtNum(val) {
    const n = Number(val || 0);
    return Number.isFinite(n) ? n.toLocaleString() : "0";
  }

  function fmtDateTime(val) {
    if (!val) return "—";
    const d = typeof val === "number" ? new Date(val * 1000) : new Date(val);
    if (isNaN(d.getTime())) return String(val);
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    const timePart = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (sameDay) return "Today, " + timePart;
    return d.toLocaleDateString([], { month: "short", day: "numeric" }) + ", " + timePart;
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
    T.announce(message, "assertive", { force: true });
  }

  function clearError() {
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
  }

  function setFile(file) {
    if (!file) return;
    fileName.textContent = "Selected: " + file.name + " · " + (file.size / (1024 * 1024)).toFixed(1) + " MB";
  }

  function setProgressUI(label, pct, showCancel, dotState, indeterminate) {
    if (activeJobBar) activeJobBar.classList.remove("hidden");
    progressWrap.classList.remove("hidden");
    status.textContent = label;
    if (indeterminate) {
      progressWrap.classList.add("progress-indeterminate");
      progressBar.style.width = "";
      progressWrap.removeAttribute("aria-valuenow");
      progressWrap.setAttribute("aria-valuetext", label);
      if (progressPct) progressPct.textContent = "";
    } else {
      progressWrap.classList.remove("progress-indeterminate");
      const clamped = Math.max(0, Math.min(100, Math.round(Number(pct) || 0)));
      if (progressPct) progressPct.textContent = clamped + "%";
      T.setMeterValue(progressWrap, progressBar, clamped, 100, clamped + "%");
    }
    if (cancelBtn) {
      cancelBtn.classList.toggle("hidden", !showCancel);
      cancelBtn.disabled = false;
    }
    if (statusDot) {
      statusDot.className = "dot " + (dotState || "live");
    }
  }

  function hideProgressUI() {
    if (activeJobBar) activeJobBar.classList.add("hidden");
    progressWrap.classList.add("hidden");
    progressWrap.classList.remove("progress-indeterminate");
    if (cancelBtn) cancelBtn.classList.add("hidden");
    T.setMeterValue(progressWrap, progressBar, 0, 100, "0%");
    if (progressPct) progressPct.textContent = "";
    status.textContent = "";
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    pollFailureCount = 0;
  }

  function renderPeakLaneCounts(peakCounts) {
    if (!peakBars) return;
    const entries = Object.entries(peakCounts || {}).sort(function (a, b) {
      return (Number(b[1]) || 0) - (Number(a[1]) || 0) || String(a[0]).localeCompare(String(b[0]));
    });
    if (!entries.length) {
      peakBars.innerHTML = '<span class="muted small">No per-lane peak counts recorded.</span>';
      return;
    }
    const maxVal = Math.max(1, ...entries.map(function (item) { return Number(item[1]) || 0; }));
    peakBars.innerHTML = entries
      .map(function (item, idx) {
        const lane = String(item[0]);
        const count = Number(item[1]) || 0;
        const widthPct = Math.round((count / maxVal) * 100);
        const label = lane.charAt(0).toUpperCase() + lane.slice(1);
        const tone = idx === 0 ? "peak-high" : idx === 1 ? "peak-mid" : "peak-low";
        return (
          '<div class="peak-row">' +
            '<div class="peak-row-top"><span>' + T.esc(label) + '</span><strong>' + fmtNum(count) + '</strong></div>' +
            '<div class="peak-track" role="meter" aria-label="' + T.esc(label) + ' peak lane count" aria-valuemin="0" aria-valuemax="' + maxVal + '" aria-valuenow="' + count + '">' +
              '<div class="peak-fill ' + tone + '" style="width:' + widthPct + '%"></div>' +
            '</div>' +
          '</div>'
        );
      })
      .join("");
  }

  function showAnalysis(record) {
    if (!record) return;
    selectedUploadId = record.upload_id != null ? record.upload_id : record.id || null;

    if (analysisEmpty) analysisEmpty.classList.add("hidden");
    resultPanel.classList.remove("hidden");

    const clipName = record.original_name || record.name || record.filename || "Annotated clip";
    if (resHeading) resHeading.textContent = "Analysis complete";
    if (resClipName) resClipName.textContent = clipName;

    const framesTotal = record.frames_total != null ? record.frames_total : record.frames || 0;
    const framesProcessed = record.frames_processed != null ? record.frames_processed : framesTotal;
    const detectionsTotal = record.detections_total != null ? record.detections_total : record.detections || 0;
    const violationsTotal = record.violations_total != null ? record.violations_total : record.violations || 0;

    resFrames.textContent = fmtNum(framesTotal);
    resProcessed.textContent = fmtNum(framesProcessed);
    resDetections.textContent = fmtNum(detectionsTotal);
    resViolations.textContent = fmtNum(violationsTotal);

    renderPeakLaneCounts(record.peak_lane_counts || {});

    const reportUrl = record.report_url || (selectedUploadId ? "/api/uploads/" + encodeURIComponent(selectedUploadId) + "/report.csv" : "#");
    if (resultCsvLink) {
      resultCsvLink.href = reportUrl;
      resultCsvLink.classList.toggle("hidden", reportUrl === "#");
    }

    const outputUrl = record.output_url || "#";
    const available = record.output_available !== false && outputUrl !== "#";
    resultLink.href = available ? outputUrl : "#";
    resultLink.classList.toggle("hidden", !available);
    if (resultUnavailable) {
      resultUnavailable.classList.toggle("hidden", available);
    }

    if (reviewMeta) reviewMeta.textContent = clipName;
    if (reviewBadge) reviewBadge.classList.toggle("hidden", !available);

    if (resultVideo && videoPlaceholder) {
      if (available) {
        if (resultVideo.getAttribute("src") !== outputUrl) {
          resultVideo.src = outputUrl;
          if (typeof resultVideo.load === "function") resultVideo.load();
        }
        resultVideo.classList.remove("hidden");
        videoPlaceholder.classList.add("hidden");
      } else {
        resultVideo.removeAttribute("src");
        resultVideo.classList.add("hidden");
        videoPlaceholder.classList.remove("hidden");
      }
    }

    if (codecWarning) {
      if (record.codec_warning) {
        codecWarning.textContent = record.codec_warning;
        codecWarning.classList.remove("hidden");
      } else {
        codecWarning.textContent = "";
        codecWarning.classList.add("hidden");
      }
    }

    renderHistoryTable();
  }

  function renderHistoryTable() {
    if (!uploadsTbody) return;
    const rows = [];

    // Active / non-done jobs from /api/jobs first (queued, running, cancelled, error)
    cachedJobs.forEach(function (job) {
      if (job.status === "done" && job.upload_id != null) {
        return; // Shown via /api/uploads with full persisted metadata
      }
      const prog = job.progress || {};
      const processed = Number(prog.frames_done != null ? prog.frames_done : (job.frames_processed || 0));
      const total = Number(prog.frames_total != null ? prog.frames_total : (job.frames_total || 0));
      const frameText = total > 0 ? fmtNum(processed) + " / " + fmtNum(total) : fmtNum(processed);
      const isActive = job.status === "queued" || job.status === "running";
      const pillDot = isActive ? '<span class="status-pill-dot" aria-hidden="true"></span>' : "";
      const actionHtml = isActive
        ? '<button class="btn btn-danger btn-small row-cancel-btn" type="button" data-job-id="' + T.esc(job.id) + '">Cancel</button>'
        : '<span class="muted small">' + T.esc(job.error ? "Failed" : "—") + '</span>';

      rows.push(
        "<tr>" +
          "<td><strong>" + T.esc(job.name || "Untitled clip") + "</strong></td>" +
          '<td class="muted">' + T.esc(fmtDateTime(job.created)) + "</td>" +
          '<td><span class="status-pill status-' + T.esc(job.status) + '">' + pillDot + T.esc(job.status) + "</span></td>" +
          '<td class="num">' + T.esc(frameText) + "</td>" +
          '<td class="num">—</td>' +
          '<td class="num">—</td>' +
          '<td class="num"><div class="row-actions">' + actionHtml + "</div></td>" +
        "</tr>"
      );
    });

    // Persisted completed uploads from /api/uploads
    cachedUploads.forEach(function (up) {
      const isSelected = selectedUploadId != null && Number(selectedUploadId) === Number(up.id);
      const reportUrl = up.report_url || "/api/uploads/" + encodeURIComponent(up.id) + "/report.csv";
      const violClass = Number(up.violations || 0) > 0 ? "kpi-warn" : "";
      rows.push(
        '<tr class="' + (isSelected ? "is-selected" : "") + '">' +
          "<td><strong>" + T.esc(up.original_name || up.filename || "clip.mp4") + "</strong></td>" +
          '<td class="muted">' + T.esc(fmtDateTime(up.ts)) + "</td>" +
          '<td><span class="status-pill status-done">done</span></td>' +
          '<td class="num">' + fmtNum(up.frames) + "</td>" +
          '<td class="num">' + fmtNum(up.detections) + "</td>" +
          '<td class="num ' + violClass + '">' + fmtNum(up.violations) + "</td>" +
          '<td class="num"><div class="row-actions">' +
            '<button class="btn btn-small row-view-btn" type="button" data-upload-id="' + T.esc(up.id) + '">View</button>' +
            '<a class="btn btn-small" href="' + T.esc(reportUrl) + '" download>CSV</a>' +
          "</div></td>" +
        "</tr>"
      );
    });

    const totalCount = rows.length;
    if (uploadsCount) {
      uploadsCount.textContent = totalCount + (totalCount === 1 ? " clip" : " clips");
    }

    if (!totalCount) {
      uploadsTbody.innerHTML = '<tr><td colspan="7" class="muted">No uploaded clips yet.</td></tr>';
      return;
    }

    uploadsTbody.innerHTML = rows.join("");

    uploadsTbody.querySelectorAll(".row-view-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const id = Number(btn.dataset.uploadId);
        const found = cachedUploads.find(function (u) { return Number(u.id) === id; });
        if (found) showAnalysis(found);
      });
    });

    uploadsTbody.querySelectorAll(".row-cancel-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        cancelJob(btn.dataset.jobId);
      });
    });
  }

  async function refreshHistory(autoSelectLatest) {
    try {
      const results = await Promise.all([
        T.fetchJSON("/api/jobs"),
        T.fetchJSON("/api/uploads"),
      ]);
      cachedJobs = Array.isArray(results[0].jobs) ? results[0].jobs : [];
      cachedUploads = Array.isArray(results[1].uploads) ? results[1].uploads : [];
      renderHistoryTable();

      if (autoSelectLatest && selectedUploadId === null && cachedUploads.length > 0) {
        showAnalysis(cachedUploads[0]);
      }

      const active = cachedJobs.find(function (j) {
        return j.status === "running" || j.status === "queued";
      });
      if (active && activeJobId !== active.id) {
        reconnectActiveJob(active);
      }
    } catch (_err) {
      // Non-fatal on initial load; error will surface on explicit user action.
    }
  }

  function formatJobProgress(job) {
    const prog = job.progress || {};
    const processed = Number(prog.frames_done != null ? prog.frames_done : (job.frames_processed || 0));
    const total = Number(prog.frames_total != null ? prog.frames_total : (job.frames_total || 0));
    if (job.status === "queued") {
      return { label: "Queued · " + (job.name || "waiting for worker"), pct: 0, indeterminate: false };
    }
    if (total > 0) {
      const pct = prog.percent != null && Number.isFinite(Number(prog.percent))
        ? Math.min(100, Math.max(0, Math.round(Number(prog.percent))))
        : Math.min(100, Math.round((processed / total) * 100));
      return {
        label: "Processing · " + fmtNum(processed) + " / " + fmtNum(total) + " frames",
        pct: pct,
        indeterminate: false,
      };
    }
    return {
      label: "Processing · " + fmtNum(processed) + " frames",
      pct: processed > 0 ? 50 : 5,
      indeterminate: true,
    };
  }

  function reconnectActiveJob(job) {
    activeJobId = job.id;
    button.disabled = true;
    const prog = formatJobProgress(job);
    setProgressUI(prog.label, prog.pct, true, "live", prog.indeterminate);
    poll(job.id, job.status || "queued");
  }

  async function cancelJob(jobId) {
    if (!jobId) return;
    if (cancelBtn) cancelBtn.disabled = true;
    try {
      const cancelled = await T.fetchJSON("/api/jobs/" + encodeURIComponent(jobId) + "/cancel", {
        method: "POST",
      });
      if (cancelled && cancelled.status === "cancelled") {
        if (activeJobId === jobId) {
          stopPolling();
          activeJobId = null;
          button.disabled = false;
          setProgressUI("Cancelled", 0, false, "paused", false);
        }
        T.announce("Video analysis cancelled.", "polite", { force: true });
        await refreshHistory(false);
      }
    } catch (err) {
      if (cancelBtn) cancelBtn.disabled = false;
      showError(err.message || "Failed to cancel job.");
    }
  }

  if (cancelBtn) {
    cancelBtn.addEventListener("click", function () {
      if (activeJobId) cancelJob(activeJobId);
    });
  }

  function poll(jobId, initialPhase) {
    stopPolling();
    activeJobId = jobId;
    let lastPhase = initialPhase || "queued";

    async function tick() {
      if (activeJobId !== jobId) return;
      try {
        const job = await T.fetchJSON("/api/jobs/" + encodeURIComponent(jobId));
        if (activeJobId !== jobId) return;
        pollFailureCount = 0;

        if (job.status === "done") {
          stopPolling();
          activeJobId = null;
          button.disabled = false;
          setProgressUI("Complete", 100, false, "live", false);
          const result = job.result || {};
          const processed = result.frames_processed != null ? result.frames_processed : (result.frames_total || 0);
          const violations = result.violations_total || 0;
          showAnalysis(Object.assign({ id: job.upload_id, upload_id: job.upload_id }, result));
          T.announce(
            "Analysis complete. Processed " + processed + " frames with " + violations + " violations.",
            "polite"
          );
          await refreshHistory(false);
          return;
        }

        if (job.status === "cancelled") {
          stopPolling();
          activeJobId = null;
          button.disabled = false;
          setProgressUI("Cancelled", 0, false, "paused", false);
          T.announce("Video analysis cancelled.", "polite");
          await refreshHistory(false);
          return;
        }

        if (job.status === "error") {
          stopPolling();
          activeJobId = null;
          button.disabled = false;
          setProgressUI("Failed", 0, false, "down", false);
          showError(job.error || "analysis failed");
          await refreshHistory(false);
          return;
        }

        const prog = formatJobProgress(job);
        setProgressUI(prog.label, prog.pct, true, "live", prog.indeterminate);

        if (job.status && job.status !== lastPhase) {
          lastPhase = job.status;
          const phaseLabel = job.status === "running" ? "processing" : job.status;
          T.announce("Video analysis " + phaseLabel + ".", "polite");
        }

        // Update job row in cachedJobs so the table reflects live frame counts.
        const idx = cachedJobs.findIndex(function (j) { return j.id === job.id; });
        if (idx >= 0) {
          cachedJobs[idx] = job;
        } else {
          cachedJobs.unshift(job);
        }
        renderHistoryTable();

        pollTimer = setTimeout(tick, BASE_POLL_MS);
      } catch (err) {
        pollFailureCount += 1;
        if (pollFailureCount <= MAX_POLL_RETRIES) {
          const delay = Math.min(MAX_POLL_MS, BASE_POLL_MS * Math.pow(2, pollFailureCount - 1));
          status.textContent = "Reconnecting… (retry " + pollFailureCount + "/" + MAX_POLL_RETRIES + ")";
          if (statusDot) statusDot.className = "dot paused";
          pollTimer = setTimeout(tick, delay);
        } else {
          stopPolling();
          activeJobId = null;
          button.disabled = false;
          if (statusDot) statusDot.className = "dot down";
          showError(err.message || "Lost connection while polling job status.");
        }
      }
    }

    pollTimer = setTimeout(tick, BASE_POLL_MS);
  }

  function uploadWithProgress(file) {
    return new Promise(function (resolve, reject) {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/upload", true);
      xhr.setRequestHeader("X-CSRF-Token", T.csrf);
      xhr.setRequestHeader("Accept", "application/json");

      if (xhr.upload) {
        xhr.upload.onprogress = function (evt) {
          if (evt.lengthComputable && evt.total > 0) {
            const pct = Math.min(100, Math.round((evt.loaded / evt.total) * 100));
            setProgressUI("Uploading · " + pct + "%", pct, false, "live", false);
          }
        };
      }

      xhr.onload = function () {
        let payload = {};
        try {
          payload = JSON.parse(xhr.responseText || "{}");
        } catch (_e) {
          payload = {};
        }
        if (xhr.status === 401) {
          window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
          reject(new Error("unauthorised"));
          return;
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(payload);
        } else {
          reject(new Error(payload.error || ("HTTP " + xhr.status)));
        }
      };

      xhr.onerror = function () {
        reject(new Error("Network error while uploading video."));
      };

      const data = new FormData();
      data.append("video", file);
      xhr.send(data);
    });
  }

  input.addEventListener("change", function () { setFile(input.files[0]); });

  const dragTarget = dropzoneBar || dropzone;
  if (dragTarget) {
    ["dragenter", "dragover"].forEach(function (evt) {
      dragTarget.addEventListener(evt, function (e) {
        e.preventDefault();
        dragTarget.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach(function (evt) {
      dragTarget.addEventListener(evt, function (e) {
        e.preventDefault();
        dragTarget.classList.remove("dragover");
      });
    });
    dragTarget.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        input.files = e.dataTransfer.files;
        setFile(e.dataTransfer.files[0]);
      }
    });
  }

  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    if (button.disabled) return;
    clearError();
    if (!input.files || !input.files.length) {
      showError("Choose a video first.");
      return;
    }
    stopPolling();
    button.disabled = true;
    setProgressUI("Uploading…", 0, false, "live", false);
    T.announce("Uploading video.", "polite", { force: true });
    try {
      const payload = await uploadWithProgress(input.files[0]);
      setProgressUI("Queued · waiting for worker", 0, true, "live", false);
      T.announce("Upload complete. Video queued for analysis.", "polite");
      poll(payload.job_id, "queued");
      await refreshHistory(false);
    } catch (err) {
      button.disabled = false;
      showError(err.message);
      hideProgressUI();
    }
  });

  // Auto-load recent uploads and reconnect to any active job on page load.
  refreshHistory(true);
})();
