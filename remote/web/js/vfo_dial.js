/**
 * Haptic Virtual VFO Tuning Dial (SVG rotary encoder + step selector).
 *
 * Features:
 * - Circular mouse & touch drag (`pointerdown`/`pointermove`/`pointerup`, `touch-action: none`)
 * - Mouse wheel support over both the dial and frequency readout
 * - Step sizes: 10 Hz, 100 Hz, 1 kHz, 5 kHz, 12.5 kHz, 25 kHz (mode-aware defaults)
 * - Instant local visual rotation & frequency preview, throttled backend CAT writes (<= 10 Hz)
 * - Automatic band-limit clamping from active profile `capabilities.band_limits`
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

function normalizeAngleDelta(delta) {
  let d = delta;
  while (d > Math.PI) d -= 2 * Math.PI;
  while (d < -Math.PI) d += 2 * Math.PI;
  return d;
}

export class VirtualVfoDial {
  constructor({
    containerEl,
    wheelTargetEl,
    onPreviewFreq,
    onCommitFreq,
    isTuningAllowed,
  }) {
    this._container = containerEl;
    this._wheelTarget = wheelTargetEl;
    this._onPreviewFreq = onPreviewFreq;
    this._onCommitFreq = onCommitFreq;
    this._isTuningAllowed = isTuningAllowed || (() => true);

    this._freqHz = 145_500_000;
    this._stepHz = 12_500;
    this._userSelectedStep = false;
    this._bandLimits = [];
    this._angleDeg = 0;

    // Drag state
    this._dragging = false;
    this._activePointerId = null;
    this._lastAngle = 0;
    this._angleAccum = 0;

    // Backend write throttling state
    this._lastSentAt = 0;
    this._pendingFreqHz = null;
    this._throttleTimer = null;

    this._knobEl = null;
    this._rotorEl = null;
    this._stepReadoutEl = null;
    this._stepBtns = [];

    if (this._container) {
      this._renderMarkup();
      this._bindEvents();
    }
  }

  get isDragging() {
    return this._dragging;
  }

  get stepHz() {
    return this._stepHz;
  }

  setFrequency(hz) {
    if (typeof hz !== "number" || !Number.isFinite(hz) || hz <= 0) return;
    if (this._dragging || this._pendingFreqHz !== null) return;
    this._freqHz = Math.round(hz);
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
    // Keep tuning inside the active band segment if current frequency lies in one
    const curBand = this._bandLimits.find(([lo, hi]) => currentHz >= lo && currentHz <= hi);
    if (curBand) {
      const [lo, hi] = curBand;
      return Math.max(lo, Math.min(hi, clamped));
    }
    // Otherwise clamp to overall min..max of configured bands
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
    // Generate 36 subtle outer knurl ticks around the dial perimeter
    const ticks = [];
    for (let i = 0; i < 36; i += 1) {
      const a = (i * 10 * Math.PI) / 180;
      const r1 = i % 3 === 0 ? 50 : 53;
      const r2 = 58;
      const x1 = (64 + r1 * Math.cos(a)).toFixed(1);
      const y1 = (64 + r1 * Math.sin(a)).toFixed(1);
      const x2 = (64 + r2 * Math.cos(a)).toFixed(1);
      const y2 = (64 + r2 * Math.sin(a)).toFixed(1);
      ticks.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" class="vfo-tick${i % 3 === 0 ? " major" : ""}" />`);
    }

    const stepButtonsHtml = STEP_OPTIONS.map(
      (s) =>
        `<button type="button" class="seg-btn${s.hz === this._stepHz ? " active" : ""}" data-dial-step="${s.hz}">${s.label}</button>`
    ).join("");

    this._container.innerHTML = `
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
          <div class="vfo-dial-header">
            <span class="param-label">VFO-Tuning-Rad</span>
            <span class="mono vfo-step-badge" id="vfo-step-readout">12.5 kHz</span>
          </div>
          <div class="vfo-step-grid" id="vfo-step-group">
            ${stepButtonsHtml}
          </div>
          <div class="vfo-dial-hint">Kreisförmig drehen (Maus/Touch) oder Mausrad</div>
        </div>
      </div>
    `;

    this._knobEl = this._container.querySelector("#vfo-dial-knob");
    this._rotorEl = this._container.querySelector("#vfo-dial-rotor");
    this._stepReadoutEl = this._container.querySelector("#vfo-step-readout");
    this._stepBtns = [...this._container.querySelectorAll("[data-dial-step]")];
  }

  _pointerAngle(evt) {
    const rect = this._knobEl.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    return Math.atan2(evt.clientY - cy, evt.clientX - cx);
  }

  _bindEvents() {
    for (const btn of this._stepBtns) {
      btn.addEventListener("click", () => {
        this._setStep(Number(btn.dataset.dialStep), true);
      });
    }

    // Circular drag via Pointer Events (works identically on Desktop mouse & iOS/Android touch)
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
