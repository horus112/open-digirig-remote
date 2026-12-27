/**
 * Customizable Dashboard Layout Editor (`layout_editor.js`).
 *
 * Features:
 * - Toggleable Edit Mode (`✏️ Layout` <-> `✅ Fertig`) + `↺ Standard` reset button
 * - Desktop HTML5 Drag-and-Drop (within and across columns) with visual drop indicators
 * - Touch-friendly Up/Down (`▲`/`▼`), Desktop column swap (`⇄`), and Show/Hide (`👁️`)
 * - Separate `localStorage` persistence for Desktop (>= 768px) and Mobile (< 768px):
 *   `odr_layout_desktop_v1` / `odr_layout_mobile_v1`
 * - Zero interference with transceiver capability hiding (`.hidden`):
 *   user visibility uses `.layout-user-hidden` independently.
 * - Automatically appends newly added widgets from future app updates.
 */

const STORAGE_KEY_DESKTOP = "odr_layout_desktop_v1";
const STORAGE_KEY_MOBILE = "odr_layout_mobile_v1";
const MOBILE_MEDIA_QUERY = "(max-width: 767px)";

export class LayoutEditor {
  constructor({
    containerEl,
    leftColEl,
    rightColEl,
    editBtn,
    resetBtn,
    onToast,
  }) {
    this._container = containerEl;
    this._leftCol = leftColEl;
    this._rightCol = rightColEl;
    this._editBtn = editBtn;
    this._resetBtn = resetBtn;
    this._onToast = onToast;

    this._editMode = false;
    this._dragWidgetId = null;
    this._dropTargetId = null;
    this._dropInsertAfter = false;

    this._mql = window.matchMedia(MOBILE_MEDIA_QUERY);
    this._isMobile = this._mql.matches;

    // Discover all widgets in initial DOM order and capture factory defaults
    this._widgets = new Map();
    this._defaultDesktop = { left: [], right: [] };
    this._defaultMobile = [];

    for (const el of this._container.querySelectorAll("[data-widget-id]")) {
      const id = el.dataset.widgetId;
      if (!id) continue;
      this._widgets.set(id, el);
      const col = el.dataset.defaultCol === "right" ? "right" : "left";
      this._defaultDesktop[col].push(id);
      this._defaultMobile.push(id);
      this._injectEditBar(el);
    }

    this._state = this._loadState(this._isMobile);
    this._bindEvents();
    this._applyLayout();
  }

  get isEditMode() {
    return this._editMode;
  }

  _storageKey(isMobile) {
    return isMobile ? STORAGE_KEY_MOBILE : STORAGE_KEY_DESKTOP;
  }

  _buildDefaultState(isMobile) {
    if (isMobile) {
      return {
        order: [...this._defaultMobile],
        hidden: [],
      };
    }
    return {
      left: [...this._defaultDesktop.left],
      right: [...this._defaultDesktop.right],
      hidden: [],
    };
  }

  _loadState(isMobile) {
    const def = this._buildDefaultState(isMobile);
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

    const validIds = new Set(this._widgets.keys());
    const hidden = Array.isArray(parsed.hidden)
      ? parsed.hidden.filter((id) => typeof id === "string" && validIds.has(id))
      : [];

    if (isMobile) {
      const seen = new Set();
      const order = [];
      for (const id of Array.isArray(parsed.order) ? parsed.order : []) {
        if (typeof id === "string" && validIds.has(id) && !seen.has(id)) {
          seen.add(id);
          order.push(id);
        }
      }
      // Append any unknown/new widgets from future updates cleanly
      for (const id of this._defaultMobile) {
        if (!seen.has(id)) {
          seen.add(id);
          order.push(id);
        }
      }
      return { order, hidden };
    }

    const seen = new Set();
    const left = [];
    const right = [];
    for (const id of Array.isArray(parsed.left) ? parsed.left : []) {
      if (typeof id === "string" && validIds.has(id) && !seen.has(id)) {
        seen.add(id);
        left.push(id);
      }
    }
    for (const id of Array.isArray(parsed.right) ? parsed.right : []) {
      if (typeof id === "string" && validIds.has(id) && !seen.has(id)) {
        seen.add(id);
        right.push(id);
      }
    }
    // Append any new widgets to their default column
    for (const id of this._defaultDesktop.left) {
      if (!seen.has(id)) {
        seen.add(id);
        left.push(id);
      }
    }
    for (const id of this._defaultDesktop.right) {
      if (!seen.has(id)) {
        seen.add(id);
        right.push(id);
      }
    }
    return { left, right, hidden };
  }

  _saveState() {
    try {
      localStorage.setItem(this._storageKey(this._isMobile), JSON.stringify(this._state));
    } catch {
      // Ignore storage quota / privacy mode restrictions.
    }
  }

  _injectEditBar(widgetEl) {
    if (widgetEl.querySelector(":scope > .widget-edit-bar")) return;
    const id = widgetEl.dataset.widgetId;
    const label = widgetEl.dataset.widgetLabel || id;

    const bar = document.createElement("div");
    bar.className = "widget-edit-bar";
    bar.innerHTML = `
      <div class="widget-edit-left">
        <span class="widget-drag-handle" title="Ziehen zum Verschieben" aria-hidden="true">⠿</span>
        <span class="widget-edit-title">${label.replace(/</g, "&lt;")}</span>
        <span class="widget-hidden-tag hidden">Ausgeblendet</span>
      </div>
      <div class="widget-edit-actions">
        <button type="button" class="widget-edit-btn" data-layout-act="up" title="Nach oben verschieben" aria-label="Nach oben">▲</button>
        <button type="button" class="widget-edit-btn" data-layout-act="down" title="Nach unten verschieben" aria-label="Nach unten">▼</button>
        <button type="button" class="widget-edit-btn widget-edit-col-btn" data-layout-act="swap-col" title="Spalte wechseln (Links ↔ Rechts)" aria-label="Spalte wechseln">⇄</button>
        <button type="button" class="widget-edit-btn widget-edit-vis-btn" data-layout-act="toggle-vis" title="Kachel ein-/ausblenden" aria-label="Sichtbarkeit umschalten">👁️</button>
      </div>
    `;
    widgetEl.prepend(bar);

    bar.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-layout-act]");
      if (!btn || !this._editMode) return;
      e.preventDefault();
      e.stopPropagation();
      const act = btn.dataset.layoutAct;
      if (act === "up") this._moveWidget(id, -1);
      else if (act === "down") this._moveWidget(id, +1);
      else if (act === "swap-col") this._swapWidgetColumn(id);
      else if (act === "toggle-vis") this._toggleVisibility(id);
    });

    // HTML5 Drag & Drop (only active while in Edit Mode and not floating out-of-flow)
    widgetEl.addEventListener("dragstart", (e) => {
      if (!this._editMode || widgetEl.classList.contains("vfo-floating")) {
        e.preventDefault();
        return;
      }
      this._dragWidgetId = id;
      widgetEl.classList.add("widget-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", id);
      }
    });

    widgetEl.addEventListener("dragend", () => {
      this._dragWidgetId = null;
      this._dropTargetId = null;
      widgetEl.classList.remove("widget-dragging");
      this._clearDropIndicators();
    });

    widgetEl.addEventListener("dragover", (e) => {
      if (!this._editMode || !this._dragWidgetId || this._dragWidgetId === id) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      const rect = widgetEl.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      this._dropTargetId = id;
      this._dropInsertAfter = after;
      this._clearDropIndicators();
      widgetEl.classList.add(after ? "drag-over-after" : "drag-over-before");
    });

    widgetEl.addEventListener("dragleave", (e) => {
      if (!widgetEl.contains(e.relatedTarget)) {
        widgetEl.classList.remove("drag-over-before", "drag-over-after");
      }
    });

    widgetEl.addEventListener("drop", (e) => {
      if (!this._editMode || !this._dragWidgetId) return;
      e.preventDefault();
      e.stopPropagation();
      const sourceId = this._dragWidgetId;
      const targetId = id;
      const rect = widgetEl.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      this._clearDropIndicators();
      if (sourceId !== targetId) {
        this._dropWidgetRelative(sourceId, targetId, after);
      }
    });
  }

  _bindEvents() {
    this._editBtn?.addEventListener("click", () => this.setEditMode(!this._editMode));

    this._resetBtn?.addEventListener("click", () => this.resetCurrentLayout());

    // Allow dropping onto an empty column on Desktop
    for (const [colName, colEl] of [
      ["left", this._leftCol],
      ["right", this._rightCol],
    ]) {
      if (!colEl) continue;
      colEl.addEventListener("dragover", (e) => {
        if (!this._editMode || !this._dragWidgetId) return;
        e.preventDefault();
        if (e.target === colEl) {
          this._clearDropIndicators();
          colEl.classList.add("col-drop-target");
        }
      });
      colEl.addEventListener("dragleave", (e) => {
        if (!colEl.contains(e.relatedTarget)) {
          colEl.classList.remove("col-drop-target");
        }
      });
      colEl.addEventListener("drop", (e) => {
        if (!this._editMode || !this._dragWidgetId) return;
        if (e.target !== colEl) return;
        e.preventDefault();
        this._clearDropIndicators();
        this._dropWidgetIntoColumnEnd(this._dragWidgetId, colName);
      });
    }

    // Automatically switch between Desktop and Mobile layouts across 768px breakpoint
    const onBreakpointChange = (e) => {
      const nextMobile = Boolean(e.matches);
      if (nextMobile === this._isMobile) return;
      this._isMobile = nextMobile;
      this._state = this._loadState(this._isMobile);
      this._applyLayout();
    };
    if (typeof this._mql.addEventListener === "function") {
      this._mql.addEventListener("change", onBreakpointChange);
    } else if (typeof this._mql.addListener === "function") {
      this._mql.addListener(onBreakpointChange);
    }
  }

  setEditMode(enabled) {
    this._editMode = Boolean(enabled);
    this._container?.classList.toggle("layout-edit-mode", this._editMode);

    if (this._editBtn) {
      this._editBtn.textContent = this._editMode ? "✅ Fertig" : "✏️ Layout";
      this._editBtn.classList.toggle("btn-primary", this._editMode);
      this._editBtn.setAttribute("aria-pressed", this._editMode ? "true" : "false");
    }
    this._resetBtn?.classList.toggle("hidden", !this._editMode);

    for (const el of this._widgets.values()) {
      const canDrag = this._editMode && !el.classList.contains("vfo-floating");
      el.setAttribute("draggable", canDrag ? "true" : "false");
    }
    if (!this._editMode) {
      this._clearDropIndicators();
    }
    this._syncEditBarStates();
  }

  resetCurrentLayout() {
    try {
      localStorage.removeItem(this._storageKey(this._isMobile));
    } catch {
      // Ignore storage errors.
    }
    this._state = this._buildDefaultState(this._isMobile);
    this._applyLayout();
    const label = this._isMobile ? "Mobile" : "Desktop";
    this._onToast?.(`${label}-Layout auf Standard zurückgesetzt`, "ok", 2800);
  }

  /** Call after device profile capability changes to keep button enable states accurate. */
  refresh() {
    this._syncEditBarStates();
  }

  _clearDropIndicators() {
    for (const el of this._widgets.values()) {
      el.classList.remove("drag-over-before", "drag-over-after");
    }
    this._leftCol?.classList.remove("col-drop-target");
    this._rightCol?.classList.remove("col-drop-target");
  }

  _isCapabilityHidden(id) {
    const el = this._widgets.get(id);
    return !el || el.classList.contains("hidden") || el.classList.contains("vfo-floating");
  }

  _moveWidget(id, delta) {
    const list = this._findListContaining(id);
    if (!list) return;
    const idx = list.indexOf(id);
    if (idx < 0) return;

    // Step across any capability-hidden widgets so each tap produces a visible move
    let targetIdx = idx + delta;
    while (targetIdx >= 0 && targetIdx < list.length && this._isCapabilityHidden(list[targetIdx])) {
      targetIdx += delta;
    }
    if (targetIdx < 0 || targetIdx >= list.length) return;

    const [item] = list.splice(idx, 1);
    list.splice(targetIdx, 0, item);
    this._saveState();
    this._applyLayout();
  }

  _swapWidgetColumn(id) {
    if (this._isMobile) return;
    const inLeft = this._state.left.indexOf(id);
    if (inLeft >= 0) {
      this._state.left.splice(inLeft, 1);
      this._state.right.push(id);
    } else {
      const inRight = this._state.right.indexOf(id);
      if (inRight >= 0) {
        this._state.right.splice(inRight, 1);
        this._state.left.push(id);
      }
    }
    this._saveState();
    this._applyLayout();
  }

  _dropWidgetRelative(sourceId, targetId, insertAfter) {
    const srcList = this._findListContaining(sourceId);
    const dstList = this._findListContaining(targetId);
    if (!srcList || !dstList) return;

    const srcIdx = srcList.indexOf(sourceId);
    if (srcIdx < 0) return;
    srcList.splice(srcIdx, 1);

    let dstIdx = dstList.indexOf(targetId);
    if (dstIdx < 0) {
      dstList.push(sourceId);
    } else {
      if (insertAfter) dstIdx += 1;
      dstList.splice(dstIdx, 0, sourceId);
    }
    this._saveState();
    this._applyLayout();
  }

  _dropWidgetIntoColumnEnd(sourceId, colName) {
    if (this._isMobile) {
      const idx = this._state.order.indexOf(sourceId);
      if (idx >= 0) {
        this._state.order.splice(idx, 1);
        this._state.order.push(sourceId);
      }
    } else {
      const srcList = this._findListContaining(sourceId);
      const dstList = colName === "right" ? this._state.right : this._state.left;
      if (!srcList || !dstList) return;
      const idx = srcList.indexOf(sourceId);
      if (idx >= 0) srcList.splice(idx, 1);
      dstList.push(sourceId);
    }
    this._saveState();
    this._applyLayout();
  }

  _toggleVisibility(id) {
    const hiddenSet = new Set(this._state.hidden);
    if (hiddenSet.has(id)) {
      hiddenSet.delete(id);
    } else {
      hiddenSet.add(id);
    }
    this._state.hidden = [...hiddenSet];
    this._saveState();
    this._applyLayout();
  }

  _findListContaining(id) {
    if (this._isMobile) {
      return this._state.order.includes(id) ? this._state.order : null;
    }
    if (this._state.left.includes(id)) return this._state.left;
    if (this._state.right.includes(id)) return this._state.right;
    return null;
  }

  _applyLayout() {
    if (!this._leftCol || !this._rightCol) return;
    const hiddenSet = new Set(this._state.hidden);

    if (this._isMobile) {
      // Single unified vertical list on mobile so every widget can move freely
      for (const id of this._state.order) {
        const el = this._widgets.get(id);
        if (el) this._leftCol.appendChild(el);
      }
      this._rightCol.classList.add("layout-col-empty-mobile");
    } else {
      this._rightCol.classList.remove("layout-col-empty-mobile");
      for (const id of this._state.left) {
        const el = this._widgets.get(id);
        if (el) this._leftCol.appendChild(el);
      }
      for (const id of this._state.right) {
        const el = this._widgets.get(id);
        if (el) this._rightCol.appendChild(el);
      }
    }

    for (const [id, el] of this._widgets.entries()) {
      const isUserHidden = hiddenSet.has(id);
      el.classList.toggle("layout-user-hidden", isUserHidden);
      const canDrag = this._editMode && !el.classList.contains("vfo-floating");
      el.setAttribute("draggable", canDrag ? "true" : "false");
    }

    this._syncEditBarStates();
  }

  _syncEditBarStates() {
    const hiddenSet = new Set(this._state.hidden);
    const lists = this._isMobile ? [this._state.order] : [this._state.left, this._state.right];

    for (const el of this._widgets.values()) {
      const canDrag = this._editMode && !el.classList.contains("vfo-floating");
      el.setAttribute("draggable", canDrag ? "true" : "false");
    }

    for (const list of lists) {
      const activeIds = list.filter((id) => !this._isCapabilityHidden(id));
      for (const id of list) {
        const el = this._widgets.get(id);
        if (!el) continue;
        const bar = el.querySelector(":scope > .widget-edit-bar");
        if (!bar) continue;

        const isUserHidden = hiddenSet.has(id);
        const visIdx = activeIds.indexOf(id);

        const upBtn = bar.querySelector('[data-layout-act="up"]');
        const downBtn = bar.querySelector('[data-layout-act="down"]');
        const colBtn = bar.querySelector('[data-layout-act="swap-col"]');
        const visBtn = bar.querySelector('[data-layout-act="toggle-vis"]');
        const hiddenTag = bar.querySelector(".widget-hidden-tag");

        if (upBtn) upBtn.disabled = visIdx <= 0;
        if (downBtn) downBtn.disabled = visIdx < 0 || visIdx >= activeIds.length - 1;
        if (colBtn) colBtn.classList.toggle("hidden", this._isMobile);
        if (visBtn) {
          visBtn.textContent = isUserHidden ? "🙈" : "👁️";
          visBtn.classList.toggle("is-hidden-state", isUserHidden);
          visBtn.title = isUserHidden ? "Kachel wieder einblenden" : "Kachel ausblenden";
        }
        hiddenTag?.classList.toggle("hidden", !isUserHidden);
      }
    }
  }
}
