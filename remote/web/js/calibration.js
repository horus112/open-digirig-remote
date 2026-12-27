/**
 * Audio / Pegel Calibration Dialog:
 * 1. Real-time RX VU meter (-60..0 dBFS, Green -24..-6, Yellow -6..-1, Red >-1)
 *    with 1.5 s Peak-Hold, clickable CLIP indicator, and live Mini-Oscilloscope.
 * 2. Persistent RX & TX Gain sliders (-24..+12 dB / -30..+12 dB), TX Soft-Limiter,
 *    and savable profiles ("Sprache" / "Digimodes") + Reset (0 dB).
 * 3. Local 5-second Mic-Check (pure browser loopback via MediaRecorder + AnalyserNode)
 *    with strict zero-RF / PTT & WebRTC TX-mute safety interlocks.
 * 4. Server-side TX Sine Generator (1000/1500 Hz, -40..0 dBFS, safe -20 dBFS default)
 *    with 10 s PTT timeout and fail-safe shutdown.
 */

const VU_MIN_DB = -60;
const VU_MAX_DB = 0;
const PEAK_HOLD_MS = 1500;
const CLIP_DB_THRESHOLD = -0.1;
const DEFAULT_TX_DBFS = -20;
const DEFAULT_PTT_TIMEOUT_S = 10;
const MIC_CHECK_DURATION_MS = 5000;

function dbToRatio(db) {
  if (typeof db !== "number" || Number.isNaN(db)) return 0;
  return Math.max(0, Math.min(1, (db - VU_MIN_DB) / (VU_MAX_DB - VU_MIN_DB)));
}

function linearToDb(val) {
  if (!Number.isFinite(val) || val <= 1e-6) return -96.0;
  return Math.max(-96.0, 20 * Math.log10(val));
}

function formatSignedDb(val) {
  const num = Number(val) || 0;
  return `${num > 0 ? "+" : ""}${num.toFixed(1)} dB`;
}

function pickSupportedRecorderMimeType() {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }
  const candidates = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/mp4;codecs=mp4a.40.2",
    "audio/mp4",
  ];
  for (const mime of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(mime)) {
        return mime;
      }
    } catch {
      // Ignore probe errors on older browsers.
    }
  }
  return "";
}

export class AudioCalibrationTool {
  constructor({
    ws,
    getAuthHeaders,
    onToast,
    onConnectAudio,
    onEmergencyStop,
    getMicConstraints,
    getOutputVolume,
    onSetWebRtcMicMuted,
    onMicCheckActiveChange,
  }) {
    this._ws = ws;
    this._getAuthHeaders = getAuthHeaders;
    this._onToast = onToast;
    this._onConnectAudio = onConnectAudio;
    this._onEmergencyStop = onEmergencyStop;
    this._getMicConstraints = getMicConstraints;
    this._getOutputVolume = getOutputVolume;
    this._onSetWebRtcMicMuted = onSetWebRtcMicMuted;
    this._onMicCheckActiveChange = onMicCheckActiveChange;

    this._dialog = document.getElementById("modal-calibration");
    this._vuCanvas = document.getElementById("cal-vu-canvas");
    this._vuCtx = this._vuCanvas.getContext("2d");
    this._scopeCanvas = document.getElementById("cal-scope-canvas");
    this._scopeCtx = this._scopeCanvas.getContext("2d");

    this._rmsEl = document.getElementById("cal-rx-rms");
    this._peakEl = document.getElementById("cal-rx-peak");
    this._clipBtn = document.getElementById("btn-cal-clip");
    this._sourceBadge = document.getElementById("cal-rx-source");
    this._scopeHint = document.getElementById("cal-scope-hint");

    // Gain & Profile controls
    this._rxGainSlider = document.getElementById("cal-rx-gain");
    this._rxGainVal = document.getElementById("cal-rx-gain-val");
    this._txGainSlider = document.getElementById("cal-tx-gain");
    this._txGainVal = document.getElementById("cal-tx-gain-val");
    this._limiterChk = document.getElementById("chk-cal-limiter");
    this._btnResetGain = document.getElementById("btn-cal-reset-gain");

    // DSP & A/B Bypass controls
    this._btnDspBypass = document.getElementById("btn-dsp-bypass");
    this._btnDspAutoOpt = document.getElementById("btn-dsp-auto-opt");
    this._btnDspAutoUndo = document.getElementById("btn-dsp-auto-undo");
    this._dspAutoStatus = document.getElementById("dsp-auto-status");
    this._dspDigimodesBanner = document.getElementById("dsp-digimodes-banner");
    this._dspControlsWrap = document.getElementById("dsp-controls-wrap");
    this._dspRnnoiseHint = document.getElementById("dsp-rnnoise-hint");
    this._dspRxBandpass = document.getElementById("dsp-rx-bandpass");
    this._dspRxBandpassLabel = document.getElementById("dsp-rx-bandpass-label");
    this._dspRxDeclicker = document.getElementById("dsp-rx-declicker");
    this._dspRxAutonotch = document.getElementById("dsp-rx-autonotch");
    this._dspRxAgc = document.getElementById("dsp-rx-agc");
    this._dspRxGate = document.getElementById("dsp-rx-gate");
    this._dspRxNrStrength = document.getElementById("dsp-rx-nr-strength");
    this._dspRxNrVal = document.getElementById("dsp-rx-nr-val");
    this._dspEqLow = document.getElementById("dsp-eq-low");
    this._dspEqLowVal = document.getElementById("dsp-eq-low-val");
    this._dspEqMid = document.getElementById("dsp-eq-mid");
    this._dspEqMidVal = document.getElementById("dsp-eq-mid-val");
    this._dspEqHigh = document.getElementById("dsp-eq-high");
    this._dspEqHighVal = document.getElementById("dsp-eq-high-val");
    this._dspGateThresh = document.getElementById("dsp-gate-thresh");
    this._dspGateThreshVal = document.getElementById("dsp-gate-thresh-val");
    this._dspGateAtten = document.getElementById("dsp-gate-atten");
    this._dspGateAttenVal = document.getElementById("dsp-gate-atten-val");
    this._dspTxHp = document.getElementById("dsp-tx-hp");
    this._dspTxComp = document.getElementById("dsp-tx-comp");
    this._dspTxCompVal = document.getElementById("dsp-tx-comp-val");
    this._dspTxPres = document.getElementById("dsp-tx-pres");
    this._dspTxPresVal = document.getElementById("dsp-tx-pres-val");

    // Local 5 s Mic-Check controls
    this._mcStatusEl = document.getElementById("mc-status-text");
    this._mcPeakEl = document.getElementById("mc-peak-db");
    this._mcCountdownEl = document.getElementById("mc-countdown");
    this._mcVuBar = document.getElementById("mc-vu-bar");
    this._mcProgressBar = document.getElementById("mc-countdown-bar");
    this._btnMcRecord = document.getElementById("btn-mc-record");
    this._btnMcStop = document.getElementById("btn-mc-stop");
    this._btnMcReplay = document.getElementById("btn-mc-replay");
    this._mcAudioEl = document.getElementById("cal-miccheck-audio");

    // TX generator controls
    this._txSlider = document.getElementById("cal-tx-level");
    this._txLevelText = document.getElementById("cal-tx-level-val");
    this._btnToneOnly = document.getElementById("btn-cal-tone-only");
    this._btnTonePtt = document.getElementById("btn-cal-tone-ptt");
    this._btnStop = document.getElementById("btn-cal-stop");
    this._btnEmergency = document.getElementById("btn-cal-emergency");
    this._statusBox = document.getElementById("cal-tx-status-box");
    this._statusText = document.getElementById("cal-tx-status-text");
    this._countdownEl = document.getElementById("cal-countdown");
    this._countdownBar = document.getElementById("cal-countdown-bar");

    // Web Audio API live tap on WebRTC RX stream
    this._audioCtx = null;
    this._sourceNode = null;
    this._analyser = null;
    this._timeData = null;
    this._hasLiveStream = false;

    // RX meter state
    this._backendRx = { rms_db: -96.0, peak_db: -96.0, clipping: false };
    this._displayRmsDb = -96.0;
    this._peakHoldDb = -96.0;
    this._peakHoldAt = 0;
    this._clipLatched = false;
    this._rafId = null;

    // Persistent audio gain, DSP & profile state
    this._audioSettings = {
      active_profile: "voice",
      rx_gain_db: 0.0,
      tx_gain_db: 0.0,
      tx_soft_limiter: true,
      effective_dsp_bypass: false,
      rnnoise_available: false,
      dsp: {
        dsp_bypass: false,
        rx_bandpass: true,
        rx_bandpass_low_hz: 290,
        rx_bandpass_high_hz: 3000,
        rx_declicker: false,
        rx_autonotch: false,
        rx_nr_mode: "spectral",
        rx_nr_strength: 35,
        rx_eq_low_db: 0.0,
        rx_eq_mid_db: 0.0,
        rx_eq_high_db: 0.0,
        rx_agc: true,
        rx_noise_gate: false,
        rx_gate_threshold_db: -45.0,
        rx_gate_attenuation_db: -18.0,
        tx_highpass: true,
        tx_compressor: 35,
        tx_presence_db: 2.0,
      },
    };
    this._gainDebounceTimer = null;
    this._draggingGain = false;
    this._dspDebounceTimer = null;
    this._draggingDsp = false;
    this._autoOptRunning = false;
    this._autoOptUndoSnapshot = null;
    this._autoOptLastSummary = "";
    this._autoOptLastKind = "idle";

    // Mic-check state
    this._mcActive = false;
    this._mcPlaying = false;
    this._mcStream = null;
    this._mcRecorder = null;
    this._mcRecorderMimeType = "";
    this._mcChunks = [];
    this._mcAudioUrl = null;
    this._mcAudioCtx = null;
    this._mcAnalyser = null;
    this._mcTimeData = null;
    this._mcStartedAt = 0;
    this._mcPeakDb = -96.0;
    this._mcTimerId = null;
    this._mcRafId = null;

    // External PTT state (for safety interlock with Mic-Check)
    this._pttActive = false;

    // TX generator state
    this._selectedFreqHz = 1000;
    this._selectedLevelDbfs = DEFAULT_TX_DBFS;
    this._calState = {
      active: false,
      mode: "idle",
      owner_client_id: null,
      freq_hz: 1000,
      level_dbfs: DEFAULT_TX_DBFS,
      duration_s: DEFAULT_PTT_TIMEOUT_S,
      elapsed_s: 0,
      remaining_s: 0,
    };
    this._hbTimer = null;
    this._hbIntervalMs = 1000;
    this._updateDebounceTimer = null;

    this._bindEvents();
  }

  get isMicCheckActive() {
    return this._mcActive;
  }

  setHeartbeatInterval(ms) {
    if (typeof ms === "number" && ms >= 100) {
      this._hbIntervalMs = ms;
    }
  }

  setExternalPttActive(active) {
    this._pttActive = Boolean(active);
    if (this._pttActive && this._mcActive) {
      this._abortMicCheck("PTT aktiviert — Mic-Check abgebrochen.");
    }
    this._renderMicCheckUi();
  }

  attachRxStream(stream) {
    this._detachAudioGraph();
    if (!stream) {
      this._hasLiveStream = false;
      this._updateSourceUi();
      return;
    }
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      this._hasLiveStream = false;
      this._updateSourceUi();
      return;
    }
    try {
      this._audioCtx = new AudioCtx();
      if (this._audioCtx.state === "suspended") {
        this._audioCtx.resume().catch(() => {});
      }
      this._sourceNode = this._audioCtx.createMediaStreamSource(stream);
      this._analyser = this._audioCtx.createAnalyser();
      this._analyser.fftSize = 1024;
      this._analyser.smoothingTimeConstant = 0;
      // Passive tap only — do NOT connect to destination (prevents double playback).
      this._sourceNode.connect(this._analyser);
      this._timeData = new Float32Array(this._analyser.fftSize);
      this._hasLiveStream = true;
    } catch {
      this._detachAudioGraph();
      this._hasLiveStream = false;
    }
    this._updateSourceUi();
  }

  _detachAudioGraph() {
    if (this._sourceNode) {
      try {
        this._sourceNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this._sourceNode = null;
    }
    if (this._analyser) {
      try {
        this._analyser.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this._analyser = null;
    }
    if (this._audioCtx) {
      this._audioCtx.close().catch(() => {});
      this._audioCtx = null;
    }
    this._timeData = null;
  }

  _updateSourceUi() {
    if (this._hasLiveStream) {
      this._sourceBadge.textContent = "WebRTC Live (60 FPS)";
      this._sourceBadge.className = "badge badge-rx active";
      this._scopeHint.classList.add("hidden");
    } else {
      this._sourceBadge.textContent = "Backend-Pegel (20 Hz)";
      this._sourceBadge.className = "badge badge-neutral";
      this._scopeHint.classList.remove("hidden");
    }
  }

  open() {
    // Safety: always reset TX test tone level slider to safe -20 dBFS when opening if idle.
    if (!this._calState.active) {
      this._selectedLevelDbfs = DEFAULT_TX_DBFS;
      this._txSlider.value = String(DEFAULT_TX_DBFS);
      this._txLevelText.textContent = `${DEFAULT_TX_DBFS.toFixed(1)} dBFS`;
    }
    if (this._audioCtx && this._audioCtx.state === "suspended") {
      this._audioCtx.resume().catch(() => {});
    }
    // Sync persisted RX/TX Gain & active profile from backend when opening modal.
    if (this._ws.connected) {
      this._ws
        .sendCommand("audio.settings.get")
        .then((res) => {
          if (res?.audio_settings) this.updateAudioSettings(res.audio_settings);
        })
        .catch(() => {});
    }
    this._updateSourceUi();
    this._renderAudioSettingsUi();
    this._refreshMicCheckSupportNotice();
    this._renderMicCheckUi();
    this._renderTxUi();
    if (!this._dialog.open) {
      this._dialog.showModal();
    }
    this._startRenderLoop();
  }

  close() {
    this.forceStopLocal("dialog_closed");
    this._cleanupMicCheck(true);
    this._stopRenderLoop();
    if (this._dialog.open) {
      this._dialog.close();
    }
  }

  updateAudioSettings(payload) {
    if (!payload) return;
    this._audioSettings = { ...this._audioSettings, ...payload };
    this._renderAudioSettingsUi();
  }

  _renderAudioSettingsUi() {
    const s = this._audioSettings;
    for (const btn of document.querySelectorAll("#cal-profile-group .seg-btn")) {
      btn.classList.toggle("active", btn.dataset.calProfile === s.active_profile);
    }
    if (!this._draggingGain) {
      this._rxGainSlider.value = String(s.rx_gain_db ?? 0);
      this._rxGainVal.textContent = formatSignedDb(s.rx_gain_db ?? 0);
      this._txGainSlider.value = String(s.tx_gain_db ?? 0);
      this._txGainVal.textContent = formatSignedDb(s.tx_gain_db ?? 0);
    }
    this._limiterChk.checked = Boolean(s.tx_soft_limiter);

    // DSP & A/B Bypass UI
    const dsp = s.dsp || {};
    const isDigimodes = s.active_profile === "digimodes";
    const effectiveBypass = Boolean(isDigimodes || dsp.dsp_bypass || s.effective_dsp_bypass);

    this._dspDigimodesBanner.classList.toggle("hidden", !isDigimodes);
    this._dspControlsWrap.classList.toggle("disabled", isDigimodes);
    this._btnDspBypass.disabled = isDigimodes;
    this._btnDspBypass.classList.toggle("active", !effectiveBypass);
    this._btnDspBypass.textContent = effectiveBypass ? "DSP: BYPASS" : "DSP: AKTIV";

    // RNNoise availability notice
    const rnAvail = Boolean(s.rnnoise_available);
    const showRnHint = !rnAvail && dsp.rx_nr_mode === "rnnoise";
    this._dspRnnoiseHint.classList.toggle("hidden", !showRnHint);

    for (const btn of document.querySelectorAll("#dsp-nr-mode-group .seg-btn")) {
      btn.classList.toggle("active", btn.dataset.nrMode === (dsp.rx_nr_mode || "spectral"));
    }

    this._dspRxBandpass.checked = Boolean(dsp.rx_bandpass);
    if (this._dspRxBandpassLabel) {
      const bpLo = Number(dsp.rx_bandpass_low_hz ?? 290);
      const bpHi = Number(dsp.rx_bandpass_high_hz ?? 3000);
      this._dspRxBandpassLabel.textContent = `Bandpass & CTCSS (${bpLo}–${bpHi} Hz)`;
    }
    this._dspRxDeclicker.checked = Boolean(dsp.rx_declicker);
    this._dspRxAutonotch.checked = Boolean(dsp.rx_autonotch);
    this._dspRxAgc.checked = Boolean(dsp.rx_agc);
    this._dspRxGate.checked = Boolean(dsp.rx_noise_gate);
    this._dspTxHp.checked = Boolean(dsp.tx_highpass);

    this._renderAutoOptimizeUi(isDigimodes);

    if (!this._draggingDsp) {
      const nrVal = Number(dsp.rx_nr_strength ?? 35);
      this._dspRxNrStrength.value = String(nrVal);
      this._dspRxNrVal.textContent = `${nrVal} %`;

      const eqL = Number(dsp.rx_eq_low_db ?? 0);
      const eqM = Number(dsp.rx_eq_mid_db ?? 0);
      const eqH = Number(dsp.rx_eq_high_db ?? 0);
      this._dspEqLow.value = String(eqL);
      this._dspEqLowVal.textContent = formatSignedDb(eqL);
      this._dspEqMid.value = String(eqM);
      this._dspEqMidVal.textContent = formatSignedDb(eqM);
      this._dspEqHigh.value = String(eqH);
      this._dspEqHighVal.textContent = formatSignedDb(eqH);

      const gTh = Number(dsp.rx_gate_threshold_db ?? -45);
      const gAt = Number(dsp.rx_gate_attenuation_db ?? -18);
      this._dspGateThresh.value = String(gTh);
      this._dspGateThreshVal.textContent = `${gTh.toFixed(0)} dBFS`;
      this._dspGateAtten.value = String(gAt);
      this._dspGateAttenVal.textContent = `${gAt.toFixed(0)} dB`;

      const txC = Number(dsp.tx_compressor ?? 35);
      const txP = Number(dsp.tx_presence_db ?? 2);
      this._dspTxComp.value = String(txC);
      this._dspTxCompVal.textContent = `${txC} %`;
      this._dspTxPres.value = String(txP);
      this._dspTxPresVal.textContent = formatSignedDb(txP);
    }
  }

  _renderAutoOptimizeUi(isDigimodes) {
    if (!this._btnDspAutoOpt || !this._btnDspAutoUndo || !this._dspAutoStatus) return;

    this._btnDspAutoOpt.disabled = isDigimodes || this._autoOptRunning;
    this._btnDspAutoOpt.textContent = this._autoOptRunning
      ? "Analysiere Signal (2 s)…"
      : "✨ Auto-Optimieren (2 s)";
    this._btnDspAutoUndo.disabled =
      isDigimodes || this._autoOptRunning || !this._autoOptUndoSnapshot;

    this._dspAutoStatus.classList.remove("dsp-auto-ok", "dsp-auto-err", "dsp-auto-busy");
    if (isDigimodes) {
      this._dspAutoStatus.textContent =
        "Auto-Optimieren ist im Profil „Digimodes“ deaktiviert (linearer Signalpfad).";
    } else if (this._autoOptRunning) {
      this._dspAutoStatus.textContent = "Analysiere Rohsignal (2 s) — bitte kurz warten…";
      this._dspAutoStatus.classList.add("dsp-auto-busy");
    } else if (this._autoOptLastSummary) {
      this._dspAutoStatus.textContent = this._autoOptLastSummary;
      if (this._autoOptLastKind === "ok") {
        this._dspAutoStatus.classList.add("dsp-auto-ok");
      } else if (this._autoOptLastKind === "err") {
        this._dspAutoStatus.classList.add("dsp-auto-err");
      }
    } else {
      this._dspAutoStatus.textContent =
        "Analysiert 2 s Live-RX-Signal (Pre-DSP) und stimmt Bandpass, NR, EQ, Gate & RX-Gain ab.";
    }
  }

  async _runAutoOptimize() {
    if (this._autoOptRunning || this._audioSettings.active_profile === "digimodes") return;

    // Save current RX-DSP + bypass + RX-Gain state before optimizing (for 1-click Undo)
    const cur = this._audioSettings;
    const curDsp = cur.dsp || {};
    const snapshot = {
      rx_gain_db: Number(cur.rx_gain_db ?? 0),
      dsp: {
        dsp_bypass: Boolean(curDsp.dsp_bypass),
        rx_bandpass: Boolean(curDsp.rx_bandpass),
        rx_bandpass_low_hz: Number(curDsp.rx_bandpass_low_hz ?? 290),
        rx_bandpass_high_hz: Number(curDsp.rx_bandpass_high_hz ?? 3000),
        rx_declicker: Boolean(curDsp.rx_declicker),
        rx_autonotch: Boolean(curDsp.rx_autonotch),
        rx_nr_mode: curDsp.rx_nr_mode || "spectral",
        rx_nr_strength: Number(curDsp.rx_nr_strength ?? 35),
        rx_eq_low_db: Number(curDsp.rx_eq_low_db ?? 0),
        rx_eq_mid_db: Number(curDsp.rx_eq_mid_db ?? 0),
        rx_eq_high_db: Number(curDsp.rx_eq_high_db ?? 0),
        rx_agc: Boolean(curDsp.rx_agc),
        rx_noise_gate: Boolean(curDsp.rx_noise_gate),
        rx_gate_threshold_db: Number(curDsp.rx_gate_threshold_db ?? -45),
        rx_gate_attenuation_db: Number(curDsp.rx_gate_attenuation_db ?? -18),
      },
    };

    this._autoOptRunning = true;
    this._renderAutoOptimizeUi(false);

    try {
      const headers = {
        "Content-Type": "application/json",
        ...(this._getAuthHeaders?.() || {}),
      };
      const resp = await fetch("/api/audio/auto-optimize", {
        method: "POST",
        headers,
        body: JSON.stringify({ duration_s: 2.0 }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.detail || `Auto-Optimierung fehlgeschlagen (${resp.status})`);
      }

      this._autoOptUndoSnapshot = snapshot;
      this._autoOptLastSummary = data.summary || "RX-DSP automatisch optimiert.";
      this._autoOptLastKind = "ok";
      if (data.audio_settings) {
        this._draggingGain = false;
        this._draggingDsp = false;
        this.updateAudioSettings(data.audio_settings);
      }
      this._onToast?.("RX-DSP automatisch optimiert", "ok", 3500);
    } catch (err) {
      this._autoOptLastSummary = `Fehler: ${err.message || "Auto-Optimierung fehlgeschlagen"}`;
      this._autoOptLastKind = "err";
      this._onToast?.(this._autoOptLastSummary, "err", 4500);
    } finally {
      this._autoOptRunning = false;
      this._renderAutoOptimizeUi(this._audioSettings.active_profile === "digimodes");
    }
  }

  async _undoAutoOptimize() {
    if (
      this._autoOptRunning ||
      !this._autoOptUndoSnapshot ||
      this._audioSettings.active_profile === "digimodes"
    ) {
      return;
    }
    const snap = this._autoOptUndoSnapshot;
    try {
      const res = await this._ws.sendCommand("audio.settings.update", snap);
      this._autoOptUndoSnapshot = null;
      this._autoOptLastSummary = "Vorherige RX-DSP- & RX-Gain-Werte wiederhergestellt.";
      this._autoOptLastKind = "idle";
      this._draggingGain = false;
      this._draggingDsp = false;
      if (res?.audio_settings) {
        this.updateAudioSettings(res.audio_settings);
      } else {
        this._renderAutoOptimizeUi(false);
      }
      this._onToast?.("Auto-Optimierung rückgängig gemacht", "ok", 3000);
    } catch (err) {
      this._onToast?.(err.message, "err", 4000);
    }
  }

  _pushDspUpdate(dspPatch, immediate = false) {
    if (!this._ws.connected) return;
    const send = () => {
      this._ws
        .sendCommand("audio.settings.update", { dsp: dspPatch })
        .then((res) => {
          if (res?.audio_settings) this.updateAudioSettings(res.audio_settings);
        })
        .catch((err) => this._onToast?.(err.message, "err"))
        .finally(() => {
          this._draggingDsp = false;
        });
    };
    clearTimeout(this._dspDebounceTimer);
    if (immediate) {
      send();
    } else {
      this._dspDebounceTimer = setTimeout(send, 75);
    }
  }

  _pushGainUpdate(patch) {
    if (!this._ws.connected) return;
    clearTimeout(this._gainDebounceTimer);
    this._gainDebounceTimer = setTimeout(() => {
      this._ws
        .sendCommand("audio.settings.update", patch)
        .then((res) => {
          if (res?.audio_settings) this.updateAudioSettings(res.audio_settings);
        })
        .catch((err) => this._onToast?.(err.message, "err"))
        .finally(() => {
          this._draggingGain = false;
        });
    }, 80);
  }

  updateBackendAudioLevel(payload) {
    if (!payload) return;
    this._backendRx = {
      rms_db: typeof payload.rx_rms_db === "number" ? payload.rx_rms_db : -96.0,
      peak_db: typeof payload.rx_peak_db === "number" ? payload.rx_peak_db : -96.0,
      clipping: Boolean(payload.rx_clipping),
    };
  }

  updateCalibrationState(payload) {
    if (!payload) return;
    const wasActive = this._calState.active;
    this._calState = { ...this._calState, ...payload };

    if (!this._calState.active) {
      this._stopHeartbeat();
      if (wasActive && payload.reason && payload.reason !== "manual_stop") {
        const label =
          payload.reason === "timeout"
            ? "PTT-Sicherheits-Timeout abgelaufen — Testton & PTT gestoppt."
            : `Audio-Test gestoppt (${payload.reason}).`;
        this._onToast?.(label, payload.reason === "timeout" ? "warn" : "err", 4500);
      }
    }
    this._renderTxUi();
    this._renderMicCheckUi();
  }

  onConnectionLost() {
    this._stopHeartbeat();
    this._calState = { ...this._calState, active: false, mode: "idle", remaining_s: 0 };
    this._renderTxUi();
    this._renderMicCheckUi();
  }

  forceStopLocal(reason = "manual_stop") {
    this._stopHeartbeat();
    if (this._calState.active && this._calState.owner_client_id === this._ws.clientId) {
      this._ws.sendRaw("calibration.stop", { reason });
    }
  }

  // --- Local 5-Second Mic-Check (Pure Browser Loopback, Zero RF) ---

  _getMicCheckSupportError() {
    if (!window.isSecureContext) {
      return "Mikrofon im Browser gesperrt: Bitte über https:// oder direkt über http://localhost aufrufen.";
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      return "Mikrofon im Browser nicht verfügbar (getUserMedia fehlt). Bitte über https:// oder http://localhost aufrufen.";
    }
    if (typeof MediaRecorder === "undefined") {
      return "Aufnahme nicht unterstützt: Dieser Browser unterstützt keinen MediaRecorder.";
    }
    return null;
  }

  _setMicCheckStatus(text, isError = false) {
    this._mcStatusEl.textContent = text;
    this._mcStatusEl.classList.toggle("mc-status-error", Boolean(isError));
  }

  _refreshMicCheckSupportNotice() {
    const err = this._getMicCheckSupportError();
    if (err) {
      this._setMicCheckStatus(err, true);
    } else if (!this._mcActive && !this._mcPlaying && !this._mcAudioUrl) {
      this._setMicCheckStatus("Bereit für lokale 5-Sekunden-Sprachprobe", false);
    }
  }

  async _startMicCheck() {
    if (this._mcActive || this._pttActive || this._calState.active) {
      this._onToast?.("Mic-Check gesperrt solange PTT oder TX-Testton aktiv ist.", "warn");
      return;
    }
    const supportErr = this._getMicCheckSupportError();
    if (supportErr) {
      this._setMicCheckStatus(supportErr, true);
      this._onToast?.(supportErr, "err", 6000);
      return;
    }

    // Stop any previous replay cleanly
    this._stopMicCheckPlayback();
    this._revokeMicCheckBlob();

    // iOS Safari unlock: create/resume AudioContext synchronously inside user click gesture
    // and touch the <audio> element before awaiting getUserMedia.
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) {
      try {
        this._mcAudioCtx = new AudioCtx();
        if (this._mcAudioCtx.state === "suspended") {
          this._mcAudioCtx.resume().catch(() => {});
        }
      } catch {
        this._mcAudioCtx = null;
      }
    }
    try {
      this._mcAudioEl.load();
    } catch {
      // Ignore preload errors on older browsers.
    }

    // CRITICAL SAFETY: mute WebRTC outgoing mic track & lock PTT before recording!
    this._mcActive = true;
    this._onSetWebRtcMicMuted?.(true);
    this._onMicCheckActiveChange?.(true);
    this._renderTxUi();
    this._renderMicCheckUi();

    try {
      const constraints = this._getMicConstraints?.() || { audio: true, video: false };
      this._mcStream = await navigator.mediaDevices.getUserMedia(constraints);

      // Live input VU meter during recording via Web Audio AnalyserNode
      if (this._mcAudioCtx) {
        if (this._mcAudioCtx.state === "suspended") {
          await this._mcAudioCtx.resume().catch(() => {});
        }
        const src = this._mcAudioCtx.createMediaStreamSource(this._mcStream);
        this._mcAnalyser = this._mcAudioCtx.createAnalyser();
        this._mcAnalyser.fftSize = 1024;
        src.connect(this._mcAnalyser);
        this._mcTimeData = new Float32Array(this._mcAnalyser.fftSize);
      }

      this._mcChunks = [];
      this._mcPeakDb = -96.0;
      this._mcStartedAt = performance.now();

      // Dynamic MIME type negotiation for Chrome/Firefox (webm) AND iOS Safari (mp4)
      const chosenMime = pickSupportedRecorderMimeType();
      this._mcRecorderMimeType = chosenMime;
      const recorder = chosenMime
        ? new MediaRecorder(this._mcStream, { mimeType: chosenMime })
        : new MediaRecorder(this._mcStream);
      this._mcRecorder = recorder;
      recorder.addEventListener("dataavailable", (evt) => {
        if (evt.data && evt.data.size > 0) {
          this._mcChunks.push(evt.data);
        }
      });
      recorder.addEventListener("stop", () => {
        this._finishMicCheckRecording();
      });

      recorder.start();
      this._setMicCheckStatus("Aufnahme läuft — bitte sprechen (kein HF)…", false);
      this._startMicCheckMeterLoop();

      this._mcTimerId = setTimeout(() => {
        this._stopMicCheckRecording();
      }, MIC_CHECK_DURATION_MS);

      this._renderMicCheckUi();
    } catch (err) {
      this._cleanupMicCheck(false);
      const errMsg = `Mic-Check fehlgeschlagen: ${err.message || err.name}`;
      this._setMicCheckStatus(errMsg, true);
      this._onToast?.(errMsg, "err", 5000);
    }
  }

  _stopMicCheckRecording() {
    if (this._mcTimerId !== null) {
      clearTimeout(this._mcTimerId);
      this._mcTimerId = null;
    }
    if (this._mcRecorder && this._mcRecorder.state === "recording") {
      try {
        this._mcRecorder.stop();
      } catch {
        this._finishMicCheckRecording();
      }
    }
  }

  _finishMicCheckRecording() {
    this._stopMicCheckMeterLoop();
    this._releaseMicCheckStream();

    const hadChunks = this._mcChunks.length > 0;
    const effectiveMime =
      this._mcRecorder?.mimeType ||
      this._mcChunks[0]?.type ||
      this._mcRecorderMimeType ||
      "audio/mp4";
    const blob = hadChunks ? new Blob(this._mcChunks, { type: effectiveMime }) : null;
    this._mcRecorder = null;
    this._mcChunks = [];

    if (blob && this._dialog.open) {
      this._mcAudioUrl = URL.createObjectURL(blob);
      this._setMicCheckStatus(
        `Aufnahme beendet (Peak ${this._mcPeakDb.toFixed(1)} dBFS) — Wiedergabe…`,
        false
      );
      this._playMicCheckRecording();
    } else {
      this._endMicCheckLock();
    }
  }

  _playMicCheckRecording() {
    if (!this._mcAudioUrl) return;
    this._stopMicCheckPlayback();

    const volPct = this._getOutputVolume ? this._getOutputVolume() : 100;
    this._mcAudioEl.volume = Math.max(0, Math.min(1, volPct / 100));
    this._mcAudioEl.src = this._mcAudioUrl;
    this._mcAudioEl.load();
    this._mcPlaying = true;
    this._setMicCheckStatus(
      `Wiedergabe läuft (Peak ${this._mcPeakDb.toFixed(1)} dBFS)…`,
      false
    );
    this._renderMicCheckUi();

    const playPromise = this._mcAudioEl.play();
    if (playPromise && typeof playPromise.catch === "function") {
      playPromise.catch(() => {
        this._mcPlaying = false;
        this._setMicCheckStatus(
          "Automatische Wiedergabe auf diesem Gerät blockiert — bitte auf „Nochmal abspielen“ tippen.",
          false
        );
        this._onToast?.(
          "Autoplay blockiert — bitte auf „Nochmal abspielen“ tippen.",
          "warn",
          4000
        );
        this._endMicCheckLock();
      });
    }
  }

  _stopMicCheckPlayback() {
    if (!this._mcAudioEl.paused) {
      this._mcAudioEl.pause();
    }
    this._mcAudioEl.currentTime = 0;
    this._mcPlaying = false;
  }

  _endMicCheckLock() {
    this._mcActive = false;
    this._mcPlaying = false;
    this._onSetWebRtcMicMuted?.(false);
    this._onMicCheckActiveChange?.(false);
    this._mcCountdownEl.textContent = "5.0 s";
    this._mcProgressBar.style.width = "0%";
    this._mcVuBar.style.width = "0%";
    this._renderTxUi();
    this._renderMicCheckUi();
  }

  _abortMicCheck(message) {
    this._cleanupMicCheck(false);
    if (message) {
      this._mcStatusEl.textContent = message;
    }
  }

  _cleanupMicCheck(revokeBlob) {
    if (this._mcTimerId !== null) {
      clearTimeout(this._mcTimerId);
      this._mcTimerId = null;
    }
    this._stopMicCheckMeterLoop();
    if (this._mcRecorder && this._mcRecorder.state === "recording") {
      try {
        this._mcRecorder.ondataavailable = null;
        this._mcRecorder.onstop = null;
        this._mcRecorder.stop();
      } catch {
        // Ignore stop error.
      }
    }
    this._mcRecorder = null;
    this._mcChunks = [];
    this._releaseMicCheckStream();
    this._stopMicCheckPlayback();
    if (revokeBlob) {
      this._revokeMicCheckBlob();
      this._refreshMicCheckSupportNotice();
      this._mcPeakEl.textContent = "-96.0 dBFS";
    }
    this._endMicCheckLock();
  }

  _releaseMicCheckStream() {
    if (this._mcStream) {
      for (const t of this._mcStream.getTracks()) {
        t.stop();
      }
      this._mcStream = null;
    }
    if (this._mcAudioCtx) {
      this._mcAudioCtx.close().catch(() => {});
      this._mcAudioCtx = null;
    }
    this._mcAnalyser = null;
    this._mcTimeData = null;
  }

  _revokeMicCheckBlob() {
    if (this._mcAudioUrl) {
      URL.revokeObjectURL(this._mcAudioUrl);
      this._mcAudioUrl = null;
    }
    this._mcAudioEl.removeAttribute("src");
  }

  _startMicCheckMeterLoop() {
    this._stopMicCheckMeterLoop();
    const tick = (now) => {
      if (!this._mcRecorder || this._mcRecorder.state !== "recording") return;
      const elapsedMs = Math.max(0, now - this._mcStartedAt);
      const remS = Math.max(0, (MIC_CHECK_DURATION_MS - elapsedMs) / 1000);
      this._mcCountdownEl.textContent = `${remS.toFixed(1)} s`;
      this._mcProgressBar.style.width = `${Math.min(100, (elapsedMs / MIC_CHECK_DURATION_MS) * 100).toFixed(1)}%`;

      if (this._mcAnalyser && this._mcTimeData) {
        this._mcAnalyser.getFloatTimeDomainData(this._mcTimeData);
        let peak = 0;
        let sumSq = 0;
        for (let i = 0; i < this._mcTimeData.length; i += 1) {
          const s = this._mcTimeData[i];
          sumSq += s * s;
          const abs = Math.abs(s);
          if (abs > peak) peak = abs;
        }
        const rmsDb = linearToDb(Math.sqrt(sumSq / this._mcTimeData.length));
        const peakDb = linearToDb(peak);
        if (peakDb > this._mcPeakDb) {
          this._mcPeakDb = peakDb;
        }
        this._mcPeakEl.textContent = `${this._mcPeakDb.toFixed(1)} dBFS`;
        this._mcVuBar.style.width = `${Math.round(dbToRatio(rmsDb) * 100)}%`;
      }
      this._mcRafId = requestAnimationFrame(tick);
    };
    this._mcRafId = requestAnimationFrame(tick);
  }

  _stopMicCheckMeterLoop() {
    if (this._mcRafId !== null) {
      cancelAnimationFrame(this._mcRafId);
      this._mcRafId = null;
    }
  }

  _renderMicCheckUi() {
    const blockedByTx = this._pttActive || this._calState.active;
    const isRecording = Boolean(this._mcRecorder && this._mcRecorder.state === "recording");
    this._btnMcRecord.disabled = blockedByTx || isRecording || this._mcPlaying;
    this._btnMcStop.disabled = !isRecording && !this._mcPlaying;
    this._btnMcReplay.disabled = !this._mcAudioUrl || isRecording || this._mcPlaying || blockedByTx;
  }

  // --- TX Calibration Generator ---

  _startHeartbeat() {
    this._stopHeartbeat();
    this._hbTimer = setInterval(() => {
      if (!this._ws.connected || !this._calState.active) {
        this._stopHeartbeat();
        return;
      }
      this._ws.sendRaw("calibration.heartbeat", {});
    }, this._hbIntervalMs);
  }

  _stopHeartbeat() {
    if (this._hbTimer !== null) {
      clearInterval(this._hbTimer);
      this._hbTimer = null;
    }
  }

  async _startMode(mode) {
    if (this._mcActive) {
      this._onToast?.("Bitte zuerst den Mic-Check beenden.", "warn");
      return;
    }
    if (!this._ws.connected) {
      this._onToast?.("Keine WebSocket-Verbindung", "err");
      return;
    }
    const payload = {
      mode,
      freq_hz: this._selectedFreqHz,
      level_dbfs: this._selectedLevelDbfs,
    };
    if (mode === "tone_ptt") {
      payload.duration_s = DEFAULT_PTT_TIMEOUT_S;
    }

    try {
      const res = await this._ws.sendCommand("calibration.start", payload);
      if (res?.calibration) {
        this._calState = res.calibration;
      }
      this._startHeartbeat();
      this._renderTxUi();
      this._renderMicCheckUi();
    } catch (err) {
      this._stopHeartbeat();
      this._onToast?.(err.message, "err", 4500);
      this._renderTxUi();
      this._renderMicCheckUi();
    }
  }

  async _stopGenerator() {
    this._stopHeartbeat();
    try {
      const res = await this._ws.sendCommand("calibration.stop", {});
      if (res?.calibration) {
        this._calState = res.calibration;
      }
    } catch (err) {
      this._onToast?.(err.message, "err");
    }
    this._renderTxUi();
    this._renderMicCheckUi();
  }

  _sendLiveUpdate() {
    if (!this._calState.active || this._calState.owner_client_id !== this._ws.clientId) {
      return;
    }
    clearTimeout(this._updateDebounceTimer);
    this._updateDebounceTimer = setTimeout(() => {
      if (!this._calState.active) return;
      this._ws
        .sendCommand("calibration.update", {
          freq_hz: this._selectedFreqHz,
          level_dbfs: this._selectedLevelDbfs,
        })
        .catch((err) => this._onToast?.(err.message, "err"));
    }, 60);
  }

  _renderTxUi() {
    const active = Boolean(this._calState.active);
    const ownedByMe = active && this._calState.owner_client_id === this._ws.clientId;
    const busyOther = active && !ownedByMe;
    const isPttMode = active && this._calState.mode === "tone_ptt";

    this._btnToneOnly.disabled =
      this._mcActive || busyOther || (ownedByMe && this._calState.mode === "tone_only");
    this._btnTonePtt.disabled = this._mcActive || busyOther || (ownedByMe && isPttMode);
    this._btnStop.disabled = !ownedByMe;

    this._statusBox.classList.toggle("active-tone", active && !isPttMode);
    this._statusBox.classList.toggle("active-ptt", isPttMode);

    if (isPttMode) {
      this._statusText.textContent = `SENDEN AKTIV: ${this._calState.freq_hz} Hz @ ${this._calState.level_dbfs.toFixed(1)} dBFS (Mikrofon stumm)`;
      const rem = Math.max(0, Number(this._calState.remaining_s) || 0);
      const dur = Math.max(1, Number(this._calState.duration_s) || DEFAULT_PTT_TIMEOUT_S);
      this._countdownEl.textContent = `Auto-Stopp in ${rem.toFixed(1)} s`;
      this._countdownBar.style.width = `${Math.min(100, (rem / dur) * 100).toFixed(1)}%`;
    } else if (active) {
      this._statusText.textContent = `NUR TON (ohne PTT): ${this._calState.freq_hz} Hz @ ${this._calState.level_dbfs.toFixed(1)} dBFS`;
      const rem = Math.max(0, Number(this._calState.remaining_s) || 0);
      const dur = Math.max(1, Number(this._calState.duration_s) || 60);
      this._countdownEl.textContent = `${rem.toFixed(0)} s`;
      this._countdownBar.style.width = `${Math.min(100, (rem / dur) * 100).toFixed(1)}%`;
    } else {
      this._statusText.textContent = "Generator inaktiv (Normalbetrieb)";
      this._countdownEl.textContent = `PTT-Limit: ${DEFAULT_PTT_TIMEOUT_S} s`;
      this._countdownBar.style.width = "0%";
    }
  }

  _resetClip() {
    this._clipLatched = false;
    this._peakHoldDb = -96.0;
    this._clipBtn.classList.remove("clipped");
    this._clipBtn.textContent = "CLIP";
  }

  _bindEvents() {
    // Open buttons (Topbar + Audio card)
    document.getElementById("btn-open-calibration").addEventListener("click", () => this.open());
    document.getElementById("btn-audio-calibrate").addEventListener("click", () => this.open());

    // Close modal -> immediate fail-safe stop of tone, PTT & Mic-Check
    document.getElementById("btn-cal-close").addEventListener("click", () => this.close());
    this._dialog.addEventListener("close", () => {
      this.forceStopLocal("dialog_closed");
      this._cleanupMicCheck(true);
      this._stopRenderLoop();
    });
    this._dialog.addEventListener("cancel", () => {
      this.forceStopLocal("dialog_cancelled");
      this._cleanupMicCheck(true);
      this._stopRenderLoop();
    });

    // Fail-safe on tab hide / reload / page leave
    document.addEventListener("visibilitychange", () => {
      if (document.hidden && this._calState.active) {
        this.forceStopLocal("tab_hidden");
      }
      if (document.hidden && this._mcActive) {
        this._abortMicCheck("Tab gewechselt — Mic-Check gestoppt.");
      }
    });
    window.addEventListener("pagehide", () => {
      this.forceStopLocal("page_unload");
      this._cleanupMicCheck(true);
    });
    window.addEventListener("beforeunload", () => this.forceStopLocal("page_unload"));

    // Clickable CLIP reset indicator
    this._clipBtn.addEventListener("click", () => this._resetClip());

    // Quick WebRTC connect inside scope hint
    document.getElementById("btn-cal-connect-webrtc").addEventListener("click", () => {
      this._onConnectAudio?.();
    });

    // Profile selector ("voice" / "digimodes") & Reset (0 dB)
    for (const btn of document.querySelectorAll("#cal-profile-group .seg-btn")) {
      btn.addEventListener("click", async () => {
        const profile = btn.dataset.calProfile;
        try {
          const res = await this._ws.sendCommand("audio.profile.select", { profile });
          if (res?.audio_settings) this.updateAudioSettings(res.audio_settings);
          this._onToast?.(
            `Profil „${profile === "digimodes" ? "Digimodes" : "Sprache"}“ aktiv`,
            "ok"
          );
        } catch (err) {
          this._onToast?.(err.message, "err");
        }
      });
    }

    this._btnResetGain.addEventListener("click", async () => {
      try {
        const res = await this._ws.sendCommand("audio.profile.reset", {});
        if (res?.audio_settings) this.updateAudioSettings(res.audio_settings);
        this._onToast?.("Aktuelles Profil auf 0 dB zurückgesetzt", "ok");
      } catch (err) {
        this._onToast?.(err.message, "err");
      }
    });

    // Persistent RX / TX Gain sliders + Soft-Limiter checkbox
    this._rxGainSlider.addEventListener("input", () => {
      this._draggingGain = true;
      const val = Number.parseFloat(this._rxGainSlider.value);
      this._rxGainVal.textContent = formatSignedDb(val);
      this._pushGainUpdate({ rx_gain_db: val });
    });

    this._txGainSlider.addEventListener("input", () => {
      this._draggingGain = true;
      const val = Number.parseFloat(this._txGainSlider.value);
      this._txGainVal.textContent = formatSignedDb(val);
      this._pushGainUpdate({ tx_gain_db: val });
    });

    this._limiterChk.addEventListener("change", () => {
      this._pushGainUpdate({ tx_soft_limiter: this._limiterChk.checked });
    });

    // Global A/B DSP Bypass (immediate zero-latency toggle)
    this._btnDspBypass.addEventListener("click", () => {
      if (this._audioSettings.active_profile === "digimodes") return;
      const curBypass = Boolean(this._audioSettings.dsp?.dsp_bypass);
      this._pushDspUpdate({ dsp_bypass: !curBypass }, true);
    });

    // Auto-Optimize (2 s raw pre-DSP analysis) & 1-click Undo
    this._btnDspAutoOpt?.addEventListener("click", () => this._runAutoOptimize());
    this._btnDspAutoUndo?.addEventListener("click", () => this._undoAutoOptimize());

    // RX & TX DSP checkboxes (immediate)
    this._dspRxBandpass.addEventListener("change", () =>
      this._pushDspUpdate({ rx_bandpass: this._dspRxBandpass.checked }, true)
    );
    this._dspRxDeclicker.addEventListener("change", () =>
      this._pushDspUpdate({ rx_declicker: this._dspRxDeclicker.checked }, true)
    );
    this._dspRxAutonotch.addEventListener("change", () =>
      this._pushDspUpdate({ rx_autonotch: this._dspRxAutonotch.checked }, true)
    );
    this._dspRxAgc.addEventListener("change", () =>
      this._pushDspUpdate({ rx_agc: this._dspRxAgc.checked }, true)
    );
    this._dspRxGate.addEventListener("change", () =>
      this._pushDspUpdate({ rx_noise_gate: this._dspRxGate.checked }, true)
    );
    this._dspTxHp.addEventListener("change", () =>
      this._pushDspUpdate({ tx_highpass: this._dspTxHp.checked }, true)
    );

    // NR mode selector (Spectral / RNNoise)
    for (const btn of document.querySelectorAll("#dsp-nr-mode-group .seg-btn")) {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.nrMode;
        this._pushDspUpdate({ rx_nr_mode: mode }, true);
      });
    }

    // DSP sliders (debounced live sync)
    this._dspRxNrStrength.addEventListener("input", () => {
      this._draggingDsp = true;
      const val = Number(this._dspRxNrStrength.value);
      this._dspRxNrVal.textContent = `${val} %`;
      this._pushDspUpdate({ rx_nr_strength: val });
    });

    const bindEqSlider = (slider, labelEl, field) => {
      slider.addEventListener("input", () => {
        this._draggingDsp = true;
        const val = Number.parseFloat(slider.value);
        labelEl.textContent = formatSignedDb(val);
        this._pushDspUpdate({ [field]: val });
      });
    };
    bindEqSlider(this._dspEqLow, this._dspEqLowVal, "rx_eq_low_db");
    bindEqSlider(this._dspEqMid, this._dspEqMidVal, "rx_eq_mid_db");
    bindEqSlider(this._dspEqHigh, this._dspEqHighVal, "rx_eq_high_db");

    this._dspGateThresh.addEventListener("input", () => {
      this._draggingDsp = true;
      const val = Number.parseFloat(this._dspGateThresh.value);
      this._dspGateThreshVal.textContent = `${val.toFixed(0)} dBFS`;
      this._pushDspUpdate({ rx_gate_threshold_db: val });
    });
    this._dspGateAtten.addEventListener("input", () => {
      this._draggingDsp = true;
      const val = Number.parseFloat(this._dspGateAtten.value);
      this._dspGateAttenVal.textContent = `${val.toFixed(0)} dB`;
      this._pushDspUpdate({ rx_gate_attenuation_db: val });
    });

    this._dspTxComp.addEventListener("input", () => {
      this._draggingDsp = true;
      const val = Number(this._dspTxComp.value);
      this._dspTxCompVal.textContent = `${val} %`;
      this._pushDspUpdate({ tx_compressor: val });
    });
    this._dspTxPres.addEventListener("input", () => {
      this._draggingDsp = true;
      const val = Number.parseFloat(this._dspTxPres.value);
      this._dspTxPresVal.textContent = formatSignedDb(val);
      this._pushDspUpdate({ tx_presence_db: val });
    });

    // Mic-Check buttons & playback end event
    this._btnMcRecord.addEventListener("click", () => this._startMicCheck());
    this._btnMcStop.addEventListener("click", () => {
      if (this._mcRecorder && this._mcRecorder.state === "recording") {
        this._stopMicCheckRecording();
      } else {
        this._stopMicCheckPlayback();
        this._mcStatusEl.textContent = "Wiedergabe gestoppt.";
        this._endMicCheckLock();
      }
    });
    this._btnMcReplay.addEventListener("click", () => {
      if (this._pttActive || this._calState.active || !this._mcAudioUrl) return;
      this._mcActive = true;
      this._onSetWebRtcMicMuted?.(true);
      this._onMicCheckActiveChange?.(true);
      this._playMicCheckRecording();
    });
    this._mcAudioEl.addEventListener("ended", () => {
      this._mcPlaying = false;
      this._setMicCheckStatus(
        `Fertig (Peak ${this._mcPeakDb.toFixed(1)} dBFS) — bereit zum erneuten Abspielen.`,
        false
      );
      this._endMicCheckLock();
    });

    // Frequency selector (1000 Hz / 1500 Hz)
    for (const btn of document.querySelectorAll("#cal-freq-group .seg-btn")) {
      btn.addEventListener("click", () => {
        for (const b of document.querySelectorAll("#cal-freq-group .seg-btn")) {
          b.classList.remove("active");
        }
        btn.classList.add("active");
        this._selectedFreqHz = Number(btn.dataset.calFreq);
        this._sendLiveUpdate();
      });
    }

    // TX generator level slider (-40..0 dBFS)
    this._txSlider.addEventListener("input", () => {
      this._selectedLevelDbfs = Number.parseFloat(this._txSlider.value);
      this._txLevelText.textContent = `${this._selectedLevelDbfs.toFixed(1)} dBFS`;
      this._sendLiveUpdate();
    });

    // Mode buttons
    this._btnToneOnly.addEventListener("click", () => this._startMode("tone_only"));
    this._btnTonePtt.addEventListener("click", () => this._startMode("tone_ptt"));
    this._btnStop.addEventListener("click", () => this._stopGenerator());
    this._btnEmergency.addEventListener("click", () => {
      this._stopHeartbeat();
      this._cleanupMicCheck(false);
      this._onEmergencyStop?.();
    });
  }

  // --- 60 FPS VU Meter + Mini-Oscilloscope Rendering ---

  _startRenderLoop() {
    if (this._rafId !== null) return;
    const frame = (now) => {
      this._renderFrame(now);
      this._rafId = requestAnimationFrame(frame);
    };
    this._rafId = requestAnimationFrame(frame);
  }

  _stopRenderLoop() {
    if (this._rafId !== null) {
      cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
  }

  _sampleRxMetrics() {
    if (this._hasLiveStream && this._analyser && this._timeData) {
      this._analyser.getFloatTimeDomainData(this._timeData);
      let sumSq = 0;
      let peak = 0;
      for (let i = 0; i < this._timeData.length; i += 1) {
        const s = this._timeData[i];
        sumSq += s * s;
        const abs = Math.abs(s);
        if (abs > peak) peak = abs;
      }
      const rms = Math.sqrt(sumSq / this._timeData.length);
      const rmsDb = linearToDb(rms);
      const peakDb = linearToDb(peak);
      return {
        rmsDb,
        peakDb,
        clipping: peak >= 0.99 || peakDb >= CLIP_DB_THRESHOLD,
        waveform: this._timeData,
      };
    }
    return {
      rmsDb: this._backendRx.rms_db,
      peakDb: this._backendRx.peak_db,
      clipping: this._backendRx.clipping || this._backendRx.peak_db >= CLIP_DB_THRESHOLD,
      waveform: null,
    };
  }

  _renderFrame(now) {
    const { rmsDb, peakDb, clipping, waveform } = this._sampleRxMetrics();

    // Smooth RMS display (fast attack, readable decay)
    const alpha = rmsDb > this._displayRmsDb ? 0.55 : 0.22;
    this._displayRmsDb += (rmsDb - this._displayRmsDb) * alpha;

    // 1.5 s Peak-Hold
    if (peakDb >= this._peakHoldDb) {
      this._peakHoldDb = peakDb;
      this._peakHoldAt = now;
    } else if (now - this._peakHoldAt > PEAK_HOLD_MS) {
      this._peakHoldDb = Math.max(peakDb, this._peakHoldDb - 0.65);
    }

    // Latched CLIP lamp
    if (clipping) {
      this._clipLatched = true;
      this._clipBtn.classList.add("clipped");
      this._clipBtn.textContent = "CLIP! (Reset)";
    }

    // Numeric readouts
    this._rmsEl.textContent = `${rmsDb.toFixed(1)} dBFS`;
    this._peakEl.textContent = `${this._peakHoldDb.toFixed(1)} dBFS`;

    this._drawVuMeter(this._displayRmsDb, this._peakHoldDb);
    this._drawOscilloscope(waveform, clipping, this._displayRmsDb);
  }

  _drawVuMeter(rmsDb, peakDb) {
    const ctx = this._vuCtx;
    const w = this._vuCanvas.width;
    const h = this._vuCanvas.height;
    ctx.clearRect(0, 0, w, h);

    ctx.fillStyle = "#080d17";
    ctx.fillRect(0, 0, w, h);

    // Zone boundaries for -60..0 dBFS
    const xOptStart = dbToRatio(-24) * w; // 60%
    const xWarnStart = dbToRatio(-6) * w; // 90%
    const xClipStart = dbToRatio(-1) * w; // 98.33%

    // Target zone guide strip along bottom 5 px
    const stripY = h - 5;
    ctx.fillStyle = "rgba(56, 189, 248, 0.22)";
    ctx.fillRect(0, stripY, xOptStart, 5);
    ctx.fillStyle = "rgba(34, 197, 94, 0.45)";
    ctx.fillRect(xOptStart, stripY, xWarnStart - xOptStart, 5);
    ctx.fillStyle = "rgba(245, 158, 11, 0.55)";
    ctx.fillRect(xWarnStart, stripY, xClipStart - xWarnStart, 5);
    ctx.fillStyle = "rgba(239, 68, 68, 0.7)";
    ctx.fillRect(xClipStart, stripY, w - xClipStart, 5);

    const barH = h - 9;
    const segCount = 60;
    const gap = 1.5;
    const segW = (w - gap * (segCount - 1)) / segCount;
    const litW = dbToRatio(rmsDb) * w;

    for (let i = 0; i < segCount; i += 1) {
      const sx = i * (segW + gap);
      const segDb = VU_MIN_DB + ((i + 0.5) / segCount) * (VU_MAX_DB - VU_MIN_DB);
      const isLit = sx + segW * 0.5 <= litW;

      if (!isLit) {
        ctx.fillStyle = "#182234";
      } else if (segDb > -1) {
        ctx.fillStyle = "#ef4444";
      } else if (segDb >= -6) {
        ctx.fillStyle = "#f59e0b";
      } else if (segDb >= -24) {
        ctx.fillStyle = "#22c55e";
      } else {
        ctx.fillStyle = "#38bdf8";
      }
      ctx.fillRect(sx, 2, segW, barH);
    }

    // Peak-Hold Marker (1.5 s hold)
    if (peakDb > VU_MIN_DB + 0.5) {
      const px = Math.min(w - 3, Math.max(0, dbToRatio(peakDb) * w - 1.5));
      ctx.fillStyle = peakDb > -1 ? "#ff6b6b" : peakDb >= -6 ? "#fde047" : "#f8fafc";
      ctx.fillRect(px, 1, 3, barH + 2);
    }
  }

  _drawOscilloscope(waveform, clipping, rmsDb) {
    const ctx = this._scopeCtx;
    const w = this._scopeCanvas.width;
    const h = this._scopeCanvas.height;
    const midY = h / 2;

    ctx.fillStyle = "#060a12";
    ctx.fillRect(0, 0, w, h);

    ctx.strokeStyle = "rgba(148, 163, 184, 0.16)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, midY);
    ctx.lineTo(w, midY);
    ctx.moveTo(0, h * 0.25);
    ctx.lineTo(w, h * 0.25);
    ctx.moveTo(0, h * 0.75);
    ctx.lineTo(w, h * 0.75);
    ctx.stroke();

    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(239, 68, 68, 0.45)";
    ctx.beginPath();
    ctx.moveTo(0, 3);
    ctx.lineTo(w, 3);
    ctx.moveTo(0, h - 3);
    ctx.lineTo(w, h - 3);
    ctx.stroke();
    ctx.restore();

    if (!waveform) {
      return;
    }

    const half = Math.floor(waveform.length / 2);
    let triggerIdx = 0;
    for (let i = 1; i < half; i += 1) {
      if (waveform[i - 1] <= 0 && waveform[i] > 0) {
        triggerIdx = i;
        break;
      }
    }

    const drawCount = half;
    const strokeColor = clipping
      ? "#ef4444"
      : rmsDb >= -6
        ? "#f59e0b"
        : rmsDb >= -24
          ? "#22c55e"
          : "#38bdf8";

    ctx.strokeStyle = strokeColor;
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    for (let i = 0; i < drawCount; i += 1) {
      const x = (i / (drawCount - 1)) * w;
      const sample = Math.max(-1, Math.min(1, waveform[triggerIdx + i]));
      const y = midY - sample * (midY - 4);
      if (i === 0) {
        ctx.moveTo(x, y);
      } else {
        ctx.lineTo(x, y);
      }
    }
    ctx.stroke();
  }
}
