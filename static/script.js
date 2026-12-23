/* ==========================================================================
   IC-FCSEE 2027 – Digital Photo Experience Booth Frontend Script
   Supports: Webcam capture, Photo upload, MULTI-FRAME selection,
             Live Canvas preview switcher, Multi-PNG generation & export,
             QRCode.js mobile batch & single download links.
   ========================================================================== */

(function () {
  "use strict";

  const state = {
    step: 1,
    stream: null,
    facingMode: "user",
    capturedDataUrl: null,
    capturedImage: null,
    frames: Array.isArray(window.INITIAL_FRAMES) ? window.INITIAL_FRAMES : [],
    frameImageCache: {},
    selectedFrameIds: [],   // Multi-select array of frame IDs
    activePreviewFrameId: null, // Which selected frame is currently shown on the canvas preview
    participantName: "",
    generatedBatch: null,   // Response from /api/generate-batch
    selectedIncomingFilename: null,
    knownIncomingSet: new Set(),
    incomingInitialized: false,
    incomingTimer: null,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function showToast(message, duration = 2600) {
    const toast = el("toast");
    if (!toast) return;
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => toast.classList.remove("show"), duration);
  }

  function setAlert(id, message, type = "error") {
    const box = el(id);
    if (!box) return;
    if (!message) {
      box.style.display = "none";
      box.textContent = "";
      return;
    }
    box.className = `alert-box alert-${type}`;
    box.textContent = message;
    box.style.display = "block";
  }

  function getSelectedFrames() {
    const idSet = new Set(state.selectedFrameIds);
    return state.frames.filter((f) => idSet.has(f.id));
  }

  function getActivePreviewFrame() {
    const selected = getSelectedFrames();
    if (!selected.length) return state.frames[0] || null;
    const match = selected.find((f) => f.id === state.activePreviewFrameId);
    return match || selected[0];
  }

  function loadImage(src) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.crossOrigin = "anonymous";
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error(`Failed to load image: ${src}`));
      img.src = src;
    });
  }

  async function getFrameImage(frame) {
    const key = `${frame.id}:${frame.filename}:${frame.url}`;
    if (state.frameImageCache[key]) return state.frameImageCache[key];
    const img = await loadImage(frame.url);
    state.frameImageCache[key] = img;
    return img;
  }

  // ---------- Step Navigation ----------
  function goToStep(stepNum) {
    if (stepNum > 1 && !state.capturedImage) {
      showToast("Please capture or upload a photograph first.");
      return;
    }
    if (stepNum > 2 && state.selectedFrameIds.length === 0) {
      showToast("Please select at least one frame.");
      return;
    }
    if (stepNum === 4 && !state.generatedBatch) {
      showToast("Click 'Generate My Photo(s)' first.");
      return;
    }

    if (stepNum !== 1 && state.stream) {
      stopCamera();
    }

    state.step = stepNum;
    document.querySelectorAll(".booth-step").forEach((sec) => {
      sec.classList.toggle("active", Number(sec.dataset.step) === stepNum);
    });

    document.querySelectorAll(".step-pill").forEach((pill) => {
      const n = Number(pill.dataset.step);
      pill.classList.remove("active", "completed");
      if (n === stepNum) pill.classList.add("active");
      else if (n < stepNum) pill.classList.add("completed");
    });

    if (stepNum === 2) {
      renderFrameGallery();
      renderPreviewTabs("framePreviewTabs", "framePreviewCanvas", false);
      renderPreviewCanvas("framePreviewCanvas", false);
    } else if (stepNum === 3) {
      updateGenerateButtonText();
      renderPreviewTabs("namePreviewTabs", "namePreviewCanvas", true);
      renderPreviewCanvas("namePreviewCanvas", true);
      const input = el("participantNameInput");
      if (input) input.focus();
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // ---------- Camera Module ----------
  async function openCamera() {
    setAlert("cameraAlert", "");
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setAlert(
        "cameraAlert",
        "Camera access is unavailable in this browser or URL. Use HTTPS or http://127.0.0.1:5000, or click 'Upload Photo'.",
        "warning"
      );
      return;
    }

    stopCamera();

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: state.facingMode,
          width: { ideal: 1280 },
          height: { ideal: 960 },
        },
        audio: false,
      });

      state.stream = stream;
      state.capturedDataUrl = null;
      state.capturedImage = null;

      const video = el("cameraVideo");
      video.srcObject = stream;
      video.classList.toggle("mirrored", state.facingMode === "user");
      video.style.display = "block";
      el("capturedPreview").style.display = "none";
      el("cameraPlaceholder").style.display = "none";

      el("openCameraBtn").style.display = "none";
      el("captureBtn").style.display = "inline-flex";
      el("switchCameraBtn").style.display = "inline-flex";
      el("retakeBtn").style.display = "none";
      el("toFramesBtn").disabled = true;

      await video.play();
    } catch (err) {
      let msg = "Could not open camera. Please check camera permissions or use Upload Photo.";
      if (err.name === "NotAllowedError" || err.name === "PermissionDeniedError") {
        msg = "Camera permission was denied. Please allow camera access in your browser address bar and try again.";
      } else if (err.name === "NotFoundError" || err.name === "DevicesNotFoundError") {
        msg = "No webcam was detected on this device. You can upload an existing photograph instead.";
      }
      setAlert("cameraAlert", msg, "error");
    }
  }

  function stopCamera() {
    if (state.stream) {
      state.stream.getTracks().forEach((track) => track.stop());
      state.stream = null;
    }
    const video = el("cameraVideo");
    if (video) video.srcObject = null;
  }

  async function switchCamera() {
    state.facingMode = state.facingMode === "user" ? "environment" : "user";
    await openCamera();
  }

  async function capturePhoto() {
    const video = el("cameraVideo");
    if (!video || !state.stream || !video.videoWidth) {
      showToast("Camera is not ready yet.");
      return;
    }

    const flash = el("shutterFlash");
    if (flash) {
      flash.classList.remove("flash");
      void flash.offsetWidth;
      flash.classList.add("flash");
    }

    const tempCanvas = document.createElement("canvas");
    tempCanvas.width = video.videoWidth;
    tempCanvas.height = video.videoHeight;
    const ctx = tempCanvas.getContext("2d");
    // Preserve original unedited photograph (no filters, no face modifications)
    ctx.drawImage(video, 0, 0, tempCanvas.width, tempCanvas.height);

    const dataUrl = tempCanvas.toDataURL("image/png");
    state.capturedDataUrl = dataUrl;
    state.capturedImage = await loadImage(dataUrl);
    state.generatedBatch = null;

    stopCamera();
    showCapturedPreview(dataUrl);
    showToast("Photo captured!");
  }

  function retakePhoto() {
    state.capturedDataUrl = null;
    state.capturedImage = null;
    state.generatedBatch = null;
    el("capturedPreview").style.display = "none";
    el("toFramesBtn").disabled = true;
    el("retakeBtn").style.display = "none";
    openCamera();
  }

  function handleFileUpload(event) {
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      setAlert("cameraAlert", "Please select a valid image file (JPG, PNG, or WebP).", "error");
      event.target.value = "";
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      setAlert("cameraAlert", "Image file is too large. Please choose a photo under 20 MB.", "error");
      event.target.value = "";
      return;
    }

    setAlert("cameraAlert", "");
    const reader = new FileReader();
    reader.onload = async (e) => {
      try {
        const dataUrl = e.target.result;
        state.capturedImage = await loadImage(dataUrl);
        state.capturedDataUrl = dataUrl;
        state.generatedBatch = null;
        stopCamera();
        showCapturedPreview(dataUrl);
        showToast("Photograph uploaded successfully!");
      } catch (_) {
        setAlert("cameraAlert", "Could not read that image file. Please try another photo.", "error");
      }
    };
    reader.readAsDataURL(file);
    event.target.value = "";
  }

  function showCapturedPreview(dataUrl) {
    const preview = el("capturedPreview");
    preview.src = dataUrl;
    preview.style.display = "block";
    el("cameraVideo").style.display = "none";
    el("cameraPlaceholder").style.display = "none";

    el("openCameraBtn").style.display = "inline-flex";
    el("openCameraBtn").textContent = "📷 Open Camera";
    el("captureBtn").style.display = "none";
    el("switchCameraBtn").style.display = "none";
    el("retakeBtn").style.display = "inline-flex";
    el("toFramesBtn").disabled = false;
  }

  // ---------- Multi-Frame Selection ----------
  function updateSelectionUI() {
    const count = state.selectedFrameIds.length;
    const badge = el("selectedCountBadge");
    if (badge) {
      badge.textContent = count === 1 ? "1 frame selected" : `${count} frames selected`;
    }
    const nextBtn = el("toNameBtn");
    if (nextBtn) {
      nextBtn.disabled = count === 0;
      nextBtn.textContent = count > 1 ? `Next: Name & WhatsApp (${count}) →` : "Next: Name & WhatsApp →";
    }
    const previewLabel = el("selectedFrameLabel");
    const active = getActivePreviewFrame();
    if (previewLabel && active) {
      previewLabel.textContent = `Previewing: ${active.name}`;
    }
    updateGenerateButtonText();
  }

  function updateGenerateButtonText() {
    const btn = el("generatePhotoBtn");
    if (!btn) return;
    const count = state.selectedFrameIds.length;
    if (window.WHATSAPP_API_CONFIGURED) {
      btn.textContent =
        count > 1 ? `💬 Generate & Send All ${count} Photos to WhatsApp` : "💬 Generate & Send to WhatsApp";
    } else {
      btn.textContent =
        count > 1 ? `💬 Generate All ${count} Photos & Send on WhatsApp` : "💬 Generate Photo & Send on WhatsApp";
    }
  }

  function renderPreviewTabs(tabsId, canvasId, includeName) {
    const container = el(tabsId);
    if (!container) return;
    const selected = getSelectedFrames();
    container.innerHTML = "";
    if (selected.length <= 1) return;

    selected.forEach((frame) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "preview-tab" + (getActivePreviewFrame().id === frame.id ? " active" : "");
      btn.textContent = frame.name;
      btn.addEventListener("click", () => {
        state.activePreviewFrameId = frame.id;
        container.querySelectorAll(".preview-tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const label = el("selectedFrameLabel");
        if (label && canvasId === "framePreviewCanvas") {
          label.textContent = `Previewing: ${frame.name}`;
        }
        renderPreviewCanvas(canvasId, includeName);
      });
      container.appendChild(btn);
    });
  }

  function renderFrameGallery() {
    const grid = el("frameGalleryGrid");
    if (!grid) return;
    grid.innerHTML = "";

    if (!state.frames.length) {
      grid.innerHTML = `<div class="empty-state">No active frames are available. Ask an admin to activate or upload a frame.</div>`;
      el("toNameBtn").disabled = true;
      return;
    }

    // Prune any removed frame IDs; select first frame by default if empty
    const validIds = new Set(state.frames.map((f) => f.id));
    state.selectedFrameIds = state.selectedFrameIds.filter((id) => validIds.has(id));
    if (state.selectedFrameIds.length === 0) {
      state.selectedFrameIds = [state.frames[0].id];
      state.activePreviewFrameId = state.frames[0].id;
    }

    state.frames.forEach((frame) => {
      const isSelected = state.selectedFrameIds.includes(frame.id);
      const card = document.createElement("div");
      card.className = "frame-card" + (isSelected ? " selected" : "");
      card.setAttribute("role", "checkbox");
      card.setAttribute("aria-checked", isSelected ? "true" : "false");
      card.setAttribute("tabindex", "0");

      const check = document.createElement("span");
      check.className = "frame-check";
      check.textContent = "✓";

      const img = document.createElement("img");
      img.src = frame.url;
      img.alt = frame.name;
      img.loading = "lazy";

      const title = document.createElement("div");
      title.className = "frame-card-title";
      title.textContent = frame.name;

      card.append(check, img, title);

      const toggleHandler = () => {
        state.generatedBatch = null;
        const idx = state.selectedFrameIds.indexOf(frame.id);
        if (idx >= 0) {
          state.selectedFrameIds.splice(idx, 1);
          card.classList.remove("selected");
          card.setAttribute("aria-checked", "false");
          if (state.activePreviewFrameId === frame.id) {
            state.activePreviewFrameId = state.selectedFrameIds[0] || null;
          }
        } else {
          state.selectedFrameIds.push(frame.id);
          state.activePreviewFrameId = frame.id;
          card.classList.add("selected");
          card.setAttribute("aria-checked", "true");
        }
        updateSelectionUI();
        renderPreviewTabs("framePreviewTabs", "framePreviewCanvas", false);
        renderPreviewCanvas("framePreviewCanvas", false);
      };

      card.addEventListener("click", toggleHandler);
      card.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          toggleHandler();
        }
      });

      grid.appendChild(card);
    });

    updateSelectionUI();
  }

  function selectAllFrames() {
    state.selectedFrameIds = state.frames.map((f) => f.id);
    if (state.selectedFrameIds.length && !state.activePreviewFrameId) {
      state.activePreviewFrameId = state.selectedFrameIds[0];
    }
    state.generatedBatch = null;
    renderFrameGallery();
    renderPreviewTabs("framePreviewTabs", "framePreviewCanvas", false);
    renderPreviewCanvas("framePreviewCanvas", false);
    showToast(`Selected all ${state.selectedFrameIds.length} frames!`);
  }

  function clearSelectedFrames() {
    state.selectedFrameIds = [];
    state.activePreviewFrameId = null;
    state.generatedBatch = null;
    document.querySelectorAll("#frameGalleryGrid .frame-card").forEach((c) => {
      c.classList.remove("selected");
      c.setAttribute("aria-checked", "false");
    });
    updateSelectionUI();
    renderPreviewTabs("framePreviewTabs", "framePreviewCanvas", false);
  }

  // ---------- HTML5 Canvas Compositing ----------
  function traceRoundedRect(ctx, x, y, w, h, r) {
    const radius = Math.max(0, Math.min(r || 0, Math.min(w, h) / 2));
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.lineTo(x + w - radius, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
    ctx.lineTo(x + w, y + h - radius);
    ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
    ctx.lineTo(x + radius, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.closePath();
  }

  function drawPhotoCover(ctx, img, pa) {
    ctx.save();
    traceRoundedRect(ctx, pa.x, pa.y, pa.width, pa.height, pa.border_radius || 0);
    ctx.clip();

    const imgRatio = img.naturalWidth / img.naturalHeight;
    const boxRatio = pa.width / pa.height;

    let drawW, drawH, drawX, drawY;
    if (imgRatio > boxRatio) {
      drawH = pa.height;
      drawW = drawH * imgRatio;
      drawX = pa.x - (drawW - pa.width) / 2;
      drawY = pa.y;
    } else {
      drawW = pa.width;
      drawH = drawW / imgRatio;
      drawX = pa.x;
      drawY = pa.y - (drawH - pa.height) * 0.35;
    }

    ctx.drawImage(img, drawX, drawY, drawW, drawH);
    ctx.restore();
  }

  function drawParticipantName(ctx, name, na) {
    if (!name || !na) return;
    const text = name.trim();
    if (!text) return;

    const maxWidth = na.max_width || 900;
    const weight = na.font_weight || "700";
    const family = na.font_family || "'Inter', 'Segoe UI', Arial, sans-serif";
    let fontSize = na.font_size || 46;

    ctx.save();
    ctx.textAlign = na.align || "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = na.color || "#FFD166";
    ctx.font = `${weight} ${fontSize}px ${family}`;

    while (fontSize > 20 && ctx.measureText(text).width > maxWidth) {
      fontSize -= 2;
      ctx.font = `${weight} ${fontSize}px ${family}`;
    }

    ctx.shadowColor = "rgba(0, 0, 0, 0.55)";
    ctx.shadowBlur = 10;
    ctx.shadowOffsetY = 2;
    ctx.fillText(text, na.x, na.y);
    ctx.restore();
  }

  async function drawComposite(canvas, frame, includeName) {
    const photo = state.capturedImage;
    if (!canvas || !frame || !photo) return;

    const frameImg = await getFrameImage(frame);
    const width = frame.canvas_width || frameImg.naturalWidth || 1200;
    const height = frame.canvas_height || frameImg.naturalHeight || 1500;

    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, width, height);

    if (frame.layer_order === "photo_on_top") {
      ctx.drawImage(frameImg, 0, 0, width, height);
      drawPhotoCover(ctx, photo, frame.photo_area);
    } else {
      drawPhotoCover(ctx, photo, frame.photo_area);
      ctx.drawImage(frameImg, 0, 0, width, height);
    }

    if (includeName) {
      const displayText = state.participantName.trim() || "Your Full Name";
      drawParticipantName(ctx, displayText, frame.name_area);
    }
  }

  async function renderPreviewCanvas(canvasId, includeName) {
    const canvas = el(canvasId);
    const frame = getActivePreviewFrame();
    if (!canvas || !frame) return;
    try {
      await drawComposite(canvas, frame, includeName);
    } catch (_) {
      showToast("Error loading frame image.");
    }
  }

  // ---------- Generate ALL Selected Framed PNGs & Send via WhatsApp ----------
  async function generateFinalPhotos() {
    setAlert("generateAlert", "");
    const nameInput = el("participantNameInput");
    const waInput = el("whatsappNumberInput");
    const formatSelect = el("sendFormatSelect");
    const name = (nameInput.value || "").trim();
    const waRaw = (waInput ? waInput.value : "").trim();
    const sendFormat = formatSelect ? formatSelect.value : "image";

    if (!name) {
      setAlert("generateAlert", "Please enter the participant's full name before generating.", "warning");
      nameInput.focus();
      return;
    }

    const digits = waRaw.replace(/\D+/g, "");
    if (!waRaw || digits.length < 10 || digits.length > 15) {
      setAlert(
        "generateAlert",
        `Please enter a valid WhatsApp number (e.g., 9876543210 or +${window.WHATSAPP_DEFAULT_CC || "91"} 9876543210).`,
        "warning"
      );
      if (waInput) waInput.focus();
      return;
    }

    const selectedFrames = getSelectedFrames();
    if (!state.capturedImage || !selectedFrames.length) {
      setAlert("generateAlert", "Please capture/upload a photo and select at least one frame.", "error");
      return;
    }

    state.participantName = name;
    const consent = el("archiveConsent") ? Boolean(el("archiveConsent").checked) : true;
    const btn = el("generatePhotoBtn");
    btn.disabled = true;

    try {
      const items = [];
      for (let i = 0; i < selectedFrames.length; i++) {
        const frame = selectedFrames[i];
        btn.textContent = `Generating ${i + 1} of ${selectedFrames.length} (${frame.name})...`;
        const exportCanvas = document.createElement("canvas");
        await drawComposite(exportCanvas, frame, true);
        items.push({
          frame_id: frame.id,
          image_data: exportCanvas.toDataURL("image/png"),
        });
      }

      btn.textContent = window.WHATSAPP_API_CONFIGURED
        ? "Sending High-Clarity Image(s) to WhatsApp..."
        : "Saving High-Clarity Photo(s)...";

      const response = await fetch("/api/generate-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          participant_name: name,
          whatsapp_number: waRaw,
          send_format: sendFormat,
          archive_consent: consent,
          items,
        }),
      });

      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.error || "Could not save photographs.");
      }

      state.generatedBatch = data;
      showResultStep(data);
      goToStep(4);

      if (data.whatsapp_delivery && data.whatsapp_delivery.status === "sent") {
        showToast(`✔ Sent ${data.count} high-clarity image(s) to ${data.whatsapp_display}!`, 3500);
      } else {
        showToast("Ready! Tap 'Open WhatsApp & Send' to deliver.", 3200);
      }
    } catch (err) {
      setAlert("generateAlert", err.message || "Something went wrong while generating.", "error");
    } finally {
      btn.disabled = false;
      updateGenerateButtonText();
    }
  }

  function updateWhatsappStatusUI(data) {
    const recipient = el("waRecipientText");
    const statusBox = el("waStatusBox");
    const openBtn = el("waOpenChatBtn");
    const pageLink = el("resultPageLink");
    const heading = el("waHeading");

    if (recipient) recipient.textContent = data.whatsapp_display ? `Recipient: ${data.whatsapp_display}` : "";
    if (openBtn) openBtn.href = data.whatsapp_share_url || "#";
    if (pageLink) pageLink.href = data.download_url || "#";

    const d = data.whatsapp_delivery || {};
    if (d.status === "sent") {
      if (heading) heading.textContent = "✔ Sent to WhatsApp!";
      statusBox.className = "alert-box alert-success";
      statusBox.innerHTML =
        `<strong>Delivered automatically!</strong> ${d.sent_count} high-clarity image${d.sent_count > 1 ? "s were" : " was"} sent directly to <strong>${data.whatsapp_display}</strong> on WhatsApp.`;
      if (openBtn) {
        openBtn.textContent = "💬 Open Chat in WhatsApp";
        openBtn.className = "btn btn-outline btn-sm";
      }
    } else if (d.status === "partial") {
      if (heading) heading.textContent = "Partially Sent to WhatsApp";
      statusBox.className = "alert-box alert-warning";
      statusBox.innerHTML =
        `Sent <strong>${d.sent_count} of ${d.total_count}</strong> image(s). ${d.error ? d.error + "<br>" : ""}You can retry below or open WhatsApp manually.`;
      if (openBtn) {
        openBtn.textContent = "💬 Open WhatsApp & Send";
        openBtn.className = "btn btn-whatsapp btn-lg";
      }
    } else if (d.status === "failed") {
      if (heading) heading.textContent = "WhatsApp API Send Failed";
      statusBox.className = "alert-box alert-error";
      statusBox.innerHTML =
        `<strong>Could not auto-send:</strong> ${d.error || "Unknown error"}<br>Tap <strong>Open WhatsApp &amp; Send</strong> below or verify credentials in Admin → WhatsApp Settings.`;
      if (openBtn) {
        openBtn.textContent = "💬 Open WhatsApp & Send";
        openBtn.className = "btn btn-whatsapp btn-lg";
      }
    } else {
      if (heading) heading.textContent = "Send on WhatsApp";
      statusBox.className = "alert-box alert-warning";
      statusBox.innerHTML =
        `Tap <strong>Open WhatsApp &amp; Send</strong> below to send the pre-filled message with the high-clarity download link to <strong>${data.whatsapp_display}</strong>.` +
        `<br><small style="opacity:0.85;">For automatic background image sending directly to chat, add Meta WhatsApp Cloud API keys in <strong>Admin → WhatsApp Settings</strong>.</small>`;
      if (openBtn) {
        openBtn.textContent = "💬 Open WhatsApp & Send";
        openBtn.className = "btn btn-whatsapp btn-lg";
      }
    }
  }

  async function canShareImageFiles() {
    try {
      return Boolean(navigator.canShare && navigator.share);
    } catch (_) {
      return false;
    }
  }

  async function shareActualImages() {
    if (!state.generatedBatch || !state.generatedBatch.photos.length) return;
    const shareBtn = el("waShareFilesBtn");
    const origText = shareBtn.textContent;
    shareBtn.disabled = true;
    shareBtn.textContent = "Preparing HD image(s)...";
    try {
      const files = [];
      for (const p of state.generatedBatch.photos) {
        const resp = await fetch(p.image_url);
        const blob = await resp.blob();
        const safeName = `${(p.participant_name || "ICFCSEE").replace(/[^A-Za-z0-9]+/g, "-")}-${(p.frame_name || "frame").replace(/[^A-Za-z0-9]+/g, "-")}.png`;
        files.push(new File([blob], safeName, { type: "image/png" }));
      }
      if (navigator.canShare && navigator.canShare({ files })) {
        await navigator.share({
          title: `IC-FCSEE 2027 – ${state.generatedBatch.participant_name}`,
          text: `Proud Participant of IC-FCSEE 2027 — ${state.generatedBatch.participant_name}`,
          files,
        });
        showToast("Shared!");
      } else {
        showToast("Direct file sharing isn't supported in this browser. Use 'Open WhatsApp & Send' or Download PNG.");
      }
    } catch (err) {
      if (err && err.name !== "AbortError") {
        showToast("Could not open share sheet.");
      }
    } finally {
      shareBtn.disabled = false;
      shareBtn.textContent = origText;
    }
  }

  async function resendBatchToWhatsapp() {
    if (!state.generatedBatch) return;
    const input = el("resendWhatsappInput");
    const msg = el("resendStatusMsg");
    const btn = el("resendWhatsappBtn");
    const num = (input.value || "").trim();
    if (!num) {
      msg.style.color = "#fda4af";
      msg.textContent = "Enter a WhatsApp number first.";
      input.focus();
      return;
    }
    btn.disabled = true;
    msg.style.color = "var(--cyan-soft)";
    msg.textContent = "Sending...";
    try {
      const formatSelect = el("sendFormatSelect");
      const resp = await fetch("/api/whatsapp/send", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          batch_id: state.generatedBatch.batch_id,
          whatsapp_number: num,
          send_format: formatSelect ? formatSelect.value : "image",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || "Send failed.");
      state.generatedBatch.whatsapp_number = data.whatsapp_number;
      state.generatedBatch.whatsapp_display = data.whatsapp_display;
      state.generatedBatch.whatsapp_share_url = data.whatsapp_share_url;
      state.generatedBatch.whatsapp_delivery = data.whatsapp_delivery;
      updateWhatsappStatusUI(state.generatedBatch);
      input.value = "";
      if (data.whatsapp_delivery.status === "sent") {
        msg.style.color = "var(--emerald-bright)";
        msg.textContent = `✔ Sent directly to ${data.whatsapp_display}!`;
      } else {
        msg.style.color = "var(--gold-bright)";
        msg.textContent = `Prepared for ${data.whatsapp_display}. Tap 'Open WhatsApp & Send'.`;
      }
    } catch (err) {
      msg.style.color = "#fda4af";
      msg.textContent = err.message || "Could not send.";
    } finally {
      btn.disabled = false;
    }
  }

  async function showResultStep(data) {
    const grid = el("generatedResultsGrid");
    grid.innerHTML = "";

    el("resultHeadingCount").textContent =
      data.count > 1
        ? `${data.count} High-Clarity Conference Photos Ready!`
        : "Your Conference Memory Is Ready!";

    data.photos.forEach((p) => {
      const card = document.createElement("div");
      card.className = "result-item-card";

      const img = document.createElement("img");
      img.src = p.image_url;
      img.alt = `${p.participant_name} – ${p.frame_name}`;

      const title = document.createElement("div");
      title.className = "result-item-title";
      title.textContent = p.frame_name;

      const actions = document.createElement("div");
      actions.className = "result-item-actions";

      const dl = document.createElement("a");
      dl.href = p.download_file_url;
      dl.className = "btn btn-primary btn-sm";
      dl.style.flex = "1";
      dl.textContent = "⬇ Download PNG";

      const waOne = document.createElement("a");
      waOne.href = p.whatsapp_share_url || data.whatsapp_share_url || "#";
      waOne.target = "_blank";
      waOne.rel = "noopener";
      waOne.className = "btn btn-whatsapp btn-sm";
      waOne.textContent = "💬";
      waOne.title = `Send ${p.frame_name} on WhatsApp`;

      actions.append(dl, waOne);
      card.append(img, title, actions);
      grid.appendChild(card);
    });

    updateWhatsappStatusUI(data);
    el("resendStatusMsg").textContent = "";
    const shareBtn = el("waShareFilesBtn");
    if (shareBtn) {
      shareBtn.style.display = (await canShareImageFiles()) ? "inline-flex" : "none";
    }
  }

  function startNewPhoto() {
    state.capturedDataUrl = null;
    state.capturedImage = null;
    state.generatedBatch = null;
    state.selectedIncomingFilename = null;
    state.participantName = "";
    el("participantNameInput").value = "";
    if (el("whatsappNumberInput")) el("whatsappNumberInput").value = "";
    if (el("resendWhatsappInput")) el("resendWhatsappInput").value = "";
    el("capturedPreview").style.display = "none";
    el("cameraPlaceholder").style.display = "block";
    el("openCameraBtn").style.display = "inline-flex";
    el("captureBtn").style.display = "none";
    el("switchCameraBtn").style.display = "none";
    el("retakeBtn").style.display = "none";
    el("toFramesBtn").disabled = true;
    document.querySelectorAll(".incoming-item").forEach((c) => c.classList.remove("active"));
    setAlert("cameraAlert", "");
    setAlert("generateAlert", "");
    goToStep(1);
    loadIncomingPhotos(true);
  }

  // ---------- Incoming Phone / External Camera Inbox ----------
  async function loadIncomingPhotos(silent = false) {
    const grid = el("incomingGrid");
    if (!grid) return;
    try {
      const resp = await fetch("/api/incoming");
      if (!resp.ok) return;
      const data = await resp.json();
      const photos = Array.isArray(data.photos) ? data.photos : [];

      // Detect newly arrived photos from phone/camera and notify operator
      let newCount = 0;
      const nextSet = new Set();
      photos.forEach((p) => {
        nextSet.add(p.filename);
        if (state.incomingInitialized && !state.knownIncomingSet.has(p.filename)) {
          newCount++;
        }
      });
      state.knownIncomingSet = nextSet;
      state.incomingInitialized = true;

      if (newCount > 0 && state.step === 1) {
        showToast(`📥 ${newCount} new photo${newCount > 1 ? "s" : ""} received from phone/camera!`, 3200);
      }

      renderIncomingGrid(photos);
    } catch (_) {
      if (!silent) showToast("Could not refresh incoming photos.");
    }
  }

  function renderIncomingGrid(photos) {
    const grid = el("incomingGrid");
    if (!grid) return;
    grid.innerHTML = "";

    if (!photos.length) {
      grid.innerHTML = `<div class="incoming-empty">No photos in the camera folder yet. Click <strong>Upload Photo</strong> above or copy photos into the folder shown.</div>`;
      return;
    }

    photos.forEach((p) => {
      const item = document.createElement("div");
      item.className = "incoming-item" + (state.selectedIncomingFilename === p.filename ? " active" : "");
      item.title = `${p.filename} (${p.size_kb} KB) — Click to select`;

      const img = document.createElement("img");
      img.src = p.url;
      img.alt = "Incoming camera photo";
      img.loading = "lazy";

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "incoming-remove";
      removeBtn.textContent = "✕";
      removeBtn.title = "Remove from inbox";
      removeBtn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        try {
          const resp = await fetch(`/api/incoming/${encodeURIComponent(p.filename)}`, { method: "DELETE" });
          if (!resp.ok) return showToast("Could not remove photo.");
          if (state.selectedIncomingFilename === p.filename) {
            state.selectedIncomingFilename = null;
          }
          loadIncomingPhotos(true);
        } catch (_) {
          showToast("Could not remove photo.");
        }
      });

      item.addEventListener("click", async () => {
        try {
          setAlert("cameraAlert", "");
          stopCamera();
          const loaded = await loadImage(p.url);
          state.capturedImage = loaded;
          state.capturedDataUrl = p.url;
          state.selectedIncomingFilename = p.filename;
          state.generatedBatch = null;
          showCapturedPreview(p.url);
          grid.querySelectorAll(".incoming-item").forEach((c) => c.classList.remove("active"));
          item.classList.add("active");
          showToast("Photo loaded! Click 'Next: Choose Frames →'.");
        } catch (_) {
          setAlert("cameraAlert", "Could not load that incoming photo. Please refresh and try again.", "error");
        }
      });

      item.append(img, removeBtn);
      grid.appendChild(item);
    });
  }

  function startIncomingPolling() {
    if (state.incomingTimer) clearInterval(state.incomingTimer);
    loadIncomingPhotos(true);
    state.incomingTimer = setInterval(() => {
      if (state.step === 1 && !document.hidden) {
        loadIncomingPhotos(true);
      }
    }, 2500);
  }

  async function refreshFrames() {
    try {
      const resp = await fetch("/api/frames");
      if (!resp.ok) return;
      const data = await resp.json();
      if (Array.isArray(data.frames)) {
        state.frames = data.frames;
      }
    } catch (_) {
      // Keep server-injected frames
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (!el("boothApp")) return;

    el("openCameraBtn").addEventListener("click", openCamera);
    el("captureBtn").addEventListener("click", capturePhoto);
    el("switchCameraBtn").addEventListener("click", switchCamera);
    el("retakeBtn").addEventListener("click", retakePhoto);
    el("photoUploadInput").addEventListener("change", handleFileUpload);

    el("toFramesBtn").addEventListener("click", async () => {
      await refreshFrames();
      goToStep(2);
    });
    el("selectAllFramesBtn").addEventListener("click", selectAllFrames);
    el("clearFramesBtn").addEventListener("click", clearSelectedFrames);

    el("backToCameraBtn").addEventListener("click", () => goToStep(1));
    el("toNameBtn").addEventListener("click", () => goToStep(3));
    el("backToFramesBtn").addEventListener("click", () => goToStep(2));
    el("generatePhotoBtn").addEventListener("click", generateFinalPhotos);

    el("participantNameInput").addEventListener("input", (e) => {
      state.participantName = e.target.value;
      renderPreviewCanvas("namePreviewCanvas", true);
    });

    el("waShareFilesBtn").addEventListener("click", shareActualImages);
    el("resendWhatsappBtn").addEventListener("click", resendBatchToWhatsapp);
    el("newPhotoBtn").addEventListener("click", startNewPhoto);

    // Incoming Camera Folder Inbox bindings
    el("refreshIncomingBtn").addEventListener("click", () => loadIncomingPhotos(false));
    startIncomingPolling();

    document.querySelectorAll(".step-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        const target = Number(pill.dataset.step);
        if (target < state.step) goToStep(target);
        else if (target === 2 && state.capturedImage) goToStep(2);
        else if (target === 3 && state.capturedImage && state.selectedFrameIds.length) goToStep(3);
      });
    });

    window.addEventListener("beforeunload", stopCamera);
  });
})();
