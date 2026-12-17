"use strict";
// VAN DJ panel: the VAN-DJ.html mockup with real playback (hall: this browser, robot: PC2 speaker bridge).
const $ = id => document.getElementById(id);
const fmt = n => { n = Math.max(0, n || 0); return Math.floor(n / 60).toString().padStart(2, "0") + ":" + Math.floor(n % 60).toString().padStart(2, "0"); };
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const channel = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("van-dj-projector") : null;

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  let data = {};
  try { data = await res.json(); } catch { }
  if (!res.ok) throw new Error(data.error || data.detail || ("HTTP " + res.status));
  return data;
}

// ------------------------------------------------------------------ projector window (?projector)
function projectorView() {
  document.body.innerHTML = '<div class="screen-mode" id="projectorScreen"><div class="screen-content"><small id="screenKicker">VAN</small><h1 id="screenTitle"></h1><p id="screenText"></p></div></div>';
  let slides = [];
  let last = { slide: Number(new URLSearchParams(location.search).get("slide") || 0), black: new URLSearchParams(location.search).get("black") === "1" };
  function update(d) { last = d; const s = slides[d.slide] || slides[0] || { title: "", text: "" }; $("screenTitle").textContent = s.title; $("screenText").textContent = s.text; $("projectorScreen").classList.toggle("black", !!d.black); }
  api("/api/config").then(c => { slides = c.show?.slides || []; $("screenKicker").textContent = "VAN · " + (c.show?.title || "").toUpperCase(); update(last); }).catch(() => update(last));
  if (channel) channel.onmessage = e => update(e.data);
  window.addEventListener("storage", e => { if (e.key === "van-dj-projector" && e.newValue) update(JSON.parse(e.newValue)); });
}

if (new URLSearchParams(location.search).has("projector")) projectorView(); else panel();

function panel() {
  let settings = {}, show = null;
  let cue = 0, slide = 0, done = new Set(), mode = "show", output = "hall";
  let playing = false, elapsed = 0, total = 0, clockRunning = false;
  let mic = false, echo = true, auto = false, sync = true, black = false;
  let padSound = -1, gestureIndex = -1, held = new Set();
  let current = null, token = 0;            // what plays now: {kind,index,route,offset,startedAt,duration,id,simulated}
  let robot = { online: false, detail: "подключение…" }, micLevel = 0, micSilent = true, micError = null;
  let toastTimer, screenWindow, volumeTimer;
  let ai = { status: "off" }, aiLine = { who: "", text: "" }, operatorOn = false, manualBusy = false, manualUntil = 0, busySent = false;

  // ---------------------------------------------------------------- hall audio (Web Audio)
  const AC = window.AudioContext || window.webkitAudioContext;
  const ctx = new AC();
  const gain = ctx.createGain(); gain.gain.value = 0.8;
  const analyser = ctx.createAnalyser(); analyser.fftSize = 512;
  gain.connect(analyser); analyser.connect(ctx.destination);
  const levelData = new Uint8Array(analyser.fftSize);
  const buffers = new Map();
  let hallSrc = null;
  const unlock = () => { if (ctx.state !== "running") ctx.resume(); };
  document.addEventListener("pointerdown", unlock); document.addEventListener("keydown", unlock);

  function loadBuffer(url) {
    if (!buffers.has(url)) buffers.set(url, fetch(url).then(r => { if (!r.ok) throw new Error("файл " + r.status); return r.arrayBuffer(); }).then(b => ctx.decodeAudioData(b)));
    return buffers.get(url);
  }
  function hallStop() { if (hallSrc) { const s = hallSrc; hallSrc = null; s.onended = null; try { s.stop(); } catch { } } }
  function hallLevel() { if (!hallSrc && !streaming()) return 0; analyser.getByteTimeDomainData(levelData); let sum = 0; for (const v of levelData) { const x = (v - 128) / 128; sum += x * x; } const rms = Math.sqrt(sum / levelData.length); return rms < 1e-4 ? 0 : Math.max(0, Math.min(1, (20 * Math.log10(rms) + 50) / 50)); }

  // ---------------------------------------------------------------- audio socket: AI / MANUAL voice to the hall, laptop mic to the server
  const wsUrl = path => (location.protocol === "https:" ? "wss://" : "ws://") + location.host + path;
  let audioWs = null, streamNext = 0;
  const streamSources = new Set();
  const streaming = () => streamSources.size > 0;
  function audioConnect() {
    const ws = new WebSocket(wsUrl("/api/audio")); ws.binaryType = "arraybuffer";
    ws.onopen = () => { audioWs = ws; busySent = false; if (operatorOn) ws.send(JSON.stringify({ type: "operator", on: true })); };
    ws.onmessage = e => {
      if (typeof e.data === "string") { const m = JSON.parse(e.data); if (m.type === "flush") streamFlush(); return; }
      streamPlay(e.data);
    };
    ws.onclose = () => { if (audioWs === ws) audioWs = null; setTimeout(audioConnect, 1500); };
  }
  function streamPlay(buf) {
    const rate = new Uint8Array(buf, 0, 1)[0] === 2 ? 24000 : 16000;
    const pcm = new Int16Array(buf.slice(1));
    if (!pcm.length) return;
    const ab = ctx.createBuffer(1, pcm.length, rate), ch = ab.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
    unlock();
    const src = ctx.createBufferSource(); src.buffer = ab; src.connect(gain);
    const at = Math.max(ctx.currentTime + 0.08, streamNext);
    src.start(at); streamNext = at + ab.duration;
    streamSources.add(src);
    src.onended = () => { streamSources.delete(src); if (!streaming()) updateAudio(); };
    if (streamSources.size === 1) updateAudio();
  }
  function streamFlush() {
    for (const s of streamSources) { s.onended = null; try { s.stop(); } catch { } }
    streamSources.clear(); streamNext = 0; updateAudio();
  }

  // laptop microphone → PCM16 mono 16 kHz in 40 ms packets (AudioWorklet)
  const WORKLET = `class VanCapture extends AudioWorkletProcessor {
    constructor() { super(); this.ratio = sampleRate / 16000; this.t = 0; this.acc = 0; this.cnt = 0; this.buf = new Int16Array(640); this.n = 0; }
    process(inputs) {
      const x = inputs[0] && inputs[0][0]; if (!x) return true;
      for (let i = 0; i < x.length; i++) {
        this.acc += x[i]; this.cnt++; this.t += 1;
        if (this.t >= this.ratio) {
          this.t -= this.ratio; const v = this.acc / this.cnt; this.acc = 0; this.cnt = 0;
          this.buf[this.n++] = Math.max(-32768, Math.min(32767, Math.round(v * 32767)));
          if (this.n === this.buf.length) { this.port.postMessage(this.buf.buffer, [this.buf.buffer]); this.buf = new Int16Array(640); this.n = 0; }
        }
      }
      return true;
    }
  }
  registerProcessor("van-capture", VanCapture);`;
  let capture = null, captureQueue = Promise.resolve(), workletLoaded = null, laptopLevel = 0, captureDevice = "";
  const sourceKind = () => $("source").value.startsWith("laptop") ? "laptop" : "robot";
  const sourceDevice = () => $("source").value.split(":")[1] || "";
  function syncCapture() {
    const want = operatorOn || (mic && sourceKind() === "laptop");
    const device = sourceKind() === "laptop" ? sourceDevice() : "";
    captureQueue = captureQueue.then(async () => {
      if (capture && (!want || captureDevice !== device)) {
        capture.stream.getTracks().forEach(t => t.stop()); capture.node.port.onmessage = null; capture.node.disconnect(); capture.source.disconnect();
        capture = null; laptopLevel = 0;
      }
      if (!want || capture) return;
      if (!navigator.mediaDevices?.getUserMedia) throw new Error("браузер не даёт микрофон (откройте панель по http://127.0.0.1)");
      workletLoaded = workletLoaded || ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([WORKLET], { type: "application/javascript" })));
      await workletLoaded;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { deviceId: device ? { exact: device } : undefined, channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      unlock();
      const source = ctx.createMediaStreamSource(stream), node = new AudioWorkletNode(ctx, "van-capture"), mute = ctx.createGain();
      mute.gain.value = 0; source.connect(node); node.connect(mute); mute.connect(ctx.destination);
      node.port.onmessage = e => {
        if (audioWs && audioWs.readyState === 1) audioWs.send(e.data);
        const x = new Int16Array(e.data); let sum = 0; for (const v of x) sum += v * v;
        const rms = Math.sqrt(sum / x.length) / 32768; laptopLevel = rms < 1e-4 ? 0 : Math.max(0, Math.min(1, (20 * Math.log10(rms) + 50) / 50));
        if (sourceKind() === "laptop") { micLevel = laptopLevel; micSilent = laptopLevel < 0.05; }
      };
      capture = { stream, source, node }; captureDevice = device;
      listDevices();
    }).catch(e => { fail("Микрофон ноутбука")(e); if (operatorOn) setOperator(false); });
  }
  async function listDevices() {
    try {
      const devices = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === "audioinput" && d.deviceId && d.deviceId !== "default" && d.label);
      const sel = $("source"), value = sel.value;
      sel.innerHTML = '<option value="robot">Микрофоны Вана</option><option value="laptop">Микрофон ноутбука (по умолчанию)</option>' + devices.map(d => '<option value="laptop:' + esc(d.deviceId) + '">' + esc(d.label) + "</option>").join("");
      sel.value = [...sel.options].some(o => o.value === value) ? value : "laptop";
    } catch { }
  }

  // ---------------------------------------------------------------- helpers
  function toast(msg) { $("toast").textContent = msg; $("toast").classList.add("show"); clearTimeout(toastTimer); toastTimer = setTimeout(() => $("toast").classList.remove("show"), 2200); }
  function event(msg) { $("lastAction").textContent = msg; }
  function fail(prefix) { return e => { toast(prefix + ": " + e.message); event(prefix + ": " + e.message); }; }
  const item = (kind, i) => kind === "cue" ? show.cues[i] : show.reactions[i];
  const robotOnline = () => robot.online;
  const motionOk = g => settings.motion_enabled && (settings.tested_gestures || []).includes(g.action_id);

  // ---------------------------------------------------------------- playback (cue or reaction, either route)
  async function startItem(kind, index, offset) {
    stopItem(false);
    const it = item(kind, index), my = ++token;
    const route = output;
    current = { kind, index, route, offset, startedAt: performance.now(), duration: it.seconds, id: null, simulated: !it.audio.exists, pending: true };
    try {
      if (it.audio.exists && route === "hall") {
        const buf = await loadBuffer(it.audio.url);
        if (my !== token) return;
        it.seconds = buf.duration; current.duration = buf.duration;
        if (offset >= buf.duration) offset = 0;
        const src = ctx.createBufferSource(); src.buffer = buf; src.connect(gain);
        src.onended = () => { if (hallSrc === src) { hallSrc = null; itemEnded(my); } };
        unlock(); src.start(0, offset); hallSrc = src;
      } else if (it.audio.exists && route === "robot") {
        const r = await api("/api/robot/play", { kind, index, offset });
        if (my !== token) return;
        current.id = r.id; current.duration = offset + r.seconds;
      }
      if (my !== token) return;
      current.offset = offset; current.startedAt = performance.now(); current.pending = false;
      if (!it.audio.exists) toast("Нет файла " + (it.audio.file || "(не указан)") + " — идёт по таймеру");
    } catch (e) {
      if (my !== token) return;
      current = null; playing = false; padSound = -1;
      fail(route === "robot" ? "Робот" : "Звук")(e);
      renderTransport(); renderPads(); updateAudio();
    }
  }
  function stopItem(sendStop = true) {
    token++;
    hallStop();
    if (current && current.route === "robot" && current.id && sendStop) api("/api/robot/stop", {}).catch(fail("Стоп робота"));
    current = null;
  }
  function itemElapsed() { return current && !current.pending ? current.offset + (performance.now() - current.startedAt) / 1000 : (current ? current.offset : 0); }
  function itemEnded(my) {
    if (my !== token || !current) return;
    const c = current; current = null;
    if (c.kind === "cue") { elapsed = item("cue", c.index).seconds; finishCue(); }
    else { padSound = -1; renderPads(); updateAudio(); }
  }
  function checkRobotEnd() {
    if (!current || current.pending) return;
    const t = itemElapsed();
    if (current.simulated) { if (t >= current.duration) itemEnded(token); return; }
    if (current.route !== "robot") return;
    const sp = robot.speech || {};
    const speakingOurs = sp.speaking && sp.speaking.id === current.id;
    const finished = sp.last && sp.last.id === current.id;
    if ((finished && t > 0.5) || (!speakingOurs && t >= current.duration + 0.3) || t >= current.duration + 4) itemEnded(token);
  }

  // ---------------------------------------------------------------- cues
  function renderCues() {
    $("cueList").innerHTML = show.cues.map((c, i) => '<button class="cue ' + (i === cue ? "active" : done.has(i) ? "done" : "") + (c.audio.exists ? "" : " missing") + '" data-cue="' + i + '" title="' + esc(c.audio.exists ? c.audio.file : "нет файла: " + (c.audio.file || "не указан")) + '"><span class="cue-n">' + (done.has(i) && i !== cue ? "✓" : String(i + 1).padStart(2, "0")) + '</span><span class="cue-info"><strong>' + esc(c.title) + '</strong><small>' + esc(c.sub) + '</small></span><span class="cue-time">' + fmt(c.seconds) + '</span></button>').join("");
    document.querySelectorAll("[data-cue]").forEach(b => b.onclick = () => selectCue(+b.dataset.cue));
    $("cueCounter").textContent = (cue + 1) + " / " + show.cues.length + " блоков";
    $("cueText").textContent = show.cues[cue].text;
    $("cueNote").textContent = show.cues[cue].note ? "◇ " + show.cues[cue].note : "";
  }
  function renderTransport() {
    const secs = show.cues[cue].seconds;
    $("cueElapsed").textContent = fmt(elapsed) + " / " + fmt(secs) + (show.cues[cue].audio.exists ? "" : " · без аудио");
    $("cueProgress").style.width = Math.min(100, 100 * elapsed / Math.max(secs, 0.1)) + "%";
    $("play").innerHTML = playing ? "Ⅱ<small>Пауза</small>" : "▶<small>Играть</small>";
  }
  function selectCue(i) {
    if (i < 0 || i >= show.cues.length) return;
    if (playing || (current && current.kind === "cue")) stopItem();
    playing = false; elapsed = 0; cue = i;
    renderCues(); renderTransport();
    if (sync && show.cues[i].slide) setSlide(show.cues[i].slide - 1);
    updateAudio();
  }
  function playCue() {
    if (mode !== "show") setMode("show");
    if (playing) { elapsed = itemElapsed(); playing = false; stopItem(); event("Пауза: " + show.cues[cue].title); }
    else {
      if (padSound >= 0) { stopItem(); padSound = -1; renderPads(); }
      if (elapsed >= show.cues[cue].seconds - 0.05) elapsed = 0;
      playing = true; clockRunning = true;
      startItem("cue", cue, elapsed);
      const c = show.cues[cue];
      if (elapsed === 0 && c.gesture) { const gi = show.gestures.findIndex(g => g.key === c.gesture); if (gi >= 0 && motionOk(show.gestures[gi])) gesture(gi); }
      event((output === "robot" ? "Робот: " : "Зал: ") + c.title);
    }
    renderTransport(); renderPads(); updateAudio();
  }
  function finishCue() {
    playing = false; done.add(cue); elapsed = show.cues[cue].seconds;
    if (auto && cue < show.cues.length - 1) { selectCue(cue + 1); playCue(); }
    else { renderCues(); renderTransport(); updateAudio(); }
  }

  // ---------------------------------------------------------------- slides / projector
  function projectorState() { return { slide, black }; }
  function sendSlide() { try { localStorage.setItem("van-dj-projector", JSON.stringify(projectorState())); } catch { } channel?.postMessage(projectorState()); }
  function setSlide(i) {
    if (!show.slides.length) return;
    slide = Math.max(0, Math.min(show.slides.length - 1, i));
    const s = show.slides[slide];
    $("thumbTitle").textContent = s.title; $("slideName").textContent = s.title;
    $("slideCount").textContent = "СЛАЙД " + String(slide + 1).padStart(2, "0") + " / " + String(show.slides.length).padStart(2, "0");
    sendSlide();
  }

  // ---------------------------------------------------------------- pads
  function renderPads() {
    const gestureActive = robot.robot?.gesture?.running ? robot.robot.gesture.id : null;
    $("gestures").innerHTML = show.gestures.map((g, i) => '<button class="pad gesture ' + ((gestureIndex === i || gestureActive === g.action_id || held.has(g.key)) ? "active " : "") + (motionOk(g) ? "" : "locked") + '" style="--padColor:' + esc(g.color) + ';--padBg:' + esc(g.color) + '22;--padBorder:' + esc(g.color) + '66" data-gesture="' + i + '" title="' + esc(g.label + " · id " + g.action_id + (g.holds ? " · держит позу, повторное нажатие отпускает" : "") + (motionOk(g) ? "" : " · не разрешён в .env")) + '"><span class="key">F' + (i + 1) + '</span><span class="pad-icon">' + esc(g.icon) + '</span><span class="pad-text">' + esc(g.label) + (held.has(g.key) ? " · отпустить" : "") + '</span></button>').join("");
    $("sounds").innerHTML = show.reactions.map((s, i) => '<button class="pad sound ' + (padSound === i ? "active" : "") + (s.audio.exists ? "" : " missing") + '" style="--padColor:' + esc(s.color) + '" data-sound="' + i + '"><span class="key">' + (i + 1) + '</span><span class="pad-text">' + esc(s.label) + '</span></button>').join("");
    document.querySelectorAll("[data-gesture]").forEach(b => b.onclick = () => gesture(+b.dataset.gesture));
    document.querySelectorAll("[data-sound]").forEach(b => b.onclick = () => sound(+b.dataset.sound));
    $("gestureHint").textContent = settings.motion_enabled ? "F1–F4 · только проверенные" : "F1–F4 · выключены в .env";
  }
  async function gesture(i) {
    const g = show.gestures[i]; if (!g) return;
    if (!settings.motion_enabled) { toast("Движения выключены: ROBOT_MOTION_ENABLED=0 в .env"); return; }
    if (!motionOk(g)) { toast("Жест «" + g.label + "» (id " + g.action_id + ") не проверен — нет в ROBOT_TESTED_GESTURES"); return; }
    const release = g.holds && held.has(g.key);
    gestureIndex = i; renderPads();
    try {
      await api("/api/robot/gesture", { key: g.key, release });
      if (g.holds) { if (release) held.delete(g.key); else held.add(g.key); }
      event((release ? "Отпустить: " : "Жест: ") + g.label); toast((release ? "Отпустить: " : "Жест: ") + g.label);
    } catch (e) { fail("Жест")(e); }
    setTimeout(() => { if (gestureIndex === i) { gestureIndex = -1; renderPads(); } }, 1200);
    renderPads();
  }
  function sound(i) {
    const s = show.reactions[i]; if (!s) return;
    if (playing) { elapsed = itemElapsed(); playing = false; }
    padSound = i; startItem("reaction", i, 0);
    renderPads(); renderTransport(); updateAudio();
    event("Реакция: " + s.label + (output === "robot" ? " · робот" : " · зал"));
  }

  // ---------------------------------------------------------------- modes, output, mic
  function setMode(m) {
    if (mode === m) return;
    mode = m; if (m !== "live" && mic) toggleMic(false);
    document.querySelectorAll("[data-mode]").forEach(b => b.classList.toggle("active", b.dataset.mode === m));
    $("manualField").classList.toggle("show", m === "manual");
    updateAudio();
  }
  function setOutput(o, silent) {
    if (o === "robot" && !robotOnline() && !silent) toast("Робот сейчас не на связи: " + (robot.detail || ""));
    if (output !== o && (playing || padSound >= 0)) { if (playing) elapsed = itemElapsed(); playing = false; padSound = -1; stopItem(); }
    output = o;
    if (aiActive()) api("/api/ai/config", { output: o }).catch(fail("ИИ"));
    document.querySelectorAll("[data-out]").forEach(b => b.classList.toggle("active", b.dataset.out === o));
    $("outLabel").textContent = o === "robot" ? "OUT · Динамик Вана" : "OUT · Колонки зала";
    $("volName").textContent = o === "robot" ? "Громкость робота" : "Громкость зала";
    if (o === "robot" && robot.bridge?.volume != null) { $("volume").value = robot.bridge.volume; $("volVal").textContent = robot.bridge.volume + "%"; }
    if (o === "hall") { $("volume").value = Math.round(gain.gain.value * 100); $("volVal").textContent = $("volume").value + "%"; }
    renderTransport(); renderPads(); updateAudio();
  }
  const aiActive = () => !["off", "error"].includes(ai.status);
  let pendingMicRequests = 0;
  function toggleMic(on) {
    const want = on === undefined ? !mic : on;
    if (want && mode !== "live") setMode("live");
    mic = want; micLevel = 0; micSilent = true;
    const robotMic = sourceKind() === "robot";
    pendingMicRequests++;
    const request = settings.ai_ready
      ? api("/api/ai", { on: want, source: sourceKind(), output, echo }).then(r => { ai = r; updateAudio(); })
      : api("/api/robot/mic", { on: want && robotMic });
    request.catch(e => {
      if (want) { mic = false; syncCapture(); }
      fail(settings.ai_ready ? "ИИ" : "Микрофон")(e); updateAudio();
    }).finally(() => { pendingMicRequests--; });
    syncCapture();
    if (want) { micError = null; event("Слушаем зал · " + (robotMic ? "микрофон робота" : "микрофон ноутбука") + (settings.ai_ready ? " · отвечает Gemini" : " · ИИ без ключа")); }
    updateAudio();
  }
  function setOperator(on) {
    if (operatorOn === on) return;
    operatorOn = on;
    if (audioWs && audioWs.readyState === 1) audioWs.send(JSON.stringify({ type: "operator", on }));
    else if (on) toast("Нет звукового канала с панелью — обновите страницу");
    syncCapture();
    $("operator").classList.toggle("on", on);
    $("operatorSub").textContent = on ? "Говорите · идёт в Вана" : "Удерживать · голос в Вана";
    if (on) event("Оператор: голос в динамик Вана");
    updateAudio();
  }
  async function manualSay() {
    const text = $("manualText").value.trim();
    if (!text) { toast("Введите текст реплики"); return; }
    if (!settings.ai_ready) { toast("Озвучке нужен ключ Gemini: python -m van_dj keys"); return; }
    if (manualBusy) return;
    manualBusy = true; $("manualSay").disabled = true; $("manualSay").textContent = "Озвучиваю…";
    try {
      if (output === "hall") streamFlush();
      const r = await api("/api/manual", { text, output });
      manualUntil = performance.now() + r.seconds * 1000;
      event("MANUAL · " + (output === "robot" ? "робот: " : "зал: ") + text.slice(0, 70));
    } catch (e) { fail("Озвучка")(e); }
    finally { manualBusy = false; $("manualSay").disabled = false; $("manualSay").textContent = "Озвучить"; updateAudio(); }
  }
  function mute() { if (mic) toggleMic(false); event("Микрофон отключён"); toast("Микрофон отключён"); }
  function stopAll() {
    const wasRobot = current && current.route === "robot";
    playing = false; padSound = -1; if (current) elapsed = current.kind === "cue" ? itemElapsed() : elapsed;
    stopItem(false); streamFlush(); manualUntil = 0; setOperator(false);
    if (aiActive()) api("/api/ai/cancel", {}).catch(() => { });
    if (robotOnline() || wasRobot) api("/api/robot/stop", {}).catch(fail("Стоп робота"));
    if (mic) toggleMic(false);
    renderPads(); renderTransport(); updateAudio();
    event("Вся озвучка остановлена"); toast("Озвучка и микрофон остановлены");
  }
  function updateAudio() {
    const output_ = playing || padSound >= 0 || streaming() || performance.now() < manualUntil;
    const gate = echo && output_;
    const listening = mic && !gate;
    $("listen").classList.toggle("on", mic);
    $("listenSub").textContent = mic ? (micError ? micError : gate ? "Заблокирован на время речи" : micSilent ? "Открыт · тишина" : "Микрофон открыт") : "Микрофон закрыт";
    $("micDot").classList.toggle("green", listening);
    $("micHead").textContent = listening ? "MIC открыт" : "MIC выключен";
    const speaking = aiActive() && (streaming() || ai.speaking);
    $("gptDot").className = "dot " + (!settings.ai_ready ? "" : ai.status === "error" ? "red" : ai.status === "listening" ? "green" : "demo");
    $("gptHead").textContent = !settings.ai_ready ? (settings.ai_provider === "openai" ? "ИИ: OpenAI не подключён" : "ИИ: нет ключа Gemini")
      : ai.status === "off" ? "Gemini готов" : ai.status === "error" ? "Gemini: ошибка" : ai.status === "listening" ? (speaking ? "Gemini говорит" : "Gemini слушает") : "Gemini: подключение…";
    $("micLabel").textContent = sourceKind() === "laptop" ? "MIC · Микрофон ноутбука" : "MIC · Микрофон робота";
    $("mute").classList.toggle("active", !mic);
    $("micLevel").textContent = listening ? (micSilent ? "ТИШИНА" : Math.round(micLevel * 100) + "%") : gate && mic ? "БЛОК" : "ВЫКЛ";
    $("outLevel").textContent = output_ ? (output === "robot" ? "РОБОТ" : "ЗАЛ") : "ТИШИНА";
    $("inputBars").classList.toggle("active", listening);
    $("outputBars").classList.toggle("active", output_);
    $("audioStatus").textContent = operatorOn ? "Оператор → робот" : output_ ? (output === "robot" ? "Играет · робот" : "Играет · зал") : listening ? "Слушает зал" : "Ожидание";
    const where = output === "robot" ? "динамик робота" : "колонки зала";
    let note, dot = "green";
    if (mode === "live") {
      if (!settings.ai_ready) { note = "LIVE · нет ключа Gemini — работает только прослушивание"; dot = "demo"; }
      else if (ai.status === "error") { note = "Gemini: " + (ai.detail || "ошибка"); dot = "red"; }
      else if (aiActive() && aiLine.text) note = (aiLine.who === "van" ? "Ван: " : aiLine.who === "hall" ? "Зал: " : "") + aiLine.text;
      else if (aiActive()) { note = ai.status === "listening" ? "LIVE · Gemini слушает, ответ в " + where : "LIVE · " + (ai.detail || "подключение к Gemini…"); dot = ai.status === "listening" ? "green" : "demo"; }
      else { note = "LIVE · нажмите «Слушать зал» — ответ пойдёт в " + where; dot = "demo"; }
    } else if (mode === "manual") { note = settings.ai_ready ? "MANUAL · текст озвучит Gemini (" + (settings.ai_voice || "голос") + ") в " + where : "MANUAL · нужен ключ Gemini"; dot = settings.ai_ready ? "green" : "demo"; }
    else note = output === "robot" ? "SHOW · фразы на динамик робота" : "SHOW · фразы в колонки зала";
    if (gate && mic) note = "Микрофон закрыт на время воспроизведения";
    $("liveNote").innerHTML = '<i class="dot ' + dot + '"></i><span>' + esc(note) + "</span>";
  }

  // ---------------------------------------------------------------- robot status
  function renderRobot() {
    const dot = $("robotDot"), mock = settings.robot_mode === "mock";
    dot.className = "dot " + (mock ? "demo" : robot.online ? "green" : "red");
    let text = mock ? "Робот: имитация" : robot.online ? "Робот: на связи" : "Робот: нет связи";
    const r = robot.robot || {};
    if (robot.online && r.battery != null) text += " · " + r.battery + "%";
    if (robot.online && r.fsm != null) text += " · FSM " + r.fsm;
    $("robotHead").textContent = text;
    $("modeLabel").textContent = mock ? "ИМИТАЦИЯ РОБОТА" : "PC2 · " + settings.robot_host;
    $("eventDot").className = "dot " + (mock ? "demo" : robot.online ? "green" : "red");
    const parts = [];
    if (mock) parts.push("Имитация робота: команды не уходят на робота");
    else parts.push(robot.online ? "PC2 на связи" : "PC2: " + (robot.detail || "нет связи"));
    if (robot.online && robot.bridge && !robot.bridge.ok) parts.push("мост динамика: " + (robot.bridge.error || "нет ответа"));
    if (robot.online && r.error) parts.push("жесты: " + r.error);
    if (r.gesture && r.gesture.code && !r.gesture.running) parts.push("жест " + r.gesture.id + ": код " + r.gesture.code);
    $("event").textContent = parts.join(" · ");
    document.querySelector('[data-out="robot"]').classList.toggle("off", !robot.online);
  }

  // ---------------------------------------------------------------- events from the server
  function connect() {
    const ws = new WebSocket(wsUrl("/api/events"));
    const ping = setInterval(() => { if (ws.readyState === 1) ws.send("ping"); }, 10000);
    ws.onmessage = e => {
      const m = JSON.parse(e.data);
      if (m.type === "state") {
        const wasGesture = robot.robot?.gesture?.running;
        robot = m.robot; renderRobot();
        if (m.ai && m.ai.status !== ai.status) { ai = { ...ai, ...m.ai }; updateAudio(); }
        // A restarted server may have lost the microphone session while the tab stayed open.
        if (m.mic && !pendingMicRequests && sourceKind() === "robot") {
          const active = m.mic.on && (!settings.ai_ready || (aiActive() && m.ai?.source === "robot"));
          if (mic !== active) {
            mic = active; micLevel = 0; micSilent = true; micError = m.mic.error;
            if (mic && mode !== "live") setMode("live");
            updateAudio();
          }
        }
        if (wasGesture !== robot.robot?.gesture?.running) renderPads();
        checkRobotEnd();
      } else if (m.type === "ai") {
        const was = ai.status; ai = m;
        if (m.status === "error" && was !== "error") { toast("Gemini: " + (m.detail || "ошибка")); event("Gemini: " + (m.detail || "ошибка")); if (mic) { mic = false; syncCapture(); api("/api/robot/mic", { on: false }).catch(() => { }); } }
        if (m.status === "listening" && was !== "listening") aiLine = { who: "", text: "" };
        updateAudio();
      } else if (m.type === "ai_text") {
        if (aiLine.who === m.who && !aiLine.closed) aiLine.text = (aiLine.text + m.text).slice(-220);
        else aiLine = { who: m.who, text: m.text };
        ai.speaking = m.who === "van";
        updateAudio();
      } else if (m.type === "ai_turn") {
        aiLine.closed = true; ai.speaking = false; updateAudio();
      } else if (m.type === "operator") {
        if (m.error) toast("Оператор: " + m.error);
      } else if (m.type === "mic") {
        if (sourceKind() === "laptop") return;
        micLevel = m.level || 0; micSilent = !!m.silent;
        if (m.off) { micError = m.error || null; if (m.error) toast(m.error); }
        updateAudio();
      }
    };
    ws.onclose = () => {
      clearInterval(ping);
      if (sourceKind() === "robot") { mic = false; micLevel = 0; micSilent = true; }
      ai = { status: "off" };
      robot = { online: false, detail: "панель не отвечает" };
      updateAudio(); renderRobot(); setTimeout(connect, 1500);
    };
  }

  // ---------------------------------------------------------------- ticker
  for (const id of ["inputBars", "outputBars"]) $(id).innerHTML = Array.from({ length: 42 }, () => "<i></i>").join("");
  let last = performance.now(), rendered = 0;
  setInterval(() => {
    const now = performance.now(), dt = Math.min((now - last) / 1000, 1); last = now;
    if (clockRunning) total += dt;
    if (playing && current && current.kind === "cue") { elapsed = Math.min(itemElapsed(), show.cues[cue].seconds); renderTransport(); }
    checkRobotEnd();
    const busy = !!hallSrc;  // a cue or reaction in the hall: the AI must not answer it
    if (busy !== busySent && audioWs && audioWs.readyState === 1) { audioWs.send(JSON.stringify({ type: "busy", on: busy })); busySent = busy; }
    if (manualUntil && performance.now() >= manualUntil) { manualUntil = 0; updateAudio(); }
    $("clock").textContent = fmt(total);
    $("clock").style.color = total >= (show?.timer_sec || 300) ? "var(--red)" : "var(--text)";
    $("timerBtn").textContent = clockRunning ? "Ⅱ" : "▶";
    if (++rendered % 2 === 0) {
      const sens = 0.4 + 1.2 * $("gain").value / 100;
      const levels = { inputBars: Math.min(1, micLevel * sens), outputBars: output === "hall" && (hallSrc || streaming()) ? hallLevel() : 0.55 };
      for (const id of ["inputBars", "outputBars"]) {
        const bars = $(id), active = bars.classList.contains("active"), lvl = levels[id];
        Array.from(bars.children).forEach((b, i) => b.style.height = active ? Math.max(9, (12 + lvl * 85) * (0.55 + 0.45 * Math.sin(i * .74 + now * .012) ** 2) * (0.85 + Math.random() * 0.3)) + "%" : "9%");
      }
    }
  }, 100);

  // ---------------------------------------------------------------- controls
  function toggle(btn, cb) { btn.setAttribute("aria-pressed", btn.getAttribute("aria-pressed") === "true" ? "false" : "true"); cb(btn.getAttribute("aria-pressed") === "true"); }
  function bind() {
    $("prev").onclick = () => selectCue(cue - 1); $("next").onclick = () => selectCue(cue + 1); $("play").onclick = playCue;
    $("stopCue").onclick = () => { playing = false; stopItem(); elapsed = 0; renderTransport(); updateAudio(); };
    $("listen").onclick = () => toggleMic();
    $("operator").onpointerdown = e => { e.preventDefault(); $("operator").setPointerCapture?.(e.pointerId); setOperator(true); };
    for (const ev of ["pointerup", "pointercancel", "lostpointercapture"]) $("operator").addEventListener(ev, () => setOperator(false));
    $("mute").onclick = mute; $("stopAll").onclick = stopAll;
    $("auto").onclick = () => toggle($("auto"), v => auto = v);
    $("echo").onclick = () => toggle($("echo"), v => { echo = v; if (aiActive()) api("/api/ai/config", { echo: v }).catch(fail("ИИ")); updateAudio(); });
    $("syncSlides").onclick = () => toggle($("syncSlides"), v => { sync = v; if (v && show.cues[cue].slide) setSlide(show.cues[cue].slide - 1); });
    $("timerBtn").onclick = () => clockRunning = !clockRunning; $("timerReset").onclick = () => { total = 0; clockRunning = false; };
    $("full").onclick = () => { if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => toast("Полноэкранный режим недоступен")); else document.exitFullscreen?.(); };
    $("slidePrev").onclick = () => setSlide(slide - 1); $("slideNext").onclick = () => setSlide(slide + 1);
    $("blackout").onclick = () => { black = !black; $("blackout").classList.toggle("active", black); $("slideThumb").style.background = black ? "#000" : ""; $("slideThumb").style.color = black ? "transparent" : ""; $("projectorStatus").textContent = black ? "Чёрный экран" : screenWindow && !screenWindow.closed ? "Экран открыт" : "Готов к открытию"; sendSlide(); };
    $("openScreen").onclick = () => { sendSlide(); const u = new URL(location.href); u.search = ""; u.searchParams.set("projector", "1"); u.searchParams.set("slide", slide); u.searchParams.set("black", black ? "1" : "0"); screenWindow = window.open(u.href, "van_projector", "popup,width=1000,height=620"); if (screenWindow) { $("projectorStatus").textContent = "Экран открыт"; screenWindow.focus(); setTimeout(sendSlide, 600); } else toast("Разрешите открытие нового окна"); };
    $("cameraBtn").onclick = () => { const box = $("cameraBox"); if (!box.hidden) { closeCamera(); return; } box.hidden = false; $("cameraNote").textContent = "Камера робота · подключение…"; $("cameraImg").src = "/api/robot/camera.mjpg?t=" + Date.now(); };
    $("cameraImg").onload = () => { $("cameraImg").style.visibility = "visible"; $("cameraNote").textContent = "Камера робота"; };
    $("cameraImg").onerror = () => { $("cameraImg").style.visibility = "hidden"; $("cameraNote").textContent = settings.robot_mode === "mock" ? "Камера недоступна в режиме имитации" : "Камера недоступна: " + (robot.online ? "агент не отдаёт кадры" : "робот не на связи"); };
    $("cameraClose").onclick = closeCamera;
    $("volume").oninput = e => {
      const v = +e.target.value; $("volVal").textContent = v + "%";
      if (output === "hall") gain.gain.value = v / 100;
      else { clearTimeout(volumeTimer); volumeTimer = setTimeout(() => api("/api/robot/volume", { volume: v }).catch(fail("Громкость робота")), 250); }
    };
    $("gain").oninput = e => $("gainVal").textContent = e.target.value + "%";
    $("source").onchange = e => {
      event("Микрофон: " + e.target.selectedOptions[0].text);
      if (mic) { toggleMic(false); toggleMic(true); } else syncCapture();
      updateAudio();
    };
    $("manualSay").onclick = manualSay;
    $("manualText").addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); manualSay(); } });
    document.querySelectorAll("[data-mode]").forEach(b => b.onclick = () => setMode(b.dataset.mode));
    document.querySelectorAll("[data-out]").forEach(b => b.onclick = () => setOutput(b.dataset.out));
    document.addEventListener("keyup", e => { if (e.code === "KeyO") setOperator(false); });
    document.addEventListener("keydown", e => {
      if (e.key === "Escape") { stopAll(); return; }
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName) || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.code === "Space") { e.preventDefault(); playCue(); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); selectCue(cue - 1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); selectCue(cue + 1); }
      else if (e.key.toLowerCase() === "m" || e.key.toLowerCase() === "ь") { e.preventDefault(); if (mic) mute(); else toggleMic(true); }
      else if (e.code === "KeyO") { e.preventDefault(); if (!e.repeat) setOperator(true); }
      else if (/^[1-8]$/.test(e.key)) sound(+e.key - 1);
      else if (/^F[1-4]$/.test(e.key)) { e.preventDefault(); gesture(+e.key[1] - 1); }
      else if (e.key === "ArrowUp" || e.key === "ArrowDown") { e.preventDefault(); const v = $("volume"); v.value = Math.max(0, Math.min(100, +v.value + (e.key === "ArrowUp" ? 5 : -5))); v.dispatchEvent(new Event("input")); }
    });
  }
  function closeCamera() { $("cameraBox").hidden = true; $("cameraImg").removeAttribute("src"); }

  // ---------------------------------------------------------------- start
  api("/api/config").then(c => {
    settings = c.settings;
    if (!c.show) { $("showError").hidden = false; $("showError").textContent = "Сценарий не загружен: " + c.show_error; return; }
    if (c.show_error) { $("showError").hidden = false; $("showError").textContent = c.show_error; }
    show = c.show;
    $("timerLabel").textContent = "ТАЙМЕР ШОУ · " + fmt(show.timer_sec);
    bind(); renderCues(); renderTransport(); renderPads();
    setSlide(show.cues[0].slide ? show.cues[0].slide - 1 : 0);
    setOutput(settings.audio_output, true); renderRobot(); connect(); audioConnect(); listDevices();
    [...show.cues, ...show.reactions].forEach(it => { if (it.audio.exists) loadBuffer(it.audio.url).then(b => { it.seconds = b.duration; renderCues(); renderTransport(); }).catch(() => { }); });
  }).catch(e => { $("showError").hidden = false; $("showError").textContent = "Панель не отвечает: " + e.message; });
}
