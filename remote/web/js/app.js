/**
 * Main entrypoint wiring WebSocket control, safe Hold-to-Talk PTT,
 * debounced EEPROM controls, WebRTC audio, S-meter, and channel manager.
 */

import { AudioCalibrationTool } from "./calibration.js";
import { ChannelManager } from "./channels.js";
import { LayoutEditor } from "./layout_editor.js";
import { AudioLevelMeter } from "./meter.js";
import { DeviceProfileManager } from "./profiles.js";
import { VirtualVfoDial } from "./vfo_dial.js";
import { AudioWaterfall } from "./waterfall.js";
import { WebRtcAudioClient } from "./webrtc-client.js";
import { WsControlClient } from "./ws-client.js";

const SLIDER_DEBOUNCE_MS = 600;

const state = {
  config: {
    mock_hardware: false,
    ptt_heartbeat_interval_ms: 1000,
    ptt_max_duration_s: 180,
    ctcss_tones_tenths: [],
  },
  radio: {},
  ptt: {
    mode: "idle",
    active: false,
    owner_client_id: null,
    elapsed_s: 0,
    remaining_s: 180,
    tot_warning: false,
  },
  holdingPtt: false,
  spaceHeld: false,
  mockCosActive: false,
  draggingVolume: false,
  draggingSquelch: false,
  draggingRfPower: false,
  atuTuning: false,
  activeProfile: null,
};

// --- Helpers ---

function getToken() {
  return sessionStorage.getItem("rt95_auth_token") || "";
}

function getAuthHeaders() {
  const token = getToken();
  return token ? { "X-Auth-Token": token } : {};
}

function showToast(message, kind = "ok", durationMs = 3500) {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), durationMs);
}

function formatDuration(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function formatFreqHtml(hz) {
  if (typeof hz !== "number") return "---.---<span class='freq-sub'>--</span>";
  const mhz = (hz / 1_000_000).toFixed(5);
  const main = mhz.slice(0, -2);
  const sub = mhz.slice(-2);
  return `${main}<span class="freq-sub">${sub}</span>`;
}

function isEditableFocused() {
  const el = document.activeElement;
  if (!el) return false;
  const tag = el.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (el.isContentEditable) return true;
  return Boolean(document.querySelector("dialog[open]"));
}

function populateCtcssSelects(tonesTenths) {
  for (const id of ["tx-ctcss", "rx-ctcss"]) {
    const sel = document.getElementById(id);
    sel.innerHTML = "";
    for (const tenths of tonesTenths) {
      const opt = document.createElement("option");
      opt.value = String(tenths);
      opt.textContent = `${(tenths / 10).toFixed(1)} Hz`;
      sel.appendChild(opt);
    }
  }
}

// --- Core Instances ---

const meter = new AudioLevelMeter({
  canvas: document.getElementById("rx-meter-canvas"),
  rxDbEl: document.getElementById("rx-db-text"),
  txBarEl: document.getElementById("tx-bar-fill"),
  txDbEl: document.getElementById("tx-db-text"),
});

let calibration = null;
let waterfall = null;

const webrtc = new WebRtcAudioClient({
  audioElement: document.getElementById("rx-audio"),
  getAuthHeaders,
  onRxStream: (stream) => {
    calibration?.attachRxStream(stream);
    waterfall?.attachRxStream(stream);
  },
  onStateChange: (audioState) => {
    const badge = document.getElementById("badge-audio");
    const btn = document.getElementById("btn-audio-toggle");
    if (audioState === "connected") {
      badge.textContent = "Audio: RX/TX";
      badge.className = "badge badge-rx active";
      btn.textContent = "Audio trennen";
    } else if (audioState === "rx-only") {
      badge.textContent = "Audio: Nur RX";
      badge.className = "badge badge-info";
      btn.textContent = "Audio trennen";
    } else {
      badge.textContent = "Audio: Aus";
      badge.className = "badge badge-neutral";
      btn.textContent = "Audio verbinden";
    }
  },
  onNotice: (msg, kind) => showToast(msg, kind, 5000),
});

function openAuthModal() {
  document.getElementById("auth-token-input").value = getToken();
  const dlg = document.getElementById("modal-auth");
  if (!dlg.open) dlg.showModal();
}

const ws = new WsControlClient({
  getToken,
  onConnectionChange: (connected) => {
    const dot = document.getElementById("ws-dot");
    const badge = document.getElementById("badge-ws");
    dot.classList.toggle("online", connected);
    badge.textContent = connected ? "WS: Verbunden" : "WS: Getrennt";
    badge.className = connected ? "badge badge-rx active" : "badge badge-tx active";
    if (!connected) {
      state.holdingPtt = false;
      state.spaceHeld = false;
      calibration?.onConnectionLost();
      renderPtt();
    }
  },
  onAuthError: () => {
    showToast("Authentifizierung fehlgeschlagen — bitte AUTH_TOKEN eingeben.", "err", 5000);
    openAuthModal();
  },
  onMessage: (msg) => handleWsMessage(msg),
});

ws.onHeartbeatSent = () => {
  const dot = document.getElementById("ptt-hb-dot");
  dot.classList.add("pulse");
  setTimeout(() => dot.classList.remove("pulse"), 180);
};

const channels = new ChannelManager({
  getAuthHeaders,
  onTuneChannel: async (ch) => {
    try {
      await ws.sendCommand("radio.tune_channel", { channel_id: ch.id });
      channels.setActiveChannelId(ch.id);
      showToast(`Getunt: ${ch.name}`, "ok");
    } catch (err) {
      showToast(err.message, "err");
    }
  },
  onToast: showToast,
  onAuthError: openAuthModal,
});

const deviceProfiles = new DeviceProfileManager({
  getAuthHeaders,
  onToast: showToast,
  onAuthError: openAuthModal,
  onActiveProfileChanged: (profile) => applyDeviceProfileCapabilities(profile),
});

let layoutEditor = null;

const vfoDial = new VirtualVfoDial({
  containerEl: document.getElementById("vfo-dial-wrap"),
  cardEl: document.getElementById("widget-vfo-dial"),
  wheelTargetEl: document.getElementById("freq-display-wrap"),
  isTuningAllowed: () =>
    Boolean(state.activeProfile?.capabilities?.vfo_tune) &&
    state.activeProfile?.cat?.driver !== "none" &&
    !state.ptt.active &&
    state.radio.vfo !== false &&
    ws.connected,
  onPreviewFreq: (hz) => {
    document.getElementById("freq-readout").innerHTML = formatFreqHtml(hz);
  },
  onCommitFreq: (hz) => {
    ws.sendCommand("radio.set_freq", { hz }).catch((err) => {
      showToast(err.message, "err");
      renderRadio();
    });
  },
  onFloatStateChange: () => layoutEditor?.refresh(),
});

calibration = new AudioCalibrationTool({
  ws,
  getAuthHeaders,
  onToast: showToast,
  onConnectAudio: () => document.getElementById("btn-audio-toggle").click(),
  onEmergencyStop: () => document.getElementById("btn-emergency-stop").click(),
  getMicConstraints: () => {
    const micId = document.getElementById("select-mic").value;
    const audio = {
      echoCancellation: document.getElementById("chk-aec").checked,
      noiseSuppression: document.getElementById("chk-ns").checked,
      autoGainControl: document.getElementById("chk-agc").checked,
      channelCount: 1,
    };
    if (micId) {
      audio.deviceId = { exact: micId };
    }
    return { audio, video: false };
  },
  getOutputVolume: () => Number(document.getElementById("slider-browser-vol").value) || 100,
  onSetWebRtcMicMuted: (muted) => webrtc.setTxMicMuted(muted),
  onMicCheckActiveChange: () => renderPtt(),
});

waterfall = new AudioWaterfall({
  titleEl: document.getElementById("wf-section-title"),
  bodyEl: document.getElementById("waterfall-body"),
  toggleBtn: document.getElementById("btn-wf-toggle"),
  modeTabsEl: document.getElementById("wf-mode-tabs"),
  tabHfBtn: document.getElementById("btn-wf-tab-hf"),
  tabAfBtn: document.getElementById("btn-wf-tab-af"),
  filterLabelEl: document.getElementById("wf-filter-label"),
  afViewEl: document.getElementById("wf-af-view"),
  afToolsEl: document.getElementById("wf-af-tools"),
  canvas: document.getElementById("wf-canvas"),
  overlayEl: document.getElementById("wf-offline-overlay"),
  connectBtn: document.getElementById("btn-wf-connect"),
  autoGainChk: document.getElementById("chk-wf-autogain"),
  gainSlider: document.getElementById("slider-wf-gain"),
  gainValEl: document.getElementById("val-wf-gain"),
  filterBandEl: document.getElementById("wf-filter-band"),
  hfViewEl: document.getElementById("wf-hf-view"),
  hfToolsEl: document.getElementById("wf-hf-tools"),
  panCanvas: document.getElementById("wf-pan-canvas"),
  hfWfCanvas: document.getElementById("wf-hf-canvas"),
  hfScaleEl: document.getElementById("wf-hf-scale"),
  hfHoverEl: document.getElementById("wf-hf-hover"),
  hfOfflineEl: document.getElementById("wf-hf-offline"),
  hfSpanGroupEl: document.getElementById("wf-hf-span-group"),
  hfTapTuneBtn: document.getElementById("btn-wf-tap-tune"),
  hfRefSlider: document.getElementById("slider-hf-ref"),
  hfRefValEl: document.getElementById("val-hf-ref"),
  onConnectAudio: () => document.getElementById("btn-audio-toggle")?.click(),
  getTuningStepHz: () => vfoDial?._stepHz || 100,
  onClickTune: (hz) => {
    if (!ws.connected || state.ptt.active) return;
    document.getElementById("freq-readout").innerHTML = formatFreqHtml(hz);
    vfoDial.setFrequency(hz);
    ws.sendCommand("radio.set_freq", { hz }).catch((err) => {
      showToast(err.message, "err");
      renderRadio();
    });
  },
  onSpanChange: (spanHz) => {
    ws.sendCommand("radio.set_spectrum_span", { span_hz: spanHz }).catch((err) =>
      showToast(err.message, "err")
    );
  },
  onRefLevelChange: (refDb) => {
    ws.sendCommand("radio.set_spectrum_ref_level", { ref_level_db: refDb }).catch((err) =>
      showToast(err.message, "err")
    );
  },
});

layoutEditor = new LayoutEditor({
  containerEl: document.getElementById("dashboard-layout"),
  leftColEl: document.getElementById("layout-col-left"),
  rightColEl: document.getElementById("layout-col-right"),
  editBtn: document.getElementById("btn-layout-edit"),
  resetBtn: document.getElementById("btn-layout-reset"),
  onToast: showToast,
});

// --- Message Handling & UI Rendering ---

function handleWsMessage(msg) {
  const { type, payload } = msg;
  if (type === "pong" && typeof payload?.ts === "number") {
    const rtt = Math.max(0, Date.now() - payload.ts);
    document.getElementById("badge-rtt").textContent = `${rtt} ms`;
    return;
  }

  if (type === "state.full") {
    if (payload.radio) {
      state.radio = { ...payload.radio };
      renderRadio();
    }
    if (payload.ptt) {
      state.ptt = { ...payload.ptt };
      renderPtt();
    }
    if (payload.calibration) {
      calibration.updateCalibrationState(payload.calibration);
    }
    if (payload.audio_settings) {
      calibration.updateAudioSettings(payload.audio_settings);
    }
    if (payload.device_profile) {
      deviceProfiles.syncExternalActive(payload.device_profile);
    }
    if (payload.rigctld) {
      renderRigctldStatus(payload.rigctld);
    }
    channels.setActiveChannelId(payload.active_channel_id);
    if (payload.audio?.level) {
      meter.update(payload.audio.level);
      calibration.updateBackendAudioLevel(payload.audio.level);
    }
    return;
  }

  if (type === "state.delta") {
    if (payload.radio) {
      state.radio = { ...state.radio, ...payload.radio };
      renderRadio();
    }
    if ("active_channel_id" in payload) {
      channels.setActiveChannelId(payload.active_channel_id);
    }
    return;
  }

  if (type === "ptt.state") {
    state.ptt = { ...payload };
    if (!state.ptt.active) {
      ws.stopPttHeartbeat();
      state.holdingPtt = false;
    }
    renderPtt();
    return;
  }

  if (type === "ptt.forced_off") {
    ws.stopPttHeartbeat();
    state.holdingPtt = false;
    state.spaceHeld = false;
    if (payload.ptt) {
      state.ptt = { ...payload.ptt };
    }
    renderPtt();
    const banner = document.getElementById("banner-forced-off");
    banner.textContent = `PTT-Watchdog Zwangsabschaltung ausgelöst: ${payload.reason || "unbekannt"}`;
    banner.classList.remove("hidden");
    setTimeout(() => banner.classList.add("hidden"), 7000);
    showToast(`PTT gestoppt (${payload.reason})`, "err", 5000);
    return;
  }

  if (type === "calibration.state") {
    calibration.updateCalibrationState(payload);
    return;
  }

  if (type === "audio.settings") {
    calibration.updateAudioSettings(payload);
    return;
  }

  if (type === "profile.activated") {
    const prof = payload?.profile || payload?.device_profile;
    if (prof) {
      deviceProfiles.syncExternalActive(prof);
      showToast(`Aktives Geräteprofil: ${prof.name}`, "ok", 3500);
    }
    return;
  }

  if (type === "rigctld.status" && payload) {
    renderRigctldStatus(payload);
    return;
  }

  if (type === "spectrum.frame" && payload) {
    waterfall?.pushRfSpectrumFrame(payload);
    return;
  }

  if (type === "audio.level") {
    meter.update(payload);
    calibration.updateBackendAudioLevel(payload);
  }
}

function renderRigctldStatus(info) {
  const badge = document.getElementById("badge-rigctld");
  if (!badge || !info) return;
  if (!info.enabled) {
    badge.classList.add("hidden");
    return;
  }
  badge.classList.remove("hidden");
  const count = Number(info.connected_clients) || 0;
  const host = info.host || "127.0.0.1";
  const port = info.port || 4532;
  if (info.running) {
    badge.textContent = `rigctld: ${count} Client${count === 1 ? "" : "s"}`;
    badge.className = count > 0 ? "badge badge-rx active" : "badge badge-info";
    badge.title = `Hamlib rigctld Proxy aktiv auf ${host}:${port} — ${count} Digimode-Client(s) verbunden`;
  } else {
    badge.textContent = "rigctld: Aus";
    badge.className = "badge badge-neutral";
    badge.title = `Hamlib rigctld Proxy (${host}:${port}) inaktiv`;
  }
}

const KNOWN_AMATEUR_BANDS = [
  { label: "160m", lo: 1_800_000, hi: 2_000_000, callHz: 1_840_000, defaultMode: "LSB" },
  { label: "80m", lo: 3_500_000, hi: 4_000_000, callHz: 3_600_000, defaultMode: "LSB" },
  { label: "60m", lo: 5_250_000, hi: 5_450_000, callHz: 5_357_000, defaultMode: "USB" },
  { label: "40m", lo: 7_000_000, hi: 7_300_000, callHz: 7_074_000, defaultMode: "LSB" },
  { label: "30m", lo: 10_100_000, hi: 10_150_000, callHz: 10_136_000, defaultMode: "USB" },
  { label: "20m", lo: 14_000_000, hi: 14_350_000, callHz: 14_200_000, defaultMode: "USB" },
  { label: "17m", lo: 18_068_000, hi: 18_168_000, callHz: 18_100_000, defaultMode: "USB" },
  { label: "15m", lo: 21_000_000, hi: 21_450_000, callHz: 21_200_000, defaultMode: "USB" },
  { label: "12m", lo: 24_890_000, hi: 24_990_000, callHz: 24_915_000, defaultMode: "USB" },
  { label: "10m", lo: 28_000_000, hi: 29_700_000, callHz: 28_400_000, defaultMode: "USB" },
  { label: "6m", lo: 50_000_000, hi: 54_000_000, callHz: 50_150_000, defaultMode: "USB" },
  { label: "4m", lo: 70_000_000, hi: 70_500_000, callHz: 70_154_000, defaultMode: "USB" },
  { label: "2m", lo: 136_000_000, hi: 174_000_000, callHz: 145_500_000, defaultMode: "FM" },
  { label: "70cm", lo: 400_000_000, hi: 490_000_000, callHz: 433_500_000, defaultMode: "FM" },
  { label: "23cm", lo: 1_240_000_000, hi: 1_300_000_000, callHz: 1_297_500_000, defaultMode: "FM" },
];

function describeBandLimit(lo, hi) {
  const mid = Math.round((lo + hi) / 2);
  const matched = KNOWN_AMATEUR_BANDS.find((b) => mid >= b.lo && mid <= b.hi);
  if (matched) {
    const targetHz = Math.max(lo, Math.min(hi, matched.callHz));
    return {
      label: matched.label,
      lo,
      hi,
      targetHz,
      defaultMode: matched.defaultMode,
    };
  }
  const mhzLabel = mid >= 1_000_000 ? `${(mid / 1_000_000).toFixed(1)} MHz` : `${Math.round(mid / 1000)} kHz`;
  const defaultMode = mid >= 100_000_000 ? "FM" : mid < 10_000_000 ? "LSB" : "USB";
  return { label: mhzLabel, lo, hi, targetHz: mid, defaultMode };
}

function pickSupportedMode(preferredMode, supportedModes) {
  const list = Array.isArray(supportedModes) ? supportedModes : [];
  if (!list.length) return null;
  const want = String(preferredMode || "").toUpperCase();
  const exact = list.find((m) => m.toUpperCase() === want);
  if (exact) return exact;
  if (want === "LSB") {
    return list.find((m) => ["DATA-L", "DATA-LSB"].includes(m.toUpperCase())) || null;
  }
  if (want === "USB") {
    return list.find((m) => ["DATA-U", "DATA-USB", "PKTUSB"].includes(m.toUpperCase())) || null;
  }
  if (want === "FM") {
    return list.find((m) => ["NFM", "PKTFM"].includes(m.toUpperCase())) || null;
  }
  return null;
}

function renderBandButtons(bandLimits, activeFreqHz, supportedModes) {
  const bandBar = document.getElementById("band-bar");
  const bandGroup = document.getElementById("band-group");
  if (!bandBar || !bandGroup) return;

  const canVfo =
    Boolean(state.activeProfile?.capabilities?.vfo_tune) &&
    state.activeProfile?.cat?.driver !== "none";
  const validLimits = Array.isArray(bandLimits)
    ? bandLimits
        .filter((pair) => Array.isArray(pair) && pair.length === 2 && Number(pair[1]) > Number(pair[0]))
        .map(([lo, hi]) => [Number(lo), Number(hi)])
    : [];

  if (!canVfo || validLimits.length === 0) {
    bandBar.classList.add("hidden");
    bandGroup.innerHTML = "";
    return;
  }

  // Expand wide contiguous HF spans (e.g. 1.8..54 MHz) into standard amateur bands if needed
  const bands = [];
  for (const [lo, hi] of validLimits) {
    const inside = KNOWN_AMATEUR_BANDS.filter((b) => b.callHz >= lo && b.callHz <= hi);
    if (inside.length > 1) {
      for (const b of inside) {
        bands.push({
          label: b.label,
          lo: Math.max(lo, b.lo),
          hi: Math.min(hi, b.hi),
          targetHz: b.callHz,
          defaultMode: b.defaultMode,
        });
      }
    } else {
      bands.push(describeBandLimit(lo, hi));
    }
  }

  bandBar.classList.remove("hidden");
  bandGroup.innerHTML = "";
  const curFreq = typeof activeFreqHz === "number" ? activeFreqHz : null;

  for (const band of bands) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isActive = curFreq !== null && curFreq >= band.lo && curFreq <= band.hi;
    btn.className = `seg-btn${isActive ? " active" : ""}`;
    btn.dataset.bandLo = String(band.lo);
    btn.dataset.bandHi = String(band.hi);
    btn.title = `${band.label} (${(band.targetHz / 1_000_000).toFixed(3)} MHz)`;
    btn.textContent = band.label;
    btn.addEventListener("click", async () => {
      try {
        await ws.sendCommand("radio.set_freq", { hz: band.targetHz });
        const targetMode = pickSupportedMode(band.defaultMode, supportedModes);
        if (targetMode && String(state.radio.mode || "").toUpperCase() !== targetMode.toUpperCase()) {
          const mRes = await ws.sendCommand("radio.set_mode", { mode: targetMode });
          if (mRes?.mode) {
            state.radio.mode = mRes.mode;
            vfoDial.applyDefaultStepForMode(mRes.mode, { force: true });
          }
        }
        vfoDial.setFrequency(band.targetHz);
        updateActiveBandHighlight(band.targetHz);
      } catch (err) {
        showToast(err.message, "err");
      }
    });
    bandGroup.appendChild(btn);
  }
}

function updateActiveBandHighlight(freqHz) {
  const cur = typeof freqHz === "number" ? freqHz : null;
  for (const btn of document.querySelectorAll("#band-group .seg-btn")) {
    const lo = Number(btn.dataset.bandLo);
    const hi = Number(btn.dataset.bandHi);
    btn.classList.toggle("active", cur !== null && cur >= lo && cur <= hi);
  }
}

function formatPttDriverLabel(driver) {
  const labels = {
    rpi_gpio: "GPIO",
    cat: "CAT",
    serial_rts: "Serial RTS",
    serial_dtr: "Serial DTR",
    cm108_hid: "CM108 HID",
    vox: "VOX",
    mock: "MOCK",
  };
  return labels[driver] || driver || "—";
}

function renderModeButtons(modes, activeMode) {
  const modeBar = document.getElementById("mode-bar");
  const modeGroup = document.getElementById("mode-group");
  if (!modeBar || !modeGroup) return;

  const list = Array.isArray(modes) ? modes.filter(Boolean) : [];
  const catNone = state.activeProfile?.cat?.driver === "none";
  if (catNone || list.length === 0) {
    modeBar.classList.add("hidden");
    modeGroup.innerHTML = "";
    return;
  }

  modeBar.classList.remove("hidden");
  const normActive = String(activeMode || list[0] || "").toUpperCase();
  modeGroup.innerHTML = "";
  for (const m of list) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `seg-btn${m.toUpperCase() === normActive ? " active" : ""}`;
    btn.dataset.mode = m;
    btn.textContent = m;
    btn.addEventListener("click", async () => {
      try {
        const res = await ws.sendCommand("radio.set_mode", { mode: m });
        if (res?.mode) {
          state.radio.mode = res.mode;
          vfoDial.applyDefaultStepForMode(res.mode);
        }
        renderModeButtons(list, res?.mode || m);
      } catch (err) {
        showToast(err.message, "err");
      }
    });
    modeGroup.appendChild(btn);
  }
}

function getFilterPresetsForMode(mode) {
  const m = String(mode || "").toUpperCase();
  if (m === "CW" || m === "CWR") {
    return [
      { id: "FIL1", label: "1.0 kHz", hz: 1000 },
      { id: "FIL2", label: "500 Hz", hz: 500 },
      { id: "FIL3", label: "250 Hz", hz: 250 },
    ];
  }
  if (m === "DATA-U" || m === "DATA-L" || m === "DATA-USB" || m === "DATA-LSB" || m === "PKTUSB") {
    return [
      { id: "FIL1", label: "3.0 kHz", hz: 3000 },
      { id: "FIL2", label: "2.4 kHz", hz: 2400 },
      { id: "FIL3", label: "500 Hz", hz: 500 },
    ];
  }
  if (m === "AM") {
    return [
      { id: "FIL1", label: "9.0 kHz", hz: 9000 },
      { id: "FIL2", label: "6.0 kHz", hz: 6000 },
      { id: "FIL3", label: "3.0 kHz", hz: 3000 },
    ];
  }
  if (m === "FM" || m === "NFM" || m === "PKTFM") {
    return [
      { id: "FIL1", label: "15 kHz", hz: 15000 },
      { id: "FIL2", label: "10 kHz", hz: 10000 },
      { id: "FIL3", label: "6 kHz", hz: 6000 },
    ];
  }
  // SSB (USB / LSB) default
  return [
    { id: "FIL1", label: "3.0 kHz", hz: 3000 },
    { id: "FIL2", label: "2.4 kHz", hz: 2400 },
    { id: "FIL3", label: "1.8 kHz", hz: 1800 },
  ];
}

function formatPassbandText(hz) {
  const n = Number(hz);
  if (!Number.isFinite(n) || n <= 0) return "—";
  return n >= 1000 ? `${(n / 1000).toFixed(n % 1000 === 0 ? 1 : 2)} kHz` : `${Math.round(n)} Hz`;
}

function renderRxFilterButtons(mode, activePassbandHz) {
  const group = document.getElementById("rx-filter-group");
  const readout = document.getElementById("val-passband");
  if (!group) return;

  const pb = Number(activePassbandHz) || 0;
  if (readout) readout.textContent = formatPassbandText(pb);

  const presets = getFilterPresetsForMode(mode);
  group.innerHTML = "";
  for (const p of presets) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isActive = pb > 0 && Math.abs(pb - p.hz) <= 50;
    btn.className = `seg-btn${isActive ? " active" : ""}`;
    btn.dataset.passbandHz = String(p.hz);
    btn.title = `${p.id}: ${p.label} (${p.hz} Hz)`;
    btn.textContent = `${p.id} ${p.label}`;
    btn.addEventListener("click", async () => {
      try {
        await ws.sendCommand("radio.set_passband", { passband_hz: p.hz });
      } catch (err) {
        showToast(err.message, "err");
      }
    });
    group.appendChild(btn);
  }
}

function renderSwrBadge(swr, txActive) {
  const badge = document.getElementById("ctrl-swr-badge");
  if (!badge) return;
  const canSwr =
    Boolean(state.activeProfile?.capabilities?.swr_meter) &&
    state.activeProfile?.cat?.driver !== "none";
  badge.classList.toggle("hidden", !canSwr);
  if (!canSwr) return;

  badge.classList.remove("swr-good", "swr-warn", "swr-high", "swr-live");
  if (typeof swr === "number" && Number.isFinite(swr) && swr >= 1.0) {
    badge.textContent = `SWR ${swr.toFixed(1)}`;
    if (swr <= 1.5) badge.classList.add("swr-good");
    else if (swr <= 2.5) badge.classList.add("swr-warn");
    else badge.classList.add("swr-high");
    if (txActive || state.atuTuning) badge.classList.add("swr-live");
  } else {
    badge.textContent = "SWR —";
  }
}

function applyDeviceProfileCapabilities(profile) {
  if (!profile) return;
  state.activeProfile = profile;
  const caps = profile.capabilities || {};
  const catDriver = profile.cat?.driver || "none";
  const pttDriver = profile.ptt?.driver || "mock";
  const cosDriver = profile.cos?.driver || "none";

  const titleEl = document.getElementById("brand-title");
  if (titleEl) {
    titleEl.innerHTML = `${profile.name.replace(/</g, "&lt;")} <span class="brand-sub">Remote</span>`;
  }
  const dispNameEl = document.getElementById("rig-display-profile-name");
  if (dispNameEl) dispNameEl.textContent = profile.name;
  const tagCatEl = document.getElementById("tag-cat-driver");
  if (tagCatEl) tagCatEl.textContent = `CAT: ${catDriver}`;
  const tagPttEl = document.getElementById("tag-ptt-driver");
  if (tagPttEl) tagPttEl.textContent = `PTT: ${formatPttDriverLabel(pttDriver)}`;

  const canVfo = Boolean(caps.vfo_tune) && catDriver !== "none";
  const canDualVfo = Boolean(caps.dual_vfo && canVfo);
  const canUpDown = Boolean(caps.up_down_gpio);
  const canVol = Boolean(caps.volume_control) && catDriver !== "none";
  const canSql = Boolean(caps.squelch_control) && catDriver !== "none";
  const canRfPowerSlider = Boolean(caps.rf_power_slider) && catDriver !== "none";
  const canPow = Boolean(caps.power_control) && catDriver !== "none" && !canRfPowerSlider;
  const canBw = Boolean(caps.bandwidth) && catDriver !== "none";
  const canOff = Boolean(caps.offset) && catDriver !== "none";
  const canCtcss = Boolean(caps.ctcss) && catDriver !== "none";

  // Extended HF CAT capabilities
  const canAtu = Boolean(caps.atu) && catDriver !== "none";
  const canRxFilter = Boolean(caps.rx_filter) && catDriver !== "none";
  const canPreAtt = Boolean(caps.preamp_att) && catDriver !== "none";
  const canNbNr = Boolean(caps.nb_nr) && catDriver !== "none";
  const canSplit = Boolean(caps.split) && catDriver !== "none";
  const canSwr = Boolean(caps.swr_meter) && catDriver !== "none";
  const canRfSpectrum = Boolean(caps.rf_spectrum) && catDriver !== "none";
  const anyHfCat =
    canAtu || canRxFilter || canRfPowerSlider || canPreAtt || canNbNr || canSplit || canSwr;

  document.getElementById("btn-slot-a")?.classList.toggle("hidden", !canDualVfo);
  document.getElementById("btn-slot-b")?.classList.toggle("hidden", !canDualVfo);
  document.getElementById("badge-mode")?.classList.toggle("hidden", !canVfo);
  document.getElementById("freq-display-wrap")?.classList.toggle("hidden", !canVfo);
  document.getElementById("widget-vfo-dial")?.classList.toggle("hidden", !canVfo);
  document.getElementById("vfo-dial-wrap")?.classList.toggle("hidden", !canVfo);
  vfoDial.syncVisibility();
  document.getElementById("freq-input-group")?.classList.toggle("hidden", !canVfo);
  document.getElementById("no-cat-banner")?.classList.toggle("hidden", canVfo);
  // Hide legacy hardcoded 2m/70cm quick-freq buttons when dynamic band-bar is active
  const hasDynamicBands = canVfo && Array.isArray(caps.band_limits) && caps.band_limits.length > 0;
  for (const btn of document.querySelectorAll("[data-quick-freq]")) {
    btn.classList.toggle("hidden", !canVfo || hasDynamicBands);
  }
  document.getElementById("btn-hw-down")?.classList.toggle("hidden", !canUpDown);
  document.getElementById("btn-hw-up")?.classList.toggle("hidden", !canUpDown);
  document.getElementById("freq-form")?.classList.toggle("hidden", !canVfo && !canUpDown);

  // Audio+PTT compact panel details (visible when vfo_tune == false)
  const apName = document.getElementById("audio-ptt-profile-name");
  if (apName) apName.textContent = profile.name;
  const apDesc = document.getElementById("audio-ptt-profile-desc");
  if (apDesc) {
    apDesc.textContent =
      profile.description || "Audio + PTT Modus (ohne CAT) — Frequenz wird direkt am Gerät gewählt.";
  }
  const apPtt = document.getElementById("audio-ptt-mode-badge");
  if (apPtt) apPtt.textContent = `PTT: ${formatPttDriverLabel(pttDriver)}`;
  const apCos = document.getElementById("audio-cos-mode-badge");
  if (apCos) apCos.textContent = `COS: ${cosDriver}`;

  // Update VFO dial band limits, mode buttons & dynamic band selector
  vfoDial.setBandLimits(caps.band_limits || []);
  const modesList = Array.isArray(caps.modes) ? caps.modes : [];
  const activeMode =
    modesList.find((m) => m.toUpperCase() === String(state.radio.mode || "").toUpperCase()) ||
    modesList[0] ||
    "FM";
  renderModeButtons(modesList, activeMode);
  renderBandButtons(caps.band_limits || [], state.radio.frequency_hz, modesList);
  const modeBarHidden = document.getElementById("mode-bar")?.classList.contains("hidden");
  const bandBarHidden = document.getElementById("band-bar")?.classList.contains("hidden");
  document
    .getElementById("widget-band-mode")
    ?.classList.toggle("hidden", Boolean(modeBarHidden && bandBarHidden));
  vfoDial.applyDefaultStepForMode(activeMode, { force: true });

  // Extended HF CAT section visibility
  document.getElementById("hf-cat-section")?.classList.toggle("hidden", !anyHfCat);
  document.getElementById("ctrl-atu-wrap")?.classList.toggle("hidden", !canAtu);
  document.getElementById("ctrl-rx-filter-wrap")?.classList.toggle("hidden", !canRxFilter);
  document.getElementById("ctrl-rf-power-wrap")?.classList.toggle("hidden", !canRfPowerSlider);
  document.getElementById("ctrl-preamp-att-wrap")?.classList.toggle("hidden", !canPreAtt);
  document.getElementById("ctrl-nb-nr-wrap")?.classList.toggle("hidden", !canNbNr);
  document.getElementById("ctrl-split-wrap")?.classList.toggle("hidden", !canSplit);
  document
    .getElementById("hf-cat-tools-grid")
    ?.classList.toggle("hidden", !canPreAtt && !canNbNr && !canSplit);
  renderSwrBadge(state.radio.swr, state.ptt.active);

  if (canRxFilter) {
    renderRxFilterButtons(activeMode, state.radio.passband_hz || state.radio.bandwidth_hz);
  }
  waterfall?.setRfSpectrumSupported(canRfSpectrum);
  waterfall?.setPassband(
    canRxFilter ? state.radio.passband_hz || state.radio.bandwidth_hz : 0,
    activeMode
  );
  waterfall?.syncHfConfig({
    halfSpanHz: state.radio.spectrum_half_span_hz,
    refLevelDb: state.radio.spectrum_ref_level_db,
    vfoHz: state.radio.frequency_hz,
  });

  document.getElementById("ctrl-volume-wrap")?.classList.toggle("hidden", !canVol);
  document.getElementById("ctrl-squelch-wrap")?.classList.toggle("hidden", !canSql);
  document.getElementById("sliders-rig-wrap")?.classList.toggle("hidden", !canVol && !canSql);
  document.getElementById("ctrl-power-wrap")?.classList.toggle("hidden", !canPow);
  document.getElementById("ctrl-bw-wrap")?.classList.toggle("hidden", !canBw);
  document.getElementById("param-power-bw-wrap")?.classList.toggle("hidden", !canPow && !canBw);
  document.getElementById("ctrl-offset-wrap")?.classList.toggle("hidden", !canOff);
  document.getElementById("ctrl-tones-wrap")?.classList.toggle("hidden", !canCtcss);

  const anyRigControl = canVol || canSql || canPow || canBw || canOff || canCtcss;
  document.getElementById("controls-card")?.classList.toggle("hidden", !anyRigControl);
  layoutEditor?.refresh();
}

function renderRadio() {
  const r = state.radio;
  if (!r || !Object.keys(r).length) return;

  const model = [r.model, r.version].filter(Boolean).join(" ");
  document.getElementById("rig-ident").textContent = model || "RT95 / AT-778UV";

  // Frequency display, VFO Dial & active band highlight sync
  if (!vfoDial.isDragging) {
    document.getElementById("freq-readout").innerHTML = formatFreqHtml(r.frequency_hz);
    vfoDial.setFrequency(r.frequency_hz);
    updateActiveBandHighlight(r.frequency_hz);
  }
  if (r.mode && state.activeProfile?.capabilities?.modes?.length) {
    for (const btn of document.querySelectorAll("#mode-group .seg-btn")) {
      btn.classList.toggle("active", btn.dataset.mode?.toUpperCase() === String(r.mode).toUpperCase());
    }
  }

  // VFO A/B & Mode badges
  document.getElementById("btn-slot-a").classList.toggle("active", r.slot === "A");
  document.getElementById("btn-slot-b").classList.toggle("active", r.slot === "B");

  const modeBadge = document.getElementById("badge-mode");
  const memBanner = document.getElementById("banner-memory");
  if (r.vfo) {
    modeBadge.textContent = "VFO";
    modeBadge.className = "badge badge-info";
    memBanner.classList.add("hidden");
  } else {
    modeBadge.textContent = `MEM #${r.channel ?? "?"}`;
    modeBadge.className = "badge badge-mock";
    memBanner.classList.remove("hidden");
  }

  const cosOpen = Boolean(r.monitor || (r.slot === "B" ? r.cos_b : r.cos_a));
  document.getElementById("badge-rx").classList.toggle("active", cosOpen);

  // Sliders (only update when user isn't actively dragging)
  if (!state.draggingVolume && typeof r.volume === "number") {
    document.getElementById("slider-volume").value = String(r.volume);
    document.getElementById("val-volume").textContent = String(r.volume);
  }
  if (!state.draggingSquelch && typeof r.squelch === "number") {
    document.getElementById("slider-squelch").value = String(r.squelch);
    document.getElementById("val-squelch").textContent = String(r.squelch);
  }

  // Power & Bandwidth segmented buttons
  for (const btn of document.querySelectorAll("#power-group .seg-btn")) {
    btn.classList.toggle("active", btn.dataset.power === r.power);
  }
  for (const btn of document.querySelectorAll("#bw-group .seg-btn")) {
    btn.classList.toggle("active", Number(btn.dataset.bw) === r.bandwidth_hz);
  }

  // Offset
  if (typeof r.offset_hz === "number") {
    const dupEl = document.getElementById("offset-duplex");
    const offEl = document.getElementById("offset-mhz");
    if (document.activeElement !== offEl && document.activeElement !== dupEl) {
      dupEl.value = r.offset_hz === 0 ? "simplex" : "-";
      offEl.value = (r.offset_hz / 1_000_000).toFixed(3);
    }
  }

  // Tones
  syncToneControlsFromState("tx", r.tx_tone);
  syncToneControlsFromState("rx", r.rx_tone);

  // Extended HF CAT controls sync (ATU, RX Filter, RF Power %, PRE/ATT, NB/NR, Split, SWR)
  const caps = state.activeProfile?.capabilities || {};
  const canRxFilter = Boolean(caps.rx_filter) && state.activeProfile?.cat?.driver !== "none";
  const pbHz = r.passband_hz || r.bandwidth_hz || 0;
  if (canRxFilter) {
    renderRxFilterButtons(r.mode, pbHz);
  }
  waterfall?.setPassband(canRxFilter ? pbHz : 0, r.mode);
  waterfall?.syncHfConfig({
    halfSpanHz: r.spectrum_half_span_hz,
    refLevelDb: r.spectrum_ref_level_db,
    vfoHz: r.frequency_hz,
  });

  const atuBtn = document.getElementById("btn-atu-toggle");
  if (atuBtn) {
    const atuOn = Boolean(r.atu_enabled);
    atuBtn.classList.toggle("active", atuOn);
    atuBtn.textContent = atuOn ? "ATU: EIN" : "ATU: AUS";
  }

  if (!state.draggingRfPower && typeof r.rf_power_percent === "number") {
    const rfSlider = document.getElementById("slider-rf-power");
    const rfVal = document.getElementById("val-rf-power");
    if (rfSlider) rfSlider.value = String(r.rf_power_percent);
    if (rfVal) rfVal.textContent = String(r.rf_power_percent);
  }

  document.getElementById("btn-cat-pre")?.classList.toggle("active", Boolean(r.preamp));
  document.getElementById("btn-cat-att")?.classList.toggle("active", Boolean(r.att));
  document.getElementById("btn-cat-nb")?.classList.toggle("active", Boolean(r.nb));
  document.getElementById("btn-cat-nr")?.classList.toggle("active", Boolean(r.nr));
  document.getElementById("btn-cat-split")?.classList.toggle("active", Boolean(r.split));

  renderSwrBadge(r.swr, state.ptt.active);
}

function syncToneControlsFromState(dir, tone) {
  if (!tone) return;
  const modeEl = document.getElementById(`${dir}-tone-mode`);
  const ctcssEl = document.getElementById(`${dir}-ctcss`);
  const dcsEl = document.getElementById(`${dir}-dcs`);
  const invEl = document.getElementById(`${dir}-dcs-inv`);
  if (
    document.activeElement === modeEl ||
    document.activeElement === ctcssEl ||
    document.activeElement === dcsEl
  ) {
    return;
  }
  modeEl.value = tone.mode || "off";
  if (tone.ctcss_tenths) ctcssEl.value = String(tone.ctcss_tenths);
  if (tone.dcs_code !== null && tone.dcs_code !== undefined) {
    dcsEl.value = String(tone.dcs_code).padStart(3, "0");
  }
  invEl.checked = Boolean(tone.dcs_invert);
  updateToneRowVisibility(dir);
}

function updateToneRowVisibility(dir) {
  const mode = document.getElementById(`${dir}-tone-mode`).value;
  document.getElementById(`${dir}-ctcss`).classList.toggle("hidden", mode !== "ctcss");
  document.getElementById(`${dir}-dcs`).classList.toggle("hidden", mode !== "dcs");
  document.getElementById(`${dir}-dcs-inv-wrap`).classList.toggle("hidden", mode !== "dcs");
}

function renderPtt() {
  const ptt = state.ptt;
  const btn = document.getElementById("btn-ptt");
  const mainText = btn.querySelector(".ptt-main-text");
  const stateLabel = document.getElementById("ptt-state-label");
  const txBadge = document.getElementById("badge-tx");
  const lockoutBadge = document.getElementById("badge-lockout");
  const totReadout = document.getElementById("tot-readout");
  const totBar = document.getElementById("tot-bar-fill");

  const maxDur = state.config.ptt_max_duration_s || 180;
  const ownedByMe = ptt.active && ptt.owner_client_id && ptt.owner_client_id === ws.clientId;
  const busyOther = ptt.active && !ownedByMe;
  const isLockout = ptt.mode === "lockout";

  txBadge.classList.toggle("active", Boolean(ptt.active));
  lockoutBadge.classList.toggle("hidden", !isLockout);

  btn.classList.toggle("tx-active", Boolean(ownedByMe));
  btn.classList.toggle("tx-busy", Boolean(busyOther));
  const micCheckActive = Boolean(calibration?.isMicCheckActive);
  btn.disabled =
    !ws.connected || isLockout || busyOther || micCheckActive || state.radio.vfo === false;
  calibration?.setExternalPttActive(Boolean(ptt.active));

  if (ownedByMe) {
    stateLabel.textContent = "SENDEN AKTIV (TX)";
    mainText.textContent = "TX AKTIV — LOSLASSEN ZUM BEENDEN";
  } else if (busyOther) {
    stateLabel.textContent = `TX BELEGT (${ptt.owner_client_id})`;
    mainText.textContent = "TX BELEGT";
  } else if (isLockout) {
    stateLabel.textContent = `LOCKOUT (${(ptt.lockout_remaining_s || 0).toFixed(1)} s)`;
    mainText.textContent = "SCHUTZSPERRE";
  } else {
    stateLabel.textContent = "BEREIT (RX)";
    mainText.textContent = "PTT HALTEN";
  }

  const elapsed = ptt.active ? ptt.elapsed_s || 0 : 0;
  totReadout.textContent = `${formatDuration(elapsed)} / ${formatDuration(maxDur)}`;
  totReadout.classList.toggle("warning", Boolean(ptt.tot_warning));

  const pct = ptt.active ? Math.min(100, (elapsed / maxDur) * 100) : 0;
  totBar.style.width = `${pct.toFixed(1)}%`;
  totBar.classList.toggle("warning", Boolean(ptt.tot_warning));

  renderSwrBadge(state.radio.swr, Boolean(ptt.active));
  const tuneBtn = document.getElementById("btn-atu-tune");
  if (tuneBtn) {
    tuneBtn.disabled = !ws.connected || Boolean(ptt.active) || isLockout || state.atuTuning;
  }
}

// --- Safe PTT Hold-to-Talk Logic ---

async function acquirePtt() {
  if (state.holdingPtt || !ws.connected) return;
  if (calibration?.isMicCheckActive) {
    showToast("PTT während lokalem Mic-Check gesperrt.", "warn");
    return;
  }
  if (state.radio.vfo === false) {
    showToast("PTT im Memory-Modus gesperrt (VFO erforderlich).", "warn");
    return;
  }
  state.holdingPtt = true;
  try {
    const res = await ws.sendCommand("ptt.acquire");
    if (!state.holdingPtt) {
      // User already released before ack arrived -> immediately release!
      ws.sendRaw("ptt.release");
      return;
    }
    if (res?.ptt) {
      state.ptt = res.ptt;
      renderPtt();
    }
    ws.startPttHeartbeat();
  } catch (err) {
    state.holdingPtt = false;
    ws.stopPttHeartbeat();
    showToast(err.message, "err");
    renderPtt();
  }
}

function releasePtt() {
  const ownedByMe = state.ptt.active && state.ptt.owner_client_id === ws.clientId;
  if (!state.holdingPtt && !ownedByMe) {
    return;
  }
  state.holdingPtt = false;
  state.spaceHeld = false;
  ws.stopPttHeartbeat();
  ws.sendRaw("ptt.release");
  // Safety retry in case a transient WS frame or race occurred during release
  window.setTimeout(() => {
    if (!state.holdingPtt && state.ptt.active && state.ptt.owner_client_id === ws.clientId) {
      ws.stopPttHeartbeat();
      ws.sendRaw("ptt.release");
    }
  }, 300);
}

function bindPttControls() {
  const btn = document.getElementById("btn-ptt");

  btn.addEventListener("pointerdown", (e) => {
    if (btn.disabled) return;
    e.preventDefault();
    try {
      btn.setPointerCapture(e.pointerId);
    } catch {
      // Ignore if capture unsupported.
    }
    acquirePtt();
  });

  for (const evt of ["pointerup", "pointercancel", "lostpointercapture"]) {
    btn.addEventListener(evt, (e) => {
      e.preventDefault();
      releasePtt();
    });
  }

  // Global touch/pointer release failsafes (crucial for iOS Safari / finger slide off button)
  for (const evt of ["pointerup", "pointercancel", "touchend", "touchcancel"]) {
    window.addEventListener(
      evt,
      () => {
        if (state.holdingPtt) releasePtt();
      },
      { passive: true },
    );
  }

  // Prevent context menu on long mobile touch
  btn.addEventListener("contextmenu", (e) => e.preventDefault());

  // Spacebar Hold-to-Talk (strictly ignored when typing in inputs or dialogs)
  window.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || e.repeat || isEditableFocused()) return;
    e.preventDefault();
    if (!state.spaceHeld) {
      state.spaceHeld = true;
      acquirePtt();
    }
  });

  window.addEventListener("keyup", (e) => {
    if (e.code !== "Space" || !state.spaceHeld) return;
    e.preventDefault();
    state.spaceHeld = false;
    releasePtt();
  });

  // Safety failsafes: release PTT immediately if window loses focus or tab hides
  window.addEventListener("blur", () => releasePtt());
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) releasePtt();
  });

  // Emergency Stop (works even if another client owns TX)
  document.getElementById("btn-emergency-stop").addEventListener("click", async () => {
    state.holdingPtt = false;
    state.spaceHeld = false;
    ws.stopPttHeartbeat();
    try {
      await ws.sendCommand("ptt.emergency_stop");
      showToast("NOT-AUS ausgelöst — PTT abgeschaltet", "warn");
    } catch (err) {
      showToast(err.message, "err");
    }
  });
}

// --- Transceiver & Audio UI Bindings ---

function bindRadioControls() {
  // Frequency direct input
  document.getElementById("freq-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("freq-input");
    const raw = input.value.trim().replace(",", ".");
    if (!raw) return;
    const mhz = Number.parseFloat(raw);
    if (!Number.isFinite(mhz) || mhz <= 0) {
      showToast("Ungültige Frequenz in MHz", "err");
      return;
    }
    const hz = Math.round((mhz * 1_000_000) / 10) * 10;
    try {
      await ws.sendCommand("radio.set_freq", { hz });
      input.value = "";
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  for (const btn of document.querySelectorAll("[data-quick-freq]")) {
    btn.addEventListener("click", async () => {
      try {
        await ws.sendCommand("radio.set_freq", { hz: Number(btn.dataset.quickFreq) });
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  // Slot A / B
  document.getElementById("btn-slot-a").addEventListener("click", () => {
    ws.sendCommand("radio.select_slot", { slot: "A" }).catch((e) => showToast(e.message, "err"));
  });
  document.getElementById("btn-slot-b").addEventListener("click", () => {
    ws.sendCommand("radio.select_slot", { slot: "B" }).catch((e) => showToast(e.message, "err"));
  });

  // Hardware UP / DOWN GPIO pulses
  document.getElementById("btn-hw-up").addEventListener("click", () => {
    ws.sendCommand("gpio.pulse", { button: "up" }).catch((e) => showToast(e.message, "err"));
  });
  document.getElementById("btn-hw-down").addEventListener("click", () => {
    ws.sendCommand("gpio.pulse", { button: "down" }).catch((e) => showToast(e.message, "err"));
  });

  // Debounced Volume & Squelch sliders (EEPROM protection)
  let volTimer = null;
  const volSlider = document.getElementById("slider-volume");
  const volSync = document.getElementById("sync-volume");
  volSlider.addEventListener("input", () => {
    state.draggingVolume = true;
    const val = Number(volSlider.value);
    document.getElementById("val-volume").textContent = String(val);
    volSync.textContent = "…";
    clearTimeout(volTimer);
    volTimer = setTimeout(async () => {
      try {
        await ws.sendCommand("radio.set_volume", { level: val });
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        volSync.textContent = "";
        state.draggingVolume = false;
      }
    }, SLIDER_DEBOUNCE_MS);
  });

  let sqlTimer = null;
  const sqlSlider = document.getElementById("slider-squelch");
  const sqlSync = document.getElementById("sync-squelch");
  sqlSlider.addEventListener("input", () => {
    state.draggingSquelch = true;
    const val = Number(sqlSlider.value);
    document.getElementById("val-squelch").textContent = String(val);
    sqlSync.textContent = "…";
    clearTimeout(sqlTimer);
    sqlTimer = setTimeout(async () => {
      try {
        await ws.sendCommand("radio.set_squelch", { level: val });
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        sqlSync.textContent = "";
        state.draggingSquelch = false;
      }
    }, SLIDER_DEBOUNCE_MS);
  });

  // Power & Bandwidth
  for (const btn of document.querySelectorAll("#power-group .seg-btn")) {
    btn.addEventListener("click", () => {
      ws.sendCommand("radio.set_power", { level: btn.dataset.power }).catch((e) =>
        showToast(e.message, "err")
      );
    });
  }
  for (const btn of document.querySelectorAll("#bw-group .seg-btn")) {
    btn.addEventListener("click", () => {
      ws.sendCommand("radio.set_bandwidth", { hz: Number(btn.dataset.bw) }).catch((e) =>
        showToast(e.message, "err")
      );
    });
  }

  // Offset
  document.getElementById("btn-offset-apply").addEventListener("click", async () => {
    const duplex = document.getElementById("offset-duplex").value;
    const raw = document.getElementById("offset-mhz").value.trim().replace(",", ".");
    const mhz = Number.parseFloat(raw || "0");
    if (!Number.isFinite(mhz) || mhz < 0) {
      showToast("Ungültige Ablage", "err");
      return;
    }
    const hz = duplex === "simplex" ? 0 : Math.round((mhz * 1_000_000) / 10) * 10;
    try {
      await ws.sendCommand("radio.set_offset", { hz, duplex: hz === 0 ? "simplex" : "-" });
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  for (const btn of document.querySelectorAll("[data-preset-offset]")) {
    btn.addEventListener("click", () => {
      const hz = Number(btn.dataset.presetOffset);
      ws.sendCommand("radio.set_offset", { hz, duplex: hz === 0 ? "simplex" : "-" }).catch((e) =>
        showToast(e.message, "err")
      );
    });
  }

  // TX & RX Tone controls
  for (const dir of ["tx", "rx"]) {
    document
      .getElementById(`${dir}-tone-mode`)
      .addEventListener("change", () => updateToneRowVisibility(dir));

    document.getElementById(`btn-${dir}-tone-apply`).addEventListener("click", async () => {
      const mode = document.getElementById(`${dir}-tone-mode`).value;
      const payload = { direction: dir, mode };
      if (mode === "ctcss") {
        payload.ctcss_tenths = Number(document.getElementById(`${dir}-ctcss`).value);
      } else if (mode === "dcs") {
        payload.dcs_code = Number.parseInt(document.getElementById(`${dir}-dcs`).value, 10);
        payload.dcs_invert = document.getElementById(`${dir}-dcs-inv`).checked;
      }
      try {
        await ws.sendCommand("radio.set_tone", payload);
        showToast(`${dir.toUpperCase()}-Ton gesetzt`, "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  // Extended HF CAT controls (ATU, RF-Power %, PRE/ATT, NB/NR, VFO Swap/Copy/Split)
  document.getElementById("btn-atu-toggle")?.addEventListener("click", async () => {
    const next = !Boolean(state.radio.atu_enabled);
    try {
      await ws.sendCommand("radio.atu_toggle", { enabled: next });
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("btn-atu-tune")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-atu-tune");
    if (state.atuTuning) return;
    state.atuTuning = true;
    if (btn) {
      btn.disabled = true;
      btn.classList.add("tuning");
      btn.textContent = "⏳ Abstimmen…";
    }
    try {
      const res = await ws.sendCommand("radio.atu_tune");
      const swr = res?.radio?.swr;
      const swrText = typeof swr === "number" ? ` (SWR ${swr.toFixed(1)})` : "";
      showToast(`ATU abgestimmt${swrText}`, "ok");
    } catch (err) {
      showToast(err.message, "err", 4500);
    } finally {
      state.atuTuning = false;
      if (btn) {
        btn.classList.remove("tuning");
        btn.textContent = "⚡ TUNE";
      }
      renderPtt();
    }
  });

  let rfPowerTimer = null;
  const rfSlider = document.getElementById("slider-rf-power");
  const rfSync = document.getElementById("sync-rf-power");
  rfSlider?.addEventListener("input", () => {
    state.draggingRfPower = true;
    const pct = Number(rfSlider.value);
    document.getElementById("val-rf-power").textContent = String(pct);
    if (rfSync) rfSync.textContent = "…";
    clearTimeout(rfPowerTimer);
    rfPowerTimer = setTimeout(async () => {
      try {
        await ws.sendCommand("radio.set_rf_power", { percent: pct });
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        if (rfSync) rfSync.textContent = "";
        state.draggingRfPower = false;
      }
    }, SLIDER_DEBOUNCE_MS);
  });

  const wireToggle = (btnId, cmd, stateKey) => {
    document.getElementById(btnId)?.addEventListener("click", async () => {
      try {
        await ws.sendCommand(cmd, { enabled: !Boolean(state.radio[stateKey]) });
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  };
  wireToggle("btn-cat-pre", "radio.set_preamp", "preamp");
  wireToggle("btn-cat-att", "radio.set_att", "att");
  wireToggle("btn-cat-nb", "radio.set_nb", "nb");
  wireToggle("btn-cat-nr", "radio.set_nr", "nr");
  wireToggle("btn-cat-split", "radio.set_split", "split");

  document.getElementById("btn-vfo-swap")?.addEventListener("click", async () => {
    try {
      await ws.sendCommand("radio.vfo_swap");
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  document.getElementById("btn-vfo-copy")?.addEventListener("click", async () => {
    try {
      await ws.sendCommand("radio.vfo_copy");
      showToast("VFO kopiert (A=B)", "ok", 2200);
    } catch (err) {
      showToast(err.message, "err");
    }
  });
}

function bindAudioControls() {
  const loadPref = (key, def) => {
    const val = localStorage.getItem(key);
    return val === null ? def : val === "true";
  };

  const chkAec = document.getElementById("chk-aec");
  const chkNs = document.getElementById("chk-ns");
  const chkAgc = document.getElementById("chk-agc");
  chkAec.checked = loadPref("rt95_aec", true);
  chkNs.checked = loadPref("rt95_ns", true);
  chkAgc.checked = loadPref("rt95_agc", true);

  chkAec.addEventListener("change", () => localStorage.setItem("rt95_aec", String(chkAec.checked)));
  chkNs.addEventListener("change", () => localStorage.setItem("rt95_ns", String(chkNs.checked)));
  chkAgc.addEventListener("change", () => localStorage.setItem("rt95_agc", String(chkAgc.checked)));

  const refreshMics = async () => {
    const mics = await webrtc.enumerateMicrophones();
    const sel = document.getElementById("select-mic");
    const prev = sel.value;
    sel.innerHTML = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "Standard-Mikrofon";
    sel.appendChild(defOpt);
    for (const dev of mics) {
      const opt = document.createElement("option");
      opt.value = dev.deviceId;
      opt.textContent = dev.label || `Mikrofon (${dev.deviceId.slice(0, 8)})`;
      sel.appendChild(opt);
    }
    if (prev) sel.value = prev;
  };

  document.getElementById("btn-audio-toggle").addEventListener("click", async () => {
    if (webrtc.connected) {
      await webrtc.disconnect();
      showToast("WebRTC-Audio getrennt", "ok");
      return;
    }
    try {
      await webrtc.connect({
        clientId: ws.clientId,
        micDeviceId: document.getElementById("select-mic").value,
        echoCancellation: chkAec.checked,
        noiseSuppression: chkNs.checked,
        autoGainControl: chkAgc.checked,
      });
      await refreshMics();
      showToast("WebRTC-Audio verbunden", "ok");
    } catch (err) {
      showToast(err.message, "err", 5000);
    }
  });

  const muteBtn = document.getElementById("btn-rx-mute");
  muteBtn.addEventListener("click", () => {
    webrtc.setMuted(!webrtc.muted);
    muteBtn.textContent = webrtc.muted ? "RX Stumm (AN)" : "RX Stumm";
    muteBtn.classList.toggle("btn-danger", webrtc.muted);
  });

  const browserVol = document.getElementById("slider-browser-vol");
  browserVol.addEventListener("input", () => {
    document.getElementById("val-browser-vol").textContent = `${browserVol.value} %`;
    webrtc.setOutputVolume(browserVol.value);
  });

  // Mock COS toggle button
  document.getElementById("btn-mock-cos").addEventListener("click", async () => {
    state.mockCosActive = !state.mockCosActive;
    try {
      const resp = await fetch("/api/v1/mock/cos", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...getAuthHeaders() },
        body: JSON.stringify({ active: state.mockCosActive }),
      });
      if (!resp.ok) throw new Error(`Fehler (${resp.status})`);
      document.getElementById("btn-mock-cos").textContent = state.mockCosActive
        ? "Test-Signal (COS / 1 kHz) aus"
        : "Test-Signal (COS / 1 kHz) ein";
    } catch (err) {
      state.mockCosActive = !state.mockCosActive;
      showToast(err.message, "err");
    }
  });

  refreshMics().catch(() => {});
}

function bindGlobalUi() {
  // Close buttons on modals
  for (const btn of document.querySelectorAll("[data-close-modal]")) {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.closeModal)?.close();
    });
  }

  // Theme toggle (Dark default)
  const savedTheme = localStorage.getItem("rt95_theme") || "dark";
  document.documentElement.setAttribute("data-theme", savedTheme);
  const themeBtn = document.getElementById("btn-theme");
  themeBtn.textContent = savedTheme === "dark" ? "☀️" : "🌙";
  themeBtn.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("rt95_theme", next);
    themeBtn.textContent = next === "dark" ? "☀️" : "🌙";
  });

  // Audio+PTT panel shortcuts
  document.getElementById("btn-audioptt-open-dsp")?.addEventListener("click", () => {
    calibration.open();
  });
  document.getElementById("btn-audioptt-open-profiles")?.addEventListener("click", () => {
    deviceProfiles.openModal();
  });

  // Auth modal
  document.getElementById("btn-auth").addEventListener("click", openAuthModal);
  document.getElementById("form-auth").addEventListener("submit", async (e) => {
    e.preventDefault();
    const token = document.getElementById("auth-token-input").value.trim();
    if (token) {
      sessionStorage.setItem("rt95_auth_token", token);
    } else {
      sessionStorage.removeItem("rt95_auth_token");
    }
    document.getElementById("modal-auth").close();
    await bootstrap();
  });
}

async function bootstrap() {
  try {
    const resp = await fetch("/api/v1/config", { headers: getAuthHeaders() });
    if (resp.status === 401) {
      openAuthModal();
      return;
    }
    if (!resp.ok) throw new Error(`Config-Fehler (${resp.status})`);
    const cfg = await resp.json();
    state.config = cfg;

    ws.setHeartbeatInterval(cfg.ptt_heartbeat_interval_ms || 1000);
    calibration.setHeartbeatInterval(cfg.ptt_heartbeat_interval_ms || 1000);
    document.getElementById("badge-mock").classList.toggle("hidden", !cfg.mock_hardware);
    document.getElementById("mock-tools").classList.toggle("hidden", !cfg.mock_hardware);

    const tones = cfg.ctcss_tones_tenths || [];
    populateCtcssSelects(tones);
    channels.populateCtcssOptions(tones);
    if (cfg.device_profile) {
      applyDeviceProfileCapabilities(cfg.device_profile);
    }

    ws.connect();
    await Promise.all([channels.load(), deviceProfiles.load()]);
  } catch (err) {
    showToast(err.message, "err", 5000);
  }
}

// --- Boot ---
bindGlobalUi();
bindPttControls();
bindRadioControls();
bindAudioControls();
meter.start();
bootstrap();
