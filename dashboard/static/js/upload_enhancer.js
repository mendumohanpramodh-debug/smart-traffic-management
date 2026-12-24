/* Accessible drag-and-drop video upload enhancer (zero-CDN, strict CSP). */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (typeof window !== "undefined") {
    window.TrafficUploadEnhancer = api;
  } else if (root && typeof root === "object") {
    root.TrafficUploadEnhancer = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var DEFAULT_ALLOWED_EXTENSIONS = Object.freeze([
    ".mp4",
    ".avi",
    ".mov",
    ".mkv",
    ".webm",
  ]);
  var DEFAULT_MAX_BYTES = 200 * 1024 * 1024; // 200 MB

  function normalizeExtension(ext) {
    if (typeof ext !== "string") return "";
    var trimmed = ext.trim().toLowerCase();
    if (!trimmed) return "";
    return trimmed.charAt(0) === "." ? trimmed : "." + trimmed;
  }

  function extractExtension(filename) {
    if (typeof filename !== "string") return "";
    var clean = filename.trim();
    if (!clean) return "";
    var slashIdx = Math.max(clean.lastIndexOf("/"), clean.lastIndexOf("\\"));
    var base = slashIdx >= 0 ? clean.slice(slashIdx + 1) : clean;
    var dotIdx = base.lastIndexOf(".");
    if (dotIdx <= 0 || dotIdx === base.length - 1) return "";
    return base.slice(dotIdx).toLowerCase();
  }

  function formatBytes(bytes) {
    var num = Number(bytes);
    if (!Number.isFinite(num) || num <= 0) return "0 B";
    var units = ["B", "KB", "MB", "GB", "TB"];
    var idx = 0;
    var value = num;
    while (value >= 1024 && idx < units.length - 1) {
      value /= 1024;
      idx += 1;
    }
    return (idx === 0 ? Math.round(value) : value.toFixed(1)) + " " + units[idx];
  }

  function validateVideoFile(file, options) {
    var opts = options && typeof options === "object" ? options : {};
    var rawAllowed = Array.isArray(opts.allowedExtensions) && opts.allowedExtensions.length
      ? opts.allowedExtensions
      : DEFAULT_ALLOWED_EXTENSIONS;
    var allowed = [];
    for (var i = 0; i < rawAllowed.length; i += 1) {
      var normalized = normalizeExtension(rawAllowed[i]);
      if (normalized && allowed.indexOf(normalized) === -1) {
        allowed.push(normalized);
      }
    }
    if (!allowed.length) {
      allowed = DEFAULT_ALLOWED_EXTENSIONS.slice();
    }

    var maxBytes =
      typeof opts.maxBytes === "number" && Number.isFinite(opts.maxBytes) && opts.maxBytes > 0
        ? opts.maxBytes
        : DEFAULT_MAX_BYTES;

    if (!file || typeof file !== "object") {
      return {
        valid: false,
        error: "No video file selected.",
        formattedSize: "0 B",
      };
    }

    var size = Number(file.size);
    var safeSize = Number.isFinite(size) && size > 0 ? size : 0;
    var formattedSize = formatBytes(safeSize);

    var name = typeof file.name === "string" ? file.name.trim() : "";
    if (!name) {
      return {
        valid: false,
        error: "Selected file is missing a filename.",
        formattedSize: formattedSize,
      };
    }

    var ext = extractExtension(name);
    if (!ext || allowed.indexOf(ext) === -1) {
      return {
        valid: false,
        error:
          "Unsupported file format" +
          (ext ? " (" + ext + ")" : "") +
          ". Allowed formats: " +
          allowed.join(", ") +
          ".",
        formattedSize: formattedSize,
      };
    }

    if (safeSize <= 0) {
      return {
        valid: false,
        error: "Selected video file is empty.",
        formattedSize: formattedSize,
      };
    }

    if (safeSize > maxBytes) {
      return {
        valid: false,
        error:
          "File size (" +
          formattedSize +
          ") exceeds the " +
          formatBytes(maxBytes) +
          " limit.",
        formattedSize: formattedSize,
      };
    }

    return {
      valid: true,
      error: null,
      formattedSize: formattedSize,
    };
  }

  function parseAllowedFromDataset(rootEl) {
    if (!rootEl || !rootEl.getAttribute) return null;
    var raw = rootEl.getAttribute("data-allowed-extensions");
    if (!raw) return null;
    var parts = raw.split(",");
    var list = [];
    for (var i = 0; i < parts.length; i += 1) {
      var ext = normalizeExtension(parts[i]);
      if (ext) list.push(ext);
    }
    return list.length ? list : null;
  }

  function parseMaxBytesFromDataset(rootEl) {
    if (!rootEl || !rootEl.getAttribute) return null;
    var rawBytes = Number(rootEl.getAttribute("data-max-bytes"));
    if (Number.isFinite(rawBytes) && rawBytes > 0) return rawBytes;
    var rawMb = Number(rootEl.getAttribute("data-max-mb"));
    if (Number.isFinite(rawMb) && rawMb > 0) return rawMb * 1024 * 1024;
    return null;
  }

  function readCsrfToken(rootEl, options) {
    if (options && typeof options.csrfToken === "string" && options.csrfToken) {
      return options.csrfToken;
    }
    if (rootEl && rootEl.querySelector) {
      var hidden = rootEl.querySelector('input[name="csrf_token"]');
      if (hidden && hidden.value) return hidden.value;
    }
    if (typeof document !== "undefined" && document.querySelector) {
      var meta = document.querySelector('meta[name="csrf-token"]');
      if (meta && meta.content) return meta.content;
    }
    if (typeof window !== "undefined" && window.Traffic && window.Traffic.csrf) {
      return window.Traffic.csrf;
    }
    return "";
  }

  function initUploadDropzone(rootEl, options) {
    if (!rootEl || typeof rootEl.querySelector !== "function") {
      return null;
    }

    var opts = options && typeof options === "object" ? options : {};
    var allowedExtensions =
      Array.isArray(opts.allowedExtensions) && opts.allowedExtensions.length
        ? opts.allowedExtensions
        : parseAllowedFromDataset(rootEl) || DEFAULT_ALLOWED_EXTENSIONS;
    var maxBytes =
      typeof opts.maxBytes === "number" && Number.isFinite(opts.maxBytes) && opts.maxBytes > 0
        ? opts.maxBytes
        : parseMaxBytesFromDataset(rootEl) || DEFAULT_MAX_BYTES;
    var uploadUrl =
      typeof opts.uploadUrl === "string" && opts.uploadUrl
        ? opts.uploadUrl
        : (rootEl.getAttribute && rootEl.getAttribute("data-upload-url")) || "/upload";
    var fieldName =
      typeof opts.fieldName === "string" && opts.fieldName ? opts.fieldName : "video";

    var dropzone = rootEl.querySelector("[data-upload-dropzone]") || rootEl;
    var input =
      rootEl.querySelector("[data-upload-input]") ||
      rootEl.querySelector('input[type="file"]');
    var previewEl = rootEl.querySelector("[data-upload-preview]");
    var fileNameEl = rootEl.querySelector("[data-upload-filename]");
    var fileSizeEl = rootEl.querySelector("[data-upload-filesize]");
    var fileTypeEl = rootEl.querySelector("[data-upload-filetype]");
    var messageEl = rootEl.querySelector("[data-upload-message]");
    var progressWrap = rootEl.querySelector("[data-upload-progress-wrap]");
    var progressEl = rootEl.querySelector("[data-upload-progress]");
    var progressBarEl = rootEl.querySelector("[data-upload-progress-bar]");
    var progressLabelEl = rootEl.querySelector("[data-upload-progress-label]");
    var clearBtn = rootEl.querySelector("[data-upload-clear]");

    var selectedFile = null;
    var dragDepth = 0;
    var activeXhr = null;

    function announceGlobal(text, priority) {
      if (
        typeof window !== "undefined" &&
        window.Traffic &&
        typeof window.Traffic.announce === "function"
      ) {
        window.Traffic.announce(text, priority || "polite", { force: true });
      }
    }

    function setMessage(text, isError) {
      var safeText = text ? String(text) : "";
      if (messageEl) {
        messageEl.textContent = safeText;
        if (messageEl.classList) {
          messageEl.classList.toggle("is-error", Boolean(isError && safeText));
          messageEl.classList.toggle("is-success", Boolean(!isError && safeText));
        }
      }
      if (rootEl.classList) {
        rootEl.classList.toggle("is-error", Boolean(isError && safeText));
      }
      if (dropzone && dropzone.setAttribute && dropzone.removeAttribute) {
        if (isError && safeText) {
          dropzone.setAttribute("aria-invalid", "true");
        } else {
          dropzone.removeAttribute("aria-invalid");
        }
      }
      if (safeText) {
        announceGlobal(safeText, isError ? "assertive" : "polite");
      }
    }

    function setDragActive(active) {
      if (dropzone && dropzone.classList) {
        dropzone.classList.toggle("is-dragover", Boolean(active));
        dropzone.classList.toggle("dragover", Boolean(active));
      }
      if (rootEl.classList) {
        rootEl.classList.toggle("is-dragover", Boolean(active));
      }
      if (dropzone && dropzone.setAttribute) {
        dropzone.setAttribute("data-drag-active", active ? "true" : "false");
      }
    }

    function updateProgress(percent, statusText) {
      var numeric = Number(percent);
      var clamped = Number.isFinite(numeric) ? Math.max(0, Math.min(100, numeric)) : 0;
      var rounded = Math.round(clamped);
      var valueText = statusText ? String(statusText) : rounded + "%";

      if (progressWrap && progressWrap.classList) {
        progressWrap.classList.remove("hidden");
      }
      if (progressEl) {
        if (String(progressEl.tagName || "").toUpperCase() === "PROGRESS") {
          progressEl.value = rounded;
          progressEl.max = 100;
        }
        if (progressEl.setAttribute) {
          progressEl.setAttribute("aria-valuemin", "0");
          progressEl.setAttribute("aria-valuemax", "100");
          progressEl.setAttribute("aria-valuenow", String(rounded));
          progressEl.setAttribute("aria-valuetext", valueText);
        }
        progressEl.textContent = rounded + "%";
      }
      if (progressBarEl && progressBarEl.style) {
        progressBarEl.style.width = clamped + "%";
      }
      if (progressLabelEl) {
        progressLabelEl.textContent = valueText;
      }
      return rounded;
    }

    function resetProgress() {
      if (progressWrap && progressWrap.classList) {
        progressWrap.classList.add("hidden");
      }
      if (progressEl) {
        if (String(progressEl.tagName || "").toUpperCase() === "PROGRESS") {
          progressEl.value = 0;
          progressEl.max = 100;
        }
        if (progressEl.setAttribute) {
          progressEl.setAttribute("aria-valuenow", "0");
          progressEl.setAttribute("aria-valuetext", "0%");
        }
        progressEl.textContent = "0%";
      }
      if (progressBarEl && progressBarEl.style) {
        progressBarEl.style.width = "0%";
      }
      if (progressLabelEl) {
        progressLabelEl.textContent = "0%";
      }
    }

    function renderPreview(file, formattedSize) {
      if (!previewEl) return;
      if (!file) {
        if (previewEl.classList) previewEl.classList.add("hidden");
        if (fileNameEl) fileNameEl.textContent = "No file selected";
        if (fileSizeEl) fileSizeEl.textContent = "";
        if (fileTypeEl) fileTypeEl.textContent = "";
        return;
      }
      var ext = extractExtension(file.name);
      if (fileNameEl) fileNameEl.textContent = file.name;
      if (fileSizeEl) fileSizeEl.textContent = formattedSize;
      if (fileTypeEl) {
        fileTypeEl.textContent = ext ? ext.slice(1).toUpperCase() : "VIDEO";
      }
      if (previewEl.classList) previewEl.classList.remove("hidden");
    }

    function syncInputFile(file) {
      if (!input || !file) return;
      if (typeof DataTransfer === "function") {
        try {
          var dt = new DataTransfer();
          dt.items.add(file);
          input.files = dt.files;
        } catch (_err) {
          // Ignore in environments where input.files is read-only.
        }
      }
    }

    function handleFile(file) {
      var result = validateVideoFile(file, {
        allowedExtensions: allowedExtensions,
        maxBytes: maxBytes,
      });
      if (!result.valid) {
        selectedFile = null;
        renderPreview(null, "0 B");
        setMessage(result.error, true);
        if (typeof opts.onError === "function") {
          opts.onError(result.error, file);
        }
        return result;
      }

      selectedFile = file;
      renderPreview(file, result.formattedSize);
      setMessage(
        "Selected " + file.name + " (" + result.formattedSize + "). Ready to upload.",
        false
      );
      if (typeof opts.onFileSelected === "function") {
        opts.onFileSelected(file, result);
      }
      return result;
    }

    function clearSelection() {
      if (activeXhr && typeof activeXhr.abort === "function") {
        activeXhr.abort();
        activeXhr = null;
      }
      selectedFile = null;
      if (input) {
        try {
          input.value = "";
        } catch (_err) {
          // Ignore if input value cannot be cleared in mock environments.
        }
      }
      renderPreview(null, "0 B");
      resetProgress();
      setMessage("File selection cleared.", false);
      if (rootEl.classList) {
        rootEl.classList.remove("is-success");
        rootEl.classList.remove("is-error");
      }
      if (typeof opts.onClear === "function") {
        opts.onClear();
      }
    }

    function openPicker() {
      if (input && typeof input.click === "function") {
        input.click();
      }
    }

    function uploadFile(fileOverride, uploadOpts) {
      var targetFile = fileOverride || selectedFile;
      var validation = validateVideoFile(targetFile, {
        allowedExtensions: allowedExtensions,
        maxBytes: maxBytes,
      });
      if (!validation.valid) {
        setMessage(validation.error, true);
        return Promise.reject(new Error(validation.error));
      }

      var cfg = uploadOpts && typeof uploadOpts === "object" ? uploadOpts : {};
      var url = cfg.url || uploadUrl;
      var csrfToken = readCsrfToken(rootEl, cfg.csrfToken ? { csrfToken: cfg.csrfToken } : opts);
      var createXHR =
        typeof cfg.createXHR === "function"
          ? cfg.createXHR
          : typeof opts.createXHR === "function"
            ? opts.createXHR
            : function () {
                return new XMLHttpRequest();
              };

      return new Promise(function (resolve, reject) {
        var xhr = createXHR();
        activeXhr = xhr;
        updateProgress(0, "Uploading 0%");
        setMessage("Uploading " + targetFile.name + "...", false);

        if (xhr.upload && typeof xhr.upload.addEventListener === "function") {
          xhr.upload.addEventListener("progress", function (evt) {
            if (evt && evt.lengthComputable && evt.total > 0) {
              var pct = (evt.loaded / evt.total) * 100;
              updateProgress(pct, "Uploading " + Math.round(pct) + "%");
              if (typeof opts.onProgress === "function") {
                opts.onProgress(Math.round(pct), evt);
              }
            }
          });
        }

        function onLoad() {
          activeXhr = null;
          var parsed = {};
          if (xhr.responseText) {
            try {
              parsed = JSON.parse(xhr.responseText);
            } catch (_parseErr) {
              parsed = {};
            }
          }
          if (xhr.status >= 200 && xhr.status < 300) {
            updateProgress(100, "Upload complete (100%)");
            if (rootEl.classList) rootEl.classList.add("is-success");
            setMessage("Upload complete.", false);
            if (typeof opts.onSuccess === "function") {
              opts.onSuccess(parsed, xhr);
            }
            resolve(parsed);
          } else {
            var errMsg =
              (parsed && parsed.error) || "Upload failed (HTTP " + xhr.status + ").";
            setMessage(errMsg, true);
            if (typeof opts.onError === "function") {
              opts.onError(errMsg, targetFile);
            }
            reject(new Error(errMsg));
          }
        }

        function onError() {
          activeXhr = null;
          var errMsg = "Network error while uploading video.";
          setMessage(errMsg, true);
          if (typeof opts.onError === "function") {
            opts.onError(errMsg, targetFile);
          }
          reject(new Error(errMsg));
        }

        function onAbort() {
          activeXhr = null;
          var errMsg = "Upload cancelled.";
          setMessage(errMsg, true);
          reject(new Error(errMsg));
        }

        if (typeof xhr.addEventListener === "function") {
          xhr.addEventListener("load", onLoad);
          xhr.addEventListener("error", onError);
          xhr.addEventListener("abort", onAbort);
        } else {
          xhr.onload = onLoad;
          xhr.onerror = onError;
          xhr.onabort = onAbort;
        }

        xhr.open("POST", url, true);
        if (typeof xhr.setRequestHeader === "function") {
          xhr.setRequestHeader("Accept", "application/json");
          if (csrfToken) {
            xhr.setRequestHeader("X-CSRF-Token", csrfToken);
          }
        }

        var formData =
          typeof FormData === "function" ? new FormData() : { fields: {} };
        if (typeof formData.append === "function") {
          formData.append(fieldName, targetFile);
          if (csrfToken) {
            formData.append("csrf_token", csrfToken);
          }
        } else {
          formData.fields[fieldName] = targetFile;
        }

        xhr.send(formData);
      });
    }

    function onDragEnter(e) {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      dragDepth += 1;
      setDragActive(true);
    }

    function onDragOver(e) {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      if (e && e.dataTransfer) {
        e.dataTransfer.dropEffect = "copy";
      }
      setDragActive(true);
    }

    function onDragLeave(e) {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) {
        setDragActive(false);
      }
    }

    function onDrop(e) {
      if (e && typeof e.preventDefault === "function") e.preventDefault();
      dragDepth = 0;
      setDragActive(false);
      var files = e && e.dataTransfer && e.dataTransfer.files;
      if (files && files.length > 0) {
        var file = files[0];
        var res = handleFile(file);
        if (res.valid) {
          syncInputFile(file);
        }
      }
    }

    function onKeyDown(e) {
      if (!e) return;
      var key = e.key;
      if (key !== "Enter" && key !== " " && key !== "Spacebar") return;
      if (clearBtn && e.target === clearBtn) return;
      if (typeof e.preventDefault === "function") e.preventDefault();
      openPicker();
    }

    function onClick(e) {
      if (e && input && e.target === input) return;
      if (e && clearBtn && e.target === clearBtn) return;
      openPicker();
    }

    function onInputChange() {
      var files = input && input.files;
      if (files && files.length > 0) {
        handleFile(files[0]);
      }
    }

    function onClearClick(e) {
      if (e && typeof e.stopPropagation === "function") e.stopPropagation();
      clearSelection();
      if (dropzone && typeof dropzone.focus === "function") {
        dropzone.focus();
      }
    }

    if (dropzone && typeof dropzone.addEventListener === "function") {
      dropzone.addEventListener("dragenter", onDragEnter);
      dropzone.addEventListener("dragover", onDragOver);
      dropzone.addEventListener("dragleave", onDragLeave);
      dropzone.addEventListener("drop", onDrop);
      dropzone.addEventListener("keydown", onKeyDown);
      dropzone.addEventListener("click", onClick);
    }
    if (input && typeof input.addEventListener === "function") {
      input.addEventListener("change", onInputChange);
    }
    if (clearBtn && typeof clearBtn.addEventListener === "function") {
      clearBtn.addEventListener("click", onClearClick);
    }

    function destroy() {
      if (dropzone && typeof dropzone.removeEventListener === "function") {
        dropzone.removeEventListener("dragenter", onDragEnter);
        dropzone.removeEventListener("dragover", onDragOver);
        dropzone.removeEventListener("dragleave", onDragLeave);
        dropzone.removeEventListener("drop", onDrop);
        dropzone.removeEventListener("keydown", onKeyDown);
        dropzone.removeEventListener("click", onClick);
      }
      if (input && typeof input.removeEventListener === "function") {
        input.removeEventListener("change", onInputChange);
      }
      if (clearBtn && typeof clearBtn.removeEventListener === "function") {
        clearBtn.removeEventListener("click", onClearClick);
      }
    }

    return {
      getFile: function () {
        return selectedFile;
      },
      selectFile: handleFile,
      validate: function (file) {
        return validateVideoFile(file, {
          allowedExtensions: allowedExtensions,
          maxBytes: maxBytes,
        });
      },
      clear: clearSelection,
      setProgress: updateProgress,
      resetProgress: resetProgress,
      upload: uploadFile,
      destroy: destroy,
    };
  }

  function autoInit() {
    if (typeof document === "undefined" || !document.querySelectorAll) return;
    var regions = document.querySelectorAll('[data-upload-enhancer="auto"]');
    for (var i = 0; i < regions.length; i += 1) {
      initUploadDropzone(regions[i]);
    }
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", autoInit);
    } else {
      autoInit();
    }
  }

  return {
    DEFAULT_ALLOWED_EXTENSIONS: DEFAULT_ALLOWED_EXTENSIONS,
    DEFAULT_MAX_BYTES: DEFAULT_MAX_BYTES,
    formatBytes: formatBytes,
    extractExtension: extractExtension,
    validateVideoFile: validateVideoFile,
    initUploadDropzone: initUploadDropzone,
  };
});
