/**
 * WebSocket control client with auto-reconnect, request/ack correlation,
 * latency ping, and dedicated PTT heartbeat loop.
 */

export class WsControlClient {
  constructor({ getToken, onMessage, onConnectionChange, onAuthError }) {
    this._getToken = getToken;
    this._onMessage = onMessage;
    this._onConnectionChange = onConnectionChange;
    this._onAuthError = onAuthError;

    this._ws = null;
    this._reqCounter = 0;
    this._pending = new Map();
    this._reconnectTimer = null;
    this._reconnectDelayMs = 1000;
    this._pingTimer = null;
    this._manualClose = false;

    this._hbTimer = null;
    this._hbSeq = 0;
    this._hbIntervalMs = 1000;
    this.onHeartbeatSent = null;
    this.clientId = null;
  }

  get connected() {
    return this._ws !== null && this._ws.readyState === WebSocket.OPEN;
  }

  setHeartbeatInterval(ms) {
    if (typeof ms === "number" && ms >= 100) {
      this._hbIntervalMs = ms;
    }
  }

  connect() {
    this._manualClose = false;
    this._clearReconnect();
    this._closeSocketOnly();

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = new URL(`${proto}//${window.location.host}/ws/control`);
    const token = this._getToken?.();
    if (token) {
      url.searchParams.set("token", token);
    }

    const ws = new WebSocket(url.toString());
    this._ws = ws;

    ws.addEventListener("open", () => {
      this._reconnectDelayMs = 1000;
      this._onConnectionChange?.(true);
      this._startPingLoop();
    });

    ws.addEventListener("message", (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }

      if (msg.type === "state.full" && msg.payload?.client_id) {
        this.clientId = msg.payload.client_id;
      }

      if (msg.req_id && this._pending.has(msg.req_id)) {
        const { resolve, reject, timer } = this._pending.get(msg.req_id);
        this._pending.delete(msg.req_id);
        clearTimeout(timer);
        if (msg.type === "cmd.error") {
          const err = new Error(msg.payload?.message || msg.payload?.code || "Command error");
          err.code = msg.payload?.code || "ERROR";
          reject(err);
        } else {
          resolve(msg.payload);
        }
      }

      this._onMessage?.(msg);
    });

    ws.addEventListener("close", (event) => {
      this.stopPttHeartbeat();
      this._stopPingLoop();
      this._rejectAllPending("WebSocket getrennt");
      this._ws = null;
      this.clientId = null;
      this._onConnectionChange?.(false);

      if (event.code === 4401) {
        this._onAuthError?.();
        return;
      }
      if (!this._manualClose) {
        this._scheduleReconnect();
      }
    });

    ws.addEventListener("error", () => {
      // Close event handles cleanup & reconnect.
    });
  }

  disconnect() {
    this._manualClose = true;
    this.stopPttHeartbeat();
    this._stopPingLoop();
    this._clearReconnect();
    this._closeSocketOnly();
  }

  _closeSocketOnly() {
    if (this._ws) {
      try {
        this._ws.close();
      } catch {
        // Ignore close errors.
      }
      this._ws = null;
    }
  }

  _scheduleReconnect() {
    this._clearReconnect();
    const delay = this._reconnectDelayMs;
    this._reconnectDelayMs = Math.min(this._reconnectDelayMs * 1.6, 8000);
    this._reconnectTimer = setTimeout(() => this.connect(), delay);
  }

  _clearReconnect() {
    if (this._reconnectTimer !== null) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _startPingLoop() {
    this._stopPingLoop();
    const doPing = () => {
      if (this.connected) {
        this.sendRaw("ping", { ts: Date.now() });
      }
    };
    doPing();
    this._pingTimer = setInterval(doPing, 5000);
  }

  _stopPingLoop() {
    if (this._pingTimer !== null) {
      clearInterval(this._pingTimer);
      this._pingTimer = null;
    }
  }

  _rejectAllPending(reason) {
    for (const { reject, timer } of this._pending.values()) {
      clearTimeout(timer);
      reject(new Error(reason));
    }
    this._pending.clear();
  }

  sendRaw(type, payload = {}) {
    if (!this.connected) {
      return false;
    }
    this._ws.send(JSON.stringify({ type, payload }));
    return true;
  }

  sendCommand(type, payload = {}, timeoutMs = 6000) {
    if (!this.connected) {
      return Promise.reject(new Error("Keine WebSocket-Verbindung"));
    }
    const reqId = `r-${++this._reqCounter}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(reqId);
        reject(new Error(`Timeout bei ${type}`));
      }, timeoutMs);
      this._pending.set(reqId, { resolve, reject, timer });
      this._ws.send(JSON.stringify({ type, payload, req_id: reqId }));
    });
  }

  startPttHeartbeat() {
    this.stopPttHeartbeat();
    this._hbSeq = 0;
    this._hbTimer = setInterval(() => {
      if (!this.connected) {
        this.stopPttHeartbeat();
        return;
      }
      this._hbSeq += 1;
      this.sendRaw("ptt.heartbeat", { seq: this._hbSeq });
      this.onHeartbeatSent?.(this._hbSeq);
    }, this._hbIntervalMs);
  }

  stopPttHeartbeat() {
    if (this._hbTimer !== null) {
      clearInterval(this._hbTimer);
      this._hbTimer = null;
    }
  }
}
