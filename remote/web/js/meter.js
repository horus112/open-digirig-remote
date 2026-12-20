/**
 * Smooth LED-style RX S-meter substitute (dBFS bargraph with peak hold) + TX bar.
 */

const MIN_DB = -90;
const MAX_DB = 0;
const SEGMENTS = 36;

function dbToNorm(db) {
  if (typeof db !== "number" || Number.isNaN(db)) return 0;
  return Math.max(0, Math.min(1, (db - MIN_DB) / (MAX_DB - MIN_DB)));
}

export class AudioLevelMeter {
  constructor({ canvas, rxDbEl, txBarEl, txDbEl }) {
    this._canvas = canvas;
    this._ctx = canvas.getContext("2d");
    this._rxDbEl = rxDbEl;
    this._txBarEl = txBarEl;
    this._txDbEl = txDbEl;

    this._targetRx = 0;
    this._displayRx = 0;
    this._peakHold = 0;
    this._peakHoldAt = 0;
    this._cosOpen = false;
    this._rafId = null;
  }

  start() {
    if (this._rafId !== null) return;
    const tick = (now) => {
      this._render(now);
      this._rafId = requestAnimationFrame(tick);
    };
    this._rafId = requestAnimationFrame(tick);
  }

  stop() {
    if (this._rafId !== null) {
      cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
  }

  update(payload) {
    if (!payload) return;
    const rxRms = typeof payload.rx_rms_db === "number" ? payload.rx_rms_db : -96;
    const rxPeak = typeof payload.rx_peak_db === "number" ? payload.rx_peak_db : rxRms;
    const txRms = typeof payload.tx_rms_db === "number" ? payload.tx_rms_db : -96;

    this._cosOpen = Boolean(payload.cos_open);
    this._targetRx = dbToNorm(rxRms);

    const peakNorm = dbToNorm(rxPeak);
    const now = performance.now();
    if (peakNorm >= this._peakHold) {
      this._peakHold = peakNorm;
      this._peakHoldAt = now;
    }

    this._rxDbEl.textContent = `${rxRms.toFixed(1)} dBFS${payload.rx_clipping ? " CLIP" : ""}`;
    this._txDbEl.textContent = `${txRms.toFixed(1)} dBFS`;
    this._txBarEl.style.width = `${Math.round(dbToNorm(txRms) * 100)}%`;
  }

  _render(now) {
    // Fast attack, smooth decay
    const alpha = this._targetRx > this._displayRx ? 0.5 : 0.18;
    this._displayRx += (this._targetRx - this._displayRx) * alpha;

    if (now - this._peakHoldAt > 700) {
      this._peakHold = Math.max(this._displayRx, this._peakHold - 0.012);
    }

    const ctx = this._ctx;
    const w = this._canvas.width;
    const h = this._canvas.height;
    ctx.clearRect(0, 0, w, h);

    const padX = 4;
    const padY = 4;
    const gap = 2;
    const segW = (w - padX * 2 - gap * (SEGMENTS - 1)) / SEGMENTS;
    const segH = h - padY * 2;
    const litSegments = Math.round(this._displayRx * SEGMENTS);
    const peakIndex = Math.min(SEGMENTS - 1, Math.round(this._peakHold * SEGMENTS) - 1);

    for (let i = 0; i < SEGMENTS; i += 1) {
      const ratio = i / SEGMENTS;
      let litColor = this._cosOpen ? "#22c55e" : "#0ea5e9";
      if (ratio >= 0.85) {
        litColor = "#ef4444";
      } else if (ratio >= 0.65) {
        litColor = "#f59e0b";
      }

      const isLit = i < litSegments;
      const isPeak = i === peakIndex && this._peakHold > 0.04;
      ctx.fillStyle = isLit || isPeak ? litColor : "#1b2436";
      ctx.fillRect(padX + i * (segW + gap), padY, segW, segH);
    }
  }
}
