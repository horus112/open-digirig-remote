/**
 * Dual-mode Spectrum & Waterfall widget:
 * 1. **HF-Scope Mode (`capabilities.rf_spectrum == true`)**:
 *    - Top Panadapter canvas: live 475-bin RF spectrum curve + translucent gradient fill,
 *      kHz/MHz frequency axis, vertical VFO cursor + scaled RX passband highlight.
 *    - Bottom HF Waterfall canvas: 475-bin scrolling transceiver colormap (~10–15 FPS).
 *    - Span selector (±25k / ±50k / ±100k / ±250k) & Ref-Level slider (-20..+20 dB).
 *    - Click-to-Tune (Mouse & Touch) snapping cleanly to current VFO step size.
 * 2. **AF-Audio Mode (universal fallback & selectable tab)**:
 *    - Pure browser-side 0–3500 Hz Audio Waterfall via Web Audio API AnalyserNode
 *      (0 % server CPU load) with live RX passband markers & Auto-Gain.
 */

const AF_MAX_FREQ_HZ = 3500;
const AF_FFT_SIZE = 2048;
const AF_FRAME_INTERVAL_MS = 40; // ~25 FPS
const STORAGE_KEY_ENABLED = "rt95_waterfall_enabled";
const STORAGE_KEY_TAP_TUNE = "rt95_wf_tap_to_tune";
const TAP_TUNE_MAX_DRAG_PX = 8;

/** Precompute 256-entry RGB transceiver waterfall palette. */
function buildColormap() {
  const stops = [
    [0, [5, 10, 22]],       // deep midnight
    [42, [10, 32, 84]],     // dark blue
    [96, [14, 116, 206]],   // bright blue
    [142, [6, 214, 240]],   // cyan
    [184, [132, 240, 128]], // cyan-green
    [214, [250, 204, 21]],  // yellow
    [240, [249, 86, 40]],   // orange-red
    [255, [255, 255, 255]], // peak white
  ];

  const lut = new Uint8ClampedArray(256 * 3);
  for (let i = 0; i < 256; i++) {
    let s0 = stops[0];
    let s1 = stops[stops.length - 1];
    for (let k = 0; k < stops.length - 1; k++) {
      if (i >= stops[k][0] && i <= stops[k + 1][0]) {
        s0 = stops[k];
        s1 = stops[k + 1];
        break;
      }
    }
    const span = Math.max(1, s1[0] - s0[0]);
    const t = (i - s0[0]) / span;
    lut[i * 3] = Math.round(s0[1][0] + (s1[1][0] - s0[1][0]) * t);
    lut[i * 3 + 1] = Math.round(s0[1][1] + (s1[1][1] - s0[1][1]) * t);
    lut[i * 3 + 2] = Math.round(s0[1][2] + (s1[1][2] - s0[1][2]) * t);
  }
  return lut;
}

const COLORMAP = buildColormap();

function decodeBase64Bytes(b64) {
  if (!b64 || typeof b64 !== "string") return null;
  try {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      out[i] = bin.charCodeAt(i);
    }
    return out;
  } catch {
    return null;
  }
}

function computeAfPassbandWindow(passbandHz, mode) {
  const pb = Number(passbandHz);
  if (!Number.isFinite(pb) || pb <= 0) return null;
  const m = String(mode || "").toUpperCase();
  if (m === "CW" || m === "CWR") {
    const half = pb / 2;
    return { lowHz: Math.max(0, 700 - half), highHz: Math.min(AF_MAX_FREQ_HZ, 700 + half) };
  }
  if (
    (m === "DATA-U" || m === "DATA-L" || m === "DATA-USB" || m === "DATA-LSB" || m === "PKTUSB") &&
    pb <= 1200
  ) {
    const half = pb / 2;
    return { lowHz: Math.max(0, 1500 - half), highHz: Math.min(AF_MAX_FREQ_HZ, 1500 + half) };
  }
  if (m === "FM" || m === "NFM" || m === "PKTFM" || m === "AM") {
    return { lowHz: 0, highHz: Math.min(AF_MAX_FREQ_HZ, pb) };
  }
  return { lowHz: 250, highHz: Math.min(AF_MAX_FREQ_HZ, 250 + pb) };
}

function formatPassbandLabel(hz) {
  if (!Number.isFinite(hz) || hz <= 0) return "";
  if (hz >= 1000) {
    return `${(hz / 1000).toFixed(hz % 1000 === 0 ? 1 : 2)} kHz`;
  }
  return `${Math.round(hz)} Hz`;
}

function formatRfAxisFreq(hz) {
  if (!Number.isFinite(hz)) return "—";
  if (hz >= 1_000_000) {
    return `${(hz / 1_000_000).toFixed(3)}`;
  }
  return `${(hz / 1000).toFixed(1)}k`;
}

export class AudioWaterfall {
  constructor({
    // Common
    titleEl,
    bodyEl,
    toggleBtn,
    modeTabsEl,
    tabHfBtn,
    tabAfBtn,
    filterLabelEl,
    // AF Audio Waterfall elements
    afViewEl,
    afToolsEl,
    canvas,
    overlayEl,
    connectBtn,
    autoGainChk,
    gainSlider,
    gainValEl,
    filterBandEl,
    // HF Panadapter + Waterfall elements
    hfViewEl,
    hfToolsEl,
    panCanvas,
    hfWfCanvas,
    hfScaleEl,
    hfHoverEl,
    hfOfflineEl,
    hfSpanGroupEl,
    hfTapTuneBtn,
    hfRefSlider,
    hfRefValEl,
    // Callbacks
    onConnectAudio,
    onClickTune,
    onSpanChange,
    onRefLevelChange,
    getTuningStepHz,
  }) {
    this._titleEl = titleEl;
    this._bodyEl = bodyEl;
    this._toggleBtn = toggleBtn;
    this._modeTabsEl = modeTabsEl;
    this._tabHfBtn = tabHfBtn;
    this._tabAfBtn = tabAfBtn;
    this._filterLabelEl = filterLabelEl;

    // AF elements
    this._afViewEl = afViewEl;
    this._afToolsEl = afToolsEl;
    this._canvas = canvas;
    this._ctx = canvas ? canvas.getContext("2d", { willReadFrequently: false }) : null;
    this._overlayEl = overlayEl;
    this._connectBtn = connectBtn;
    this._autoGainChk = autoGainChk;
    this._gainSlider = gainSlider;
    this._gainValEl = gainValEl;
    this._filterBandEl = filterBandEl;

    // HF elements
    this._hfViewEl = hfViewEl;
    this._hfToolsEl = hfToolsEl;
    this._panCanvas = panCanvas;
    this._panCtx = panCanvas ? panCanvas.getContext("2d") : null;
    this._hfWfCanvas = hfWfCanvas;
    this._hfWfCtx = hfWfCanvas ? hfWfCanvas.getContext("2d", { willReadFrequently: false }) : null;
    this._hfScaleEl = hfScaleEl;
    this._hfHoverEl = hfHoverEl;
    this._hfOfflineEl = hfOfflineEl;
    this._hfSpanGroupEl = hfSpanGroupEl;
    this._hfTapTuneBtn = hfTapTuneBtn;
    this._hfRefSlider = hfRefSlider;
    this._hfRefValEl = hfRefValEl;

    this._onConnectAudio = onConnectAudio;
    this._onClickTune = onClickTune;
    this._onSpanChange = onSpanChange;
    this._onRefLevelChange = onRefLevelChange;
    this._getTuningStepHz = getTuningStepHz || (() => 100);

    // AF Audio graph state
    this._audioCtx = null;
    this._sourceNode = null;
    this._analyser = null;
    this._freqData = null;
    this._rxStream = null;
    this._rafId = null;
    this._lastFrameMs = 0;
    this._rowImage = null;
    this._noiseFloorDb = -82.0;
    this._autoGain = true;
    this._gainOffsetDb = 0;

    // HF Spectrum state
    this._rfSpectrumSupported = false;
    this._activeView = "af"; // "hf" | "af"
    this._lastHfFrame = null;
    this._hfRowImage = null;
    this._vfoHz = null;
    this._halfSpanHz = 50_000;
    this._refLevelDb = 0.0;
    this._draggingRef = false;
    this._refDebounceTimer = null;

    // Shared filter state
    this._passbandHz = 0;
    this._mode = "FM";

    // Restore persisted collapse state (default enabled) and Tap-to-Tune state (default OFF)
    let savedEnabled = true;
    let savedTapTune = false;
    try {
      const raw = localStorage.getItem(STORAGE_KEY_ENABLED);
      if (raw === "0" || raw === "false") savedEnabled = false;
      const rawTap = localStorage.getItem(STORAGE_KEY_TAP_TUNE);
      if (rawTap === "1" || rawTap === "true") savedTapTune = true;
    } catch {
      // Ignore storage restrictions.
    }
    this._enabled = savedEnabled;
    this._tapToTuneEnabled = savedTapTune;

    this._bindEvents();
    this._clearAfCanvas();
    this._clearHfCanvases();
    this._syncViewUi();
    this._syncTapToTuneUi();
    this._syncToggleUi();
    this._syncAfOverlayUi();
    this._renderAfPassbandOverlay();
  }

  _bindEvents() {
    this._toggleBtn?.addEventListener("click", () => this.setEnabled(!this._enabled));
    this._connectBtn?.addEventListener("click", () => this._onConnectAudio?.());

    this._tabHfBtn?.addEventListener("click", () => {
      if (this._rfSpectrumSupported) this._setActiveView("hf");
    });
    this._tabAfBtn?.addEventListener("click", () => this._setActiveView("af"));

    this._autoGainChk?.addEventListener("change", () => {
      this._autoGain = Boolean(this._autoGainChk.checked);
    });

    this._gainSlider?.addEventListener("input", () => {
      this._gainOffsetDb = Number.parseFloat(this._gainSlider.value) || 0;
      if (this._gainValEl) {
        const sign = this._gainOffsetDb > 0 ? "+" : "";
        this._gainValEl.textContent = `${sign}${this._gainOffsetDb} dB`;
      }
    });

    // HF Span buttons (±25k / ±50k / ±100k / ±250k)
    if (this._hfSpanGroupEl) {
      for (const btn of this._hfSpanGroupEl.querySelectorAll("[data-hf-span]")) {
        btn.addEventListener("click", () => {
          const spanHz = Number(btn.dataset.hfSpan);
          if (!Number.isFinite(spanHz)) return;
          this._halfSpanHz = spanHz;
          this._syncHfSpanButtons();
          this._onSpanChange?.(spanHz);
        });
      }
    }

    // Explicit Tap-to-Tune opt-in toggle (default OFF to prevent accidental touch retuning while scrolling)
    this._hfTapTuneBtn?.addEventListener("click", () => {
      this.setTapToTuneEnabled(!this._tapToTuneEnabled);
    });

    // HF Ref-Level slider (-20..+20 dB, debounced)
    this._hfRefSlider?.addEventListener("input", () => {
      this._draggingRef = true;
      const val = Number.parseFloat(this._hfRefSlider.value) || 0;
      this._refLevelDb = val;
      if (this._hfRefValEl) {
        this._hfRefValEl.textContent = `${val > 0 ? "+" : ""}${val.toFixed(0)} dB`;
      }
      clearTimeout(this._refDebounceTimer);
      this._refDebounceTimer = setTimeout(() => {
        this._draggingRef = false;
        this._onRefLevelChange?.(val);
      }, 280);
    });

    // Guarded Tap-to-Tune (requires explicit opt-in + <= 8 px drag check to ignore scroll/swipe gestures)
    const bindHfPointer = (el) => {
      if (!el) return;
      let activeTap = null;

      el.addEventListener("pointerdown", (e) => {
        if (!this._tapToTuneEnabled) return;
        if (e.button !== undefined && e.button !== 0 && e.pointerType === "mouse") return;
        activeTap = {
          pointerId: e.pointerId,
          startX: e.clientX,
          startY: e.clientY,
          cancelled: false,
        };
      });

      el.addEventListener("pointermove", (e) => {
        if (activeTap && activeTap.pointerId === e.pointerId) {
          const dist = Math.hypot(e.clientX - activeTap.startX, e.clientY - activeTap.startY);
          if (dist > TAP_TUNE_MAX_DRAG_PX) {
            activeTap.cancelled = true;
          }
        }
        if (e.pointerType !== "mouse") return;
        const hz = this._freqAtPointerEvent(el, e);
        if (this._hfHoverEl) {
          if (hz !== null) {
            const prefix = this._tapToTuneEnabled ? "Tune" : "Cursor";
            this._hfHoverEl.textContent = `${prefix}: ${(hz / 1_000_000).toFixed(4)} MHz`;
            this._hfHoverEl.classList.remove("hidden");
          } else {
            this._hfHoverEl.classList.add("hidden");
          }
        }
      });

      el.addEventListener("pointerup", (e) => {
        if (!activeTap || activeTap.pointerId !== e.pointerId) return;
        const tap = activeTap;
        activeTap = null;
        if (!this._tapToTuneEnabled || tap.cancelled) return;
        const dist = Math.hypot(e.clientX - tap.startX, e.clientY - tap.startY);
        if (dist > TAP_TUNE_MAX_DRAG_PX) return;
        const hz = this._freqAtPointerEvent(el, e);
        if (hz === null) return;
        this._onClickTune?.(hz);
      });

      el.addEventListener("pointercancel", () => {
        activeTap = null;
      });

      el.addEventListener("pointerleave", () => {
        this._hfHoverEl?.classList.add("hidden");
      });
    };
    bindHfPointer(this._panCanvas);
    bindHfPointer(this._hfWfCanvas);
  }

  get tapToTuneEnabled() {
    return this._tapToTuneEnabled;
  }

  setTapToTuneEnabled(enabled) {
    this._tapToTuneEnabled = Boolean(enabled);
    try {
      localStorage.setItem(STORAGE_KEY_TAP_TUNE, this._tapToTuneEnabled ? "1" : "0");
    } catch {
      // Ignore storage errors.
    }
    this._syncTapToTuneUi();
  }

  _syncTapToTuneUi() {
    const armed = Boolean(this._tapToTuneEnabled);
    if (this._hfTapTuneBtn) {
      this._hfTapTuneBtn.classList.toggle("active", armed);
      this._hfTapTuneBtn.setAttribute("aria-pressed", armed ? "true" : "false");
      this._hfTapTuneBtn.title = armed
        ? "Tap-to-Tune aktiv — Tippen/Klicken im Spektrum stimmt ab (Klick zum Sperren)"
        : "Tap-to-Tune gesperrt (Scroll-Schutz) — Klicken zum Aktivieren";
    }
    const hint = armed
      ? "Tap-to-Tune aktiv: Klicken / Tippen zum Abstimmen"
      : "Tap-to-Tune gesperrt (oben über 🎯 Tap-to-Tune aktivieren)";
    for (const c of [this._panCanvas, this._hfWfCanvas]) {
      if (!c) continue;
      c.classList.toggle("tap-tune-armed", armed);
      c.title = hint;
    }
    if (this._titleEl && this._activeView === "hf" && this._rfSpectrumSupported) {
      this._titleEl.textContent = armed
        ? "HF-Panadapter & Wasserfall (Tap-to-Tune EIN)"
        : "HF-Panadapter & Wasserfall";
    }
  }

  _freqAtPointerEvent(canvasEl, event) {
    const frame = this._lastHfFrame;
    if (!frame || frame.end_hz <= frame.start_hz) return null;
    const rect = canvasEl.getBoundingClientRect();
    if (!rect.width) return null;
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const rawHz = frame.start_hz + ratio * (frame.end_hz - frame.start_hz);
    const step = Math.max(10, Number(this._getTuningStepHz?.()) || 100);
    return Math.max(10_000, Math.round(rawHz / step) * step);
  }

  setRfSpectrumSupported(supported) {
    const next = Boolean(supported);
    const changed = next !== this._rfSpectrumSupported;
    this._rfSpectrumSupported = next;
    if (next) {
      if (changed) {
        this._activeView = "hf";
        this._lastHfFrame = null;
        this._clearHfCanvases();
      }
    } else {
      this._activeView = "af";
      this._lastHfFrame = null;
    }
    this._syncViewUi();
    this._syncLoops();
  }

  _setActiveView(view) {
    this._activeView = view === "hf" && this._rfSpectrumSupported ? "hf" : "af";
    this._syncViewUi();
    this._syncLoops();
  }

  _syncViewUi() {
    const isHf = this._activeView === "hf" && this._rfSpectrumSupported;
    this._modeTabsEl?.classList.toggle("hidden", !this._rfSpectrumSupported);
    this._tabHfBtn?.classList.toggle("active", isHf);
    this._tabAfBtn?.classList.toggle("active", !isHf);

    this._hfViewEl?.classList.toggle("hidden", !isHf);
    this._hfToolsEl?.classList.toggle("hidden", !isHf);
    this._afViewEl?.classList.toggle("hidden", isHf);
    this._afToolsEl?.classList.toggle("hidden", isHf);

    if (this._titleEl) {
      this._titleEl.textContent = isHf
        ? this._tapToTuneEnabled
          ? "HF-Panadapter & Wasserfall (Tap-to-Tune EIN)"
          : "HF-Panadapter & Wasserfall"
        : "Audio-Wasserfall (0–3.5 kHz)";
    }
    if (this._hfOfflineEl) {
      this._hfOfflineEl.classList.toggle("hidden", Boolean(this._lastHfFrame));
    }
    this._syncHfSpanButtons();
  }

  _syncHfSpanButtons() {
    if (!this._hfSpanGroupEl) return;
    for (const btn of this._hfSpanGroupEl.querySelectorAll("[data-hf-span]")) {
      btn.classList.toggle("active", Number(btn.dataset.hfSpan) === this._halfSpanHz);
    }
  }

  syncHfConfig({ halfSpanHz, refLevelDb, vfoHz } = {}) {
    if (typeof halfSpanHz === "number" && halfSpanHz > 0) {
      this._halfSpanHz = halfSpanHz;
      this._syncHfSpanButtons();
    }
    if (!this._draggingRef && typeof refLevelDb === "number" && Number.isFinite(refLevelDb)) {
      this._refLevelDb = refLevelDb;
      if (this._hfRefSlider) this._hfRefSlider.value = String(refLevelDb);
      if (this._hfRefValEl) {
        this._hfRefValEl.textContent = `${refLevelDb > 0 ? "+" : ""}${refLevelDb.toFixed(0)} dB`;
      }
    }
    if (typeof vfoHz === "number" && vfoHz > 0) {
      this._vfoHz = vfoHz;
      if (this._lastHfFrame && this._activeView === "hf" && this._enabled) {
        this._drawHfPanadapter(this._lastHfFrame);
      }
    }
  }

  setEnabled(enabled) {
    this._enabled = Boolean(enabled);
    try {
      localStorage.setItem(STORAGE_KEY_ENABLED, this._enabled ? "1" : "0");
    } catch {
      // Ignore storage errors.
    }
    this._syncToggleUi();
    this._syncLoops();
  }

  _syncToggleUi() {
    this._bodyEl?.classList.toggle("hidden", !this._enabled);
    if (this._toggleBtn) {
      this._toggleBtn.textContent = this._enabled ? "Ausblenden" : "Einblenden";
      this._toggleBtn.classList.toggle("active", this._enabled);
      this._toggleBtn.setAttribute("aria-expanded", this._enabled ? "true" : "false");
    }
  }

  _syncAfOverlayUi() {
    this._overlayEl?.classList.toggle("hidden", Boolean(this._rxStream));
  }

  _syncLoops() {
    if (this._enabled && this._activeView === "af" && this._rxStream) {
      this._ensureAudioGraph();
      this._startAfLoop();
    } else {
      this._stopAfLoop();
    }
  }

  attachRxStream(stream) {
    this._teardownAudioGraph();
    this._rxStream = stream || null;
    this._syncAfOverlayUi();
    if (!this._rxStream) {
      this._stopAfLoop();
      this._clearAfCanvas();
      return;
    }
    this._syncLoops();
  }

  setPassband(passbandHz, mode) {
    const nextPb = Number(passbandHz) || 0;
    const nextMode = mode ? String(mode).toUpperCase() : this._mode;
    if (nextPb === this._passbandHz && nextMode === this._mode) return;
    this._passbandHz = nextPb;
    this._mode = nextMode;
    this._renderAfPassbandOverlay();
    if (this._lastHfFrame && this._activeView === "hf" && this._enabled) {
      this._drawHfPanadapter(this._lastHfFrame);
    }
  }

  _renderAfPassbandOverlay() {
    if (this._filterLabelEl) {
      if (this._passbandHz > 0) {
        this._filterLabelEl.textContent = `Filter ${formatPassbandLabel(this._passbandHz)}`;
        this._filterLabelEl.classList.remove("hidden");
      } else {
        this._filterLabelEl.textContent = "";
        this._filterLabelEl.classList.add("hidden");
      }
    }
    if (!this._filterBandEl) return;
    const win = computeAfPassbandWindow(this._passbandHz, this._mode);
    if (!win || win.highHz <= win.lowHz) {
      this._filterBandEl.classList.add("hidden");
      return;
    }
    const leftPct = (win.lowHz / AF_MAX_FREQ_HZ) * 100;
    const widthPct = ((win.highHz - win.lowHz) / AF_MAX_FREQ_HZ) * 100;
    this._filterBandEl.classList.remove("hidden");
    this._filterBandEl.style.left = `${leftPct.toFixed(2)}%`;
    this._filterBandEl.style.width = `${Math.max(1.2, widthPct).toFixed(2)}%`;
  }

  // --- HF Spectrum Frame Rendering (475 Bins from CI-V `0x27 0x00` or Mock) ---

  pushRfSpectrumFrame(payload) {
    if (!payload || !payload.bins_b64) return;
    const bins = decodeBase64Bytes(payload.bins_b64);
    if (!bins || !bins.length) return;

    const frame = {
      start_hz: Number(payload.start_hz) || 0,
      end_hz: Number(payload.end_hz) || 0,
      center_hz: Number(payload.center_hz) || 0,
      span_hz: Number(payload.span_hz) || 100_000,
      max_val: Number(payload.max_val) || 160,
      bins,
    };
    this._lastHfFrame = frame;
    if (this._hfOfflineEl) {
      this._hfOfflineEl.classList.add("hidden");
    }

    if (!this._enabled || this._activeView !== "hf" || document.hidden) {
      return;
    }
    this._drawHfPanadapter(frame);
    this._drawHfWaterfallRow(frame);
    this._renderHfScale(frame);
  }

  _clearHfCanvases() {
    if (this._panCtx && this._panCanvas) {
      this._panCtx.fillStyle = "#060d1c";
      this._panCtx.fillRect(0, 0, this._panCanvas.width, this._panCanvas.height);
    }
    if (this._hfWfCtx && this._hfWfCanvas) {
      this._hfWfCtx.fillStyle = "#050a16";
      this._hfWfCtx.fillRect(0, 0, this._hfWfCanvas.width, this._hfWfCanvas.height);
    }
  }

  _drawHfPanadapter(frame) {
    const ctx = this._panCtx;
    const canvas = this._panCanvas;
    if (!ctx || !canvas) return;
    const w = canvas.width;
    const h = canvas.height;
    const bins = frame.bins;
    const n = bins.length;
    const maxVal = Math.max(1, frame.max_val);

    // Background + subtle horizontal/vertical dB & frequency grid
    ctx.fillStyle = "#060d1c";
    ctx.fillRect(0, 0, w, h);

    ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
    ctx.lineWidth = 1;
    for (let g = 1; g <= 3; g++) {
      const gy = Math.round((h * g) / 4) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, gy);
      ctx.lineTo(w, gy);
      ctx.stroke();
    }
    for (let g = 1; g <= 7; g++) {
      const gx = Math.round((w * g) / 8) + 0.5;
      ctx.beginPath();
      ctx.moveTo(gx, 0);
      ctx.lineTo(gx, h);
      ctx.stroke();
    }

    // Spectrum area gradient fill + crisp cyan trace
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, "rgba(56, 189, 248, 0.65)");
    grad.addColorStop(0.55, "rgba(14, 116, 206, 0.34)");
    grad.addColorStop(1, "rgba(10, 32, 84, 0.08)");

    ctx.beginPath();
    ctx.moveTo(0, h);
    for (let i = 0; i < n; i++) {
      const x = (i / (n - 1)) * w;
      const y = h - 2 - (Math.min(maxVal, bins[i]) / maxVal) * (h - 6);
      ctx.lineTo(x, y);
    }
    ctx.lineTo(w, h);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const x = (i / (n - 1)) * w;
      const y = h - 2 - (Math.min(maxVal, bins[i]) / maxVal) * (h - 6);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 1.4;
    ctx.stroke();

    // VFO marker & RX passband highlight scaled to actual RF span
    const span = frame.end_hz - frame.start_hz;
    const vfoHz = this._vfoHz || frame.center_hz;
    if (span > 0 && vfoHz >= frame.start_hz && vfoHz <= frame.end_hz) {
      const vfoX = ((vfoHz - frame.start_hz) / span) * w;
      const pb = this._passbandHz > 0 ? this._passbandHz : 2400;
      const pbPx = Math.max(4, (pb / span) * w);
      const mode = String(this._mode || "").toUpperCase();

      let pbStart = vfoX - pbPx / 2;
      if (mode === "USB" || mode === "DATA-U" || mode === "DATA-USB" || mode === "PKTUSB") {
        pbStart = vfoX;
      } else if (mode === "LSB" || mode === "DATA-L" || mode === "DATA-LSB" || mode === "PKTLSB") {
        pbStart = vfoX - pbPx;
      }

      ctx.fillStyle = "rgba(250, 204, 21, 0.22)";
      ctx.fillRect(pbStart, 0, pbPx, h);

      ctx.strokeStyle = "#facc15";
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(Math.round(vfoX) + 0.5, 0);
      ctx.lineTo(Math.round(vfoX) + 0.5, h);
      ctx.stroke();
    }
  }

  _drawHfWaterfallRow(frame) {
    const ctx = this._hfWfCtx;
    const canvas = this._hfWfCanvas;
    if (!ctx || !canvas) return;
    const w = canvas.width;
    const h = canvas.height;
    const bins = frame.bins;
    const n = bins.length;
    const maxVal = Math.max(1, frame.max_val);

    // Scroll down by 1 pixel
    ctx.drawImage(canvas, 0, 0, w, h - 1, 0, 1, w, h - 1);

    if (!this._hfRowImage || this._hfRowImage.width !== w) {
      this._hfRowImage = ctx.createImageData(w, 1);
    }
    const pixels = this._hfRowImage.data;

    for (let x = 0; x < w; x++) {
      const pos = (x / (w - 1)) * (n - 1);
      const b0 = Math.floor(pos);
      const b1 = Math.min(n - 1, b0 + 1);
      const frac = pos - b0;
      const val = bins[b0] * (1 - frac) + bins[b1] * frac;
      const norm = Math.max(0, Math.min(1, val / maxVal));
      const lutIdx = Math.round(norm * 255) * 3;
      const px = x * 4;
      pixels[px] = COLORMAP[lutIdx];
      pixels[px + 1] = COLORMAP[lutIdx + 1];
      pixels[px + 2] = COLORMAP[lutIdx + 2];
      pixels[px + 3] = 255;
    }

    ctx.putImageData(this._hfRowImage, 0, 0);
  }

  _renderHfScale(frame) {
    if (!this._hfScaleEl) return;
    const ticks = 5;
    const span = frame.end_hz - frame.start_hz;
    if (span <= 0) return;
    const spans = this._hfScaleEl.children;
    if (spans.length !== ticks) {
      this._hfScaleEl.innerHTML = "";
      for (let i = 0; i < ticks; i++) {
        this._hfScaleEl.appendChild(document.createElement("span"));
      }
    }
    for (let i = 0; i < ticks; i++) {
      const hz = frame.start_hz + (span * i) / (ticks - 1);
      this._hfScaleEl.children[i].textContent = formatRfAxisFreq(hz);
    }
  }

  // --- AF Audio Waterfall (Web Audio API AnalyserNode, 0–3500 Hz) ---

  _ensureAudioGraph() {
    if (!this._rxStream || this._analyser) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;

    try {
      const ctx = new AudioCtx();
      const source = ctx.createMediaStreamSource(this._rxStream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = AF_FFT_SIZE;
      analyser.smoothingTimeConstant = 0.25;
      source.connect(analyser);

      if (ctx.state === "suspended") {
        ctx.resume().catch(() => {});
      }

      this._audioCtx = ctx;
      this._sourceNode = source;
      this._analyser = analyser;
      this._freqData = new Float32Array(analyser.frequencyBinCount);
      this._noiseFloorDb = -82.0;
    } catch {
      this._teardownAudioGraph();
    }
  }

  _teardownAudioGraph() {
    if (this._sourceNode) {
      try {
        this._sourceNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this._sourceNode = null;
    }
    this._analyser = null;
    this._freqData = null;
    if (this._audioCtx) {
      this._audioCtx.close().catch(() => {});
      this._audioCtx = null;
    }
  }

  _clearAfCanvas() {
    if (!this._ctx || !this._canvas) return;
    this._ctx.fillStyle = "#050a16";
    this._ctx.fillRect(0, 0, this._canvas.width, this._canvas.height);
  }

  _startAfLoop() {
    if (this._rafId !== null) return;
    this._lastFrameMs = 0;
    const tick = (nowMs) => {
      if (!this._enabled || this._activeView !== "af" || !this._rxStream) {
        this._rafId = null;
        return;
      }
      if (!document.hidden && nowMs - this._lastFrameMs >= AF_FRAME_INTERVAL_MS) {
        this._lastFrameMs = nowMs;
        this._drawAfRow();
      }
      this._rafId = requestAnimationFrame(tick);
    };
    this._rafId = requestAnimationFrame(tick);
  }

  _stopAfLoop() {
    if (this._rafId !== null) {
      cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
  }

  _drawAfRow() {
    if (!this._ctx || !this._canvas || !this._analyser || !this._freqData) return;
    if (this._audioCtx?.state === "suspended") {
      this._audioCtx.resume().catch(() => {});
    }

    const w = this._canvas.width;
    const h = this._canvas.height;
    if (w <= 0 || h <= 0) return;

    this._analyser.getFloatFrequencyData(this._freqData);
    const sampleRate = this._audioCtx?.sampleRate || 48000;
    const binHz = sampleRate / this._analyser.fftSize;
    const maxBin = Math.min(this._freqData.length - 1, Math.ceil(AF_MAX_FREQ_HZ / binHz));
    if (maxBin <= 1) return;

    if (this._autoGain) {
      const startBin = Math.max(1, Math.floor(200 / binHz));
      const endBin = Math.min(maxBin, Math.floor(3200 / binHz));
      let sum = 0;
      let count = 0;
      for (let b = startBin; b <= endBin; b++) {
        const v = this._freqData[b];
        if (Number.isFinite(v) && v > -130) {
          sum += v;
          count++;
        }
      }
      if (count > 0) {
        const estFloor = Math.max(-105, Math.min(-40, sum / count - 6.0));
        this._noiseFloorDb = this._noiseFloorDb * 0.94 + estFloor * 0.06;
      }
    }

    const minDb = (this._autoGain ? this._noiseFloorDb : -95.0) - this._gainOffsetDb;
    const dynamicRangeDb = 58.0;

    this._ctx.drawImage(this._canvas, 0, 0, w, h - 1, 0, 1, w, h - 1);

    if (!this._rowImage || this._rowImage.width !== w) {
      this._rowImage = this._ctx.createImageData(w, 1);
    }
    const pixels = this._rowImage.data;

    for (let x = 0; x < w; x++) {
      const freqHz = (x / (w - 1)) * AF_MAX_FREQ_HZ;
      const exactBin = freqHz / binHz;
      const b0 = Math.min(maxBin, Math.floor(exactBin));
      const b1 = Math.min(maxBin, b0 + 1);
      const frac = exactBin - b0;
      const v0 = this._freqData[b0];
      const v1 = this._freqData[b1];
      const db =
        (Number.isFinite(v0) ? v0 : -120) * (1 - frac) + (Number.isFinite(v1) ? v1 : -120) * frac;

      const norm = Math.max(0, Math.min(1, (db - minDb) / dynamicRangeDb));
      const lutIdx = Math.round(norm * 255) * 3;
      const px = x * 4;
      pixels[px] = COLORMAP[lutIdx];
      pixels[px + 1] = COLORMAP[lutIdx + 1];
      pixels[px + 2] = COLORMAP[lutIdx + 2];
      pixels[px + 3] = 255;
    }

    this._ctx.putImageData(this._rowImage, 0, 0);
  }
}
