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

  function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
  }

  function clearError() {
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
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

  function poll(jobId) {
    let elapsed = 0;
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
          const result = job.result || {};
          document.getElementById("res-frames").textContent = result.frames_total || 0;
          document.getElementById("res-processed").textContent = result.frames_processed || 0;
          document.getElementById("res-detections").textContent = result.detections_total || 0;
          document.getElementById("res-violations").textContent = result.violations_total || 0;
          const link = document.getElementById("result-link");
          link.href = result.output_url || "#";
          resultPanel.classList.remove("hidden");
        } else if (job.status === "error") {
          clearInterval(timer);
          button.disabled = false;
          showError(job.error || "analysis failed");
          status.textContent = "failed";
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
    button.disabled = true;
    status.textContent = "uploading…";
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
