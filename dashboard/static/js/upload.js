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
  const resultHeading = document.getElementById("result-heading");
  const resultName = document.getElementById("result-name");
  const detectorPill = document.getElementById("result-detector");
  const detectorDot = document.getElementById("result-detector-dot");
  const detectorText = document.getElementById("result-detector-text");
  const detectorWarning = document.getElementById("result-detector-warning");
  const videoWrap = document.getElementById("result-video-wrap");
  const videoEl = document.getElementById("result-video");
  const playbackNote = document.getElementById("result-playback-note");
  const resultUnavailable = document.getElementById("result-unavailable");
  const downloadLink = document.getElementById("result-download");
  const openLink = document.getElementById("result-link");
  const lanesSection = document.getElementById("result-lanes-section");
  const peakLanesEl = document.getElementById("res-peak-lanes");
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
    if (videoEl) {
      if (typeof videoEl.pause === "function") {
        videoEl.pause();
      }
      videoEl.removeAttribute("src");
      if (typeof videoEl.load === "function") {
        videoEl.load();
      }
    }
    if (resultName) {
      resultName.textContent = "";
      resultName.classList.add("hidden");
    }
    if (downloadLink) {
      downloadLink.href = "#";
      downloadLink.classList.remove("hidden");
    }
    if (openLink) {
      openLink.href = "#";
      openLink.classList.remove("hidden");
    }
    if (resultUnavailable) {
      resultUnavailable.classList.add("hidden");
    }
    if (playbackNote) {
      playbackNote.classList.add("hidden");
    }
    if (detectorWarning) {
      detectorWarning.classList.add("hidden");
      detectorWarning.textContent = "";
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

    renderMedia(result);
    renderPeakLanes(result.peak_lane_counts);
    const detectorState = renderDetector(result.detector);

    resultPanel.classList.remove("hidden");
    if (detectorState.isOffline) {
      T.announce(
        "Analysis completed without vehicle detection. " + detectorState.errorMsg,
        "assertive",
        { force: true }
      );
    } else if (announceText) {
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

  function buildDownloadUrl(outputUrl) {
    if (!outputUrl) return "#";
    return outputUrl + (outputUrl.indexOf("?") === -1 ? "?download=1" : "&download=1");
  }

  function peakFillClass(count, maxPeak) {
    if (!count || maxPeak <= 0) return "CLEAR";
    const ratio = count / maxPeak;
    if (ratio >= 0.85) return "HEAVY";
    if (ratio >= 0.6) return "MODERATE";
    if (ratio >= 0.3) return "LIGHT";
    return "CLEAR";
  }

  function renderPeakLanes(peakCounts) {
    if (!peakLanesEl) return;
    peakLanesEl.innerHTML = "";
    const entries = peakCounts && typeof peakCounts === "object" ? Object.entries(peakCounts) : [];
    if (!entries.length) {
      if (lanesSection) lanesSection.classList.add("hidden");
      return;
    }
    if (lanesSection) lanesSection.classList.remove("hidden");
    const values = entries.map(function (entry) { return Number(entry[1]) || 0; });
    const maxPeak = Math.max(1, ...values);

    entries.forEach(function (entry) {
      const lane = entry[0];
      const count = Number(entry[1]) || 0;
      const fillClass = peakFillClass(count, maxPeak);
      const countLabel = count + (count === 1 ? " vehicle" : " vehicles");
      const row = document.createElement("div");
      row.className = "density-row";
      row.innerHTML =
        '<span>' + T.esc(lane) + '</span>' +
        '<div class="density-track" role="meter" aria-label="' + T.esc(lane) + ' peak vehicles" aria-valuemin="0" aria-valuemax="' + maxPeak + '" aria-valuenow="' + count + '" aria-valuetext="' + T.esc(countLabel) + '">' +
          '<div class="density-fill ' + fillClass + '" style="width:0%"></div>' +
        '</div>' +
        '<span class="density-value">' + T.esc(countLabel) + '</span>';
      peakLanesEl.appendChild(row);
      const track = row.querySelector(".density-track");
      const fill = row.querySelector(".density-fill");
      T.setMeterValue(track, fill, count, maxPeak, countLabel);
    });
  }

  function renderDetector(detector) {
    const info = detector && typeof detector === "object" ? detector : null;
    const isOffline = Boolean(info && info.available === false);

    if (detectorPill && detectorText) {
      if (info && (info.name || info.device || isOffline)) {
        const parts = [];
        if (info.name) parts.push(info.name);
        if (info.device) parts.push(info.device);
        parts.push(isOffline ? "Offline" : "Active");
        detectorText.textContent = "Detector: " + parts.join(" · ");
        if (detectorDot) {
          detectorDot.className = isOffline ? "dot down" : "dot live";
        }
        detectorPill.classList.remove("hidden");
      } else {
        detectorPill.classList.add("hidden");
      }
    }

    if (isOffline) {
      const errorMsg = (info && info.error) || "Vehicle detector is unavailable; counts may be incomplete.";
      if (resultHeading) {
        resultHeading.textContent = "Analysis completed without vehicle detection";
      }
      if (detectorWarning) {
        detectorWarning.textContent = "Detector offline: " + errorMsg;
        detectorWarning.classList.remove("hidden");
      }
      return { isOffline: true, errorMsg: errorMsg };
    }

    if (resultHeading) {
      resultHeading.textContent = "Analysis complete";
    }
    if (detectorWarning) {
      detectorWarning.classList.add("hidden");
      detectorWarning.textContent = "";
    }
    return { isOffline: false, errorMsg: "" };
  }

  function renderMedia(result) {
    const outputUrl = result.output_url || "";
    const hasOutput = Boolean(outputUrl);
    const playable = result.playable_in_browser !== false && hasOutput;

    if (downloadLink) {
      downloadLink.href = buildDownloadUrl(outputUrl);
      downloadLink.classList.toggle("hidden", !hasOutput);
    }
    if (openLink) {
      openLink.href = outputUrl || "#";
      openLink.classList.toggle("hidden", !hasOutput);
    }
    if (resultUnavailable) {
      resultUnavailable.classList.toggle("hidden", hasOutput);
    }

    if (playable) {
      if (videoWrap) videoWrap.classList.remove("hidden");
      if (playbackNote) playbackNote.classList.add("hidden");
      if (videoEl) {
        videoEl.src = outputUrl;
        if (typeof videoEl.load === "function") {
          videoEl.load();
        }
      }
    } else {
      if (videoWrap) videoWrap.classList.add("hidden");
      if (videoEl) {
        if (typeof videoEl.pause === "function") {
          videoEl.pause();
        }
        videoEl.removeAttribute("src");
        if (typeof videoEl.load === "function") {
          videoEl.load();
        }
      }
      if (playbackNote) {
        playbackNote.classList.toggle("hidden", !hasOutput);
      }
    }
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
