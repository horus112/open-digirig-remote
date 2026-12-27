/**
 * Device Profiles Manager UI:
 * - Topbar quick profile switcher (`#profile-switcher`)
 * - Full CRUD + Duplicate modal (`#modal-profiles`) backed by `/api/profiles`
 * - Dynamic dropdowns populated via `/api/hardware/probe` (serial ports, audio devices, drivers)
 * - Context-sensitive driver fields (CAT, PTT, COS) and capability flags
 */

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function parseHexOrInt(val, fallback) {
  const s = String(val ?? "").trim();
  if (!s) return fallback;
  const parsed = s.toLowerCase().startsWith("0x") ? Number.parseInt(s, 16) : Number.parseInt(s, 10);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function formatHex4(num) {
  const n = Number(num);
  if (!Number.isFinite(n)) return "0x0D8C";
  return `0x${n.toString(16).toUpperCase().padStart(4, "0")}`;
}

export class DeviceProfileManager {
  constructor({ getAuthHeaders, onToast, onAuthError, onActiveProfileChanged }) {
    this._getAuthHeaders = getAuthHeaders;
    this._onToast = onToast;
    this._onAuthError = onAuthError;
    this._onActiveProfileChanged = onActiveProfileChanged;

    this._profiles = [];
    this._presets = [];
    this._probe = null;
    this._editingId = null;
    this._formModes = ["FM", "NFM"];
    this._formBandLimits = [
      [136_000_000, 174_000_000],
      [400_000_000, 490_000_000],
    ];
    this._switching = false;
    this._testingHw = false;
    this._lastTestMsg = "";
    this._lastTestKind = "idle";

    this._switcher = document.getElementById("profile-switcher");
    this._dialog = document.getElementById("modal-profiles");
    this._listEl = document.getElementById("profiles-list");
    this._form = document.getElementById("form-profile");
    this._formTitle = document.getElementById("profile-form-title");
    this._probeSummaryEl = document.getElementById("profiles-probe-summary");
    this._presetSelect = document.getElementById("prof-preset-select");
    this._btnTestCat = document.getElementById("btn-profile-test-cat");
    this._btnTestPtt = document.getElementById("btn-profile-test-ptt");
    this._testStatusEl = document.getElementById("profile-test-status");

    this._bindEvents();
  }

  get activeProfile() {
    return this._profiles.find((p) => p.is_active) || this._profiles[0] || null;
  }

  async _api(path, options = {}) {
    const headers = {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...this._getAuthHeaders(),
      ...(options.headers || {}),
    };
    const resp = await fetch(path, { ...options, headers });
    if (resp.status === 401) {
      this._onAuthError?.();
      throw new Error("Authentifizierung erforderlich");
    }
    if (resp.status === 204) return null;
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `API-Fehler (${resp.status})`);
    }
    return data;
  }

  async load() {
    try {
      this._profiles = await this._api("/api/profiles");
      this._renderSwitcher();
      this._renderList();
      if (this.activeProfile) {
        this._onActiveProfileChanged?.(this.activeProfile);
      }
    } catch (err) {
      this._onToast?.(err.message, "err", 4000);
    }
  }

  async loadProbe() {
    try {
      this._probe = await this._api("/api/hardware/probe");
      this._populateProbeSelects();
      const spCount = this._probe.serial_ports?.length || 0;
      const inCount = this._probe.audio?.inputs?.length || 0;
      const outCount = this._probe.audio?.outputs?.length || 0;
      if (this._probeSummaryEl) {
        this._probeSummaryEl.textContent = `Erkannt (${this._probe.platform}): ${spCount} Serial-Port(s), ${inCount} Audio-In, ${outCount} Audio-Out`;
      }
    } catch (err) {
      if (this._probeSummaryEl) {
        this._probeSummaryEl.textContent = `Hardware-Scan fehlgeschlagen: ${err.message}`;
      }
    }
  }

  async loadPresets() {
    try {
      this._presets = await this._api("/api/profiles/presets");
      if (this._presetSelect) {
        this._presetSelect.innerHTML = `<option value="">Vorlage laden…</option>`;
        const groups = new Map();
        for (const preset of this._presets) {
          const cat = preset.category || "Allgemein";
          if (!groups.has(cat)) {
            const og = document.createElement("optgroup");
            og.label = cat;
            groups.set(cat, og);
            this._presetSelect.appendChild(og);
          }
          const opt = document.createElement("option");
          opt.value = preset.id;
          opt.textContent = preset.label;
          opt.title = preset.description || "";
          groups.get(cat).appendChild(opt);
        }
      }
    } catch (err) {
      this._onToast?.(`Vorlagen konnten nicht geladen werden: ${err.message}`, "warn", 3500);
    }
  }

  async openModal() {
    await Promise.all([this.load(), this.loadProbe(), this.loadPresets()]);
    if (this._editingId === null && this.activeProfile) {
      this._fillForm(this.activeProfile, { asNew: false });
    } else {
      this._updateHardwareTestUi();
    }
    if (!this._dialog.open) {
      this._dialog.showModal();
    }
  }

  syncExternalActive(profile) {
    if (!profile) return;
    let found = false;
    this._profiles = this._profiles.map((p) => {
      if (p.id === profile.id) {
        found = true;
        return { ...profile, is_active: true };
      }
      return { ...p, is_active: false };
    });
    if (!found) {
      this._profiles.push({ ...profile, is_active: true });
    }
    this._renderSwitcher();
    this._renderList();
    this._updateHardwareTestUi();
    this._onActiveProfileChanged?.(profile);
  }

  async activateProfile(profileId) {
    if (this._switching) return;
    const id = Number(profileId);
    if (!Number.isFinite(id)) return;
    this._switching = true;
    if (this._switcher) this._switcher.disabled = true;
    try {
      const res = await this._api(`/api/profiles/${id}/activate`, { method: "POST" });
      if (res?.profile) {
        this.syncExternalActive(res.profile);
        this._onToast?.(`Geräteprofil „${res.profile.name}“ aktiviert (PTT sicher zurückgesetzt)`, "ok", 4000);
      }
    } catch (err) {
      this._onToast?.(err.message, "err", 5500);
      // Restore switcher selection to actually active profile
      this._renderSwitcher();
    } finally {
      this._switching = false;
      if (this._switcher) this._switcher.disabled = false;
      this._renderList();
    }
  }

  _renderSwitcher() {
    if (!this._switcher) return;
    this._switcher.innerHTML = "";
    for (const p of this._profiles) {
      const opt = document.createElement("option");
      opt.value = String(p.id);
      opt.textContent = p.is_active ? `● ${p.name}` : p.name;
      if (p.is_active) opt.selected = true;
      this._switcher.appendChild(opt);
    }
  }

  _renderList() {
    if (!this._listEl) return;
    this._listEl.innerHTML = "";
    for (const p of this._profiles) {
      const card = document.createElement("div");
      card.className = `profile-item${p.is_active ? " active" : ""}`;
      card.innerHTML = `
        <div class="profile-item-info">
          <div class="profile-item-title">
            <strong>${escapeHtml(p.name)}</strong>
            ${p.is_active ? '<span class="badge badge-rx active">AKTIV</span>' : ""}
            ${p.is_default ? '<span class="badge badge-neutral">Standard</span>' : ""}
          </div>
          <div class="profile-item-meta mono">
            CAT: ${escapeHtml(p.cat.driver)} | PTT: ${escapeHtml(p.ptt.driver)} | COS: ${escapeHtml(p.cos.driver)} | Audio: ${escapeHtml(p.audio.channel_mode)}
          </div>
          ${p.description ? `<div class="profile-item-desc">${escapeHtml(p.description)}</div>` : ""}
        </div>
        <div class="profile-item-actions">
          ${p.is_active ? "" : `<button type="button" class="btn btn-primary btn-sm" data-act="activate" data-id="${p.id}">Aktivieren</button>`}
          <button type="button" class="btn btn-sm" data-act="edit" data-id="${p.id}">Bearbeiten</button>
          <button type="button" class="btn btn-sm" data-act="duplicate" data-id="${p.id}">Duplizieren</button>
          <button type="button" class="btn btn-sm btn-danger" data-act="delete" data-id="${p.id}" ${p.is_active ? "disabled" : ""}>Löschen</button>
        </div>
      `;
      this._listEl.appendChild(card);
    }
  }

  _populateProbeSelects() {
    if (!this._probe) return;
    const ports = this._probe.serial_ports || [];
    const fillSerialSelect = (selectId, currentValue) => {
      const sel = document.getElementById(selectId);
      if (!sel) return;
      const keepVal = currentValue ?? sel.value;
      sel.innerHTML = `<option value="">— Manuell / Standard —</option>`;
      for (const p of ports) {
        const opt = document.createElement("option");
        opt.value = p.device;
        opt.textContent = p.persistent ? `${p.description} (${p.resolved_device})` : `${p.device} — ${p.description}`;
        sel.appendChild(opt);
      }
      if (keepVal && !ports.some((p) => p.device === keepVal)) {
        const custom = document.createElement("option");
        custom.value = keepVal;
        custom.textContent = `${keepVal} (gespeichert)`;
        sel.appendChild(custom);
      }
      sel.value = keepVal || "";
    };

    fillSerialSelect("prof-cat-port-select", document.getElementById("prof-cat-port")?.value);
    fillSerialSelect("prof-ptt-port-select", document.getElementById("prof-ptt-port")?.value);
    fillSerialSelect("prof-cos-port-select", document.getElementById("prof-cos-port")?.value);

    const fillAudioSelect = (selectId, devices, currentValue) => {
      const sel = document.getElementById(selectId);
      if (!sel) return;
      const keepVal = currentValue ?? sel.value;
      sel.innerHTML = `<option value="">System-Standard</option>`;
      if (selectId === "prof-audio-out") {
        const nullOpt = document.createElement("option");
        nullOpt.value = "null";
        nullOpt.textContent = "Kein TX-Ausgang (null / nur RX)";
        sel.appendChild(nullOpt);
      }
      const seen = new Set(["", "null"]);
      for (const d of devices || []) {
        if (seen.has(d.id)) continue;
        seen.add(d.id);
        const opt = document.createElement("option");
        opt.value = d.id;
        opt.textContent = d.hostapi ? `${d.name} [${d.hostapi}]` : d.name;
        sel.appendChild(opt);
      }
      if (keepVal && !seen.has(keepVal)) {
        const custom = document.createElement("option");
        custom.value = keepVal;
        custom.textContent = `${keepVal} (gespeichert)`;
        sel.appendChild(custom);
      }
      sel.value = keepVal || "";
    };

    fillAudioSelect("prof-audio-in", this._probe.audio?.inputs || []);
    fillAudioSelect("prof-audio-out", this._probe.audio?.outputs || []);
  }

  _updateDriverFieldVisibility() {
    const catDriver = document.getElementById("prof-cat-driver").value;
    const pttDriver = document.getElementById("prof-ptt-driver").value;
    const cosDriver = document.getElementById("prof-cos-driver").value;

    document.getElementById("prof-cat-serial-fields").classList.toggle("hidden", catDriver === "none");
    document.getElementById("prof-cat-hamlib-fields").classList.toggle("hidden", catDriver !== "hamlib");
    document.getElementById("prof-cat-civ-fields").classList.toggle("hidden", catDriver !== "icom_civ");
    document.getElementById("prof-cat-none-hint").classList.toggle("hidden", catDriver !== "none");

    document.getElementById("prof-ptt-gpio-fields").classList.toggle("hidden", pttDriver !== "rpi_gpio");
    document
      .getElementById("prof-ptt-serial-fields")
      .classList.toggle("hidden", pttDriver !== "serial_rts" && pttDriver !== "serial_dtr");
    document.getElementById("prof-ptt-cm108-fields").classList.toggle("hidden", pttDriver !== "cm108_hid");
    document
      .getElementById("prof-ptt-invert-wrap")
      .classList.toggle(
        "hidden",
        pttDriver !== "serial_rts" && pttDriver !== "serial_dtr" && pttDriver !== "cm108_hid"
      );

    document.getElementById("prof-cos-gpio-fields").classList.toggle("hidden", cosDriver !== "rpi_gpio");
    document.getElementById("prof-cos-serial-fields").classList.toggle("hidden", cosDriver !== "serial_cts");
    document.getElementById("prof-cos-audio-fields").classList.toggle("hidden", cosDriver !== "audio_level");
    document
      .getElementById("prof-cos-invert-wrap")
      .classList.toggle("hidden", cosDriver !== "rpi_gpio" && cosDriver !== "serial_cts");
  }

  _applyDriverCapabilityDefaults() {
    const catDriver = document.getElementById("prof-cat-driver").value;
    const pttDriver = document.getElementById("prof-ptt-driver").value;
    const isNoCat = catDriver === "none";
    const isHamlib = catDriver === "hamlib";
    const isCiv = catDriver === "icom_civ";
    const isHfCat = isHamlib || isCiv;

    document.getElementById("cap-vfo-tune").checked = !isNoCat;
    document.getElementById("cap-ctcss").checked = !isNoCat && !isHfCat;
    document.getElementById("cap-power").checked = !isNoCat;
    document.getElementById("cap-offset").checked = !isNoCat && !isHfCat;
    document.getElementById("cap-bandwidth").checked = !isNoCat && !isHfCat;
    document.getElementById("cap-volume").checked = !isNoCat && !isHfCat;
    document.getElementById("cap-squelch").checked = !isNoCat && !isHfCat;
    document.getElementById("cap-dual-vfo").checked = !isNoCat;
    document.getElementById("cap-s-meter").checked = isHfCat;
    document.getElementById("cap-up-down").checked = pttDriver === "rpi_gpio" || pttDriver === "mock";
    document.getElementById("cap-atu").checked = isHfCat;
    document.getElementById("cap-rx-filter").checked = isHfCat;
    document.getElementById("cap-rf-power").checked = isHfCat;
    document.getElementById("cap-preamp-att").checked = isHfCat;
    document.getElementById("cap-nb-nr").checked = isHfCat;
    document.getElementById("cap-split").checked = isHfCat;
    document.getElementById("cap-swr").checked = isHfCat;
    document.getElementById("cap-rf-spectrum").checked = isCiv;

    if (isNoCat) {
      this._formModes = ["FM"];
      this._formBandLimits = [];
    } else if (isHfCat) {
      this._formModes = ["USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"];
      this._formBandLimits = [
        [1_810_000, 2_000_000],
        [3_500_000, 3_800_000],
        [5_351_500, 5_366_500],
        [7_000_000, 7_200_000],
        [10_100_000, 10_150_000],
        [14_000_000, 14_350_000],
        [18_068_000, 18_168_000],
        [21_000_000, 21_450_000],
        [24_890_000, 24_990_000],
        [28_000_000, 29_700_000],
        [50_000_000, 52_000_000],
      ];
    } else {
      this._formModes = ["FM", "NFM"];
      this._formBandLimits = [
        [136_000_000, 174_000_000],
        [400_000_000, 490_000_000],
      ];
    }
    this._renderCapabilitiesMeta();
  }

  _renderCapabilitiesMeta() {
    const metaEl = document.getElementById("prof-caps-meta");
    if (!metaEl) return;
    const modesTxt = this._formModes.length ? this._formModes.join(", ") : "—";
    const bandsTxt = this._formBandLimits.length ? `${this._formBandLimits.length} Bandbereich(e)` : "keine";
    metaEl.textContent = `Modes: ${modesTxt} · Bänder: ${bandsTxt}`;
  }

  _fillForm(profile, { asNew = false, duplicate = false } = {}) {
    this._editingId = asNew ? null : profile.id;
    this._formTitle.textContent = asNew
      ? duplicate
        ? "Profil duplizieren"
        : "Neues Geräteprofil anlegen"
      : `Profil bearbeiten: ${profile.name}`;

    document.getElementById("prof-name").value = duplicate ? `${profile.name} (Kopie)` : profile.name || "";
    document.getElementById("prof-desc").value = profile.description || "";

    // CAT
    document.getElementById("prof-cat-driver").value = profile.cat?.driver || "rt95_micbus";
    document.getElementById("prof-cat-port").value = profile.cat?.serial_port || "";
    document.getElementById("prof-cat-baud").value = String(profile.cat?.baudrate ?? 9600);
    document.getElementById("prof-cat-civ-baud").value = String(
      profile.cat?.driver === "icom_civ" ? (profile.cat?.baudrate ?? 115200) : 115200
    );
    const civAddr = Number(profile.cat?.civ_address ?? 0x94);
    document.getElementById("prof-cat-civ-addr").value = `0x${civAddr.toString(16).toUpperCase().padStart(2, "0")}`;
    document.getElementById("prof-cat-scope-enabled").checked = Boolean(profile.cat?.scope_enabled ?? true);
    document.getElementById("prof-cat-host").value = profile.cat?.rigctld_host || "127.0.0.1";
    document.getElementById("prof-cat-tcp-port").value = String(profile.cat?.rigctld_port ?? 4532);
    document.getElementById("prof-cat-model").value =
      profile.cat?.rig_model != null ? String(profile.cat.rig_model) : "";

    // PTT
    document.getElementById("prof-ptt-driver").value = profile.ptt?.driver || "mock";
    document.getElementById("prof-ptt-chip").value = profile.ptt?.gpio_chip || "/dev/gpiochip0";
    document.getElementById("prof-ptt-pin").value = String(profile.ptt?.gpio_ptt_pin ?? 17);
    document.getElementById("prof-ptt-up-pin").value = String(profile.ptt?.gpio_up_pin ?? 27);
    document.getElementById("prof-ptt-down-pin").value = String(profile.ptt?.gpio_down_pin ?? 22);
    document.getElementById("prof-ptt-pulse").value = String(profile.ptt?.gpio_pulse_ms ?? 120);
    document.getElementById("prof-ptt-port").value = profile.ptt?.serial_port || "";
    document.getElementById("prof-ptt-cm108-pin").value = String(profile.ptt?.cm108_gpio_pin ?? 3);
    document.getElementById("prof-ptt-vid").value = formatHex4(profile.ptt?.hid_vid ?? 0x0d8c);
    document.getElementById("prof-ptt-pid").value = formatHex4(profile.ptt?.hid_pid ?? 0x000c);
    document.getElementById("prof-ptt-invert").checked = Boolean(profile.ptt?.invert);

    // COS
    document.getElementById("prof-cos-driver").value = profile.cos?.driver || "cat_poll";
    document.getElementById("prof-cos-chip").value = profile.cos?.gpio_chip || "/dev/gpiochip0";
    document.getElementById("prof-cos-pin").value = String(profile.cos?.gpio_pin ?? 23);
    document.getElementById("prof-cos-port").value = profile.cos?.serial_port || "";
    document.getElementById("prof-cos-thresh").value = String(profile.cos?.audio_threshold_dbfs ?? -40);
    document.getElementById("prof-cos-invert").checked = Boolean(profile.cos?.invert);

    // Audio
    this._populateProbeSelects();
    const audioIn = document.getElementById("prof-audio-in");
    const audioOut = document.getElementById("prof-audio-out");
    if (profile.audio?.input_device && ![...audioIn.options].some((o) => o.value === profile.audio.input_device)) {
      const opt = document.createElement("option");
      opt.value = profile.audio.input_device;
      opt.textContent = `${profile.audio.input_device} (gespeichert)`;
      audioIn.appendChild(opt);
    }
    if (profile.audio?.output_device && ![...audioOut.options].some((o) => o.value === profile.audio.output_device)) {
      const opt = document.createElement("option");
      opt.value = profile.audio.output_device;
      opt.textContent = `${profile.audio.output_device} (gespeichert)`;
      audioOut.appendChild(opt);
    }
    audioIn.value = profile.audio?.input_device || "";
    audioOut.value = profile.audio?.output_device || "";
    document.getElementById("prof-audio-ch").value = profile.audio?.channel_mode || "mono";
    document.getElementById("prof-audio-sr").value = String(profile.audio?.sample_rate ?? 48000);
    document.getElementById("prof-audio-rxgain").value = String(profile.audio?.rx_gain_db ?? 0);
    document.getElementById("prof-audio-txgain").value = String(profile.audio?.tx_gain_db ?? 0);
    document.getElementById("prof-audio-dsp").value = profile.audio?.default_dsp_profile || "voice";

    // Capabilities (preserve full modes & band_limits arrays in form state!)
    const caps = profile.capabilities || {};
    this._formModes = Array.isArray(caps.modes) ? [...caps.modes] : ["FM", "NFM"];
    this._formBandLimits = Array.isArray(caps.band_limits)
      ? caps.band_limits.map((pair) => [Number(pair[0]), Number(pair[1])])
      : [];
    document.getElementById("cap-vfo-tune").checked = Boolean(caps.vfo_tune ?? true);
    document.getElementById("cap-ctcss").checked = Boolean(caps.ctcss ?? true);
    document.getElementById("cap-power").checked = Boolean(caps.power_control ?? true);
    document.getElementById("cap-up-down").checked = Boolean(caps.up_down_gpio ?? true);
    document.getElementById("cap-s-meter").checked = Boolean(caps.s_meter ?? false);
    document.getElementById("cap-offset").checked = Boolean(caps.offset ?? true);
    document.getElementById("cap-bandwidth").checked = Boolean(caps.bandwidth ?? true);
    document.getElementById("cap-volume").checked = Boolean(caps.volume_control ?? true);
    document.getElementById("cap-squelch").checked = Boolean(caps.squelch_control ?? true);
    document.getElementById("cap-dual-vfo").checked = Boolean(caps.dual_vfo ?? true);
    document.getElementById("cap-atu").checked = Boolean(caps.atu ?? false);
    document.getElementById("cap-rx-filter").checked = Boolean(caps.rx_filter ?? false);
    document.getElementById("cap-rf-power").checked = Boolean(caps.rf_power_slider ?? false);
    document.getElementById("cap-preamp-att").checked = Boolean(caps.preamp_att ?? false);
    document.getElementById("cap-nb-nr").checked = Boolean(caps.nb_nr ?? false);
    document.getElementById("cap-split").checked = Boolean(caps.split ?? false);
    document.getElementById("cap-swr").checked = Boolean(caps.swr_meter ?? false);
    document.getElementById("cap-rf-spectrum").checked = Boolean(caps.rf_spectrum ?? false);
    this._renderCapabilitiesMeta();

    this._updateDriverFieldVisibility();
    this._lastTestMsg = "";
    this._lastTestKind = "idle";
    this._updateHardwareTestUi();
  }

  _applyPreset(presetId) {
    const preset = this._presets.find((p) => p.id === presetId);
    if (!preset || !preset.profile) return;

    // Preserve any already-selected local serial ports or audio devices in the form
    const keepCatPort = document.getElementById("prof-cat-port").value.trim();
    const keepPttPort = document.getElementById("prof-ptt-port").value.trim();
    const keepCosPort = document.getElementById("prof-cos-port").value.trim();
    const keepAudioIn = document.getElementById("prof-audio-in").value;
    const keepAudioOut = document.getElementById("prof-audio-out").value;
    const curName = document.getElementById("prof-name").value.trim();
    const curDesc = document.getElementById("prof-desc").value.trim();

    const tpl = preset.profile;
    const merged = {
      id: this._editingId,
      name: this._editingId === null || !curName ? tpl.name : curName,
      description: this._editingId === null || !curDesc ? tpl.description : curDesc,
      cat: {
        ...tpl.cat,
        serial_port: keepCatPort || tpl.cat?.serial_port || "",
      },
      ptt: {
        ...tpl.ptt,
        serial_port: keepPttPort || tpl.ptt?.serial_port || "",
      },
      cos: {
        ...tpl.cos,
        serial_port: keepCosPort || tpl.cos?.serial_port || "",
      },
      audio: {
        ...tpl.audio,
        input_device: keepAudioIn || tpl.audio?.input_device || null,
        output_device: keepAudioOut || tpl.audio?.output_device || null,
      },
      capabilities: { ...tpl.capabilities },
    };

    this._fillForm(merged, { asNew: this._editingId === null });
    this._onToast?.(
      `Vorlage „${preset.label}“ geladen — bitte ggf. Serial-/Audio-Ports prüfen & speichern.`,
      "ok",
      4000
    );
  }

  _updateHardwareTestUi() {
    if (!this._btnTestCat || !this._btnTestPtt || !this._testStatusEl) return;
    const isEditingActive =
      this._editingId !== null && this.activeProfile !== null && this._editingId === this.activeProfile.id;

    this._btnTestCat.disabled = !isEditingActive || this._testingHw || this._switching;
    this._btnTestPtt.disabled = !isEditingActive || this._testingHw || this._switching;

    this._testStatusEl.classList.remove("test-ok", "test-warn", "test-err", "test-busy");
    if (!isEditingActive) {
      this._testStatusEl.textContent = "Profil zuerst aktivieren, um Hardware zu testen.";
    } else if (this._testingHw) {
      this._testStatusEl.textContent = this._lastTestMsg || "Hardware-Test läuft…";
      this._testStatusEl.classList.add("test-busy");
    } else if (this._lastTestMsg) {
      this._testStatusEl.textContent = this._lastTestMsg;
      if (this._lastTestKind === "ok") this._testStatusEl.classList.add("test-ok");
      else if (this._lastTestKind === "warn") this._testStatusEl.classList.add("test-warn");
      else if (this._lastTestKind === "err") this._testStatusEl.classList.add("test-err");
    } else {
      this._testStatusEl.textContent = "Bereit für CAT-Verbindungstest und sicheren 200-ms-PTT-Kurztest.";
    }
  }

  async _runCatTest() {
    if (this._testingHw) return;
    this._testingHw = true;
    this._lastTestMsg = "Prüfe CAT-Verbindung…";
    this._lastTestKind = "busy";
    this._updateHardwareTestUi();

    try {
      const res = await this._api("/api/profiles/active/test/cat", { method: "POST" });
      this._lastTestMsg = res.message || (res.ok ? "CAT OK" : "CAT-Test fehlgeschlagen");
      this._lastTestKind = res.ok ? "ok" : res.skipped ? "warn" : "err";
      this._onToast?.(this._lastTestMsg, this._lastTestKind === "ok" ? "ok" : this._lastTestKind, 4000);
    } catch (err) {
      this._lastTestMsg = `CAT-Test Fehler: ${err.message}`;
      this._lastTestKind = "err";
      this._onToast?.(this._lastTestMsg, "err", 4500);
    } finally {
      this._testingHw = false;
      this._updateHardwareTestUi();
    }
  }

  async _runPttTest() {
    if (this._testingHw) return;
    this._testingHw = true;
    this._lastTestMsg = "Sende sicheren 200-ms-PTT-Impuls…";
    this._lastTestKind = "busy";
    this._updateHardwareTestUi();

    try {
      const res = await this._api("/api/profiles/active/test/ptt", {
        method: "POST",
        body: JSON.stringify({ duration_ms: 200 }),
      });
      this._lastTestMsg = res.message || "PTT-Kurztest (200 ms) OK";
      this._lastTestKind = res.skipped ? "warn" : "ok";
      this._onToast?.(this._lastTestMsg, res.skipped ? "warn" : "ok", 4000);
    } catch (err) {
      this._lastTestMsg = `PTT-Test abgelehnt/Fehler: ${err.message}`;
      this._lastTestKind = "err";
      this._onToast?.(this._lastTestMsg, "err", 4500);
    } finally {
      this._testingHw = false;
      this._updateHardwareTestUi();
    }
  }

  _collectPayload() {
    const rigModelRaw = document.getElementById("prof-cat-model").value.trim();
    const rigModel = rigModelRaw ? Number.parseInt(rigModelRaw, 10) : null;
    const catDriver = document.getElementById("prof-cat-driver").value;
    const baudVal =
      catDriver === "icom_civ"
        ? Number.parseInt(document.getElementById("prof-cat-civ-baud").value, 10) || 115200
        : Number.parseInt(document.getElementById("prof-cat-baud").value, 10) || 9600;
    const civAddress = Math.max(
      0x01,
      Math.min(0xef, parseHexOrInt(document.getElementById("prof-cat-civ-addr").value, 0x94))
    );
    return {
      name: document.getElementById("prof-name").value.trim(),
      description: document.getElementById("prof-desc").value.trim(),
      cat: {
        driver: catDriver,
        serial_port: document.getElementById("prof-cat-port").value.trim(),
        baudrate: baudVal,
        rigctld_host: document.getElementById("prof-cat-host").value.trim() || "127.0.0.1",
        rigctld_port: Number.parseInt(document.getElementById("prof-cat-tcp-port").value, 10) || 4532,
        rig_model: Number.isFinite(rigModel) ? rigModel : null,
        civ_address: civAddress,
        scope_enabled: document.getElementById("prof-cat-scope-enabled").checked,
      },
      ptt: {
        driver: document.getElementById("prof-ptt-driver").value,
        gpio_chip: document.getElementById("prof-ptt-chip").value.trim() || "/dev/gpiochip0",
        gpio_ptt_pin: Number.parseInt(document.getElementById("prof-ptt-pin").value, 10) || 17,
        gpio_up_pin: Number.parseInt(document.getElementById("prof-ptt-up-pin").value, 10) || 27,
        gpio_down_pin: Number.parseInt(document.getElementById("prof-ptt-down-pin").value, 10) || 22,
        gpio_pulse_ms: Number.parseInt(document.getElementById("prof-ptt-pulse").value, 10) || 120,
        serial_port: document.getElementById("prof-ptt-port").value.trim(),
        cm108_gpio_pin: Number.parseInt(document.getElementById("prof-ptt-cm108-pin").value, 10) || 3,
        hid_vid: parseHexOrInt(document.getElementById("prof-ptt-vid").value, 0x0d8c),
        hid_pid: parseHexOrInt(document.getElementById("prof-ptt-pid").value, 0x000c),
        invert: document.getElementById("prof-ptt-invert").checked,
      },
      cos: {
        driver: document.getElementById("prof-cos-driver").value,
        gpio_chip: document.getElementById("prof-cos-chip").value.trim() || "/dev/gpiochip0",
        gpio_pin: Number.parseInt(document.getElementById("prof-cos-pin").value, 10) || 23,
        serial_port: document.getElementById("prof-cos-port").value.trim(),
        audio_threshold_dbfs: Number.parseFloat(document.getElementById("prof-cos-thresh").value) || -40.0,
        invert: document.getElementById("prof-cos-invert").checked,
      },
      audio: {
        input_device: document.getElementById("prof-audio-in").value || null,
        output_device: document.getElementById("prof-audio-out").value || null,
        channel_mode: document.getElementById("prof-audio-ch").value || "mono",
        sample_rate: Number.parseInt(document.getElementById("prof-audio-sr").value, 10) || 48000,
        rx_gain_db: Number.parseFloat(document.getElementById("prof-audio-rxgain").value) || 0.0,
        tx_gain_db: Number.parseFloat(document.getElementById("prof-audio-txgain").value) || 0.0,
        default_dsp_profile: document.getElementById("prof-audio-dsp").value || "voice",
      },
      capabilities: {
        vfo_tune: document.getElementById("cap-vfo-tune").checked,
        band_limits: this._formBandLimits.map(([lo, hi]) => [Math.round(lo), Math.round(hi)]),
        modes: [...this._formModes],
        ctcss: document.getElementById("cap-ctcss").checked,
        power_control: document.getElementById("cap-power").checked,
        up_down_gpio: document.getElementById("cap-up-down").checked,
        s_meter: document.getElementById("cap-s-meter").checked,
        offset: document.getElementById("cap-offset").checked,
        bandwidth: document.getElementById("cap-bandwidth").checked,
        volume_control: document.getElementById("cap-volume").checked,
        squelch_control: document.getElementById("cap-squelch").checked,
        dual_vfo: document.getElementById("cap-dual-vfo").checked,
        atu: document.getElementById("cap-atu").checked,
        rx_filter: document.getElementById("cap-rx-filter").checked,
        rf_power_slider: document.getElementById("cap-rf-power").checked,
        preamp_att: document.getElementById("cap-preamp-att").checked,
        nb_nr: document.getElementById("cap-nb-nr").checked,
        split: document.getElementById("cap-split").checked,
        swr_meter: document.getElementById("cap-swr").checked,
        rf_spectrum: document.getElementById("cap-rf-spectrum").checked,
      },
    };
  }

  _bindEvents() {
    document.getElementById("btn-open-profiles")?.addEventListener("click", () => this.openModal());

    this._switcher?.addEventListener("change", () => {
      const targetId = Number(this._switcher.value);
      if (Number.isFinite(targetId) && targetId !== this.activeProfile?.id) {
        this.activateProfile(targetId);
      }
    });

    document.getElementById("btn-profile-new")?.addEventListener("click", () => {
      this._fillForm(
        {
          name: "",
          description: "",
          cat: { driver: "none", serial_port: "", baudrate: 9600, rigctld_host: "127.0.0.1", rigctld_port: 4532 },
          ptt: { driver: "serial_rts", serial_port: "", gpio_ptt_pin: 17, gpio_up_pin: 27, gpio_down_pin: 22, gpio_pulse_ms: 120, cm108_gpio_pin: 3, hid_vid: 0x0d8c, hid_pid: 0x000c },
          cos: { driver: "audio_level", audio_threshold_dbfs: -40 },
          audio: { input_device: null, output_device: null, channel_mode: "mono", sample_rate: 48000, rx_gain_db: 0, tx_gain_db: 0, default_dsp_profile: "voice" },
          capabilities: { vfo_tune: false, ctcss: false, power_control: false, up_down_gpio: false, s_meter: false, offset: false, bandwidth: false, volume_control: false, squelch_control: false, dual_vfo: false },
        },
        { asNew: true }
      );
    });

    document.getElementById("btn-probe-refresh")?.addEventListener("click", () => this.loadProbe());

    this._presetSelect?.addEventListener("change", () => {
      const id = this._presetSelect.value;
      if (!id) return;
      this._applyPreset(id);
      this._presetSelect.value = "";
    });

    this._btnTestCat?.addEventListener("click", () => this._runCatTest());
    this._btnTestPtt?.addEventListener("click", () => this._runPttTest());

    // Serial port quick-select dropdowns copy selected port into text input
    const wirePortSelect = (selId, inputId) => {
      document.getElementById(selId)?.addEventListener("change", (e) => {
        if (e.target.value) {
          document.getElementById(inputId).value = e.target.value;
        }
      });
    };
    wirePortSelect("prof-cat-port-select", "prof-cat-port");
    wirePortSelect("prof-ptt-port-select", "prof-ptt-port");
    wirePortSelect("prof-cos-port-select", "prof-cos-port");

    document.getElementById("prof-cat-driver")?.addEventListener("change", () => {
      this._updateDriverFieldVisibility();
      if (this._editingId === null) {
        this._applyDriverCapabilityDefaults();
      }
    });
    document.getElementById("prof-ptt-driver")?.addEventListener("change", () => {
      this._updateDriverFieldVisibility();
      if (this._editingId === null) {
        this._applyDriverCapabilityDefaults();
      }
    });
    document.getElementById("prof-cos-driver")?.addEventListener("change", () => {
      this._updateDriverFieldVisibility();
    });

    this._listEl?.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const act = btn.dataset.act;
      const prof = this._profiles.find((p) => p.id === id);
      if (!prof) return;

      if (act === "activate") {
        await this.activateProfile(id);
      } else if (act === "edit") {
        this._fillForm(prof, { asNew: false });
      } else if (act === "duplicate") {
        this._fillForm(prof, { asNew: true, duplicate: true });
      } else if (act === "delete") {
        try {
          await this._api(`/api/profiles/${id}`, { method: "DELETE" });
          this._onToast?.(`Profil „${prof.name}“ gelöscht`, "ok");
          await this.load();
          if (this._editingId === id && this.activeProfile) {
            this._fillForm(this.activeProfile, { asNew: false });
          }
        } catch (err) {
          this._onToast?.(err.message, "err", 4500);
        }
      }
    });

    this._form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = this._collectPayload();
      if (!payload.name) {
        this._onToast?.("Bitte einen Profilnamen eingeben.", "warn");
        return;
      }
      try {
        let saved;
        if (this._editingId !== null) {
          saved = await this._api(`/api/profiles/${this._editingId}`, {
            method: "PUT",
            body: JSON.stringify(payload),
          });
          this._onToast?.(`Profil „${saved.name}“ gespeichert`, "ok");
        } else {
          saved = await this._api("/api/profiles", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          this._editingId = saved.id;
          this._onToast?.(`Profil „${saved.name}“ angelegt`, "ok");
        }
        await this.load();
        if (saved) this._fillForm(saved, { asNew: false });
      } catch (err) {
        this._onToast?.(err.message, "err", 4500);
      }
    });
  }
}
