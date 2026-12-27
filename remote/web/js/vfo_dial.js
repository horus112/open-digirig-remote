/**
 * Haptic Virtual VFO Tuning Dial (SVG rotary encoder + step selector)
 * with floating bottom-left overlay, resizing, minimize/expand, and dock toggle.
 *
 * Features:
 * - Default floating bottom-left overlay (`position: fixed`, z-index 400 below modals)
 * - Resizable knob (`140px..360px` via `−`/`+` 20px steps or top-right corner drag)
 *   driving CSS variable `--vfo-dial-size` with exact dynamic `getBoundingClientRect()` angle math
 * - Minimize (`▾`) to compact floating `🎛️ VFO` pill + 1-tap restore
 * - Pin/Dock toggle (`📌`) to switch seamlessly between floating overlay and dashboard card
 * - Separate `localStorage` persistence for Desktop (`odr_vfo_float_desktop_v1`) and
 *   Mobile (`odr_vfo_float_mobile_v1`) across the 768px breakpoint
 * - Circular mouse & touch drag (`pointerdown`/`pointermove`/`pointerup`, `touch-action: none`),
 *   mouse wheel over dial & frequency display, keyboard arrows, band-limit clamping & throttling
 */

const STEP_OPTIONS = [
  { hz: 10, label: "10 Hz" },
  { hz: 100, label: "100 Hz" },
  { hz: 1000, label: "1 kHz" },
  { hz: 5000, label: "5 kHz" },
  { hz: 12500, label: "12.5 kHz" },
  { hz: 25000, label: "25 kHz" },
];

const DETENT_RAD = (15 * Math.PI) / 180; // 24 detents per full revolution
const THROTTLE_MS = 100;

const STORAGE_KEY_DESKTOP = "odr_vfo_float_desktop_v1";
const STORAGE_KEY_MOBILE = "odr_vfo_float_mobile_v1";
const MOBILE_MEDIA_QUERY = "(max-width: 767px)";

const MIN_SIZE_PX = 140;
const MAX_SIZE_PX = 360;
const SIZE_STEP_PX = 20;
const DEFAULT_DESKTOP_SIZE_PX = 220;
const DEFAULT_MOBILE_SIZE_PX = 180;

function normalizeAngleDelta(delta) {
  let d = delta;
  while (d > Math.PI) d -= 2 * Math.PI;
  while (d < -Math.PI) d += 2 * Math.PI;
  return d;
}

function formatMiniFreq(hz) {
  if (typeof hz !== "number" || !Number.isFinite(hz) || hz <= 0) return "---.---";
  return `${(hz / 1_000_000).toFixed(4)} MHz`;
}

export class VirtualVfoDial {
  constructor({
    containerEl,
    cardEl,
    wheelTargetEl,
    onPreviewFreq,
    onCommitFreq,
    isTuningAllowed,
    onFloatStateChange,
  }) {
    this._container = containerEl;
    this._cardEl = cardEl || containerEl;
    this._wheelTarget = wheelTargetEl;
    this._onPreviewFreq = onPreviewFreq;
    this._onCommitFreq = onCommitFreq;
    this._isTuningAllowed = isTuningAllowed || (() => true);
    this._onFloatStateChange = onFloatStateChange;

    this._freqHz = 145_500_000;
    this._stepHz = 12_500;
    this._userSelectedStep = false;
    this._bandLimits = [];
    this._angleDeg = 0;

    // Dial drag state
    this._dragging = false;
    this._activePointerId = null;
    this._lastAngle = 0;
    this._angleAccum = 0;

    // Corner resize drag state
    this._resizing = false;
    this._resizePointerId = null;
    this._resizeStartX = 0;
    this._resizeStartY = 0;
    this._resizeStartSize = DEFAULT_DESKTOP_SIZE_PX;

    // Backend write throttling state
    this._lastSentAt = 0;
    this._pendingFreqHz = null;
    this._throttleTimer = null;

    // Floating / Resize / Minimize state (separate Desktop vs Mobile)
    this._mql = window.matchMedia(MOBILE_MEDIA_QUERY);
    this._isMobile = this._mql.matches;
    this._uiState = this._loadUiState(this._isMobile);

    this._knobEl = null;
    this._rotorEl = null;
    this._stepReadoutEl = null;
    this._miniFreqEl = null;
    this._pillFreqEl = null;
    this._sizeDownBtn = null;
    this._sizeUpBtn = null;
    this._pinBtn = null;
    this._minBtn = null;
    this._restoreBtn = null;
    this._resizeHandleEl = null;
    this._stepBtns = [];

    if (this._container) {
      this._renderMarkup();
      this._bindEvents();
      this._applyFloatingUi();
    }
  }

  get isDragging() {
    return this._dragging;
  }

  get stepHz() {
    return this._stepHz;
  }

  get isFloating() {
    return Boolean(this._uiState.floating);
  }

  _storageKey(isMobile) {
    return isMobile ? STORAGE_KEY_MOBILE : STORAGE_KEY_DESKTOP;
  }

  _defaultUiState(isMobile) {
    return {
      floating: true,
      minimized: false,
      sizePx: isMobile ? DEFAULT_MOBILE_SIZE_PX : DEFAULT_DESKTOP_SIZE_PX,
    };
  }

  _clampSize(px) {
    const viewportCap = Math.max(MIN_SIZE_PX, Math.min(MAX_SIZE_PX, (window.innerWidth || 390) - 56));
    const maxAllowed = this._uiState?.floating ? viewportCap : MAX_SIZE_PX;
    return Math.max(MIN_SIZE_PX, Math.min(maxAllowed, Math.round(Number(px) || DEFAULT_DESKTOP_SIZE_PX)));
  }

  _loadUiState(isMobile) {
    const def = this._defaultUiState(isMobile);
    let parsed = null;
    try {
      const raw = localStorage.getItem(this._storageKey(isMobile));
      if (raw) parsed = JSON.parse(raw);
    } catch {
      parsed = null;
    }
    if (!parsed || typeof parsed !== "object") {
      return def;
    }
    const sizeRaw = Number(parsed.sizePx);
    return {
      floating: typeof parsed.floating === "boolean" ? parsed.floating : def.floating,
      minimized: typeof parsed.minimized === "boolean" ? parsed.minimized : def.minimized,
      sizePx: Number.isFinite(sizeRaw)
        ? Math.max(MIN_SIZE_PX, Math.min(MAX_SIZE_PX, Math.round(sizeRaw)))
        : def.sizePx,
    };
  }

  _saveUiState() {
    try {
      localStorage.setItem(this._storageKey(this._isMobile), JSON.stringify(this._uiState));
    } catch {
      // Ignore storage quota / privacy mode errors.
    }
  }

  _applyFloatingUi() {
    const card = this._cardEl;
    const isFloating = Boolean(this._uiState.floating);
    const isMinimized = isFloating && Boolean(this._uiState.minimized);
    const sizePx = this._clampSize(this._uiState.sizePx);
    const isCapabilityHidden = Boolean(card?.classList.contains("hidden"));

    if (card) {
      card.classList.toggle("vfo-floating", isFloating);
      card.classList.toggle("vfo-minimized", isMinimized);
      card.style.setProperty("--vfo-dial-size", `${sizePx}px`);
    }

    // Reserve bottom scroll clearance on <body> whenever floating overlay is visible
    const activeFloat = isFloating && !isCapabilityHidden;
    document.body.classList.toggle("has-floating-vfo", activeFloat && !isMinimized);
    document.body.classList.toggle("has-floating-vfo-min", activeFloat && isMinimized);
    document.documentElement.style.setProperty("--vfo-float-clearance", `${sizePx + 128}px`);

    if (this._sizeDownBtn) this._sizeDownBtn.disabled = sizePx <= MIN_SIZE_PX;
    if (this._sizeUpBtn) this._sizeUpBtn.disabled = sizePx >= this._clampSize(MAX_SIZE_PX);

    if (this._pinBtn) {
      this._pinBtn.classList.toggle("active", !isFloating);
      this._pinBtn.setAttribute("aria-pressed", !isFloating ? "true" : "false");
      this._pinBtn.title = isFloating
        ? "Im Dashboard-Layout andocken"
        : "Als schwebendes Overlay unten links lösen";
    }
    if (this._minBtn) {
      this._minBtn.classList.toggle("hidden", !isFloating);
    }
    if (this._resizeHandleEl) {
      this._resizeHandleEl.classList.toggle("hidden", !isFloating || isMinimized);
    }

    this._onFloatStateChange?.({ floating: isFloating, minimized: isMinimized, sizePx });
  }

  /** Call whenever capability visibility (`.hidden`) changes so body scroll clearance stays accurate. */
  syncVisibility() {
    this._applyFloatingUi();
  }

  setFrequency(hz) {
    if (typeof hz !== "number" || !Number.isFinite(hz) || hz <= 0) return;
    if (this._dragging || this._pendingFreqHz !== null) return;
    this._freqHz = Math.round(hz);
    this._updateMiniFreqReadout();
  }

  _updateMiniFreqReadout() {
    const txt = formatMiniFreq(this._freqHz);
    if (this._miniFreqEl) this._miniFreqEl.textContent = txt;
    if (this._pillFreqEl) this._pillFreqEl.textContent = txt;
  }

  setBandLimits(limits) {
    if (!Array.isArray(limits)) {
      this._bandLimits = [];
      return;
    }
    this._bandLimits = limits
      .filter((pair) => Array.isArray(pair) && pair.length === 2)
      .map(([lo, hi]) => [Number(lo), Number(hi)])
      .filter(([lo, hi]) => Number.isFinite(lo) && Number.isFinite(hi) && hi > lo)
      .sort((a, b) => a[0] - b[0]);
  }

  applyDefaultStepForMode(mode, { force = false } = {}) {
    if (this._userSelectedStep && !force) return;
    const upper = String(mode || "").toUpperCase();
    const isFm = upper === "FM" || upper === "NFM" || upper === "PKTFM";
    this._setStep(isFm ? 12500 : 100, false);
  }

  _setStep(stepHz, byUser) {
    this._stepHz = stepHz;
    if (byUser) {
      this._userSelectedStep = true;
    }
    for (const btn of this._stepBtns) {
      btn.classList.toggle("active", Number(btn.dataset.dialStep) === stepHz);
    }
    if (this._stepReadoutEl) {
      const opt = STEP_OPTIONS.find((s) => s.hz === stepHz);
      this._stepReadoutEl.textContent = opt ? opt.label : `${stepHz} Hz`;
    }
  }

  _clampToBandLimits(targetHz, currentHz) {
    const safeMin = 100_000;
    const safeMax = 1_500_000_000;
    let clamped = Math.max(safeMin, Math.min(safeMax, Math.round(targetHz)));
    if (!this._bandLimits.length) {
      return clamped;
    }
    const curBand = this._bandLimits.find(([lo, hi]) => currentHz >= lo && currentHz <= hi);
    if (curBand) {
      const [lo, hi] = curBand;
      return Math.max(lo, Math.min(hi, clamped));
    }
    const minLo = this._bandLimits[0][0];
    const maxHi = this._bandLimits[this._bandLimits.length - 1][1];
    clamped = Math.max(minLo, Math.min(maxHi, clamped));
    return clamped;
  }

  _stepBy(detents) {
    if (!detents || !this._isTuningAllowed()) return;
    const nextHz = this._clampToBandLimits(this._freqHz + detents * this._stepHz, this._freqHz);
    if (nextHz === this._freqHz) return;
    this._freqHz = nextHz;
    this._updateMiniFreqReadout();
    this._onPreviewFreq?.(nextHz);
    this._scheduleCommit(nextHz, false);
  }

  _scheduleCommit(hz, immediate) {
    this._pendingFreqHz = hz;
    if (immediate) {
      clearTimeout(this._throttleTimer);
      this._throttleTimer = null;
      this._flushCommit();
      return;
    }

    const now = performance.now();
    const elapsed = now - this._lastSentAt;
    if (elapsed >= THROTTLE_MS) {
      clearTimeout(this._throttleTimer);
      this._throttleTimer = null;
      this._flushCommit();
    } else if (this._throttleTimer === null) {
      this._throttleTimer = setTimeout(() => {
        this._throttleTimer = null;
        this._flushCommit();
      }, THROTTLE_MS - elapsed);
    }
  }

  _flushCommit() {
    if (this._pendingFreqHz === null) return;
    const hz = this._pendingFreqHz;
    this._pendingFreqHz = null;
    this._lastSentAt = performance.now();
    this._onCommitFreq?.(hz);
  }

  _updateVisualRotation() {
    if (this._rotorEl) {
      this._rotorEl.style.transform = `rotate(${this._angleDeg.toFixed(1)}deg)`;
    }
  }

  _renderMarkup() {
    const ticks = [];
    for (let i = 0; i < 36; i += 1) {
      const a = (i * 10 * Math.PI) / 180;
      const r1 = i % 3 === 0 ? 50 : 53;
      const r2 = 58;
      const x1 = (64 + r1 * Math.cos(a)).toFixed(1);
      const y1 = (64 + r1 * Math.sin(a)).toFixed(1);
      const x2 = (64 + r2 * Math.cos(a)).toFixed(1);
      const y2 = (64 + r2 * Math.sin(a)).toFixed(1);
      ticks.push(
        `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" class="vfo-tick${i % 3 === 0 ? " major" : ""}" />`
      );
    }

    const stepButtonsHtml = STEP_OPTIONS.map(
      (s) =>
        `<button type="button" class="seg-btn${s.hz === this._stepHz ? " active" : ""}" data-dial-step="${s.hz}">${s.label}</button>`
    ).join("");

    this._container.innerHTML = `
      <!-- Minimized floating pill (visible only when floating + minimized) -->
      <button type="button" class="vfo-min-pill" id="btn-vfo-restore" title="VFO-Tuning-Rad ausklappen" aria-label="VFO-Tuning-Rad ausklappen">
        <span class="vfo-min-pill-icon">🎛️</span>
        <span class="vfo-min-pill-label">VFO</span>
        <span class="mono vfo-min-pill-freq" id="vfo-pill-freq">${formatMiniFreq(this._freqHz)}</span>
      </button>

      <!-- Full VFO Dial panel (floating or docked) -->
      <div class="vfo-panel-inner">
        <div class="vfo-ctrl-bar">
          <div class="vfo-ctrl-title">
            <span class="param-label">VFO</span>
            <span class="mono vfo-mini-freq" id="vfo-mini-freq">${formatMiniFreq(this._freqHz)}</span>
            <span class="mono vfo-step-badge" id="vfo-step-readout">12.5 kHz</span>
          </div>
          <div class="vfo-ctrl-actions">
            <button type="button" class="vfo-ctrl-btn" id="btn-vfo-size-down" title="VFO-Rad verkleinern (-20 px)" aria-label="Verkleinern">−</button>
            <button type="button" class="vfo-ctrl-btn" id="btn-vfo-size-up" title="VFO-Rad vergrößern (+20 px)" aria-label="Vergrößern">+</button>
            <button type="button" class="vfo-ctrl-btn" id="btn-vfo-pin" aria-pressed="false" title="Im Dashboard-Layout andocken" aria-label="Andocken umschalten">📌</button>
            <button type="button" class="vfo-ctrl-btn" id="btn-vfo-minimize" title="VFO-Rad minimieren" aria-label="Minimieren">▾</button>
          </div>
        </div>

        <button
          type="button"
          class="vfo-resize-handle"
          id="vfo-resize-handle"
          title="Ziehen zum stufenlosen Skalieren"
          aria-label="Größe per Ziehen ändern"
        >⤢</button>

        <div class="vfo-dial-layout">
          <div class="vfo-dial-knob" id="vfo-dial-knob" role="slider" tabindex="0" aria-label="Virtuelles VFO-Tuning-Rad" title="Ziehen oder Mausrad zum Abstimmen">
            <svg class="vfo-dial-svg" viewBox="0 0 128 128" aria-hidden="true">
              <circle cx="64" cy="64" r="61" class="vfo-ring-outer" />
              <g class="vfo-dial-rotor" id="vfo-dial-rotor">
                <circle cx="64" cy="64" r="58" class="vfo-body" />
                ${ticks.join("")}
                <circle cx="64" cy="64" r="44" class="vfo-face" />
                <circle cx="64" cy="30" r="9.5" class="vfo-dimple" />
                <circle cx="64" cy="30" r="3" class="vfo-dimple-dot" />
              </g>
              <circle cx="64" cy="64" r="6" class="vfo-center-cap" />
            </svg>
          </div>

          <div class="vfo-dial-meta">
            <div class="vfo-step-grid" id="vfo-step-group">
              ${stepButtonsHtml}
            </div>
            <div class="vfo-dial-hint">Kreisförmig drehen (Maus/Touch) oder Mausrad</div>
          </div>
        </div>
      </div>
    `;

    this._knobEl = this._container.querySelector("#vfo-dial-knob");
    this._rotorEl = this._container.querySelector("#vfo-dial-rotor");
    this._stepReadoutEl = this._container.querySelector("#vfo-step-readout");
    this._miniFreqEl = this._container.querySelector("#vfo-mini-freq");
    this._pillFreqEl = this._container.querySelector("#vfo-pill-freq");
    this._sizeDownBtn = this._container.querySelector("#btn-vfo-size-down");
    this._sizeUpBtn = this._container.querySelector("#btn-vfo-size-up");
    this._pinBtn = this._container.querySelector("#btn-vfo-pin");
    this._minBtn = this._container.querySelector("#btn-vfo-minimize");
    this._restoreBtn = this._container.querySelector("#btn-vfo-restore");
    this._resizeHandleEl = this._container.querySelector("#vfo-resize-handle");
    this._stepBtns = [...this._container.querySelectorAll("[data-dial-step]")];
  }

  _pointerAngle(evt) {
    const rect = this._knobEl.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    return Math.atan2(evt.clientY - cy, evt.clientX - cx);
  }

  _adjustSize(deltaPx) {
    this._uiState.sizePx = this._clampSize(this._uiState.sizePx + deltaPx);
    this._saveUiState();
    this._applyFloatingUi();
  }

  _bindEvents() {
    for (const btn of this._stepBtns) {
      btn.addEventListener("click", () => {
        this._setStep(Number(btn.dataset.dialStep), true);
      });
    }

    // Floating / Resize / Minimize controls
    this._sizeDownBtn?.addEventListener("click", () => this._adjustSize(-SIZE_STEP_PX));
    this._sizeUpBtn?.addEventListener("click", () => this._adjustSize(+SIZE_STEP_PX));

    this._pinBtn?.addEventListener("click", () => {
      this._uiState.floating = !this._uiState.floating;
      if (!this._uiState.floating) {
        this._uiState.minimized = false;
      }
      this._saveUiState();
      this._applyFloatingUi();
    });

    this._minBtn?.addEventListener("click", () => {
      this._uiState.minimized = true;
      this._saveUiState();
      this._applyFloatingUi();
    });

    this._restoreBtn?.addEventListener("click", () => {
      this._uiState.minimized = false;
      this._saveUiState();
      this._applyFloatingUi();
    });

    // Smooth corner drag resize (top-right handle on bottom-left fixed overlay)
    if (this._resizeHandleEl) {
      this._resizeHandleEl.addEventListener("pointerdown", (e) => {
        if (e.pointerType === "mouse" && e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        this._resizing = true;
        this._resizePointerId = e.pointerId;
        this._resizeStartX = e.clientX;
        this._resizeStartY = e.clientY;
        this._resizeStartSize = this._uiState.sizePx;
        this._cardEl?.classList.add("vfo-resizing");
        try {
          this._resizeHandleEl.setPointerCapture(e.pointerId);
        } catch {
          // Ignore capture errors.
        }
      });

      this._resizeHandleEl.addEventListener("pointermove", (e) => {
        if (!this._resizing || e.pointerId !== this._resizePointerId) return;
        e.preventDefault();
        // Dragging right (+dx) or up (-dy) enlarges the bottom-left overlay
        const dx = e.clientX - this._resizeStartX;
        const dy = this._resizeStartY - e.clientY;
        const delta = Math.abs(dx) >= Math.abs(dy) ? dx : dy;
        this._uiState.sizePx = this._clampSize(this._resizeStartSize + delta);
        this._applyFloatingUi();
      });

      const endResize = (e) => {
        if (!this._resizing || (e.pointerId !== undefined && e.pointerId !== this._resizePointerId)) {
          return;
        }
        this._resizing = false;
        this._resizePointerId = null;
        this._cardEl?.classList.remove("vfo-resizing");
        this._saveUiState();
      };
      this._resizeHandleEl.addEventListener("pointerup", endResize);
      this._resizeHandleEl.addEventListener("pointercancel", endResize);
    }

    // Separate Desktop / Mobile persistence across 768px breakpoint
    const onBreakpointChange = (e) => {
      const nextMobile = Boolean(e.matches);
      if (nextMobile === this._isMobile) return;
      this._isMobile = nextMobile;
      this._uiState = this._loadUiState(this._isMobile);
      this._applyFloatingUi();
    };
    if (typeof this._mql.addEventListener === "function") {
      this._mql.addEventListener("change", onBreakpointChange);
    } else if (typeof this._mql.addListener === "function") {
      this._mql.addListener(onBreakpointChange);
    }

    window.addEventListener("resize", () => {
      if (this._uiState.floating) {
        this._applyFloatingUi();
      }
    });

    // Circular drag via Pointer Events (dynamic getBoundingClientRect() works at any dial size)
    this._knobEl.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      if (!this._isTuningAllowed()) return;
      e.preventDefault();
      this._dragging = true;
      this._activePointerId = e.pointerId;
      this._lastAngle = this._pointerAngle(e);
      this._angleAccum = 0;
      this._knobEl.classList.add("turning");
      try {
        this._knobEl.setPointerCapture(e.pointerId);
      } catch {
        // Ignore capture errors on synthetic events.
      }
    });

    this._knobEl.addEventListener("pointermove", (e) => {
      if (!this._dragging || e.pointerId !== this._activePointerId) return;
      e.preventDefault();
      const angle = this._pointerAngle(e);
      const delta = normalizeAngleDelta(angle - this._lastAngle);
      this._lastAngle = angle;

      this._angleDeg = (this._angleDeg + (delta * 180) / Math.PI) % 360;
      this._updateVisualRotation();

      this._angleAccum += delta;
      if (Math.abs(this._angleAccum) >= DETENT_RAD) {
        const steps = Math.trunc(this._angleAccum / DETENT_RAD);
        this._angleAccum -= steps * DETENT_RAD;
        this._stepBy(steps);
      }
    });

    const endDrag = (e) => {
      if (!this._dragging || (e.pointerId !== undefined && e.pointerId !== this._activePointerId)) {
        return;
      }
      this._dragging = false;
      this._activePointerId = null;
      this._knobEl.classList.remove("turning");
      if (this._pendingFreqHz !== null) {
        this._scheduleCommit(this._pendingFreqHz, true);
      }
    };
    this._knobEl.addEventListener("pointerup", endDrag);
    this._knobEl.addEventListener("pointercancel", endDrag);

    // Keyboard arrow support when dial is focused
    this._knobEl.addEventListener("keydown", (e) => {
      if (e.key === "ArrowUp" || e.key === "ArrowRight") {
        e.preventDefault();
        this._angleDeg = (this._angleDeg + 15) % 360;
        this._updateVisualRotation();
        this._stepBy(+1);
      } else if (e.key === "ArrowDown" || e.key === "ArrowLeft") {
        e.preventDefault();
        this._angleDeg = (this._angleDeg - 15) % 360;
        this._updateVisualRotation();
        this._stepBy(-1);
      }
    });

    // Mouse wheel tuning over the dial AND over the main frequency display
    const onWheel = (e) => {
      if (!this._isTuningAllowed()) return;
      e.preventDefault();
      const dir = e.deltaY < 0 ? 1 : -1;
      this._angleDeg = (this._angleDeg + dir * 15) % 360;
      this._updateVisualRotation();
      this._stepBy(dir);
    };
    this._knobEl.addEventListener("wheel", onWheel, { passive: false });
    if (this._wheelTarget) {
      this._wheelTarget.addEventListener("wheel", onWheel, { passive: false });
    }
  }
}
