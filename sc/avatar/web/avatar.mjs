// ATHENA's 3D presence. Two kinds of model:
//   .vrm  (default: Lillith) — three-vrm with MToon shading, spring-bone hair, VRMA moves on an
//         AnimationMixer (an idle loop, a talking loop while she speaks, one-shot moves on request),
//         eyes that follow the camera, and VRM's five mouth shapes driven by the speech audio.
//   .glb  (fallback: the old Athena) — ARKit + Oculus viseme morphs and a procedural idle.
// Both get blinks, glances, moods, and the same Speaker (sc-core's voice -> lipsync.mjs).
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { MeshoptDecoder } from 'three/addons/libs/meshopt_decoder.module.js';
import { VRMLoaderPlugin, VRMUtils } from './vendor/three-vrm.module.min.js';
import { VRMAnimationLoaderPlugin, VRMLookAtQuaternionProxy, createVRMAnimationClip } from './vendor/three-vrm-animation.module.min.js';
import { analyse, sample, VISEMES } from './lipsync.mjs';

// Many VRoid models ship hair with no gravity: it keeps its shape by stiffness alone, so when she
// drops into a crouch, kneels or sits, long hair floats up past her head and takes a second or two
// to drift back. Hair that hangs down gets a little weight; strands that point up or out (an ahoge,
// a swept fringe) are left alone. Standing, long hair hangs a few cm lower than authored.
export const HAIR_GRAVITY = 0.5;
export function weighHair(vrm, gravity = HAIR_GRAVITY) {
  const sb = vrm.springBoneManager, head = vrm.humanoid?.getRawBoneNode('head');
  if (!sb || !head) return 0;
  const under = b => { for (let o = b; o; o = o.parent) if (o === head) return true; return false; };
  vrm.scene.updateMatrixWorld(true);
  const a = new THREE.Vector3(), b = new THREE.Vector3();
  let n = 0;
  for (const j of sb.joints) {
    if (!under(j.bone) || j.settings.gravityPower >= gravity) continue;
    // the way this segment points: to its child, or (for the last joint) on from its parent
    if (j.child) { j.bone.getWorldPosition(a); j.child.getWorldPosition(b); }
    else if (j.bone.parent) { j.bone.parent.getWorldPosition(a); j.bone.getWorldPosition(b); }
    else continue;
    if (b.y >= a.y) continue;
    j.settings.gravityPower = gravity;
    j.settings.gravityDir.set(0, -1, 0);
    n++;
  }
  return n;
}

const noise = (t, s) => Math.sin(t * 1.3 + s) * 0.5 + Math.sin(t * 0.71 + s * 2.1) * 0.3 + Math.sin(t * 2.3 + s * 0.7) * 0.2;
const ease = (dt, rate) => 1 - Math.exp(-dt * rate);

// GLB (Athena): where each limb should point after relaxing the T/A pose (model space, +x = her left).
const RELAX = [
  ['LeftArm', 'LeftForeArm', [0.2, -1, 0.04]], ['RightArm', 'RightForeArm', [-0.2, -1, 0.04]],
  ['LeftForeArm', 'LeftHand', [0.08, -1, 0.22]], ['RightForeArm', 'RightHand', [-0.08, -1, 0.22]],
];
const OUTFIT = { color: new THREE.Color(0x231833), sheen: new THREE.Color(0x8f6ad8) };
// Camera: target height (fraction of body height), distance (body heights), lens.
const VIEWS = {
  portrait: { y: 0.915, dist: 0.62, fov: 24, vrmDist: 0.62, vrmBelowHead: 0.035 },
  bust: { y: 0.86, dist: 0.78, fov: 26, vrmDist: 1.12, vrmBelowHead: 0.115 },
  full: { y: 0.52, dist: 1.9, fov: 30, vrmDist: 1.9 },
};
// VRM mouth: the most each shape may open, so the lower teeth barely show even at full volume,
// and the most all of them together may add up to.
export const MOUTH_CAP = { aa: 0.4, oh: 0.38, ou: 0.42, ee: 0.36, ih: 0.36 };
const MOUTH_TOTAL = 0.48;

export class Avatar {
  constructor(canvas, { model, view = 'bust', onstatus = () => {} } = {}) {
    this.canvas = canvas;
    this.onstatus = onstatus;
    this.view = view;
    this.mood = 'idle';
    this.loaded = false;
    this.kind = /\.vrm(\?|$)/i.test(model) ? 'vrm' : 'glb';
    this.bones = {};
    this.morphs = [];
    this.base = {};
    this.blink = { next: 2, t: -1 };
    this.gaze = { x: 0, y: 0, tx: 0, ty: 0, next: 1 };
    this.mouth = null;
    this.level = 0;
    this.frames = 0;
    this.moves = {};          // name -> AnimationClip (VRM)
    this.move = null;         // the one-shot move playing now: {name, action}
    this.movesPlayed = [];

    const r = this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
    r.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    r.outputColorSpace = THREE.SRGBColorSpace;
    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(26, 1, 0.05, 50);
    this.camY = null;
    if (this.kind === 'vrm') {
      // MToon is a toon shader: plain white light, no tone mapping, a little colour from behind.
      r.toneMapping = THREE.NoToneMapping;
      const key = new THREE.DirectionalLight(0xffffff, 2.6); key.position.set(0.6, 1.6, 2.2);
      const rim = new THREE.DirectionalLight(0xb9a0ff, 1.2); rim.position.set(-1.5, 1.8, -2);
      this.scene.add(key, rim, new THREE.AmbientLight(0xffffff, 0.55));
    } else {
      r.toneMapping = THREE.ACESFilmicToneMapping;
      r.toneMappingExposure = 1.05;
      const pm = new THREE.PMREMGenerator(r);
      this.scene.environment = pm.fromScene(new RoomEnvironment(), 0.04).texture;
      this.scene.environmentIntensity = 0.55;
      // Nightfall lighting: warm key, plum fill, cyan rim from behind.
      const key = new THREE.DirectionalLight(0xffe8d6, 2.3); key.position.set(1.2, 2.4, 2.2);
      const fill = new THREE.DirectionalLight(0xb48cff, 0.7); fill.position.set(-2, 1.2, 1.5);
      const rimL = new THREE.DirectionalLight(0x6fe3ff, 2.2); rimL.position.set(-1.6, 2.0, -2.2);
      const rimR = new THREE.DirectionalLight(0xc98cff, 1.1); rimR.position.set(1.8, 1.6, -2.0);
      this.scene.add(key, fill, rimL, rimR, new THREE.HemisphereLight(0x9aa6ff, 0x1a1020, 0.35));
    }
    this.clock = new THREE.Clock();
    new ResizeObserver(() => this.resize()).observe(canvas.parentElement || canvas);
    this.resize();
    this.ready = (this.kind === 'vrm' ? this.loadVrm(model) : this.loadGlb(model)).catch(e => {
      this.onstatus(`The avatar didn't load (${e.message || e}). Chat still works.`);
      throw e;
    });
    r.setAnimationLoop(() => this.tick());
  }

  resize() {
    const el = this.canvas.parentElement || this.canvas;
    const w = Math.max(1, el.clientWidth), h = Math.max(1, el.clientHeight);
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.frame(true);
  }

  setView(view) { this.view = VIEWS[view] ? view : 'bust'; this.frame(true); }

  /** Place the camera. In close views it follows her head (she may kneel or jump). */
  frame(snap = false, dt = 0) {
    if (!this.height) return;
    const v = VIEWS[this.view], h = this.height;
    this.camera.fov = v.fov;
    const narrow = this.camera.aspect < 0.8 ? 1.25 : 1; // phone: pull back so the head isn't cropped
    let y = this.floor + h * v.y;
    let dist = v.dist;
    if (this.kind === 'vrm') {
      dist = v.vrmDist;
      if (this.view !== 'full' && this.headBone) y = this.headBone.getWorldPosition(new THREE.Vector3()).y - h * v.vrmBelowHead;
    }
    this.camY = snap || this.camY === null ? y : this.camY + (y - this.camY) * ease(dt, 4);
    this.camera.position.set(0, this.camY + h * 0.02, h * dist * narrow);
    this.camera.lookAt(0, this.camY, 0);
    this.camera.updateProjectionMatrix();
  }

  loadFile(loader, url) {
    return new Promise((resolve, reject) => loader.load(url, resolve, e => {
      // e.total is the gzipped size, e.loaded counts unzipped bytes: show MB, not a percentage
      this.onstatus(`Loading ATHENA… ${(e.loaded / 1048576).toFixed(1)} MB`);
    }, reject));
  }

  shadow() {
    const g = document.createElement('canvas'); g.width = g.height = 128;
    const c = g.getContext('2d'), grad = c.createRadialGradient(64, 64, 4, 64, 64, 64);
    grad.addColorStop(0, 'rgba(0,0,0,0.55)'); grad.addColorStop(1, 'rgba(0,0,0,0)');
    c.fillStyle = grad; c.fillRect(0, 0, 128, 128);
    const s = new THREE.Mesh(new THREE.PlaneGeometry(this.height * 0.5, this.height * 0.3),
      new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(g), transparent: true, depthWrite: false }));
    s.rotation.x = -Math.PI / 2; s.position.y = this.floor + 0.002;
    this.scene.add(s);
    this.shadowMesh = s;
  }

  /** Change to another VRM without reloading the page. The one showing now is taken out and its
   *  meshes, textures and moves are freed first, so only one avatar is ever held (GPU and RAM). */
  swap(url) {
    if (this.kind !== 'vrm' || !/\.vrm(\?|$)/i.test(url)) return Promise.reject(new Error('only VRM to VRM swaps in place'));
    this.ready = this.ready.catch(() => null).then(() => {
      this.unloadVrm();
      return this.loadVrm(url);
    }).catch(e => {
      this.onstatus(`That avatar didn't load (${e.message || e}). Chat still works.`);
      throw e;
    });
    return this.ready;
  }

  unloadVrm() {
    this.loaded = false;
    const vrm = this.vrm;
    if (this.mixer) {
      this.mixer.stopAllAction();
      for (const clip of Object.values(this.moves)) this.mixer.uncacheClip(clip);
      if (vrm) this.mixer.uncacheRoot(vrm.scene);
    }
    this.mixer = null; this.moves = {}; this.move = null; this.idle = this.talk = null; this.talking = false;
    if (vrm) { this.scene.remove(vrm.scene); VRMUtils.deepDispose(vrm.scene); }
    this.vrm = null; this.headBone = null; this.meta = null;
    if (this.lookTarget) { this.scene.remove(this.lookTarget); this.lookTarget = null; }
    if (this.shadowMesh) {
      const s = this.shadowMesh;
      this.scene.remove(s); s.geometry.dispose(); s.material.map?.dispose(); s.material.dispose();
      this.shadowMesh = null;
    }
    this.base = {}; this.height = 0; this.camY = null; this.level = 0;
    this.renderer.renderLists.dispose();
  }

  // ── VRM ───────────────────────────────────────────────────────────────
  async loadVrm(url) {
    this.onstatus('Loading ATHENA…');
    const loader = new GLTFLoader();
    loader.register(p => new VRMLoaderPlugin(p));
    const gltf = await this.loadFile(loader, url);
    const vrm = this.vrm = gltf.userData.vrm;
    try { VRMUtils.removeUnnecessaryVertices(gltf.scene); } catch { /* older files */ }
    try { (VRMUtils.combineSkeletons || VRMUtils.removeUnnecessaryJoints)(gltf.scene); } catch { /* optional */ }
    VRMUtils.rotateVRM0(vrm); // VRM 0.x faces -Z: turn it to face the camera
    vrm.scene.traverse(o => { o.frustumCulled = false; });
    this.scene.add(vrm.scene);
    weighHair(vrm);
    this.lookTarget = new THREE.Object3D();
    this.scene.add(this.lookTarget);
    if (vrm.lookAt) {
      vrm.lookAt.target = this.lookTarget;
      const proxy = new VRMLookAtQuaternionProxy(vrm.lookAt); // lets VRMA clips carry eye tracks
      proxy.name = 'VRMLookAtQuaternionProxy';
      vrm.scene.add(proxy);
    }
    this.headBone = vrm.humanoid.getNormalizedBoneNode('head');
    this.mixer = new THREE.AnimationMixer(vrm.scene);
    this.mixer.addEventListener('finished', e => { if (this.move && e.action === this.move.action) this.endMove(); });
    // idle first, so she never stands in a T-pose
    await this.loadMove('idle').catch(() => null);
    await this.loadMove('talk').catch(() => null);
    if (this.moves.idle) {
      this.idle = this.mixer.clipAction(this.moves.idle).play();
      this.talk = this.moves.talk ? this.mixer.clipAction(this.moves.talk) : null;
    } else {
      this.armsDown();
    }
    this.mixer.update(0.01);
    vrm.update(0.01);
    vrm.scene.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(vrm.scene);
    this.height = box.max.y - box.min.y;
    this.floor = box.min.y;
    this.meta = vrm.meta;
    this.shadow();
    this.frame(true);
    this.loaded = true;
    this.onstatus('');
  }

  armsDown() { // no idle clip: at least lower the arms (VRM 0.x normalized arms point the other way)
    const s = this.vrm.meta?.metaVersion === '0' ? -1 : 1, h = this.vrm.humanoid;
    h.getNormalizedBoneNode('leftUpperArm').rotation.z = -1.2 * s;
    h.getNormalizedBoneNode('rightUpperArm').rotation.z = 1.2 * s;
  }

  async loadMove(name) {
    if (this.moves[name]) return this.moves[name];
    const vrm = this.vrm;
    const loader = new GLTFLoader();
    loader.register(p => new VRMAnimationLoaderPlugin(p));
    const gltf = await new Promise((resolve, reject) => loader.load(`moves/${encodeURIComponent(name)}.vrma`, resolve, undefined, reject));
    const anim = gltf.userData.vrmAnimations?.[0];
    if (!anim) throw new Error(`${name}.vrma has no VRM animation`);
    // the avatar was swapped while the file came in: this clip would drive the wrong skeleton
    if (!vrm || this.vrm !== vrm) throw new Error('avatar changed');
    const clip = createVRMAnimationClip(anim, vrm);
    clip.name = name;
    this.moves[name] = clip;
    return clip;
  }

  /** Play a one-shot move (a .vrma in moves/), then go back to idle. Resolves when it starts.
   *  If the avatar is swapped while the move's file loads, it plays on the new one instead. */
  async play(name) {
    if (this.kind !== 'vrm') return false;
    let clip;
    for (let tries = 0; ; tries++) {
      await this.ready;
      const vrm = this.vrm;
      try { clip = await this.loadMove(name); } catch (e) { if (this.vrm === vrm || tries > 2) throw e; }
      if (clip && this.loaded && this.vrm === vrm) break;
      clip = null;
      if (tries > 2) return false;
    }
    const action = this.mixer.clipAction(clip);
    action.reset();
    action.setLoop(THREE.LoopOnce, 1);
    action.clampWhenFinished = true;
    const from = this.move?.action || (this.talk?.isRunning() && this.talk.getEffectiveWeight() > 0.5 ? this.talk : this.idle);
    action.play();
    if (from && from !== action) from.crossFadeTo(action, 0.35, false);
    this.move = { name, action };
    this.movesPlayed.push(name);
    return true;
  }

  endMove() {
    const { action } = this.move;
    this.move = null;
    const to = this.mouth && this.talk ? this.talk : this.idle;
    if (!to) return;
    to.reset().play();
    action.crossFadeTo(to, 0.5, false);
  }

  /** While she speaks (and no move is playing) the talking loop adds hand gestures. */
  updateTalk(speaking) {
    if (!this.talk || this.move) return;
    if (speaking && !this.talking) {
      this.talking = true;
      this.talk.reset().play();
      this.idle.crossFadeTo(this.talk, 0.6, false);
    } else if (!speaking && this.talking) {
      this.talking = false;
      this.idle.reset().play();
      this.talk.crossFadeTo(this.idle, 0.8, false);
    }
  }

  tickVrm(dt, t) {
    const vrm = this.vrm, speaking = !!this.mouth;
    this.updateTalk(speaking);
    this.mixer.update(dt);
    // a little life on top of the clip: head sway, more while speaking
    if (!this.move) {
      const amp = speaking ? 1.5 : 1, head = this.headBone;
      head.rotation.x += noise(t * 0.5, 7) * 0.03 * amp + (this.mood === 'thinking' ? -0.06 : 0) + this.level * 0.05;
      head.rotation.y += noise(t * 0.45, 8) * 0.05 * amp + (this.mood === 'thinking' ? 0.1 : 0);
      head.rotation.z += noise(t * 0.4, 9) * 0.03 + (this.mood === 'listening' ? 0.08 : 0);
    }
    // eyes: at the camera, with small glances (up and aside while thinking)
    const gz = this.gaze;
    gz.next -= dt;
    if (gz.next <= 0) {
      gz.next = 0.8 + Math.random() * 2.5;
      gz.tx = (Math.random() - 0.5) * (speaking ? 0.12 : 0.25);
      gz.ty = (Math.random() - 0.5) * 0.1;
      if (this.mood === 'thinking') { gz.tx = 0.35; gz.ty = 0.3; }
    }
    gz.x += (gz.tx - gz.x) * ease(dt, 14); gz.y += (gz.ty - gz.y) * ease(dt, 14);
    this.lookTarget.position.copy(this.camera.position).add(new THREE.Vector3(gz.x, gz.y, 0));
    // face
    const em = vrm.expressionManager, w = {};
    this.blinkWeights(dt, w);
    w.blink = w.eyeBlinkLeft || 0;
    const smile = { idle: 0.22, listening: 0.32, thinking: 0.05, speaking: 0.18, happy: 0.6 }[this.mood] ?? 0.22;
    w.happy = smile;
    if (this.mood === 'thinking') w.relaxed = 0.25;
    const m = this.mouth?.current();
    this.level += ((m ? m.open : 0) - this.level) * ease(dt, 20);
    if (m) {
      const v = m.w, close = 1 - Math.min(1, v.PP || 0);
      const want = {
        aa: (v.aa || 0) * close,
        ee: ((v.E || 0) + 0.35 * (v.SS || 0)) * close,
        ih: ((v.I || 0) + 0.45 * (v.SS || 0) + 0.3 * (v.DD || 0) + 0.3 * (v.nn || 0) + 0.25 * (v.FF || 0)) * close,
        oh: (v.O || 0) * close,
        ou: ((v.U || 0) + 0.5 * (v.CH || 0)) * close,
      };
      let sum = 0;
      for (const k of Object.keys(want)) { want[k] = Math.min(MOUTH_CAP[k], want[k] * 0.9); sum += want[k]; }
      const scale = sum > MOUTH_TOTAL ? MOUTH_TOTAL / sum : 1;
      for (const k of Object.keys(want)) w[k] = want[k] * scale;
      w.happy = smile * (1 - m.open * 0.5);
    }
    for (const name of ['aa', 'ee', 'ih', 'oh', 'ou', 'blink', 'happy', 'relaxed']) {
      const target = w[name] || 0, cur = this.base[name] || 0;
      const k = name === 'blink' ? 1 : ease(dt, ['aa', 'ee', 'ih', 'oh', 'ou'].includes(name) ? 26 : 6);
      const val = cur + (target - cur) * k;
      this.base[name] = val;
      em?.setValue(name, val);
    }
    this.debugMouth = ['aa', 'ee', 'ih', 'oh', 'ou'].reduce((a, k) => Math.max(a, this.base[k] || 0), 0);
    vrm.update(dt);
    this.frame(false, dt);
  }

  blinkWeights(dt, w) {
    this.blink.next -= dt;
    if (this.blink.next <= 0 && this.blink.t < 0) { this.blink.t = 0; this.blink.next = 2 + Math.random() * 4; }
    if (this.blink.t >= 0) {
      this.blink.t += dt;
      const p = this.blink.t / 0.16;
      w.eyeBlinkLeft = w.eyeBlinkRight = p < 0.5 ? p * 2 : Math.max(0, 2 - p * 2);
      if (p >= 1) this.blink.t = -1;
    }
  }

  // ── GLB (Athena) ──────────────────────────────────────────────────────
  async loadGlb(url) {
    this.onstatus('Loading ATHENA…');
    const gltf = await this.loadFile(new GLTFLoader().setMeshoptDecoder(MeshoptDecoder), url);
    const root = this.root = gltf.scene;
    root.traverse(o => {
      if (o.isBone) this.bones[o.name.replace(/^mixamorig:?/, '')] = o;
      if (!o.isMesh) return;
      o.frustumCulled = false;
      if (o.morphTargetDictionary) this.morphs.push({ mesh: o, dict: o.morphTargetDictionary });
      for (const m of [o.material].flat()) {
        if (!m) continue;
        const n = (m.name || '').toLowerCase();
        if (/eyebrow|eyelash|lash|brow/.test(n)) { m.alphaToCoverage = true; m.alphaTest = 0.25; m.transparent = false; }
        if (/hair|ponytail|bob/.test(n)) { m.alphaToCoverage = true; m.alphaTest = 0.35; m.transparent = false; m.side = THREE.DoubleSide; m.roughness = 0.5; m.color?.multiplyScalar(0.75); }
        if (/body|skin/.test(n)) { m.roughness = 0.62; m.metalness = 0; }
        if (/high-poly|eye/.test(n) && !/lash|brow/.test(n)) { m.roughness = 0.12; m.envMapIntensity = 0.6; m.color?.setRGB(0.85, 0.9, 0.95); }
        if (/suit|cloth|dress/.test(n)) {
          o.material = new THREE.MeshPhysicalMaterial({
            name: m.name, color: OUTFIT.color, roughness: 0.66, metalness: 0, normalMap: m.normalMap,
            normalScale: new THREE.Vector2(1.2, 1.2), sheen: 0.55, sheenColor: OUTFIT.sheen, sheenRoughness: 0.6,
          });
          m.dispose();
        }
      }
    });
    this.relaxArms(root);
    this.rest = {};
    for (const [name, b] of Object.entries(this.bones)) this.rest[name] = b.quaternion.clone();
    this.scene.add(root);
    root.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(root);
    this.height = box.max.y - box.min.y;
    this.floor = box.min.y;
    root.position.x -= (box.min.x + box.max.x) / 2;
    this.shadow();
    this.frame(true);
    this.loaded = true;
    this.onstatus('');
  }

  relaxArms(root) {
    const a = new THREE.Vector3(), b = new THREE.Vector3(), want = new THREE.Vector3();
    const qw = new THREE.Quaternion(), bw = new THREE.Quaternion(), pw = new THREE.Quaternion(), rootQ = new THREE.Quaternion();
    for (const [name, childName, dir] of RELAX) {
      const bone = this.bones[name], child = this.bones[childName];
      if (!bone || !child) continue;
      root.updateMatrixWorld(true);
      root.getWorldQuaternion(rootQ);
      bone.getWorldPosition(a); child.getWorldPosition(b);
      qw.setFromUnitVectors(b.sub(a).normalize(), want.set(...dir).normalize().applyQuaternion(rootQ));
      bone.getWorldQuaternion(bw);
      bone.parent.getWorldQuaternion(pw);
      bone.quaternion.copy(pw.invert().multiply(qw.multiply(bw)));
    }
    root.updateMatrixWorld(true);
  }

  applyPose(extra = {}) {
    const e = new THREE.Euler(), q = new THREE.Quaternion();
    for (const [name, rest] of Object.entries(this.rest)) {
      const b = this.bones[name], x = extra[name];
      b.quaternion.copy(rest);
      if (x) b.quaternion.multiply(q.setFromEuler(e.set(x[0], x[1], x[2])));
    }
  }

  setMorph(name, v) {
    for (const { mesh, dict } of this.morphs) {
      const i = dict[name];
      if (i !== undefined) mesh.morphTargetInfluences[i] = v;
    }
  }

  tickGlb(dt, t) {
    const speaking = !!this.mouth, amp = speaking ? 1.6 : 1, breath = Math.sin(t * 1.6) * 0.012;
    this.applyPose({
      Spine: [breath * 0.6, noise(t * 0.3, 1) * 0.012, noise(t * 0.25, 2) * 0.01],
      Spine1: [breath, 0, 0],
      Spine2: [breath * 0.8, noise(t * 0.35, 3) * 0.015, 0],
      Neck: [noise(t * 0.4, 4) * 0.02 * amp, noise(t * 0.3, 5) * 0.04 * amp, noise(t * 0.33, 6) * 0.015],
      Head: [noise(t * 0.5, 7) * 0.03 * amp + (this.mood === 'thinking' ? -0.05 : 0) + this.level * 0.04,
        noise(t * 0.45, 8) * 0.05 * amp + (this.mood === 'thinking' ? 0.08 : 0),
        noise(t * 0.4, 9) * 0.03 + (this.mood === 'listening' ? 0.07 : 0)],
      LeftArm: [0, 0, -breath * 0.5], RightArm: [0, 0, breath * 0.5],
    });
    const w = {};
    this.blinkWeights(dt, w);
    const gz = this.gaze;
    gz.next -= dt;
    if (gz.next <= 0) {
      gz.next = 0.8 + Math.random() * 2.5;
      gz.tx = (Math.random() - 0.5) * (speaking ? 0.25 : 0.4);
      gz.ty = (Math.random() - 0.5) * 0.2;
      if (this.mood === 'thinking') { gz.tx = 0.55; gz.ty = 0.5; }
    }
    gz.x += (gz.tx - gz.x) * ease(dt, 14); gz.y += (gz.ty - gz.y) * ease(dt, 14);
    if (gz.x > 0) { w.eyeLookOutLeft = gz.x; w.eyeLookInRight = gz.x; } else { w.eyeLookInLeft = -gz.x; w.eyeLookOutRight = -gz.x; }
    if (gz.y > 0) { w.eyeLookUpLeft = w.eyeLookUpRight = gz.y; } else { w.eyeLookDownLeft = w.eyeLookDownRight = -gz.y; }
    const smile = { idle: 0.18, listening: 0.28, thinking: 0.05, speaking: 0.22, happy: 0.55 }[this.mood] ?? 0.18;
    w.mouthSmileLeft = w.mouthSmileRight = smile;
    w.cheekSquintLeft = w.cheekSquintRight = smile * 0.35;
    if (this.mood === 'thinking') { w.browInnerUp = 0.35; w.mouthPressLeft = w.mouthPressRight = 0.2; }
    if (this.mood === 'listening') { w.browOuterUpLeft = w.browOuterUpRight = 0.2; w.eyeWideLeft = w.eyeWideRight = 0.1; }
    const m = this.mouth?.current();
    this.level += ((m ? m.open : 0) - this.level) * ease(dt, 20);
    if (m) {
      for (const v of VISEMES) w[`viseme_${v}`] = Math.min(0.75, (m.w[v] || 0));
      w.jawOpen = Math.min(0.22, m.open * 0.2);
      w.mouthSmileLeft = w.mouthSmileRight = smile * (1 - m.open * 0.6);
    }
    const all = this.allNames ||= [...new Set(this.morphs.flatMap(x => Object.keys(x.dict)))];
    for (const n of all) {
      const target = w[n] || 0, cur = this.base[n] || 0;
      const k = n.startsWith('eyeBlink') ? 1 : ease(dt, n.startsWith('viseme_') || n === 'jawOpen' ? 26 : 6);
      const v = cur + (target - cur) * k;
      if (Math.abs(v - cur) > 1e-4 || v === 0) this.setMorph(n, v);
      this.base[n] = v;
    }
    this.debugMouth = m ? Math.max(0, ...Object.values(m.w), m.open) : 0;
  }

  setMood(mood) { this.mood = mood; }

  tick() {
    const dt = Math.min(0.1, this.clock.getDelta()), t = this.clock.elapsedTime;
    if (this.loaded) {
      if (this.kind === 'vrm') this.tickVrm(dt, t); else this.tickGlb(dt, t);
    }
    this.renderer.render(this.scene, this.camera);
    if (this.loaded) this.frames++;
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
