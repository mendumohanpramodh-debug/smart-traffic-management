/* Video upload and job polling. */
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
  const detectorPill = document.getElementById("result-detector");
  const detectorDot = document.getElementById("result-detector-dot");
  const detectorText = document.getElementById("result-detector-text");
  const detectorWarning = document.getElementById("result-detector-warning");
  const videoWrap = document.getElementById("result-video-wrap");
  const videoEl = document.getElementById("result-video");
  const playbackNote = document.getElementById("result-playback-note");
  const downloadLink = document.getElementById("result-download");
  const openLink = document.getElementById("result-link");
  const lanesSection = document.getElementById("result-lanes-section");
  const peakLanesEl = document.getElementById("res-peak-lanes");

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
    const playable = result.playable_in_browser !== false && Boolean(outputUrl);

    if (downloadLink) {
      downloadLink.href = buildDownloadUrl(outputUrl);
    }
    if (openLink) {
      openLink.href = outputUrl || "#";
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
      if (playbackNote) playbackNote.classList.remove("hidden");
    }
  }

  function renderResult(result) {
    const processed = result.frames_processed || 0;
    const violations = result.violations_total || 0;
    document.getElementById("res-frames").textContent = result.frames_total || 0;
    document.getElementById("res-processed").textContent = processed;
    document.getElementById("res-detections").textContent = result.detections_total || 0;
    document.getElementById("res-violations").textContent = violations;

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
    } else {
      T.announce(
        "Analysis complete. Processed " + processed + " frames with " + violations + " violations.",
        "polite"
      );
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

  function poll(jobId) {
    let elapsed = 0;
    let lastPhase = "queued";
    const timer = setInterval(async function () {
      elapsed += 1;
      try {
        const job = await T.fetchJSON("/api/jobs/" + encodeURIComponent(jobId));
        status.textContent = job.status + " · " + elapsed + "s";
        const pct = Math.min(95, 10 + elapsed * 2);
        T.setMeterValue(progressWrap, progressBar, pct, 100, pct + "%");
        if (job.status === "done") {
          clearInterval(timer);
          T.setMeterValue(progressWrap, progressBar, 100, 100, "100%");
          status.textContent = "complete";
          button.disabled = false;
          renderResult(job.result || {});
        } else if (job.status === "error") {
          clearInterval(timer);
          button.disabled = false;
          showError(job.error || "analysis failed");
          status.textContent = "failed";
        } else if (job.status && job.status !== lastPhase) {
          lastPhase = job.status;
          const phaseLabel = job.status === "running" ? "processing" : job.status;
          T.announce("Video analysis " + phaseLabel + ".", "polite");
        }
      } catch (err) {
        clearInterval(timer);
        button.disabled = false;
        showError(err.message);
      }
    }, 1000);
  }

  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    clearError();
    if (!input.files || !input.files.length) {
      showError("Choose a video first.");
      return;
    }
    resultPanel.classList.add("hidden");
    if (videoEl && typeof videoEl.pause === "function") {
      videoEl.pause();
    }
    button.disabled = true;
    status.textContent = "uploading…";
    T.announce("Uploading video.", "polite", { force: true });
    progressWrap.classList.remove("hidden");
    T.setMeterValue(progressWrap, progressBar, 8, 100, "8%");
    const data = new FormData();
    data.append("video", input.files[0]);
    try {
      const res = await fetch("/upload", {
        method: "POST",
        headers: { "X-CSRF-Token": T.csrf, Accept: "application/json" },
        body: data,
      });
      const payload = await res.json().catch(function () { return {}; });
      if (!res.ok) throw new Error(payload.error || ("HTTP " + res.status));
      status.textContent = "queued";
      T.announce("Upload complete. Video queued for analysis.", "polite");
      T.setMeterValue(progressWrap, progressBar, 12, 100, "12%");
      poll(payload.job_id);
    } catch (err) {
      button.disabled = false;
      showError(err.message);
      status.textContent = "failed";
      T.setMeterValue(progressWrap, progressBar, 0, 100, "0%");
      progressWrap.classList.add("hidden");
    }
  });
})();
