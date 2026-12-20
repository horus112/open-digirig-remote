/**
 * Repeater & memory channel manager (REST CRUD, search/filter, 1-click tune,
 * JSON & CHIRP-CSV import/export).
 */

function mhzToHz(raw) {
  const normalized = String(raw || "").trim().replace(",", ".");
  const val = Number.parseFloat(normalized);
  if (!Number.isFinite(val) || val < 0) {
    throw new Error(`Ungültige Frequenz: ${raw}`);
  }
  return Math.round((val * 1_000_000) / 10) * 10;
}

function hzToMhz(hz, digits = 4) {
  if (typeof hz !== "number") return "0.0000";
  return (hz / 1_000_000).toFixed(digits);
}

function formatToneBadge(ch) {
  const parts = [];
  if (ch.tx_tone_mode === "ctcss" && ch.tx_ctcss_tenths) {
    parts.push(`TX ${(ch.tx_ctcss_tenths / 10).toFixed(1)}`);
  } else if (ch.tx_tone_mode === "dcs" && ch.tx_dcs_code !== null) {
    parts.push(`TX D${String(ch.tx_dcs_code).padStart(3, "0")}${ch.tx_dcs_invert ? "I" : "N"}`);
  }
  if (ch.rx_tone_mode === "ctcss" && ch.rx_ctcss_tenths) {
    parts.push(`RX ${(ch.rx_ctcss_tenths / 10).toFixed(1)}`);
  } else if (ch.rx_tone_mode === "dcs" && ch.rx_dcs_code !== null) {
    parts.push(`RX D${String(ch.rx_dcs_code).padStart(3, "0")}${ch.rx_dcs_invert ? "I" : "N"}`);
  }
  return parts.join(" / ");
}

export class ChannelManager {
  constructor({ getAuthHeaders, onTuneChannel, onToast, onAuthError }) {
    this._getAuthHeaders = getAuthHeaders;
    this._onTuneChannel = onTuneChannel;
    this._onToast = onToast;
    this._onAuthError = onAuthError;

    this._channels = [];
    this._activeChannelId = null;
    this._filters = { q: "", band: "", group: "", favoritesOnly: false };

    this._listEl = document.getElementById("channel-list");
    this._searchEl = document.getElementById("ch-search");
    this._groupSelectEl = document.getElementById("ch-group-filter");
    this._favFilterBtn = document.getElementById("btn-filter-fav");

    this._modalCh = document.getElementById("modal-channel");
    this._formCh = document.getElementById("form-channel");
    this._modalImport = document.getElementById("modal-import");
    this._formImport = document.getElementById("form-import");

    this._bindEvents();
  }

  populateCtcssOptions(tonesTenths) {
    for (const id of ["ch-tx-ctcss", "ch-rx-ctcss"]) {
      const sel = document.getElementById(id);
      if (!sel) continue;
      sel.innerHTML = "";
      for (const tenths of tonesTenths) {
        const opt = document.createElement("option");
        opt.value = String(tenths);
        opt.textContent = `${(tenths / 10).toFixed(1)} Hz`;
        sel.appendChild(opt);
      }
    }
  }

  setActiveChannelId(channelId) {
    this._activeChannelId = channelId ?? null;
    this._render();
  }

  async _apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      ...options,
      headers: {
        ...(options.headers || {}),
        ...this._getAuthHeaders(),
      },
    });
    if (resp.status === 401) {
      this._onAuthError?.();
      throw new Error("Authentifizierung erforderlich");
    }
    return resp;
  }

  async load() {
    const params = new URLSearchParams();
    if (this._filters.q) params.set("q", this._filters.q);
    if (this._filters.band) params.set("band", this._filters.band);
    if (this._filters.group) params.set("group", this._filters.group);
    if (this._filters.favoritesOnly) params.set("favorites_only", "true");

    const qs = params.toString();
    const resp = await this._apiFetch(`/api/v1/channels${qs ? `?${qs}` : ""}`);
    if (!resp.ok) {
      throw new Error(`Kanäle konnten nicht geladen werden (${resp.status})`);
    }
    this._channels = await resp.json();
    this._refreshGroupFilter();
    this._render();
  }

  _refreshGroupFilter() {
    const current = this._filters.group;
    const groups = new Set(this._channels.map((c) => c.group).filter(Boolean));
    if (current) groups.add(current);

    this._groupSelectEl.innerHTML = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "Alle Gruppen";
    this._groupSelectEl.appendChild(allOpt);

    for (const g of Array.from(groups).sort((a, b) => a.localeCompare(b))) {
      const opt = document.createElement("option");
      opt.value = g;
      opt.textContent = g;
      this._groupSelectEl.appendChild(opt);
    }
    this._groupSelectEl.value = current;
  }

  _render() {
    this._listEl.innerHTML = "";
    if (!this._channels.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Keine passenden Kanäle gefunden.";
      this._listEl.appendChild(empty);
      return;
    }

    for (const ch of this._channels) {
      const row = document.createElement("div");
      row.className = `ch-item${ch.id === this._activeChannelId ? " active" : ""}`;

      // Favorite toggle
      const favBtn = document.createElement("button");
      favBtn.type = "button";
      favBtn.className = `ch-fav-btn${ch.favorite ? " fav" : ""}`;
      favBtn.textContent = ch.favorite ? "★" : "☆";
      favBtn.title = "Favorit umschalten";
      favBtn.addEventListener("click", () => this._toggleFavorite(ch));

      // Info block (XSS-safe textContent)
      const info = document.createElement("div");
      info.className = "ch-info";

      const nameRow = document.createElement("div");
      nameRow.className = "ch-name-row";
      const nameSpan = document.createElement("span");
      nameSpan.className = "ch-name";
      nameSpan.textContent = ch.name;
      nameRow.appendChild(nameSpan);

      if (ch.group) {
        const grp = document.createElement("span");
        grp.className = "ch-group-tag";
        grp.textContent = ch.group;
        nameRow.appendChild(grp);
      }
      info.appendChild(nameRow);

      const meta = document.createElement("div");
      meta.className = "ch-meta mono";
      const freqText = `${hzToMhz(ch.rx_hz, 4)} MHz`;
      const offsetText =
        ch.duplex === "-" && ch.offset_hz > 0
          ? `-${hzToMhz(ch.offset_hz, 3)}`
          : "Simplex";
      const bwText = `${(ch.bandwidth_hz / 1000).toFixed(1)}k`;
      const toneText = formatToneBadge(ch);

      for (const item of [freqText, offsetText, ch.power.toUpperCase(), bwText, toneText]) {
        if (!item) continue;
        const s = document.createElement("span");
        s.textContent = item;
        meta.appendChild(s);
      }
      info.appendChild(meta);

      if (ch.notes) {
        const notes = document.createElement("div");
        notes.className = "ch-notes";
        notes.textContent = ch.notes;
        info.appendChild(notes);
      }

      // Action buttons
      const actions = document.createElement("div");
      actions.className = "ch-row-actions";

      const tuneBtn = document.createElement("button");
      tuneBtn.type = "button";
      tuneBtn.className = "btn btn-primary btn-sm";
      tuneBtn.textContent = "Tunen";
      tuneBtn.addEventListener("click", () => this._onTuneChannel(ch));

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-sm";
      editBtn.textContent = "✎";
      editBtn.title = "Bearbeiten";
      editBtn.addEventListener("click", () => this._openEditModal(ch));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger btn-sm";
      delBtn.textContent = "✕";
      delBtn.title = "Löschen";
      delBtn.addEventListener("click", () => this._deleteChannel(ch));

      actions.append(tuneBtn, editBtn, delBtn);
      row.append(favBtn, info, actions);
      this._listEl.appendChild(row);
    }
  }

  _bindEvents() {
    let searchTimer = null;
    this._searchEl.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        this._filters.q = this._searchEl.value.trim();
        this.load().catch((e) => this._onToast(e.message, "err"));
      }, 200);
    });

    for (const pill of document.querySelectorAll(".pill[data-band]")) {
      pill.addEventListener("click", () => {
        for (const p of document.querySelectorAll(".pill[data-band]")) {
          p.classList.remove("active");
        }
        pill.classList.add("active");
        this._filters.band = pill.dataset.band || "";
        this.load().catch((e) => this._onToast(e.message, "err"));
      });
    }

    this._favFilterBtn.addEventListener("click", () => {
      this._filters.favoritesOnly = !this._filters.favoritesOnly;
      this._favFilterBtn.classList.toggle("active", this._filters.favoritesOnly);
      this.load().catch((e) => this._onToast(e.message, "err"));
    });

    this._groupSelectEl.addEventListener("change", () => {
      this._filters.group = this._groupSelectEl.value;
      this.load().catch((e) => this._onToast(e.message, "err"));
    });

    document.getElementById("btn-ch-add").addEventListener("click", () => this._openCreateModal());
    document.getElementById("btn-ch-import").addEventListener("click", () => {
      document.getElementById("import-text").value = "";
      document.getElementById("import-file").value = "";
      document.getElementById("import-replace").checked = false;
      this._modalImport.showModal();
    });
    document.getElementById("btn-ch-exp-json").addEventListener("click", () => this._export("json"));
    document.getElementById("btn-ch-exp-csv").addEventListener("click", () => this._export("csv"));

    // Sync tone subfields inside modal
    for (const prefix of ["ch-tx", "ch-rx"]) {
      const modeSel = document.getElementById(`${prefix}-mode`);
      modeSel.addEventListener("change", () => this._syncModalToneVisibility(prefix));
    }

    // Duplex / offset helper inside modal
    document.getElementById("ch-duplex").addEventListener("change", (e) => {
      const offEl = document.getElementById("ch-offset-mhz");
      if (e.target.value === "simplex") {
        offEl.value = "0";
      } else if (Number.parseFloat(offEl.value) === 0) {
        offEl.value = "0.600";
      }
    });

    this._formCh.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await this._saveChannelFromModal();
        this._modalCh.close();
      } catch (err) {
        this._onToast(err.message, "err");
      }
    });

    document.getElementById("import-file").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const text = await file.text();
      document.getElementById("import-text").value = text;
      if (file.name.toLowerCase().endsWith(".csv")) {
        document.getElementById("import-format").value = "chirp_csv";
      } else if (file.name.toLowerCase().endsWith(".json")) {
        document.getElementById("import-format").value = "json";
      }
    });

    this._formImport.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await this._runImport();
        this._modalImport.close();
      } catch (err) {
        this._onToast(err.message, "err");
      }
    });
  }

  _syncModalToneVisibility(prefix) {
    const mode = document.getElementById(`${prefix}-mode`).value;
    document.getElementById(`${prefix}-ctcss`).classList.toggle("hidden", mode !== "ctcss");
    document.getElementById(`${prefix}-dcs`).classList.toggle("hidden", mode !== "dcs");
  }

  _openCreateModal() {
    document.getElementById("modal-ch-title").textContent = "Neuer Kanal";
    document.getElementById("ch-id").value = "";
    document.getElementById("ch-name").value = "";
    document.getElementById("ch-group").value = "Relais";
    document.getElementById("ch-rx-mhz").value = "145.500";
    document.getElementById("ch-duplex").value = "simplex";
    document.getElementById("ch-offset-mhz").value = "0";
    document.getElementById("ch-bw").value = "12500";
    document.getElementById("ch-power").value = "medium";
    document.getElementById("ch-tx-mode").value = "off";
    document.getElementById("ch-rx-mode").value = "off";
    document.getElementById("ch-notes").value = "";
    document.getElementById("ch-favorite").checked = false;
    this._syncModalToneVisibility("ch-tx");
    this._syncModalToneVisibility("ch-rx");
    this._modalCh.showModal();
  }

  _openEditModal(ch) {
    document.getElementById("modal-ch-title").textContent = "Kanal bearbeiten";
    document.getElementById("ch-id").value = String(ch.id);
    document.getElementById("ch-name").value = ch.name;
    document.getElementById("ch-group").value = ch.group || "";
    document.getElementById("ch-rx-mhz").value = hzToMhz(ch.rx_hz, 5);
    document.getElementById("ch-duplex").value = ch.duplex;
    document.getElementById("ch-offset-mhz").value = hzToMhz(ch.offset_hz, 3);
    document.getElementById("ch-bw").value = String(ch.bandwidth_hz);
    document.getElementById("ch-power").value = ch.power;
    document.getElementById("ch-tx-mode").value = ch.tx_tone_mode;
    if (ch.tx_ctcss_tenths) document.getElementById("ch-tx-ctcss").value = String(ch.tx_ctcss_tenths);
    document.getElementById("ch-tx-dcs").value = ch.tx_dcs_code !== null ? String(ch.tx_dcs_code).padStart(3, "0") : "";
    document.getElementById("ch-rx-mode").value = ch.rx_tone_mode;
    if (ch.rx_ctcss_tenths) document.getElementById("ch-rx-ctcss").value = String(ch.rx_ctcss_tenths);
    document.getElementById("ch-rx-dcs").value = ch.rx_dcs_code !== null ? String(ch.rx_dcs_code).padStart(3, "0") : "";
    document.getElementById("ch-notes").value = ch.notes || "";
    document.getElementById("ch-favorite").checked = Boolean(ch.favorite);
    this._syncModalToneVisibility("ch-tx");
    this._syncModalToneVisibility("ch-rx");
    this._modalCh.showModal();
  }

  async _saveChannelFromModal() {
    const id = document.getElementById("ch-id").value;
    const rxHz = mhzToHz(document.getElementById("ch-rx-mhz").value);
    const duplex = document.getElementById("ch-duplex").value;
    const offsetHz = duplex === "simplex" ? 0 : mhzToHz(document.getElementById("ch-offset-mhz").value);

    const txMode = document.getElementById("ch-tx-mode").value;
    const rxMode = document.getElementById("ch-rx-mode").value;

    const payload = {
      name: document.getElementById("ch-name").value.trim(),
      group: document.getElementById("ch-group").value.trim() || "Allgemein",
      rx_hz: rxHz,
      offset_hz: offsetHz,
      duplex: offsetHz === 0 ? "simplex" : "-",
      bandwidth_hz: Number(document.getElementById("ch-bw").value),
      power: document.getElementById("ch-power").value,
      tx_tone_mode: txMode,
      tx_ctcss_tenths: txMode === "ctcss" ? Number(document.getElementById("ch-tx-ctcss").value) : null,
      tx_dcs_code: txMode === "dcs" ? Number.parseInt(document.getElementById("ch-tx-dcs").value, 10) : null,
      rx_tone_mode: rxMode,
      rx_ctcss_tenths: rxMode === "ctcss" ? Number(document.getElementById("ch-rx-ctcss").value) : null,
      rx_dcs_code: rxMode === "dcs" ? Number.parseInt(document.getElementById("ch-rx-dcs").value, 10) : null,
      notes: document.getElementById("ch-notes").value.trim(),
      favorite: document.getElementById("ch-favorite").checked,
    };

    const url = id ? `/api/v1/channels/${id}` : "/api/v1/channels";
    const method = id ? "PUT" : "POST";
    const resp = await this._apiFetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail ? JSON.stringify(errBody.detail) : `Fehler (${resp.status})`);
    }
    this._onToast(id ? "Kanal aktualisiert" : "Kanal gespeichert", "ok");
    await this.load();
  }

  async _toggleFavorite(ch) {
    try {
      const resp = await this._apiFetch(`/api/v1/channels/${ch.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ favorite: !ch.favorite }),
      });
      if (!resp.ok) throw new Error(`Fehler (${resp.status})`);
      await this.load();
    } catch (err) {
      this._onToast(err.message, "err");
    }
  }

  async _deleteChannel(ch) {
    if (!window.confirm(`Kanal „${ch.name}“ wirklich löschen?`)) return;
    try {
      const resp = await this._apiFetch(`/api/v1/channels/${ch.id}`, { method: "DELETE" });
      if (!resp.ok) throw new Error(`Löschen fehlgeschlagen (${resp.status})`);
      this._onToast(`Kanal „${ch.name}“ gelöscht`, "ok");
      await this.load();
    } catch (err) {
      this._onToast(err.message, "err");
    }
  }

  async _runImport() {
    const format = document.getElementById("import-format").value;
    const rawText = document.getElementById("import-text").value.trim();
    const replace = document.getElementById("import-replace").checked;
    if (!rawText) throw new Error("Bitte Datei wählen oder Text einfügen.");

    let body;
    if (format === "json") {
      const parsed = JSON.parse(rawText);
      const list = Array.isArray(parsed) ? parsed : parsed.channels;
      if (!Array.isArray(list)) {
        throw new Error("JSON muss ein Array oder { channels: [...] } sein.");
      }
      body = { format: "json", replace, channels: list };
    } else {
      body = { format: "chirp_csv", replace, csv_text: rawText };
    }

    const resp = await this._apiFetch("/api/v1/channels/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail || `Import fehlgeschlagen (${resp.status})`);
    }
    const res = await resp.json();
    const msg = `Importiert: ${res.imported}, Übersprungen: ${res.skipped}`;
    this._onToast(msg, res.skipped > 0 ? "warn" : "ok");
    await this.load();
  }

  async _export(format) {
    try {
      const resp = await this._apiFetch(`/api/v1/channels/export?format=${format}`);
      if (!resp.ok) throw new Error(`Export fehlgeschlagen (${resp.status})`);
      const content =
        format === "csv" ? await resp.text() : JSON.stringify(await resp.json(), null, 2);
      const mime = format === "csv" ? "text/csv;charset=utf-8" : "application/json;charset=utf-8";
      const blob = new Blob([content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = format === "csv" ? "rt95-channels-chirp.csv" : "rt95-channels.json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      this._onToast(err.message, "err");
    }
  }
}
