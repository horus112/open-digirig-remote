/**
 * Main entrypoint wiring WebSocket control, safe Hold-to-Talk PTT,
 * debounced EEPROM controls, WebRTC audio, S-meter, and channel manager.
 */

import { ChannelManager } from "./channels.js";
import { AudioLevelMeter } from "./meter.js";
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

const webrtc = new WebRtcAudioClient({
  audioElement: document.getElementById("rx-audio"),
  getAuthHeaders,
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
    channels.setActiveChannelId(payload.active_channel_id);
    if (payload.audio?.level) {
      meter.update(payload.audio.level);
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

  if (type === "audio.level") {
    meter.update(payload);
  }
}

function renderRadio() {
  const r = state.radio;
  if (!r || !Object.keys(r).length) return;

  const model = [r.model, r.version].filter(Boolean).join(" ");
  document.getElementById("rig-ident").textContent = model || "RT95 / AT-778UV";

  // Frequency display
  document.getElementById("freq-readout").innerHTML = formatFreqHtml(r.frequency_hz);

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
  btn.disabled = !ws.connected || isLockout || busyOther || state.radio.vfo === false;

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
}

// --- Safe PTT Hold-to-Talk Logic ---

async function acquirePtt() {
  if (state.holdingPtt || !ws.connected) return;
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
  if (!state.holdingPtt && !(state.ptt.active && state.ptt.owner_client_id === ws.clientId)) {
    return;
  }
  state.holdingPtt = false;
  state.spaceHeld = false;
  ws.stopPttHeartbeat();
  ws.sendRaw("ptt.release");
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
    document.getElementById("badge-mock").classList.toggle("hidden", !cfg.mock_hardware);
    document.getElementById("mock-tools").classList.toggle("hidden", !cfg.mock_hardware);

    const tones = cfg.ctcss_tones_tenths || [];
    populateCtcssSelects(tones);
    channels.populateCtcssOptions(tones);

    ws.connect();
    await channels.load();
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
