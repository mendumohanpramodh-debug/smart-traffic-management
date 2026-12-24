/* Video upload, real frame progress polling, and recent job history. */
(function () {
  const T = window.Traffic;
  const form = document.getElementById("upload-form");
  if (!form) return;
  const input = document.getElementById("video-input");
  const dropzone = document.getElementById("dropzone");
  const fileName = document.getElementById("file-name");
  const button = document.getElementById("upload-button");
  const status = document.getElementById("upload-status");
  const progressWrap = document.getElementById("progress-wrap");
  const progressBar = document.getElementById("progress-bar");
  const errorBox = document.getElementById("upload-error");
  const resultPanel = document.getElementById("result-panel");
  const resultName = document.getElementById("result-name");
  const resultLink = document.getElementById("result-link");
  const resultUnavailable = document.getElementById("result-unavailable");
  const recentJobsBody = document.getElementById("recent-jobs-body");
  const recentJobsCount = document.getElementById("recent-jobs-count");

  let activeTimer = null;
  let activeJobId = null;
  let jobsById = Object.create(null);

  function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
    T.announce(message, "assertive", { force: true });
  }

  function clearError() {
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
  }

  function stopPolling() {
    if (activeTimer !== null) {
      clearTimeout(activeTimer);
      activeTimer = null;
    }
    activeJobId = null;
  }

  function hideResult() {
    resultPanel.classList.add("hidden");
    if (resultName) {
      resultName.textContent = "";
      resultName.classList.add("hidden");
    }
    if (resultLink) {
      resultLink.href = "#";
      resultLink.classList.remove("hidden");
    }
    if (resultUnavailable) {
      resultUnavailable.classList.add("hidden");
    }
  }

  function resetProgress() {
    progressWrap.classList.remove("progress-indeterminate");
    T.setMeterValue(progressWrap, progressBar, 0, 100, "0%");
  }

  function setIndeterminateProgress(labelCount) {
    progressWrap.classList.add("progress-indeterminate");
    progressBar.style.width = "";
    progressWrap.removeAttribute("aria-valuenow");
    progressWrap.setAttribute(
      "aria-valuetext",
      "Processing (" + labelCount + " frames processed)"
    );
  }

  function applyProgress(job) {
    const prog = (job && job.progress) || {};
    if (job.status === "queued") {
      progressWrap.classList.remove("progress-indeterminate");
      T.setMeterValue(progressWrap, progressBar, 0, 100, "Queued (0%)");
      status.textContent = "queued";
      return;
    }
    if (job.status === "done") {
      progressWrap.classList.remove("progress-indeterminate");
      T.setMeterValue(progressWrap, progressBar, 100, 100, "100%");
      status.textContent = "complete";
      return;
    }
    if (job.status === "error") {
      progressWrap.classList.remove("progress-indeterminate");
      status.textContent = "failed";
      return;
    }
    const framesDone = Number(prog.frames_done) || 0;
    const framesProcessed = Number(prog.frames_processed) || 0;
    const framesTotal = prog.frames_total != null ? Number(prog.frames_total) : 0;
    if (framesTotal > 0 && prog.percent != null && Number.isFinite(Number(prog.percent))) {
      const pct = Math.min(100, Math.max(0, Math.round(Number(prog.percent))));
      progressWrap.classList.remove("progress-indeterminate");
      T.setMeterValue(
        progressWrap,
        progressBar,
        pct,
        100,
        pct + "% (" + framesDone + " / " + framesTotal + " frames)"
      );
      status.textContent = "running · " + pct + "% (" + framesDone + "/" + framesTotal + " frames)";
    } else {
      const count = framesDone > 0 ? framesDone : framesProcessed;
      setIndeterminateProgress(count);
      status.textContent = "running · " + count + " frames processed";
    }
  }

  function showResult(job, announceText) {
    const result = (job && job.result) || {};
    const clipName = (job && job.name) || result.original_name || "";
    const framesTotal = result.frames_total != null ? result.frames_total : 0;
    const processed = result.frames_processed;
    const detections = result.detections_total != null ? result.detections_total : 0;
    const violations = result.violations_total != null ? result.violations_total : 0;

    if (resultName) {
      if (clipName) {
        resultName.textContent = clipName;
        resultName.classList.remove("hidden");
      } else {
        resultName.textContent = "";
        resultName.classList.add("hidden");
      }
    }
    document.getElementById("res-frames").textContent = String(framesTotal);
    document.getElementById("res-processed").textContent = processed != null ? String(processed) : "—";
    document.getElementById("res-detections").textContent = String(detections);
    document.getElementById("res-violations").textContent = String(violations);

    if (result.output_url) {
      resultLink.href = result.output_url;
      resultLink.classList.remove("hidden");
      if (resultUnavailable) resultUnavailable.classList.add("hidden");
    } else {
      resultLink.href = "#";
      resultLink.classList.add("hidden");
      if (resultUnavailable) resultUnavailable.classList.remove("hidden");
    }
    resultPanel.classList.remove("hidden");
    if (announceText) {
      T.announce(announceText, "polite");
    }
  }

  function formatStatusBadge(job) {
    const st = job.status || "queued";
    let label = st;
    if (st === "running") {
      const prog = job.progress || {};
      if (prog.frames_total > 0 && prog.percent != null) {
        label = "running · " + Math.round(Number(prog.percent)) + "%";
      } else {
        const count = Number(prog.frames_done) || Number(prog.frames_processed) || 0;
        label = "running · " + count + " frames";
      }
    }
    const cls = "badge badge-" + T.esc(st);
    return '<span class="' + cls + '">' + T.esc(label) + "</span>";
  }

  function renderRecentJobs(jobs) {
    if (!recentJobsBody) return;
    jobsById = Object.create(null);
    const list = Array.isArray(jobs) ? jobs : [];
    if (recentJobsCount) {
      recentJobsCount.textContent = String(list.length);
    }
    if (!list.length) {
      recentJobsBody.innerHTML =
        '<tr><td colspan="4" class="muted">No video analyses yet. Upload a clip above to get started.</td></tr>';
      return;
    }

    recentJobsBody.innerHTML = list
      .map(function (job) {
        jobsById[job.id] = job;
        const isDone = job.status === "done";
        const result = job.result || {};
        const violations = isDone ? (result.violations_total != null ? result.violations_total : 0) : null;
        const violationsCell = isDone
          ? T.esc(violations + (violations === 1 ? " violation" : " violations"))
          : '<span class="muted">—</span>';

        let outputCell = '<span class="muted small">In progress…</span>';
        if (isDone) {
          const inspectBtn =
            '<button type="button" class="btn btn-small btn-ghost job-inspect-btn" data-job-id="' +
            T.esc(job.id) +
            '">Inspect</button>';
          const openLink = result.output_url
            ? '<a class="btn btn-small btn-primary" href="' +
              T.esc(result.output_url) +
              '" target="_blank" rel="noopener">Open</a>'
            : '<span class="muted small">File unavailable</span>';
          outputCell = '<div class="job-actions">' + inspectBtn + openLink + "</div>";
        } else if (job.status === "error") {
          outputCell = '<span class="muted small">' + T.esc(job.error || "Analysis failed") + "</span>";
        }

        const timeLabel = job.created_at ? T.time(job.created_at) : "";
        const rowClass = isDone ? ' class="job-row-clickable" data-job-id="' + T.esc(job.id) + '"' : "";
        return (
          "<tr" +
          rowClass +
          ">" +
          '<td><div class="job-clip"><strong>' +
          T.esc(job.name || "video") +
          "</strong>" +
          (timeLabel ? '<span class="muted small">' + T.esc(timeLabel) + "</span>" : "") +
          "</div></td>" +
          "<td>" +
          formatStatusBadge(job) +
          "</td>" +
          "<td>" +
          violationsCell +
          "</td>" +
          "<td>" +
          outputCell +
          "</td>" +
          "</tr>"
        );
      })
      .join("");
  }

  async function loadJobs(options) {
    const resumeActive = Boolean(options && options.resumeActive);
    try {
      const data = await T.fetchJSON("/api/jobs");
      const list = (data && data.jobs) || [];
      renderRecentJobs(list);
      if (resumeActive && !activeJobId) {
        const running = list.find(function (job) {
          return job.status === "queued" || job.status === "running";
        });
        if (running) {
          clearError();
          hideResult();
          button.disabled = true;
          progressWrap.classList.remove("hidden");
          applyProgress(running);
          poll(running.id, running.status);
        }
      }
    } catch (_) {
      // Non-fatal: keep existing table contents if refresh fails transiently.
    }
  }

  function setFile(file) {
    if (!file) return;
    fileName.textContent = file.name + " · " + (file.size / (1024 * 1024)).toFixed(1) + " MB";
  }

  input.addEventListener("change", function () { setFile(input.files[0]); });
  ["dragenter", "dragover"].forEach(function (evt) {
    dropzone.addEventListener(evt, function (e) { e.preventDefault(); dropzone.classList.add("dragover"); });
  });
  ["dragleave", "drop"].forEach(function (evt) {
    dropzone.addEventListener(evt, function (e) { e.preventDefault(); dropzone.classList.remove("dragover"); });
  });
  dropzone.addEventListener("drop", function (e) {
    if (e.dataTransfer.files && e.dataTransfer.files.length) {
      input.files = e.dataTransfer.files;
      setFile(e.dataTransfer.files[0]);
    }
  });

  if (recentJobsBody) {
    recentJobsBody.addEventListener("click", function (e) {
      if (e.target.closest("a")) return;
      const trigger = e.target.closest("[data-job-id]");
      if (!trigger) return;
      const job = jobsById[trigger.getAttribute("data-job-id")];
      if (!job || job.status !== "done") return;
      clearError();
      const result = job.result || {};
      showResult(
        job,
        "Showing analysis results for " + (job.name || "selected video") +
          " (" + (result.violations_total || 0) + " violations)."
      );
      resultPanel.scrollIntoView({ behavior: "smooth", block: "nearest" });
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
        applyProgress(job);
        if (job.status === "done") {
          stopPolling();
          button.disabled = false;
          const result = job.result || {};
          const processed = result.frames_processed != null ? result.frames_processed : (result.frames_total || 0);
          const violations = result.violations_total || 0;
          showResult(
            job,
            "Analysis complete. Processed " + processed + " frames with " + violations + " violations."
          );
          loadJobs({ resumeActive: false });
          return;
        }
        if (job.status === "error") {
          stopPolling();
          button.disabled = false;
          showError(job.error || "analysis failed");
          loadJobs({ resumeActive: false });
          return;
        }
        if (job.status && job.status !== lastPhase) {
          lastPhase = job.status;
          const phaseLabel = job.status === "running" ? "processing" : job.status;
          T.announce("Video analysis " + phaseLabel + ".", "polite");
          loadJobs({ resumeActive: false });
        }
        activeTimer = setTimeout(tick, 1000);
      } catch (err) {
        if (activeJobId !== jobId) return;
        stopPolling();
        button.disabled = false;
        progressWrap.classList.remove("progress-indeterminate");
        showError(err.message);
      }
    }

    activeTimer = setTimeout(tick, 500);
  }

  function uploadFile(file) {
    return new Promise(function (resolve, reject) {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/upload", true);
      xhr.setRequestHeader("X-CSRF-Token", T.csrf);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.upload.addEventListener("progress", function (evt) {
        if (evt.lengthComputable && evt.total > 0) {
          const pct = Math.min(100, Math.max(0, Math.round((evt.loaded / evt.total) * 100)));
          progressWrap.classList.remove("progress-indeterminate");
          T.setMeterValue(progressWrap, progressBar, pct, 100, "Uploading " + pct + "%");
          status.textContent = "uploading · " + pct + "%";
        }
      });
      xhr.addEventListener("load", function () {
        if (xhr.status === 401) {
          window.location.href = "/login?next=" + encodeURIComponent(window.location.pathname);
          reject(new Error("unauthorised"));
          return;
        }
        let payload = {};
        try {
          payload = JSON.parse(xhr.responseText || "{}");
        } catch (_) {
          payload = {};
        }
        if (xhr.status < 200 || xhr.status >= 300) {
          reject(new Error(payload.error || ("HTTP " + xhr.status)));
          return;
        }
        resolve(payload);
      });
      xhr.addEventListener("error", function () {
        reject(new Error("Upload failed due to a network error."));
      });
      const data = new FormData();
      data.append("video", file);
      xhr.send(data);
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
    hideResult();
    resetProgress();
    button.disabled = true;
    status.textContent = "uploading…";
    T.announce("Uploading video.", "polite", { force: true });
    progressWrap.classList.remove("hidden");
    try {
      const payload = await uploadFile(input.files[0]);
      status.textContent = "queued";
      T.announce("Upload complete. Video queued for analysis.", "polite");
      T.setMeterValue(progressWrap, progressBar, 0, 100, "Queued (0%)");
      loadJobs({ resumeActive: false });
      poll(payload.job_id, "queued");
    } catch (err) {
      button.disabled = false;
      showError(err.message);
      status.textContent = "failed";
      resetProgress();
      progressWrap.classList.add("hidden");
    }
  });

  loadJobs({ resumeActive: true });
})();
