/**
 * Bidirectional WebRTC audio client (Opus 48 kHz) bound to WS client_id.
 */

export class WebRtcAudioClient {
  constructor({ audioElement, getAuthHeaders, onStateChange, onNotice }) {
    this._audioEl = audioElement;
    this._getAuthHeaders = getAuthHeaders;
    this._onStateChange = onStateChange;
    this._onNotice = onNotice;

    this._pc = null;
    this._localStream = null;
    this._sessionId = null;
    this._connected = false;
    this._muted = false;
  }

  get connected() {
    return this._connected;
  }

  get muted() {
    return this._muted;
  }

  setOutputVolume(percent) {
    const clamped = Math.max(0, Math.min(100, Number(percent) || 0));
    this._audioEl.volume = clamped / 100;
  }

  setMuted(muted) {
    this._muted = Boolean(muted);
    this._audioEl.muted = this._muted;
  }

  async enumerateMicrophones() {
    if (!navigator.mediaDevices?.enumerateDevices) {
      return [];
    }
    const devices = await navigator.mediaDevices.enumerateDevices();
    return devices.filter((d) => d.kind === "audioinput");
  }

  async connect({ clientId, micDeviceId, echoCancellation, noiseSuppression, autoGainControl }) {
    await this.disconnect();

    const pc = new RTCPeerConnection();
    this._pc = pc;

    pc.addEventListener("track", (event) => {
      if (event.track.kind === "audio") {
        const stream = event.streams?.[0] || new MediaStream([event.track]);
        this._audioEl.srcObject = stream;
        this._audioEl.muted = this._muted;
        this._audioEl.play().catch(() => {
          this._onNotice?.("Audio-Wiedergabe vom Browser blockiert — bitte erneut klicken.", "warn");
        });
      }
    });

    pc.addEventListener("connectionstatechange", () => {
      const state = pc.connectionState;
      if (state === "connected") {
        this._connected = true;
        this._onStateChange?.("connected");
      } else if (state === "failed" || state === "closed" || state === "disconnected") {
        this._connected = false;
        this._onStateChange?.("disconnected");
      }
    });

    // Try capturing microphone for TX; fall back to RX-only if browser blocks getUserMedia (e.g. HTTP LAN).
    let hasMic = false;
    if (navigator.mediaDevices?.getUserMedia) {
      try {
        const audioConstraints = {
          echoCancellation: Boolean(echoCancellation),
          noiseSuppression: Boolean(noiseSuppression),
          autoGainControl: Boolean(autoGainControl),
          channelCount: 1,
        };
        if (micDeviceId) {
          audioConstraints.deviceId = { exact: micDeviceId };
        }
        this._localStream = await navigator.mediaDevices.getUserMedia({
          audio: audioConstraints,
          video: false,
        });
        for (const track of this._localStream.getAudioTracks()) {
          pc.addTrack(track, this._localStream);
        }
        hasMic = true;
      } catch (err) {
        this._onNotice?.(
          `Mikrofon nicht verfügbar (${err.name || err.message}) — verbinde im reinen RX-Modus. Für TX-Mikrofon ist HTTPS erforderlich.`,
          "warn"
        );
      }
    } else {
      this._onNotice?.(
        "Browser erlaubt kein Mikrofon auf unsicherer HTTP-Verbindung (nur HTTPS/localhost) — verbinde im RX-Modus.",
        "warn"
      );
    }

    if (!hasMic) {
      pc.addTransceiver("audio", { direction: "recvonly" });
    }

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await this._waitIceGathering(pc, 2000);

    const headers = {
      "Content-Type": "application/json",
      ...this._getAuthHeaders(),
    };
    const resp = await fetch("/api/v1/webrtc/offer", {
      method: "POST",
      headers,
      body: JSON.stringify({
        sdp: pc.localDescription.sdp,
        type: pc.localDescription.type,
        client_id: clientId || null,
      }),
    });

    if (!resp.ok) {
      const detail = await resp.text();
      await this.disconnect();
      throw new Error(`WebRTC Offer fehlgeschlagen (${resp.status}): ${detail}`);
    }

    const answer = await resp.json();
    this._sessionId = answer.session_id;
    await pc.setRemoteDescription(new RTCSessionDescription({ sdp: answer.sdp, type: answer.type }));
    this._connected = true;
    this._onStateChange?.(hasMic ? "connected" : "rx-only");
    return { sessionId: this._sessionId, hasMic };
  }

  async disconnect() {
    const sid = this._sessionId;
    this._sessionId = null;
    this._connected = false;

    if (this._localStream) {
      for (const track of this._localStream.getTracks()) {
        track.stop();
      }
      this._localStream = null;
    }

    if (this._pc) {
      try {
        this._pc.close();
      } catch {
        // Ignore close errors.
      }
      this._pc = null;
    }

    this._audioEl.srcObject = null;

    if (sid) {
      try {
        await fetch("/api/v1/webrtc/hangup", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...this._getAuthHeaders(),
          },
          body: JSON.stringify({ session_id: sid }),
        });
      } catch {
        // Best effort hangup.
      }
    }
    this._onStateChange?.("disconnected");
  }

  _waitIceGathering(pc, timeoutMs) {
    if (pc.iceGatheringState === "complete") {
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, timeoutMs);
      const onChange = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timer);
          pc.removeEventListener("icegatheringstatechange", onChange);
          resolve();
        }
      };
      pc.addEventListener("icegatheringstatechange", onChange);
    });
  }
}
