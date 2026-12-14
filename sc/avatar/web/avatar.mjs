// ATHENA's 3D presence: three.js, a rigged GLB with ARKit + Oculus viseme morphs, procedural idle
// (breathing, sway, blinks, gaze), moods, and a speech queue whose audio drives the mouth.
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { analyse, sample, VISEMES } from './lipsync.mjs';

const noise = (t, s) => Math.sin(t * 1.3 + s) * 0.5 + Math.sin(t * 0.71 + s * 2.1) * 0.3 + Math.sin(t * 2.3 + s * 0.7) * 0.2;

// Extra rest-pose tweaks (radians, local axes, applied after the bind pose). The arms are brought
// down from the T/A pose by relaxArms(), which works from the skeleton's own geometry.
const POSE = {};
// Where each limb should point (model space, +x = the avatar's left, -y = down, +z = forward).
const RELAX = [
  ['LeftArm', 'LeftForeArm', [0.2, -1, 0.04]], ['RightArm', 'RightForeArm', [-0.2, -1, 0.04]],
  ['LeftForeArm', 'LeftHand', [0.08, -1, 0.22]], ['RightForeArm', 'RightHand', [-0.08, -1, 0.22]],
];
const OUTFIT = { color: new THREE.Color(0x231833), sheen: new THREE.Color(0x8f6ad8) };
const VIEWS = { // camera target height (fraction of body height) and distance (in body heights)
  portrait: { y: 0.915, dist: 0.62, fov: 24 },
  bust: { y: 0.87, dist: 0.74, fov: 26 },
  full: { y: 0.52, dist: 1.9, fov: 30 },
};

export class Avatar {
  constructor(canvas, { model, view = 'portrait', onstatus = () => {} } = {}) {
    this.canvas = canvas;
    this.onstatus = onstatus;
    this.view = view;
    this.mood = 'idle';
    this.loaded = false;
    this.bones = {};
    this.morphs = []; // [{mesh, dict}]
    this.base = {};   // expression weights wanted this frame (name -> 0..1)
    this.blink = { next: 2, t: -1 };
    this.gaze = { x: 0, y: 0, tx: 0, ty: 0, next: 1 };
    this.mouth = null;
    this.level = 0;
    this.frames = 0;
    this.pose = structuredClone(POSE);

    const r = this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
    r.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    r.outputColorSpace = THREE.SRGBColorSpace;
    r.toneMapping = THREE.ACESFilmicToneMapping;
    r.toneMappingExposure = 1.05;
    this.scene = new THREE.Scene();
    const pm = new THREE.PMREMGenerator(r);
    this.scene.environment = pm.fromScene(new RoomEnvironment(), 0.04).texture;
    this.scene.environmentIntensity = 0.55;
    this.camera = new THREE.PerspectiveCamera(26, 1, 0.05, 50);

    // Nightfall lighting: warm key, plum fill, cyan rim from behind.
    const key = new THREE.DirectionalLight(0xffe8d6, 2.3); key.position.set(1.2, 2.4, 2.2);
    const fill = new THREE.DirectionalLight(0xb48cff, 0.7); fill.position.set(-2, 1.2, 1.5);
    const rimL = new THREE.DirectionalLight(0x6fe3ff, 2.2); rimL.position.set(-1.6, 2.0, -2.2);
    const rimR = new THREE.DirectionalLight(0xc98cff, 1.1); rimR.position.set(1.8, 1.6, -2.0);
    this.scene.add(key, fill, rimL, rimR, new THREE.HemisphereLight(0x9aa6ff, 0x1a1020, 0.35));

    this.clock = new THREE.Clock();
    new ResizeObserver(() => this.resize()).observe(canvas.parentElement || canvas);
    this.resize();
    this.load(model);
    r.setAnimationLoop(() => this.tick());
  }

  resize() {
    const el = this.canvas.parentElement || this.canvas;
    const w = Math.max(1, el.clientWidth), h = Math.max(1, el.clientHeight);
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.frame();
  }

  setView(view) { this.view = VIEWS[view] ? view : 'portrait'; this.frame(); }

  frame() {
    if (!this.height) return;
    const v = VIEWS[this.view], h = this.height;
    this.camera.fov = v.fov;
    // Narrow screens (phone): pull back a little so the head isn't cropped.
    const narrow = this.camera.aspect < 0.8 ? 1.25 : 1;
    const y = this.floor + h * v.y;
    this.camera.position.set(0, y + h * 0.02, h * v.dist * narrow);
    this.camera.lookAt(0, y, 0);
    this.camera.updateProjectionMatrix();
  }

  async load(url) {
    this.onstatus('Loading ATHENA…');
    const loader = new GLTFLoader().setMeshoptDecoder(MeshoptDecoder);
    let gltf;
    try {
      gltf = await new Promise((resolve, reject) => loader.load(url, resolve, e => {
        // e.total is the gzipped size, e.loaded counts unzipped bytes: show MB, not a percentage
        this.onstatus(`Loading ATHENA… ${(e.loaded / 1048576).toFixed(1)} MB`);
      }, reject));
    } catch (e) {
      this.onstatus(`The avatar didn't load (${e.message || e}). Chat still works.`);
      throw e;
    }
    const root = this.root = gltf.scene;
    root.traverse(o => {
      if (o.isBone) this.bones[o.name.replace(/^mixamorig:?/, '')] = o;
      if (o.isMesh) {
        o.frustumCulled = false;
        if (o.morphTargetDictionary) this.morphs.push({ mesh: o, dict: o.morphTargetDictionary });
        for (const m of [o.material].flat()) {
          if (!m) continue;
          const n = (m.name || '').toLowerCase();
          if (/eyebrow|eyelash|lash|brow/.test(n)) { m.alphaToCoverage = true; m.alphaTest = 0.25; m.transparent = false; }
          if (/hair|ponytail|bob/.test(n)) { m.alphaToCoverage = true; m.alphaTest = 0.35; m.transparent = false; m.side = THREE.DoubleSide; m.roughness = 0.5; m.color?.multiplyScalar(0.75); }
          if (/body|skin/.test(n)) { m.roughness = 0.62; m.metalness = 0; if ('sheen' in m) { m.sheen = 0.25; m.sheenColor = new THREE.Color(0xffd8c8); } }
          if (/high-poly|eye/.test(n) && !/lash|brow/.test(n)) { m.roughness = 0.12; m.envMapIntensity = 0.6; m.color?.setRGB(0.85, 0.9, 0.95); }
          if (/suit|cloth|dress/.test(n)) {
            // ATHENA's outfit: the stock t-shirt-and-jeans texture gives way to a dark plum fabric
            // with a soft sheen (the folds and seams stay, from the normal map).
            o.material = new THREE.MeshPhysicalMaterial({
              name: m.name, color: OUTFIT.color, roughness: 0.66, metalness: 0, normalMap: m.normalMap,
              normalScale: new THREE.Vector2(1.2, 1.2), sheen: 0.55, sheenColor: OUTFIT.sheen, sheenRoughness: 0.6,
              clearcoat: 0,
            });
            m.dispose();
          }
        }
      }
    });
    this.relaxArms(root);
    this.rest = {};
    for (const [name, b] of Object.entries(this.bones)) this.rest[name] = b.quaternion.clone();
    this.applyPose();
    this.scene.add(root);
    root.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(root);
    this.height = box.max.y - box.min.y;
    this.floor = box.min.y;
    root.position.x -= (box.min.x + box.max.x) / 2;
    // contact shadow
    const g = document.createElement('canvas'); g.width = g.height = 128;
    const c = g.getContext('2d'), grad = c.createRadialGradient(64, 64, 4, 64, 64, 64);
    grad.addColorStop(0, 'rgba(0,0,0,0.55)'); grad.addColorStop(1, 'rgba(0,0,0,0)');
    c.fillStyle = grad; c.fillRect(0, 0, 128, 128);
    const shadow = new THREE.Mesh(new THREE.PlaneGeometry(this.height * 0.5, this.height * 0.3),
      new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(g), transparent: true, depthWrite: false }));
    shadow.rotation.x = -Math.PI / 2; shadow.position.y = this.floor + 0.002;
    this.scene.add(shadow);
    this.frame();
    this.loaded = true;
    this.onstatus('');
  }

  /** Turn each RELAX bone so its child lies along the wanted direction (arms down, elbows soft). */
  relaxArms(root) {
    const a = new THREE.Vector3(), b = new THREE.Vector3(), want = new THREE.Vector3();
    const qw = new THREE.Quaternion(), bw = new THREE.Quaternion(), pw = new THREE.Quaternion(), rootQ = new THREE.Quaternion();
    for (const [name, childName, dir] of RELAX) {
      const bone = this.bones[name], child = this.bones[childName];
      if (!bone || !child) continue;
      root.updateMatrixWorld(true);
      root.getWorldQuaternion(rootQ);
      bone.getWorldPosition(a); child.getWorldPosition(b);
      const have = b.sub(a).normalize();
      want.set(...dir).normalize().applyQuaternion(rootQ);
      qw.setFromUnitVectors(have, want);
      bone.getWorldQuaternion(bw);
      bone.parent.getWorldQuaternion(pw);
      bone.quaternion.copy(pw.invert().multiply(qw.multiply(bw)));
    }
    root.updateMatrixWorld(true);
  }

  applyPose(extra = {}) {
    const e = new THREE.Euler(), q = new THREE.Quaternion();
    for (const [name, rest] of Object.entries(this.rest)) {
      const b = this.bones[name];
      b.quaternion.copy(rest);
      const p = this.pose[name], x = extra[name];
      if (p) b.quaternion.multiply(q.setFromEuler(e.set(p[0], p[1], p[2])));
      if (x) b.quaternion.multiply(q.setFromEuler(e.set(x[0], x[1], x[2])));
    }
  }

  setMood(mood) { this.mood = mood; }

  setMorph(name, v) {
    for (const { mesh, dict } of this.morphs) {
      const i = dict[name];
      if (i !== undefined) mesh.morphTargetInfluences[i] = v;
    }
  }

  tick() {
    const dt = Math.min(0.1, this.clock.getDelta()), t = this.clock.elapsedTime;
    if (!this.loaded) { this.renderer.render(this.scene, this.camera); return; }
    const speaking = !!this.mouth;
    // ── body: breathing, weight shift, head sway (more animated while speaking)
    const amp = speaking ? 1.6 : 1;
    const breath = Math.sin(t * 1.6) * 0.012;
    const extra = {
      Spine: [breath * 0.6, noise(t * 0.3, 1) * 0.012, noise(t * 0.25, 2) * 0.01],
      Spine1: [breath, 0, 0],
      Spine2: [breath * 0.8, noise(t * 0.35, 3) * 0.015, 0],
      Neck: [noise(t * 0.4, 4) * 0.02 * amp, noise(t * 0.3, 5) * 0.04 * amp, noise(t * 0.33, 6) * 0.015],
      Head: [noise(t * 0.5, 7) * 0.03 * amp + (this.mood === 'thinking' ? -0.05 : 0) + this.level * 0.04,
        noise(t * 0.45, 8) * 0.05 * amp + (this.mood === 'thinking' ? 0.08 : 0),
        noise(t * 0.4, 9) * 0.03 + (this.mood === 'listening' ? 0.07 : 0)],
      LeftArm: [0, 0, -breath * 0.5], RightArm: [0, 0, breath * 0.5],
    };
    this.applyPose(extra);
    // ── face
    const w = {};
    // blinks
    this.blink.next -= dt;
    if (this.blink.next <= 0 && this.blink.t < 0) { this.blink.t = 0; this.blink.next = 2 + Math.random() * 4; }
    if (this.blink.t >= 0) {
      this.blink.t += dt;
      const p = this.blink.t / 0.16;
      w.eyeBlinkLeft = w.eyeBlinkRight = p < 0.5 ? p * 2 : Math.max(0, 2 - p * 2);
      if (p >= 1) this.blink.t = -1;
    }
    // gaze: small saccades; up-and-aside while thinking
    const gz = this.gaze;
    gz.next -= dt;
    if (gz.next <= 0) {
      gz.next = 0.8 + Math.random() * 2.5;
      gz.tx = (Math.random() - 0.5) * (speaking ? 0.25 : 0.4);
      gz.ty = (Math.random() - 0.5) * 0.2;
      if (this.mood === 'thinking') { gz.tx = 0.55; gz.ty = 0.5; }
    }
    gz.x += (gz.tx - gz.x) * Math.min(1, dt * 14); gz.y += (gz.ty - gz.y) * Math.min(1, dt * 14);
    const look = (dir, v) => { if (v > 0) { w[`eyeLook${dir}Left`] = v; } };
    if (gz.x > 0) { w.eyeLookOutLeft = gz.x; w.eyeLookInRight = gz.x; } else { w.eyeLookInLeft = -gz.x; w.eyeLookOutRight = -gz.x; }
    if (gz.y > 0) { w.eyeLookUpLeft = w.eyeLookUpRight = gz.y; } else { w.eyeLookDownLeft = w.eyeLookDownRight = -gz.y; }
    void look;
    // mood
    const smile = { idle: 0.18, listening: 0.28, thinking: 0.05, speaking: 0.22, happy: 0.55 }[this.mood] ?? 0.18;
    w.mouthSmileLeft = w.mouthSmileRight = smile;
    w.cheekSquintLeft = w.cheekSquintRight = smile * 0.35;
    if (this.mood === 'thinking') { w.browInnerUp = 0.35; w.mouthPressLeft = w.mouthPressRight = 0.2; }
    if (this.mood === 'listening') { w.browOuterUpLeft = w.browOuterUpRight = 0.2; w.eyeWideLeft = w.eyeWideRight = 0.1; }
    // mouth from speech
    const m = this.mouth?.current();
    this.level += ((m ? m.open : 0) - this.level) * Math.min(1, dt * 20);
    if (m) {
      for (const v of VISEMES) w[`viseme_${v}`] = Math.min(1, (m.w[v] || 0) * 1.1);
      w.jawOpen = Math.min(0.35, m.open * 0.28);
      w.mouthSmileLeft = w.mouthSmileRight = smile * (1 - m.open * 0.6);
      w.browInnerUp = (w.browInnerUp || 0) + m.open * 0.12;
    }
    // ease every morph toward its target
    const all = this.allNames ||= [...new Set(this.morphs.flatMap(x => Object.keys(x.dict)))];
    for (const n of all) {
      const target = w[n] || 0, cur = this.base[n] || 0;
      const k = n.startsWith('viseme_') || n === 'jawOpen' || n.startsWith('eyeBlink') ? 1 : Math.min(1, dt * 6);
      const v = cur + (target - cur) * k;
      if (Math.abs(v - cur) > 1e-4 || v === 0) this.setMorph(n, v);
      this.base[n] = v;
    }
    this.debugMouth = m ? Math.max(0, ...Object.values(m.w), m.open) : 0;
    this.renderer.render(this.scene, this.camera);
    this.frames++;
  }
}

/** Speaks sentences in order with sc-core's voice; the avatar's mouth follows the audio. */
export class Speaker {
  constructor(avatar, { speechUrl = 'api/speech', onstate = () => {} } = {}) {
    this.avatar = avatar;
    this.url = speechUrl;
    this.onstate = onstate;
    this.queue = [];   // promises of {buffer, track} in sentence order
    this.playing = false;
    this.gen = 0;
    this.ctx = null;
    this.enabled = true;
    this.stats = { sentences: 0, mouthFrames: 0, frames: 0 };
  }

  unlock() {
    if (!this.ctx) this.ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (this.ctx.state === 'suspended') this.ctx.resume();
    return this.ctx.state;
  }

  say(text) {
    text = String(text || '').replace(/[*_`#>]+/g, '').replace(/\s+/g, ' ').trim();
    if (!text || !this.enabled) return;
    this.unlock();
    const gen = this.gen, t0 = performance.now(), times = {};
    const job = fetch(this.url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: text.slice(0, 1000), response_format: 'wav' }) })
      .then(r => { if (!r.ok) throw new Error(`speech ${r.status}`); return r.arrayBuffer(); })
      .then(b => { times.fetchMs = Math.round(performance.now() - t0); return this.ctx.decodeAudioData(b); })
      .then(buffer => {
        const t1 = performance.now(), track = analyse(buffer);
        times.analyseMs = Math.round(performance.now() - t1);
        this.stats.last = times;
        return { buffer, track, text, gen };
      })
      .catch(e => ({ error: e, gen }));
    this.queue.push(job);
    if (!this.playing) this.pump();
  }

  async pump() {
    this.playing = true;
    this.onstate('speaking');
    while (this.queue.length) {
      const item = await this.queue.shift();
      if (item.gen !== this.gen || item.error) { if (item.error) console.warn(item.error); continue; }
      await this.play(item);
    }
    this.playing = false;
    this.avatar.mouth = null;
    this.onstate('idle');
  }

  play({ buffer, track }) {
    return new Promise(resolve => {
      const ctx = this.ctx, src = ctx.createBufferSource();
      src.buffer = buffer;
      src.connect(ctx.destination);
      const start = ctx.currentTime + 0.05;
      const latency = (ctx.outputLatency || ctx.baseLatency || 0);
      this.current = src;
      const self = this;
      this.avatar.mouth = {
        current() {
          const m = sample(track, ctx.currentTime - start - latency);
          self.stats.frames++;
          if (m && (m.open > 0.05)) self.stats.mouthFrames++;
          return m || { open: 0, w: {} };
        },
      };
      src.onended = () => { this.current = null; this.stats.sentences++; resolve(); };
      src.start(start);
    });
  }

  stop() {
    this.gen++;
    this.queue = [];
    try { this.current?.stop(); } catch { /* already stopped */ }
    this.avatar.mouth = null;
  }
}
