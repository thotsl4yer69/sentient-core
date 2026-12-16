// orb.mjs: fairy-light orb avatar for ATHENA (a copy of avatar/orb/orb-avatar.js from the avatar work)
// Plain Canvas 2D, no dependencies, transparent background, capped frame rate.
//   const av = createAvatar({ design: 'sprite', color: 'moonlight' });
//   await av.load(containerEl);   av.setState('listening');
//   av.attachAudio(ttsAudioEl);   // or av.followSpeech(utterance) for browser TTS
//   av.unload();

export const COLORS = {
  moonlight:  { name: 'Moonlight',  core: '#ffffff', glow: '#6fcbff', wing: '#d2f0ff', spark: '#e8f8ff', gain: 1.0,  pulseHz: 0.35, pulse: 0.10 },
  ember:      { name: 'Ember',      core: '#fff6dc', glow: '#ffa53a', wing: '#ffdca2', spark: '#fff1c4', gain: 1.0,  pulseHz: 0.30, pulse: 0.10 },
  orchid:     { name: 'Orchid',     core: '#fff2ff', glow: '#c46bff', wing: '#ffc2f0', spark: '#ffd8f6', gain: 1.0,  pulseHz: 0.35, pulse: 0.10 },
  glade:      { name: 'Glade',      core: '#f2fff7', glow: '#3ef0a0', wing: '#c4ffe0', spark: '#dcffe9', gain: 0.95, pulseHz: 0.30, pulse: 0.10 },
  rose:       { name: 'Rose',       core: '#fff1f3', glow: '#ff6f91', wing: '#ffc4d2', spark: '#ffe0e8', gain: 1.0,  pulseHz: 0.30, pulse: 0.10 },
  alarm:      { name: 'Alarm',      core: '#fff0ec', glow: '#ff3a30', wing: '#ff9a8c', spark: '#ffc6bc', gain: 1.1,  pulseHz: 1.60, pulse: 0.28 },
  nightlight: { name: 'Nightlight', core: '#fff3e4', glow: '#e9b98a', wing: '#f5dcc2', spark: '#fff0de', gain: 0.5,  pulseHz: 0.18, pulse: 0.07 },
};

// Body designs. Wings: shape, length (x orb radius), base angle from straight up,
// flap amplitude, phase offset, opacity. hz = wing beats per second at rest.
export const DESIGNS = {
  sprite: {
    name: 'Sprite', blurb: 'Bright white heart, four quick dragonfly wings that blur', core: 'crisp', aura: 11,
    hz: 11, hzGain: 9, blur: 3, gravity: 18, dust: 1, powder: false, tail: 0, ring: 0, flame: 0,
    wings: [
      { shape: 'slender', len: 2.7, base: 0.82, amp: 0.16, off: 0, alpha: 0.85 },
      { shape: 'slender', len: 1.9, base: 2.25, amp: 0.14, off: 0.6, alpha: 0.7 },
    ],
  },
  moth: {
    name: 'Moth', blurb: 'Soft round wings with eye spots, slow drowsy beats, powder trail', core: 'soft', aura: 8,
    hz: 1.7, hzGain: 4, blur: 1, gravity: 7, dust: 1.4, powder: true, tail: 0, ring: 0, flame: 0,
    wings: [
      { shape: 'broad', len: 2.5, base: 0.75, amp: 0.45, off: 0, alpha: 0.85 },
      { shape: 'broad', len: 1.6, base: 2.05, amp: 0.4, off: 0.35, alpha: 0.7 },
    ],
  },
  seraph: {
    name: 'Seraph', blurb: 'Six long blades fanned out, slow sweeping strokes', core: 'crisp', aura: 10,
    hz: 1.2, hzGain: 3.5, blur: 2, gravity: 14, dust: 0.8, powder: false, tail: 0, ring: 0, flame: 0,
    wings: [
      { shape: 'blade', len: 2.9, base: 0.42, amp: 0.2, off: 0, alpha: 0.85 },
      { shape: 'blade', len: 2.4, base: 0.98, amp: 0.2, off: 0.4, alpha: 0.8 },
      { shape: 'blade', len: 1.8, base: 1.6, amp: 0.18, off: 0.8, alpha: 0.7 },
    ],
  },
  wisp: {
    name: 'Wisp', blurb: 'No wings, a flickering flame with a comet tail and rising embers', core: 'soft', aura: 10,
    hz: 0, hzGain: 0, blur: 1, gravity: -34, dust: 1.2, powder: false, tail: 18, ring: 0, flame: 1, wings: [],
  },
  ring: {
    name: 'Ring', blurb: 'A clean light with two orbiting rings that spin up when it talks', core: 'crisp', aura: 9,
    hz: 0, hzGain: 0, blur: 1, gravity: 0, dust: 0.5, powder: false, tail: 0, ring: 1, flame: 0, wings: [],
  },
};

export const STATES = ['idle', 'listening', 'thinking', 'speaking', 'attention'];

export const meta = {
  id: 'fairy-orb',
  name: 'Fairy orb',
  kind: 'canvas2d',
  designs: Object.keys(DESIGNS),
  colors: Object.keys(COLORS),
  states: STATES,
};

const TARGETS = {
  idle:      { glow: 0.62, bob: 1.0,  wander: 1.0,  wingHz: 1.0, scale: 1.0,  lean: 0.0, think: 0, dust: 5, react: 0.4, spin: 0.6 },
  listening: { glow: 0.92, bob: 0.45, wander: 0.35, wingHz: 1.6, scale: 1.14, lean: 1.0, think: 0, dust: 7, react: 0.4, spin: 1.2 },
  thinking:  { glow: 0.72, bob: 0.6,  wander: 0.5,  wingHz: 1.1, scale: 1.02, lean: 0.0, think: 1, dust: 4, react: 0.4, spin: 2.6 },
  speaking:  { glow: 0.62, bob: 0.7,  wander: 0.55, wingHz: 1.1, scale: 1.03, lean: 0.3, think: 0, dust: 6, react: 1.0, spin: 1.0 },
};

const DEFAULTS = {
  design: 'sprite',
  color: 'moonlight',
  maxFps: 30,          // 0 = display rate
  maxDpr: 1.5,         // pixel-ratio ceiling, keeps fill cost down on the Orin
  size: 1,             // orb size multiplier
  anchor: [0.5, 0.45], // home position as a fraction of the container
  autoSpeak: true,     // switch to 'speaking' while attached audio plays
  interactive: false,  // click/tap the orb to make it dart
  chimes: false,       // soft bell sparkles on dart, listening and speech peaks
  chimeVolume: 0.5,    // 0..1
  maxParticles: 90,
  onState: null,       // (state, previous) => void
};

const TAU = Math.PI * 2;
const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
const lerp = (a, b, k) => a + (b - a) * k;

function rgba(hex, a) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}

function canvas(w, h) {
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  return c;
}

function radialSprite(size, stops) {
  const c = canvas(size, size);
  const x = c.getContext('2d');
  const r = size / 2;
  const g = x.createRadialGradient(r, r, 0, r, r, r);
  for (const [at, col] of stops) g.addColorStop(at, col);
  x.fillStyle = g;
  x.fillRect(0, 0, size, size);
  return c;
}

// Wing outlines in a 96x200 box, root at (48,196), tip towards y=0.
const WING_PATHS = {
  slender(x) {
    x.moveTo(48, 196);
    x.bezierCurveTo(32, 150, 26, 44, 42, 8);
    x.bezierCurveTo(58, -4, 70, 40, 64, 112);
    x.bezierCurveTo(60, 152, 53, 182, 48, 196);
  },
  broad(x) {
    x.moveTo(48, 196);
    x.bezierCurveTo(2, 160, -2, 44, 38, 10);
    x.bezierCurveTo(80, -12, 99, 60, 92, 112);
    x.bezierCurveTo(87, 160, 62, 186, 48, 196);
  },
  blade(x) {
    x.moveTo(46, 196);
    x.bezierCurveTo(36, 140, 30, 60, 42, 2);
    x.bezierCurveTo(54, 50, 58, 140, 50, 196);
  },
};

function wingSprite(shape, v) {
  const c = canvas(96, 200);
  const x = c.getContext('2d');
  const path = () => { x.beginPath(); WING_PATHS[shape](x); x.closePath(); };
  path();
  const g = x.createLinearGradient(48, 196, 48, 0);
  if (shape === 'blade') {
    g.addColorStop(0, rgba(v.wing, 0.75));
    g.addColorStop(0.5, rgba(v.wing, 0.35));
    g.addColorStop(1, rgba(v.wing, 0.9));
  } else {
    g.addColorStop(0, rgba(v.wing, 0.5));
    g.addColorStop(0.55, rgba(v.wing, 0.12));
    g.addColorStop(1, rgba(v.wing, 0.3));
  }
  x.fillStyle = g;
  x.fill();
  const sheen = x.createRadialGradient(44, 70, 0, 44, 70, 50);
  sheen.addColorStop(0, 'rgba(255,255,255,0.3)');
  sheen.addColorStop(1, 'rgba(255,255,255,0)');
  x.fillStyle = sheen;
  x.fill();
  x.strokeStyle = rgba(v.wing, shape === 'broad' ? 0.55 : 0.8);
  x.lineWidth = shape === 'blade' ? 1.2 : 1.5;
  x.stroke();
  x.save();
  path();
  x.clip();
  if (shape === 'broad') {
    const eye = x.createRadialGradient(54, 72, 0, 54, 72, 20);
    eye.addColorStop(0, rgba(v.core, 0.55));
    eye.addColorStop(0.45, rgba(v.glow, 0.15));
    eye.addColorStop(0.7, rgba(v.glow, 0.5));
    eye.addColorStop(1, rgba(v.glow, 0));
    x.fillStyle = eye;
    x.fillRect(30, 48, 48, 48);
    let seed = 7;
    const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
    x.fillStyle = 'rgba(255,255,255,0.18)';
    for (let i = 0; i < 160; i++) x.fillRect(rnd() * 96, rnd() * 200, 1.2, 1.2);
  } else if (shape === 'slender') {
    x.strokeStyle = 'rgba(255,255,255,0.2)';
    x.lineWidth = 0.8;
    for (const [ex, ey] of [[36, 30], [52, 12], [62, 80]]) {
      x.beginPath();
      x.moveTo(48, 194);
      x.quadraticCurveTo(48 + (ex - 48) * 0.3, (194 + ey) / 2, ex, ey);
      x.stroke();
    }
  }
  x.restore();
  return c;
}

function buildSprites(design, v) {
  const shapes = [...new Set(design.wings.map((w) => w.shape))];
  const core = design.core === 'crisp'
    ? [[0, 'rgba(255,255,255,1)'], [0.34, 'rgba(255,255,255,1)'], [0.42, rgba(v.core, 0.95)],
       [0.55, rgba(v.glow, 0.7)], [0.75, rgba(v.glow, 0.2)], [1, rgba(v.glow, 0)]]
    : [[0, 'rgba(255,255,255,1)'], [0.16, rgba(v.core, 1)], [0.36, rgba(v.glow, 0.85)],
       [0.62, rgba(v.glow, 0.25)], [1, rgba(v.glow, 0)]];
  return {
    halo: radialSprite(256, [
      [0, rgba(v.glow, 0.85)], [0.1, rgba(v.glow, 0.6)], [0.28, rgba(v.glow, 0.24)],
      [0.6, rgba(v.glow, 0.07)], [1, rgba(v.glow, 0)],
    ]),
    core: radialSprite(128, core),
    spark: radialSprite(32, [
      [0, 'rgba(255,255,255,1)'], [0.25, rgba(v.spark, 0.9)], [0.6, rgba(v.glow, 0.3)], [1, rgba(v.glow, 0)],
    ]),
    wings: Object.fromEntries(shapes.map((s) => [s, wingSprite(s, v)])),
    ringWide: rgba(v.glow, 0.14),
    ringThin: rgba(v.wing, 0.75),
  };
}

// One AudioContext for every orb instance: a media element can only be wrapped
// once, and that wrapper belongs to the context that made it.
let sharedCtx = null;
const elementSources = new WeakMap();

function audioCtx() {
  if (!sharedCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) throw new Error('Web Audio is not available in this browser');
    sharedCtx = new AC();
  }
  if (sharedCtx.state === 'suspended') sharedCtx.resume().catch(() => {});
  return sharedCtx;
}

// Soft bell sparkles: high pentatonic notes, sine plus a bell partial, fast decay.
const BELL = [1568, 1760, 2093, 2349, 2637, 3136];
function chime(notes, vol, spacing = 0.07) {
  let ac;
  try { ac = audioCtx(); } catch (e) { return; }
  if (ac.state !== 'running') return;
  const t0 = ac.currentTime + 0.01;
  notes.forEach((f, i) => {
    const s = t0 + i * spacing;
    const g = ac.createGain();
    g.gain.setValueAtTime(0.0001, s);
    g.gain.exponentialRampToValueAtTime(Math.max(vol, 0.0002), s + 0.006);
    g.gain.exponentialRampToValueAtTime(0.0001, s + 0.9);
    g.connect(ac.destination);
    for (const [mult, amp] of [[1, 1], [2.76, 0.18]]) {
      const o = ac.createOscillator();
      const og = ac.createGain();
      o.type = 'sine';
      o.frequency.value = f * mult;
      og.gain.value = amp;
      o.connect(og).connect(g);
      o.start(s);
      o.stop(s + 1);
    }
  });
}

export class OrbAvatar {
  static meta = meta;
  static designs = DESIGNS;
  static colors = COLORS;
  static states = STATES;

  constructor(options = {}) {
    this.opts = { ...DEFAULTS, ...options };
    if (!DESIGNS[this.opts.design]) this.opts.design = DEFAULTS.design;
    if (!COLORS[this.opts.color]) this.opts.color = DEFAULTS.color;
    this.design = this.opts.design;
    this.color = this.opts.color;
    this.state = 'idle';
    this.level = 0;   // final 0..1 voice level, read it for meters
    this.fps = 0;
    this.loaded = false;
    this._loop = this._loop.bind(this);
    this._onVisibility = this._onVisibility.bind(this);
    this._onClick = this._onClick.bind(this);
  }

  // ---- lifecycle -----------------------------------------------------------

  async load(container) {
    if (this.loaded) this.unload();
    if (!container) throw new Error('OrbAvatar.load needs a container element');
    this.container = container;
    const c = (this.canvas = canvas(1, 1));
    c.className = 'orb-avatar';
    c.setAttribute('aria-hidden', 'true');
    Object.assign(c.style, {
      position: 'absolute', inset: '0', width: '100%', height: '100%',
      pointerEvents: this.opts.interactive ? 'auto' : 'none', display: 'block',
    });
    if (getComputedStyle(container).position === 'static') container.style.position = 'relative';
    container.appendChild(c);
    this.ctx = c.getContext('2d');
    this._rebuild();

    this._reduced = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    this._p = { ...TARGETS.idle, flash: 0 };
    this._t = 0;
    this._phase = 0;
    this._prevPhase = 0;
    this._spinA = 0;
    this._pos = null;
    this._vel = { x: 0, y: 0 };
    this._tilt = 0;
    this._dart = null;
    this._dustAcc = 0;
    this._parts = Array.from({ length: this.opts.maxParticles }, () => ({ life: 0 }));
    this._trail = [];
    this._env = 0;
    this._ext = 0;
    this._extUntil = 0;
    this._bump = 0;
    this._sim = null;
    this._simGain = 1;
    this._autoPrev = null;
    this._quietFor = 0;
    this._lastChime = 0;
    this._last = 0;
    this._fpsAcc = 0;
    this._fpsN = 0;

    this._ro = new ResizeObserver(() => this._resize());
    this._ro.observe(container);
    this._resize();
    document.addEventListener('visibilitychange', this._onVisibility);
    if (this.opts.interactive) c.addEventListener('pointerdown', this._onClick);
    this.loaded = true;
    this._raf = requestAnimationFrame(this._loop);
    return this;
  }

  unload() {
    if (!this.loaded) return;
    cancelAnimationFrame(this._raf);
    this._ro.disconnect();
    document.removeEventListener('visibilitychange', this._onVisibility);
    this.canvas.removeEventListener('pointerdown', this._onClick);
    this.detachAudio();
    this.canvas.remove();
    if (this._dart) this._dart.done();
    this.canvas = this.ctx = this.sprites = this._parts = this._dart = this._trail = null;
    this.loaded = false;
  }

  // ---- control ---------------------------------------------------------------

  setState(state) {
    if (state === 'attention') { this.dart(); return; }
    if (!TARGETS[state]) throw new Error(`Unknown state "${state}". Use: ${STATES.join(', ')}`);
    this._autoPrev = null;
    this._setState(state);
  }

  _setState(state) {
    if (state === this.state) return;
    const prev = this.state;
    this.state = state;
    if (state === 'listening' && this.opts.chimes) chime([BELL[2], BELL[4]], 0.05 * this.opts.chimeVolume);
    if (typeof this.opts.onState === 'function') this.opts.onState(state, prev);
  }

  setDesign(name) {
    if (!DESIGNS[name]) throw new Error(`Unknown design "${name}". Use: ${Object.keys(DESIGNS).join(', ')}`);
    this.design = name;
    if (this.loaded) { this._rebuild(); this._p.flash = 1; this._trail.length = 0; }
  }

  setColor(name) {
    if (!COLORS[name]) throw new Error(`Unknown colour "${name}". Use: ${Object.keys(COLORS).join(', ')}`);
    this.color = name;
    if (this.loaded) { this._rebuild(); this._p.flash = 1; }
  }

  _rebuild() {
    this.sprites = buildSprites(DESIGNS[this.design], COLORS[this.color]);
  }

  setOptions(o) {
    Object.assign(this.opts, o);
    if (o.chimes) { try { audioCtx(); } catch (e) { /* no audio */ } }
    if ('maxDpr' in o && this.loaded) this._resize();
    if ('interactive' in o && this.loaded) {
      this.canvas.style.pointerEvents = o.interactive ? 'auto' : 'none';
      this.canvas.removeEventListener('pointerdown', this._onClick);
      if (o.interactive) this.canvas.addEventListener('pointerdown', this._onClick);
    }
  }

  // Quick flight out across the screen and back. Resolves when it lands.
  dart() {
    if (!this.loaded) return Promise.resolve();
    if (this._dart) return this._dart.promise;
    if (this.opts.chimes) chime([BELL[0], BELL[2], BELL[3], BELL[5]], 0.05 * this.opts.chimeVolume);
    if (this._reduced) { this._p.flash = 1; return Promise.resolve(); }
    const w = this._w, h = this._h;
    const home = this._home();
    const right = home.x < w / 2;
    const fx = right ? w * (0.82 + Math.random() * 0.08) : w * (0.1 + Math.random() * 0.08);
    let done;
    const promise = new Promise((r) => (done = r));
    this._dart = {
      t0: this._t, dur: 1.7,
      c1: { x: fx, y: home.y - h * (0.18 + Math.random() * 0.12) },
      c2: { x: fx, y: home.y + h * (0.12 + Math.random() * 0.1) },
      promise, done,
    };
    this._p.flash = 0.8;
    return promise;
  }

  // Feed a level from anywhere (e.g. visemes over a socket). 0..1, holds 250 ms.
  setLevel(v) {
    this._ext = clamp(+v || 0, 0, 1);
    this._extUntil = performance.now() + 250;
  }

  // One decaying pulse, e.g. per spoken word.
  pulse(v = 1) {
    this._bump = Math.max(this._bump, clamp(+v || 0, 0, 1));
  }

  // Fake speech rhythm, for previews or TTS you can't tap. gain scales it (0..1).
  simulateSpeech(on = true, seconds = 0, gain = 1) {
    this._sim = on ? { until: seconds > 0 ? this._t + seconds : Infinity, syl: null } : null;
    this._simGain = gain;
  }

  // Follow a browser SpeechSynthesisUtterance: speaking while it talks, a pulse per word.
  // Call before speechSynthesis.speak(u).
  followSpeech(u) {
    let prev = null;
    const end = () => {
      this.simulateSpeech(false);
      if (prev && this.state === 'speaking') this._setState(prev);
      prev = null;
    };
    u.addEventListener('start', () => {
      prev = this.state === 'speaking' ? 'idle' : this.state;
      this._autoPrev = null;
      this._setState('speaking');
      this.simulateSpeech(true, 0, 0.65);
    });
    u.addEventListener('boundary', () => this.pulse(1));
    u.addEventListener('end', end);
    u.addEventListener('error', end);
    return u;
  }

  // ---- audio -------------------------------------------------------------------

  // Tap an <audio>/<video> element. Playback continues through the speakers.
  attachAudio(el) {
    this.detachAudio();
    const ac = audioCtx();
    let src = elementSources.get(el);
    if (!src) {
      src = ac.createMediaElementSource(el);
      src.connect(ac.destination); // once wrapped, the element only plays through the graph
      elementSources.set(el, src);
    }
    this._tap(src, { el });
    return this;
  }

  // Tap a MediaStream (mic or WebRTC). Not routed to the speakers.
  attachStream(stream) {
    this.detachAudio();
    const src = audioCtx().createMediaStreamSource(stream);
    this._tap(src, { own: true });
    return this;
  }

  // Tap an AudioNode you already own (e.g. ATHENA's lip-sync source). Uses that node's context.
  attachNode(node) {
    this.detachAudio();
    this._tap(node, {});
    return this;
  }

  detachAudio() {
    const a = this._audio;
    if (!a) return;
    try { a.node.disconnect(a.analyser); } catch (e) { /* already gone */ }
    if (a.own) { try { a.node.disconnect(); } catch (e) { /* already gone */ } }
    this._audio = null;
    if (this._autoPrev) { this._setState(this._autoPrev); this._autoPrev = null; }
  }

  _tap(node, extra) {
    const analyser = node.context.createAnalyser();
    analyser.fftSize = 512;
    analyser.smoothingTimeConstant = 0;
    node.connect(analyser);
    this._audio = { node, analyser, buf: new Float32Array(analyser.fftSize), ...extra };
  }

  _readAudio() {
    const a = this._audio;
    if (!a) return 0;
    a.analyser.getFloatTimeDomainData(a.buf);
    let sum = 0;
    for (let i = 0; i < a.buf.length; i++) sum += a.buf[i] * a.buf[i];
    const rms = Math.sqrt(sum / a.buf.length);
    return Math.pow(clamp((rms - 0.012) / 0.22, 0, 1), 0.8);
  }

  _simLevel() {
    const s = this._sim;
    if (!s) return 0;
    if (this._t > s.until) { this._sim = null; return 0; }
    if (!s.syl || this._t >= s.syl.end) {
      const gap = Math.random() < 0.14;
      const len = gap ? 0.18 + Math.random() * 0.35 : 0.11 + Math.random() * 0.18;
      s.syl = { start: this._t, end: this._t + len, amp: gap ? 0 : 0.45 + Math.random() * 0.55 };
    }
    const u = (this._t - s.syl.start) / (s.syl.end - s.syl.start);
    return s.syl.amp * Math.pow(Math.sin(Math.PI * clamp(u, 0, 1)), 0.7) * this._simGain;
  }

  // ---- loop ----------------------------------------------------------------------

  _onVisibility() {
    if (!this.loaded) return;
    if (document.hidden) cancelAnimationFrame(this._raf);
    else { this._last = 0; this._raf = requestAnimationFrame(this._loop); }
  }

  _onClick(e) {
    if (!this._pos) return;
    const r = this.canvas.getBoundingClientRect();
    const dx = e.clientX - r.left - this._pos.x, dy = e.clientY - r.top - this._pos.y;
    if (dx * dx + dy * dy < (this._R * 3) ** 2) this.dart();
  }

  _resize() {
    const cw = this.container.clientWidth || 1, ch = this.container.clientHeight || 1;
    const dpr = Math.min(window.devicePixelRatio || 1, this.opts.maxDpr);
    this._w = cw; this._h = ch; this._dpr = dpr;
    this.canvas.width = Math.max(1, Math.round(cw * dpr));
    this.canvas.height = Math.max(1, Math.round(ch * dpr));
    this._R = clamp(Math.min(cw, ch) * 0.055 * this.opts.size, 12, 130);
  }

  _home() {
    const [ax, ay] = this.opts.anchor;
    return { x: this._w * ax, y: this._h * ay + this._h * 0.05 * this._p.lean };
  }

  _loop(now) {
    if (!this.loaded) return;
    this._raf = requestAnimationFrame(this._loop);
    if (!this._last) { this._last = now; return; }
    const elapsed = now - this._last;
    const cap = this.opts.maxFps > 0 ? 1000 / this.opts.maxFps : 0;
    if (elapsed < cap - 2) return;
    this._last = now;
    const dt = Math.min(elapsed / 1000, 0.1);
    this._fpsAcc += elapsed; this._fpsN++;
    if (this._fpsAcc >= 500) { this.fps = Math.round((this._fpsN * 1000) / this._fpsAcc); this._fpsAcc = 0; this._fpsN = 0; }
    this._update(dt);
    this._draw();
  }

  _update(dt) {
    this._t += dt;
    const t = this._t;
    const D = DESIGNS[this.design], v = COLORS[this.color];

    // voice level: analyser, external feed, word pulses and simulation, loudest wins
    const now = performance.now();
    this._bump *= Math.exp(-dt * 7);
    const raw = Math.max(this._readAudio(), now < this._extUntil ? this._ext : 0, this._simLevel(), this._bump);
    const prevLevel = this._env;
    const k = raw > this._env ? 1 - Math.exp(-dt * 30) : 1 - Math.exp(-dt * 7);
    this._env = lerp(this._env, raw, k);
    this.level = this._env;

    // auto-switch to speaking while the attached element plays
    const a = this._audio;
    if (this.opts.autoSpeak && a && a.el) {
      const playing = !a.el.paused && !a.el.ended;
      if (playing && this.level > 0.06 && this.state !== 'speaking') {
        this._autoPrev = this.state;
        this._setState('speaking');
      }
      this._quietFor = playing && this.level > 0.03 ? 0 : this._quietFor + dt;
      if (this._autoPrev && (!playing || this._quietFor > 1.2)) {
        this._setState(this._autoPrev);
        this._autoPrev = null;
      }
    }

    // a quiet twinkle on loud speech peaks
    if (this.opts.chimes && this.state === 'speaking' && this.level > 0.55 && prevLevel <= 0.55 && t - this._lastChime > 0.35) {
      this._lastChime = t;
      chime([BELL[(Math.random() * BELL.length) | 0]], 0.022 * this.opts.chimeVolume);
    }

    // ease state parameters
    const tg = TARGETS[this.state];
    const p = this._p;
    const ke = 1 - Math.exp(-dt * 5);
    for (const key in tg) p[key] = lerp(p[key], tg[key], ke);
    p.flash = Math.max(0, p.flash - dt * 1.6);

    const lv = this.level * p.react;
    const motion = this._reduced ? 0.3 : 1;

    // position: slow drift plus bob, or the dart curve
    const R = this._R;
    const home = this._home();
    const m = Math.min(this._w, this._h);
    const wx = (Math.sin(t * 0.31) * 0.6 + Math.sin(t * 0.83 + 1.3) * 0.4) * m * 0.07 * p.wander * motion;
    const wy = (Math.sin(t * 0.47 + 0.7) * 0.5 + Math.sin(t * 1.13) * 0.5) * m * 0.035 * p.wander * motion;
    const bob = Math.sin(t * 1.7) * R * 0.3 * p.bob * motion;
    let x = home.x + wx, y = home.y + wy + bob;

    if (this._dart) {
      const d = this._dart;
      const u = (t - d.t0) / d.dur;
      if (u >= 1) { d.done(); this._dart = null; }
      else {
        const e = u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2;
        const i = 1 - e;
        x = i * i * i * x + 3 * i * i * e * d.c1.x + 3 * i * e * e * d.c2.x + e * e * e * x;
        y = i * i * i * y + 3 * i * i * e * d.c1.y + 3 * i * e * e * d.c2.y + e * e * e * y;
      }
    }

    if (this._pos) {
      this._vel.x = lerp(this._vel.x, (x - this._pos.x) / dt, 0.5);
      this._vel.y = lerp(this._vel.y, (y - this._pos.y) / dt, 0.5);
    }
    this._pos = { x, y };
    this._tilt = lerp(this._tilt, clamp(this._vel.x * 0.0016, -0.45, 0.45), 1 - Math.exp(-dt * 8));

    if (D.tail) {
      this._trail.push({ x, y });
      if (this._trail.length > D.tail) this._trail.shift();
    }

    // wings beat (design rate x state factor), rings spin
    const hz = D.hz * p.wingHz + lv * D.hzGain + (this._dart ? D.hz * 0.8 + 2 : 0);
    this._prevPhase = this._phase;
    this._phase += dt * hz * TAU;
    this._spinA += dt * (p.spin + lv * 3 + (this._dart ? 3 : 0));

    // glow and size
    const pulse = 1 + v.pulse * Math.sin(t * TAU * v.pulseHz);
    const flick = D.tail ? 1 + (Math.random() - 0.5) * 0.12 : 1;
    this._glow = clamp((p.glow + lv * 0.55 + p.flash * 0.5) * pulse * flick, 0, 1.6);
    this._scale = p.scale + lv * 0.14 + p.flash * 0.08;

    // dust
    const speed = Math.hypot(this._vel.x, this._vel.y);
    const rate = (p.dust + lv * 30 + speed * 0.09) * D.dust * (this._reduced ? 0.4 : 1);
    this._dustAcc += rate * dt;
    while (this._dustAcc >= 1) { this._dustAcc -= 1; this._spawn(R, D); }
    for (const q of this._parts) {
      if (q.life <= 0) continue;
      q.life -= dt;
      q.vy += D.gravity * dt;
      q.vx *= 1 - dt * 1.5;
      q.x += q.vx * dt;
      q.y += q.vy * dt;
    }
  }

  _spawn(R, D) {
    const q = this._parts.find((o) => o.life <= 0);
    if (!q) return;
    const a = Math.random() * TAU, r = Math.random() * R * 0.5;
    q.x = this._pos.x + Math.cos(a) * r;
    q.y = this._pos.y + Math.sin(a) * r;
    q.vx = -this._vel.x * 0.08 + (Math.random() - 0.5) * 30;
    q.vy = -this._vel.y * 0.08 + (Math.random() - 0.5) * 20 + (D.gravity < 0 ? -14 : 8);
    q.max = q.life = 0.6 + Math.random() * 0.9;
    q.size = R * (D.powder ? 0.08 + Math.random() * 0.14 : 0.16 + Math.random() * 0.3);
  }

  _draw() {
    const c = this.ctx, s = this.sprites, R = this._R, dpr = this._dpr;
    if (!this._pos) return;
    const D = DESIGNS[this.design], v = COLORS[this.color];
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, this.canvas.width, this.canvas.height);
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.globalCompositeOperation = 'lighter';
    const { x, y } = this._pos;
    const glow = this._glow, sc = this._scale;

    // dust
    for (const q of this._parts) {
      if (q.life <= 0) continue;
      const u = q.life / q.max;
      const sz = q.size * (0.4 + 0.6 * u);
      c.globalAlpha = Math.pow(u, 1.2) * 0.9;
      c.drawImage(s.spark, q.x - sz, q.y - sz, sz * 2, sz * 2);
    }

    // comet tail (wisp)
    const tr = this._trail;
    if (tr && tr.length > 1) {
      for (let i = 0; i < tr.length - 1; i++) {
        const u = (i + 1) / tr.length;
        const sz = R * sc * (0.5 + 1.6 * u);
        c.globalAlpha = Math.pow(u, 1.6) * 0.45 * clamp(glow, 0, 1);
        c.drawImage(s.halo, tr[i].x - sz, tr[i].y - sz, sz * 2, sz * 2);
      }
    }

    // aura
    const hs = R * D.aura * sc * (0.7 + 0.3 * glow) * Math.sqrt(v.gain);
    c.globalAlpha = clamp(glow * v.gain * 0.9, 0, 1);
    c.drawImage(s.halo, x - hs / 2, y - hs / 2, hs, hs);

    const think = this._p.think;
    if (think > 0.02) this._motes(x, y, R * sc, think, false);
    if (D.ring) this._rings(x, y, R * sc, false);

    // wings, motion-blurred when they beat faster than the frame rate
    if (D.wings.length) {
      c.save();
      c.translate(x, y);
      c.rotate(this._tilt);
      c.scale(sc, sc);
      const wingAlpha = clamp(0.5 + glow * 0.3, 0, 1);
      const d = this._phase - this._prevPhase;
      const n = D.blur;
      for (let i = 0; i < n; i++) {
        const ph = d >= TAU || n === 1 ? this._phase + (i * TAU) / n : this._prevPhase + (d * (i + 1)) / n;
        for (const w of D.wings) {
          const pw = ph - w.off;
          const open = 0.3 + 0.7 * (0.5 + 0.5 * Math.cos(pw));
          const ang = w.base + Math.sin(pw) * w.amp * (w.base > 1.5 ? -1 : 1);
          const al = (w.alpha * wingAlpha * (n > 1 ? 1.7 : 1)) / n;
          this._wing(s.wings[w.shape], 1, ang, R * w.len, open, al);
          this._wing(s.wings[w.shape], -1, ang, R * w.len, open, al);
        }
      }
      c.restore();
    }

    // flame tongue (wisp): soft blobs stacked upward, swaying and leaning against motion
    if (D.flame) {
      const t = this._t, lv = this.level;
      for (let i = 4; i >= 0; i--) {
        const fy = y - R * sc * (0.35 + i * (0.42 + lv * 0.12));
        const fx = x + Math.sin(t * 6.3 + i * 1.3) * R * 0.14 * i - this._vel.x * 0.004 * i * R / 20;
        const fs = R * sc * (2.1 - i * 0.34) * (0.92 + Math.random() * 0.16);
        c.globalAlpha = clamp((0.6 - i * 0.1) * glow, 0, 1);
        c.drawImage(s.core, fx - fs / 2, fy - fs / 2, fs, fs);
      }
    }

    // core
    const flicker = 1 + (Math.random() - 0.5) * 0.04;
    const cs = R * (D.core === 'crisp' ? 2.6 : 2.3) * sc * (0.88 + 0.14 * Math.min(glow, 1.2)) * flicker;
    c.globalAlpha = clamp(0.75 + glow * 0.3, 0, 1);
    c.drawImage(s.core, x - cs / 2, y - cs / 2, cs, cs);
    const ws = R * 0.6 * sc * (0.85 + 0.25 * glow);
    c.globalAlpha = clamp(0.4 + glow * 0.4, 0, 1);
    c.drawImage(s.spark, x - ws / 2, y - ws / 2, ws, ws);

    if (D.ring) this._rings(x, y, R * sc, true);
    if (think > 0.02) this._motes(x, y, R * sc, think, true);

    c.globalAlpha = 1;
    c.globalCompositeOperation = 'source-over';
  }

  // side: 1 right, -1 left. angle measured from straight up.
  _wing(img, side, angle, len, open, alpha) {
    const c = this.ctx, k = len / 200;
    c.save();
    c.rotate(angle * side);
    c.scale(side * open * k, k);
    c.globalAlpha = alpha;
    c.drawImage(img, -48, -196);
    c.restore();
  }

  // Two tilted rings; the far half is drawn before the core, the near half after.
  _rings(x, y, R, front) {
    const c = this.ctx, s = this.sprites, t = this._t, lv = this.level;
    const rings = [
      { r: R * (2.3 + lv * 0.5), tilt: 0.35, squash: 0.3 + 0.06 * Math.sin(t * 0.5), dir: 1, beads: 3 },
      { r: R * (1.75 + lv * 0.35), tilt: -0.55, squash: 0.24, dir: -1.4, beads: 2 },
    ];
    const glow = clamp(this._glow, 0, 1.2);
    for (const g of rings) {
      c.save();
      c.translate(x, y);
      c.rotate(g.tilt);
      const start = front ? 0 : Math.PI, end = front ? Math.PI : TAU;
      for (const [w, col, al] of [[R * 0.35, s.ringWide, 1], [1.4, s.ringThin, front ? 0.9 : 0.45]]) {
        c.beginPath();
        c.ellipse(0, 0, g.r, g.r * g.squash, 0, start, end);
        c.lineWidth = w;
        c.strokeStyle = col;
        c.globalAlpha = clamp(al * glow, 0, 1);
        c.stroke();
      }
      for (let i = 0; i < g.beads; i++) {
        const a = this._spinA * g.dir + (i * TAU) / g.beads;
        if ((Math.sin(a) >= 0) !== front) continue;
        const bx = Math.cos(a) * g.r, by = Math.sin(a) * g.r * g.squash;
        const bs = R * (0.42 + 0.12 * Math.sin(a));
        c.globalAlpha = clamp((front ? 0.95 : 0.5) * glow, 0, 1);
        c.drawImage(s.spark, bx - bs, by - bs, bs * 2, bs * 2);
      }
      c.restore();
    }
  }

  _motes(x, y, R, amt, front) {
    const c = this.ctx, s = this.sprites, t = this._t, n = 5;
    for (let i = 0; i < n; i++) {
      const a = t * 1.9 + (i * TAU) / n;
      const depth = Math.sin(a);
      if (front !== depth >= 0) continue;
      const ox = Math.cos(a) * R * 2.6;
      const oy = depth * R * 0.75 - Math.cos(a) * R * 0.35;
      const sz = R * (0.34 + 0.16 * depth) * amt;
      c.globalAlpha = (0.45 + 0.5 * (depth + 1) / 2) * amt;
      c.drawImage(s.spark, x + ox - sz, y + oy - sz, sz * 2, sz * 2);
    }
  }
}

export function createAvatar(options) {
  return new OrbAvatar(options);
}

export default OrbAvatar;
