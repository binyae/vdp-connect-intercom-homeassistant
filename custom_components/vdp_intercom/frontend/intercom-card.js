// Dashboard card: live video, open door, speaker and talk.
//
// - Video starts muted by itself. Sound plays in its own <audio>, started by the Speaker button.
// - Talk uses the browser microphone (needs https). In the iOS app over plain http it uses the app's own
//   microphone stream instead.
// - iOS refuses video.play() for a few seconds after the app is opened from a notification. Until then the
//   live frames are drawn on a canvas.
const WORKER_URL = new URL("draw-worker.js", import.meta.url);

class VdpIntercomCard extends HTMLElement {
  setConfig(config) {
    if (!config.camera || !config.door) throw new Error("camera and door are required");
    this._cfg = config;
    this._speaker = false;
    this._talking = false;
    if (!this.shadowRoot) this._build();
  }
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first && this.isConnected) this._start();
  }
  getCardSize() { return 8; }
  getGridOptions() { return { columns: "full", rows: "auto" }; }

  _build() {
    const r = this.attachShadow({ mode: "open" });
    r.innerHTML = `
<style>
  :host { display: block; max-width: 720px; margin: 0 auto; padding: 8px; box-sizing: border-box; }
  .vidcard { overflow: hidden; border-radius: 12px; }
  .vid { position: relative; background: #000; aspect-ratio: 4 / 3; }
  video { width: 100%; height: 100%; object-fit: contain; display: block; pointer-events: none; }
  .cv { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; pointer-events: none; display: none; background: #000; }
  .msg { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
         color: #fff; font-size: 15px; text-align: center; padding: 12px; pointer-events: none; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .tile { grid-column: span 1; display: flex; align-items: center; gap: 12px; padding: 10px 12px; min-height: 56px;
          box-sizing: border-box; width: 100%; text-align: left; font: inherit; color: var(--primary-text-color);
          background: var(--ha-card-background, var(--card-background-color, #fff));
          border: 1px solid var(--ha-card-border-color, var(--divider-color, #e0e0e0));
          border-radius: 12px; cursor: pointer;
          -webkit-user-select: none; user-select: none; -webkit-touch-callout: none; touch-action: none;
          -webkit-tap-highlight-color: transparent; transition: background-color .15s; }
  .tile.wide { grid-column: span 2; }
  .tile * { pointer-events: none; }
  .ic { flex: none; width: 36px; height: 36px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
        --mdc-icon-size: 24px; color: var(--c); background: color-mix(in srgb, var(--c) 20%, transparent); }
  .txt { min-width: 0; display: flex; flex-direction: column; }
  .name { font-size: 14px; font-weight: 500; line-height: 20px; }
  .st { font-size: 12px; line-height: 16px; color: var(--secondary-text-color); }
  #door { --c: var(--state-button-color, var(--primary-color, #03a9f4)); }
  #spk, #ptt { --c: var(--state-inactive-color, #9e9e9e); }
  #spk.on { --c: var(--primary-color, #03a9f4); }
  #ptt.talk { --c: var(--success-color, #43a047); background: color-mix(in srgb, var(--success-color, #43a047) 12%, var(--card-background-color, #fff)); }
  .note { padding: 8px 4px 0; font-size: 13px; color: var(--secondary-text-color); min-height: 1em; }
</style>
<ha-card class="vidcard">
  <div class="vid"><video playsinline autoplay muted></video><canvas class="cv"></canvas><audio playsinline></audio><div class="msg">Connecting…</div></div>
</ha-card>
<div class="grid">
  <button class="tile wide" id="door"><div class="ic"><ha-icon icon="mdi:door-open"></ha-icon></div>
    <div class="txt"><span class="name">Open door</span><span class="st">Tap to open</span></div></button>
  <button class="tile" id="spk"><div class="ic"><ha-icon icon="mdi:volume-off"></ha-icon></div>
    <div class="txt"><span class="name">Speaker</span><span class="st">Off</span></div></button>
  <button class="tile" id="ptt"><div class="ic"><ha-icon icon="mdi:microphone"></ha-icon></div>
    <div class="txt"><span class="name">Talk</span><span class="st">Tap to talk</span></div></button>
</div>
<div class="note"></div>`;
    this._audio = r.querySelector("audio");
    this._msg = r.querySelector(".msg");
    this._note = r.querySelector(".note");
    this._bSpk = r.querySelector("#spk");
    this._bPtt = r.querySelector("#ptt");
    this._useVideo(r.querySelector("video"));
    r.querySelector(".vid").addEventListener("click", () => { if (this._video.paused && this._video.srcObject) this._play(); });
    r.querySelector("#door").addEventListener("click", () => this._door());
    this._bSpk.addEventListener("click", () => this._toggleSpeaker());
    // Tap = on or off. Holding longer than 0.6 s and letting go also stops.
    this._bPtt.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      if (this._talking) { this._pressStarted = false; this._talk(false); }
      else { this._pressStarted = true; this._pressT = Date.now(); this._talk(true); }
    });
    for (const ev of ["pointerup", "pointercancel"]) this._bPtt.addEventListener(ev, () => {
      if (this._pressStarted && this._talking && Date.now() - this._pressT > 600) this._talk(false);
      this._pressStarted = false;
    });
    this._bPtt.addEventListener("contextmenu", (e) => e.preventDefault());
    this._onAct = () => { if (this._video.paused && this._video.srcObject) this._play(); };
    this._onVis = () => { if (document.hidden) { this._talk(false); this._stop(); } else { this._start(); this._onAct(); } };
  }

  _useVideo(v) {
    this._video = v;
    v.addEventListener("playing", () => { this._msg.textContent = ""; this._playing = true; this._canvasStop(); });
    // Count the frames that reach the screen: a decoder can keep running while the picture is dead.
    this._shown = 0;
    if (v.requestVideoFrameCallback) {
      const tick = () => { this._shown++; v.requestVideoFrameCallback(tick); };
      v.requestVideoFrameCallback(tick);
    }
  }

  connectedCallback() {
    VdpIntercomCard._all.add(this);
    document.addEventListener("visibilitychange", this._onVis);
    for (const ev of ["focus", "pageshow"]) window.addEventListener(ev, this._onAct);
    if (this._hass) this._start();
  }
  disconnectedCallback() {
    VdpIntercomCard._all.delete(this);
    document.removeEventListener("visibilitychange", this._onVis);
    for (const ev of ["focus", "pageshow"]) window.removeEventListener(ev, this._onAct);
    this._talk(false);
    this._stop();
  }

  // ---------------------------------------------------------------- video and sound (Home Assistant camera WebRTC)
  async _start() {
    if (this._pc || document.hidden || !this._hass || !this.isConnected) return;
    const gen = (this._gen = (this._gen || 0) + 1);
    this._playing = false;
    this._msg.textContent = "Connecting…";
    let cfg = {};
    try {
      const c = await this._hass.callWS({ type: "camera/webrtc/get_client_config", entity_id: this._cfg.camera });
      cfg = c.configuration || {};
    } catch (e) { /* use defaults */ }
    if (gen !== this._gen) return;
    const pc = (this._pc = new RTCPeerConnection(cfg));
    pc.addTransceiver("video", { direction: "recvonly" });
    this._audioTx = pc.addTransceiver("audio", { direction: "sendrecv" }); // the microphone is attached only while talking
    const stream = new MediaStream(), astream = new MediaStream();
    this._astream = astream;
    pc.ontrack = (ev) => {
      if (ev.track.kind === "audio") {
        astream.addTrack(ev.track);
        if (this._speaker) this._audioOn();
        return;
      }
      stream.addTrack(ev.track);
      this._canvasStart(ev.track);
      if (this._video.srcObject !== stream) this._video.srcObject = stream; // setting it again aborts play() on iOS
      this._video.muted = true;
      this._play();
    };
    pc.onconnectionstatechange = () => {
      if (["failed", "disconnected"].includes(pc.connectionState) && pc === this._pc) this._restart(2000);
    };
    this._watch(pc);
    const pending = [];
    pc.onicecandidate = (ev) => {
      if (!ev.candidate) return;
      const cand = { candidate: ev.candidate.candidate, sdpMid: ev.candidate.sdpMid, sdpMLineIndex: ev.candidate.sdpMLineIndex };
      if (this._sid) this._sendCand(cand); else pending.push(cand);
    };
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    if (gen !== this._gen) return;
    try {
      const unsub = await this._hass.connection.subscribeMessage((m) => {
        if (pc !== this._pc) return;
        if (m.type === "session") { this._sid = m.session_id; pending.splice(0).forEach((c) => this._sendCand(c)); }
        else if (m.type === "answer") pc.setRemoteDescription({ type: "answer", sdp: m.answer }).catch((e) => this._fail(e));
        else if (m.type === "candidate" && m.candidate) pc.addIceCandidate(m.candidate).catch(() => {});
        else if (m.type === "error") this._fail(m.message || m.code);
      }, { type: "camera/webrtc/offer", entity_id: this._cfg.camera, offer: offer.sdp });
      if (gen !== this._gen) { try { unsub(); } catch (e) {} return; }
      this._unsub = unsub;
    } catch (e) { this._fail(e.message || e); }
  }
  _watch(pc) { // say so when the picture stops, and start over when it stays frozen for 12 s
    clearInterval(this._wd);
    let lastN = -1, lastAt = Date.now(), stalled = false, lastDec = -1, nudgeAt = 0;
    this._wd = setInterval(async () => {
      if (pc !== this._pc) return;
      let dec = -1;
      try { (await pc.getStats()).forEach((r) => { if (r.type === "inbound-rtp" && r.kind === "video") dec = r.framesDecoded || 0; }); }
      catch (e) { dec = -2; }
      if (pc !== this._pc) return;
      if (dec > 0 && this._video.paused) this._play();
      const decMoved = dec > 0 && dec !== lastDec;
      lastDec = dec;
      const n = this._shown > 0 ? this._shown : dec; // frames on screen if the browser can tell, else decoded ones
      const now = Date.now();
      if (n === lastN && decMoved && now - lastAt > 2000 && now - nudgeAt > 2500) {
        nudgeAt = now; // decoder alive, screen dead: re-attach the stream
        const so = this._video.srcObject; this._video.srcObject = null; this._video.srcObject = so;
        this._video.play().catch(() => {});
      }
      if (n !== lastN) {
        lastN = n; lastAt = now;
        if (stalled) { stalled = false; this._msg.textContent = ""; }
      } else if (lastN > 0 && now - lastAt > 4000 && !stalled) {
        stalled = true; this._msg.textContent = "Reconnecting…";
      }
      if (now - lastAt > 12000) {
        this._hass.callWS({ type: "vdp_intercom/viewer_frozen", entity_id: this._cfg.camera }).catch(() => {});
        this._restart(1500);
      }
    }, 1000);
  }
  _play() { // when refused, keep trying
    const v = this._video;
    v.play().catch((e) => {
      if (e && e.name === "AbortError") return;
      v.muted = true;
      if (this._playLoop) return;
      let tries = 0;
      this._playLoop = setInterval(() => {
        const cur = this._video;
        if (!cur.srcObject || !cur.paused) { this._playLoopStop(); return; }
        if (++tries === 8) this._freshVideo();
        this._video.play().then(() => this._playLoopStop()).catch(() => {});
      }, 250);
    });
  }
  _playLoopStop() { clearInterval(this._playLoop); this._playLoop = null; }
  _freshVideo() { // still refused after 2 s: a new <video> with the same stream
    const old = this._video;
    if (this._freshDone) return;
    this._freshDone = true;
    const nv = document.createElement("video");
    nv.setAttribute("playsinline", ""); nv.setAttribute("autoplay", ""); nv.muted = true; nv.defaultMuted = true;
    nv.srcObject = old.srcObject;
    this._useVideo(nv);
    old.replaceWith(nv); old.srcObject = null;
  }

  // ---------------------------------------------------------------- live frames on a canvas until <video> plays
  _newCanvas() {
    const cv = document.createElement("canvas"); cv.className = "cv";
    this.shadowRoot.querySelector(".cv").replaceWith(cv);
    return (this._canvas = cv);
  }
  _canvasStart(track) {
    if (this._cvWorker || this._cvMain || !this._video.paused) return;
    const gen = this._gen, cv = this._newCanvas();
    let w, c;
    try {
      w = new Worker(WORKER_URL);
      this._cvWorker = w;
      w.onmessage = (e) => {
        const bitmap = e.data.bitmap;
        if (w === this._cvWorker) { if (bitmap) this._drawBitmap(bitmap); if (e.data.first) this._canvasShow(); }
        if (bitmap) bitmap.close();
      };
      c = track.clone();
      const oc = cv.transferControlToOffscreen ? cv.transferControlToOffscreen() : null;
      w.postMessage({ cmd: "track", track: c, canvas: oc }, oc ? [c, oc] : [c]);
    } catch (e) { // desktop Chrome cannot send a track to a worker
      if (c) c.stop();
      if (w) w.terminate();
      this._cvWorker = null;
      this._newCanvas();
      this._canvasOnPage(track, gen);
    }
  }
  _drawBitmap(bm) {
    const cv = this._canvas;
    if (cv.width !== bm.width || cv.height !== bm.height) { cv.width = bm.width; cv.height = bm.height; }
    cv.getContext("2d").drawImage(bm, 0, 0);
  }
  _canvasShow() {
    if (this._playing) return;
    this._canvas.style.display = "block"; this._msg.textContent = "";
  }
  async _canvasOnPage(track, gen) {
    if (typeof window.MediaStreamTrackProcessor !== "function") return;
    const c = track.clone(), rd = new window.MediaStreamTrackProcessor({ track: c }).readable.getReader();
    const stop = () => { rd.cancel().catch(() => {}); c.stop(); };
    this._cvMain = stop;
    const cv = this._canvas, ctx = cv.getContext("2d", { alpha: false });
    while (this._cvMain === stop && gen === this._gen) {
      let r; try { r = await rd.read(); } catch (e) { break; }
      if (r.done) break;
      const f = r.value;
      if (cv.width !== f.displayWidth || cv.height !== f.displayHeight) { cv.width = f.displayWidth; cv.height = f.displayHeight; }
      ctx.drawImage(f, 0, 0, cv.width, cv.height);
      f.close();
      if (this._cvMain === stop) this._canvasShow();
    }
    stop(); if (this._cvMain === stop) this._cvMain = null;
  }
  _canvasStop() {
    if (this._cvMain) { const s = this._cvMain; this._cvMain = null; s(); }
    const w = this._cvWorker; this._cvWorker = null;
    if (w) { w.postMessage({ cmd: "stop" }); setTimeout(() => w.terminate(), 300); }
    if (this._canvas) this._canvas.style.display = "none";
  }

  // ---------------------------------------------------------------- connection helpers
  _sendCand(candidate) {
    this._hass.callWS({ type: "camera/webrtc/candidate", entity_id: this._cfg.camera, session_id: this._sid, candidate }).catch(() => {});
  }
  _restart(ms) {
    this._msg.textContent = "Reconnecting…";
    this._stop(); clearTimeout(this._retry); this._retry = setTimeout(() => this._start(), ms);
  }
  _fail(err) {
    console.warn("vdp-intercom-card:", err);
    this._restart(5000);
    this._msg.textContent = "Video unavailable, retrying…";
  }
  _stop() {
    this._gen = (this._gen || 0) + 1;
    clearInterval(this._wd); this._wd = null;
    this._playLoopStop();
    if (this._unsub) { try { this._unsub(); } catch (e) {} this._unsub = null; }
    if (this._pc) { this._pc.close(); this._pc = null; }
    this._sid = null; this._audioTx = null; this._astream = null; this._freshDone = false;
    this._video.srcObject = null;
    this._audio.pause(); this._audio.srcObject = null;
    this._canvasStop();
  }

  // ---------------------------------------------------------------- buttons
  _door() {
    this._hass.callService("button", "press", { entity_id: this._cfg.door })
      .then(() => this._flash("Door open command sent"))
      .catch((e) => this._flash("Open door failed: " + (e.message || e)));
  }
  _audioOn() {
    const a = this._audio;
    if (!this._astream || !this._astream.getTracks().length) return;
    if (a.srcObject !== this._astream) a.srcObject = this._astream;
    a.muted = this._talking;
    a.play().catch(() => {});
  }
  _toggleSpeaker() {
    this._speaker = !this._speaker;
    this._bSpk.classList.toggle("on", this._speaker);
    this._bSpk.querySelector("ha-icon").setAttribute("icon", this._speaker ? "mdi:volume-high" : "mdi:volume-off");
    this._bSpk.querySelector(".st").textContent = this._speaker ? "On" : "Off";
    if (this._speaker) this._audioOn(); else { this._audio.muted = true; this._audio.pause(); }
    if (this._video.paused && this._video.srcObject) this._play();
  }
  _iosApp() {
    const ext = this._hass && this._hass.auth && this._hass.auth.external;
    return ext && ext.config && ext.config.webrtc && ext.config.webrtc.hasCameraMicrophoneStream ? ext : null;
  }
  _setTalkUi(state) { // "off" | "connecting" | "on"
    this._bPtt.classList.toggle("talk", state !== "off");
    this._bPtt.querySelector(".st").textContent = state === "on" ? "Talking… tap to stop" : state === "connecting" ? "Connecting mic…" : "Tap to talk";
  }
  async _talk(on) {
    if (on === this._talking) return;
    clearTimeout(this._talkMax);
    const gen = (this._talkGen = (this._talkGen || 0) + 1);
    if (!on) {
      this._talking = false;
      this._setTalkUi("off");
      if (this._nativeSid) { this._nativeStop(this._nativeSid); this._nativeSid = null; }
      if (this._audioTx) this._audioTx.sender.replaceTrack(null).catch(() => {});
      this._micStop(); // iOS plays through the earpiece while the microphone is held
      setTimeout(() => { if (!this._talking && this._speaker) this._audioOn(); }, 300);
      return;
    }
    const browserMic = window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia;
    const ext = browserMic ? null : this._iosApp();
    if (!browserMic && !ext) {
      this._flash("No microphone here. Open Home Assistant over https, or update the app."); return;
    }
    this._talking = true;
    this._audio.muted = true; // no echo
    this._setTalkUi("connecting");
    this._talkMax = setTimeout(() => this._talk(false), 120000); // never leave the microphone open
    try {
      if (ext) {
        this._hookStopped(ext);
        const res = await ext.sendMessage({ type: "webrtc/stream/start", payload: { stream_type: "microphone", entity_id: this._cfg.camera } });
        const sid = res && res.session_id;
        if (gen !== this._talkGen) { if (sid) this._nativeStop(sid); return; } // let go while connecting
        this._nativeSid = sid;
      } else {
        const mic = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
        if (gen !== this._talkGen) { mic.getTracks().forEach((t) => t.stop()); return; }
        this._mic = mic;
        if (!this._audioTx) throw new Error("video not connected yet");
        await this._audioTx.sender.replaceTrack(mic.getAudioTracks()[0]);
      }
      if (gen === this._talkGen) this._setTalkUi("on");
    } catch (e) {
      if (gen !== this._talkGen) return;
      const why = (e && (e.message || e.code || e.name)) || String(e);
      this._talk(false);
      this._flash(/denied|NotAllowed/i.test(why) ? "Microphone blocked: allow it for Home Assistant in the settings" : "Talk failed: " + why);
    }
  }
  _micStop() { if (this._mic) { this._mic.getTracks().forEach((t) => t.stop()); this._mic = null; } }
  _nativeStop(sid) {
    const ext = this._iosApp();
    if (ext) ext.fireMessage({ type: "webrtc/stream/stop", payload: { session_id: sid } });
  }
  _hookStopped(ext) { // the app can end the microphone stream by itself
    if (ext._vdpIntercomHooked) return;
    ext._vdpIntercomHooked = true;
    const orig = ext.receiveMessage.bind(ext);
    ext.receiveMessage = (msg) => {
      if (msg && msg.type === "command" && msg.command === "webrtc/stream/stopped" && msg.payload) {
        for (const el of VdpIntercomCard._all) {
          if (el._nativeSid && msg.payload.session_id === el._nativeSid) {
            el._nativeSid = null; el._talk(false);
            el._flash("Talk ended by the app" + (msg.payload.error_code ? ": " + msg.payload.error_code : ""));
          }
        }
      }
      return orig(msg);
    };
  }
  _flash(t) {
    this._note.textContent = t;
    clearTimeout(this._noteT); this._noteT = setTimeout(() => { this._note.textContent = ""; }, 6000);
  }
}
VdpIntercomCard._all = new Set();
if (!customElements.get("vdp-intercom-card")) customElements.define("vdp-intercom-card", VdpIntercomCard);
window.customCards = window.customCards || [];
window.customCards.push({ type: "vdp-intercom-card", name: "VDP Connect intercom", description: "Live video, open door, speaker and talk" });
