// Build ATHENA's move library: VRM Animation (.vrma) files for sc/avatar/web/moves/.
//
//   node tools/vrma/build_moves.mjs UAL1.glb UAL2.glb [OUTDIR]
//
// UAL1/UAL2 are Quaternius's Universal Animation Library 1 and 2, Standard (CC0 1.0):
//   https://opengameart.org/content/universal-animation-library      (AnimationLibrary_Godot_Standard.glb)
//   https://opengameart.org/content/universal-animation-library-2    (UAL2_Standard.glb)
// Their rigs rest in a T-pose facing +Z, the VRM 1.0 / VRMA convention, so each clip is retargeted by
// taking every bone's world rotation relative to its rest (that is the normalized VRM bone's
// rotation) and writing it as a VRMA humanoid track. Moves with no CC0 clip (wave, raise arms, turn
// around, blow a kiss) are keyframed here by hand. Any other .vrma dropped into moves/ is used as is.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const T = await import(pathToFileURL(fileURLToPath(new URL('../../sc/avatar/web/vendor/three/three.module.min.js', import.meta.url))).href);
const FPS = 30;

// ── VRM humanoid ← source rigs ───────────────────────────────────────────
const FINGERS = [['Thumb', 'thumb', ['Metacarpal', 'Proximal', 'Distal']], ['Index', 'index', ['Proximal', 'Intermediate', 'Distal']],
  ['Middle', 'middle', ['Proximal', 'Intermediate', 'Distal']], ['Ring', 'ring', ['Proximal', 'Intermediate', 'Distal']],
  ['Little', 'pinky', ['Proximal', 'Intermediate', 'Distal']]];
function fingers(side, rig) {
  const out = {};
  for (const [vrm, src, names] of FINGERS) {
    names.forEach((n, i) => {
      out[`${side}${vrm}${n}`] = rig === 1
        ? `DEF-${src === 'thumb' ? 'thumb' : 'f_' + src}.0${i + 1}.${side === 'left' ? 'L' : 'R'}`
        : `${src}_0${i + 1}_${side === 'left' ? 'l' : 'r'}`;
    });
  }
  return out;
}
const MAP = {
  1: {
    hips: 'DEF-hips', spine: 'DEF-spine.001', chest: 'DEF-spine.002', upperChest: 'DEF-spine.003', neck: 'DEF-neck', head: 'DEF-head',
    leftShoulder: 'DEF-shoulder.L', leftUpperArm: 'DEF-upper_arm.L', leftLowerArm: 'DEF-forearm.L', leftHand: 'DEF-hand.L',
    rightShoulder: 'DEF-shoulder.R', rightUpperArm: 'DEF-upper_arm.R', rightLowerArm: 'DEF-forearm.R', rightHand: 'DEF-hand.R',
    leftUpperLeg: 'DEF-thigh.L', leftLowerLeg: 'DEF-shin.L', leftFoot: 'DEF-foot.L', leftToes: 'DEF-toe.L',
    rightUpperLeg: 'DEF-thigh.R', rightLowerLeg: 'DEF-shin.R', rightFoot: 'DEF-foot.R', rightToes: 'DEF-toe.R',
    ...fingers('left', 1), ...fingers('right', 1),
  },
  2: {
    hips: 'pelvis', spine: 'spine_01', chest: 'spine_02', upperChest: 'spine_03', neck: 'neck_01', head: 'Head',
    leftShoulder: 'clavicle_l', leftUpperArm: 'upperarm_l', leftLowerArm: 'lowerarm_l', leftHand: 'hand_l',
    rightShoulder: 'clavicle_r', rightUpperArm: 'upperarm_r', rightLowerArm: 'lowerarm_r', rightHand: 'hand_r',
    leftUpperLeg: 'thigh_l', leftLowerLeg: 'calf_l', leftFoot: 'foot_l', leftToes: 'ball_l',
    rightUpperLeg: 'thigh_r', rightLowerLeg: 'calf_r', rightFoot: 'foot_r', rightToes: 'ball_r',
    ...fingers('left', 2), ...fingers('right', 2),
  },
};
// VRM humanoid parents (the VRMA node tree, and what "local" means for each rotation)
const PARENT = {
  spine: 'hips', chest: 'spine', upperChest: 'chest', neck: 'upperChest', head: 'neck',
  leftShoulder: 'upperChest', leftUpperArm: 'leftShoulder', leftLowerArm: 'leftUpperArm', leftHand: 'leftLowerArm',
  rightShoulder: 'upperChest', rightUpperArm: 'rightShoulder', rightLowerArm: 'rightUpperArm', rightHand: 'rightLowerArm',
  leftUpperLeg: 'hips', leftLowerLeg: 'leftUpperLeg', leftFoot: 'leftLowerLeg', leftToes: 'leftFoot',
  rightUpperLeg: 'hips', rightLowerLeg: 'rightUpperLeg', rightFoot: 'rightLowerLeg', rightToes: 'rightFoot',
};
for (const side of ['left', 'right']) {
  for (const [f, , names] of FINGERS) names.forEach((n, i) => { PARENT[`${side}${f}${n}`] = i ? `${side}${f}${names[i - 1]}` : `${side}Hand`; });
}
const BONES = ['hips', ...Object.keys(PARENT)];

// ── read a GLB rig + its clips ───────────────────────────────────────────
function readGlb(path) {
  const b = readFileSync(path);
  const jl = b.readUInt32LE(12), j = JSON.parse(b.slice(20, 20 + jl).toString());
  const binStart = 20 + jl + 8, bin = b.slice(binStart, binStart + b.readUInt32LE(20 + jl));
  const acc = i => {
    const a = j.accessors[i], v = j.bufferViews[a.bufferView], n = { SCALAR: 1, VEC3: 3, VEC4: 4 }[a.type];
    const off = bin.byteOffset + (v.byteOffset || 0) + (a.byteOffset || 0);
    return new Float32Array(bin.buffer.slice(off, off + a.count * n * 4));
  };
  const parent = {};
  j.nodes.forEach((x, i) => (x.children || []).forEach(c => { parent[c] = i; }));
  const byName = Object.fromEntries(j.nodes.map((x, i) => [x.name, i]));
  const clips = {};
  for (const a of j.animations || []) {
    const tracks = {};
    let dur = 0;
    for (const ch of a.channels) {
      const s = a.samplers[ch.sampler], times = acc(s.input), vals = acc(s.output);
      (tracks[ch.target.node] ||= {})[ch.target.path] = { times, vals, interp: s.interpolation || 'LINEAR' };
      dur = Math.max(dur, times[times.length - 1]);
    }
    clips[a.name] = { tracks, dur };
  }
  return { j, parent, byName, clips };
}

function sampleTrack(tr, t, n) {
  const { times, vals, interp } = tr, k = interp === 'CUBICSPLINE' ? 3 : 1, o = k === 3 ? 1 : 0;
  const at = i => Array.from(vals.slice((i * k + o) * n, (i * k + o) * n + n));
  if (t <= times[0]) return at(0);
  if (t >= times[times.length - 1]) return at(times.length - 1);
  let i = 0;
  while (times[i + 1] < t) i++;
  const f = interp === 'STEP' ? 0 : (t - times[i]) / (times[i + 1] - times[i]);
  const a = at(i), b = at(i + 1);
  if (n === 4) return new T.Quaternion(...a).slerp(new T.Quaternion(...b), f).toArray();
  return a.map((v, m) => v + (b[m] - v) * f);
}

/** world matrix of node i at time t of a clip (or the rest pose when clip is null) */
function pose(rig, clip, t) {
  const { j, parent } = rig, cache = {};
  const local = i => {
    const x = j.nodes[i], tr = clip ? clip.tracks[i] : null;
    const r = tr?.rotation ? sampleTrack(tr.rotation, t, 4) : (x.rotation || [0, 0, 0, 1]);
    const p = tr?.translation ? sampleTrack(tr.translation, t, 3) : (x.translation || [0, 0, 0]);
    const s = tr?.scale ? sampleTrack(tr.scale, t, 3) : (x.scale || [1, 1, 1]);
    return new T.Matrix4().compose(new T.Vector3(...p), new T.Quaternion(...r), new T.Vector3(...s));
  };
  const world = i => (cache[i] ||= parent[i] === undefined ? local(i) : world(parent[i]).clone().multiply(local(i)));
  return world;
}
const decompose = m => { const p = new T.Vector3(), q = new T.Quaternion(), s = new T.Vector3(); m.decompose(p, q, s); return { p, q }; };

function retarget(rig, map, clipNames, opts = {}) {
  const rest = pose(rig, null, 0), restQ = {}, restP = {};
  for (const b of BONES) {
    const i = rig.byName[map[b]];
    if (i === undefined) continue;
    const { p, q } = decompose(rest(i));
    restQ[b] = q; restP[b] = p;
  }
  const frames = [];
  for (const cn of clipNames) {
    const clip = rig.clips[cn];
    if (!clip) throw new Error(`no clip ${cn}`);
    for (let t = 0; t <= clip.dur + 1e-6; t += 1 / FPS) {
      const world = pose(rig, clip, t), wq = {}, out = { rot: {}, hips: null };
      for (const b of BONES) {
        if (!restQ[b]) continue;
        const { p, q } = decompose(world(rig.byName[map[b]]));
        wq[b] = q.multiply(restQ[b].clone().invert()); // rotation from rest, in world = the normalized bone's world rotation
        if (b === 'hips') out.hips = p.toArray();
      }
      for (const b of BONES) {
        if (!wq[b]) continue;
        let par = PARENT[b];
        while (par && !wq[par]) par = PARENT[par];
        out.rot[b] = (par ? wq[par].clone().invert().multiply(wq[b]) : wq[b].clone()).toArray();
      }
      if (opts.pinHips) out.hips = [restP.hips.x, out.hips[1], restP.hips.z]; // in place: no drifting off screen
      frames.push(out);
    }
  }
  return { frames, restP };
}

// ── hand-keyed moves (normalized local rotations in degrees, XYZ; VRM 1.0: facing +Z, left = +X) ───
const ARMS_DOWN = { leftUpperArm: [0, 0, -72], rightUpperArm: [0, 0, 72], leftLowerArm: [0, -10, 0], rightLowerArm: [0, 10, 0] };
function keyed(keys) {
  // keys: [[time, {bone: [x, y, z]}, hipsLift], ...]; a bone not named is at rest (identity)
  const frames = [], dur = keys[keys.length - 1][0];
  const q = b => new T.Quaternion().setFromEuler(new T.Euler(...b.map(d => d * Math.PI / 180), 'XYZ'));
  for (let t = 0; t <= dur + 1e-6; t += 1 / FPS) {
    let i = 0;
    while (i < keys.length - 2 && keys[i + 1][0] < t) i++;
    const [t0, a, h0 = 0] = keys[i], [t1, b, h1 = 0] = keys[i + 1];
    const f0 = Math.min(1, Math.max(0, (t - t0) / (t1 - t0))), f = f0 * f0 * (3 - 2 * f0); // ease in/out
    const out = { rot: {}, hips: [0, 0.917 + h0 + (h1 - h0) * f, 0] };
    for (const bone of new Set([...Object.keys(a), ...Object.keys(b)])) {
      out.rot[bone] = q(a[bone] || [0, 0, 0]).slerp(q(b[bone] || [0, 0, 0]), f).toArray();
    }
    frames.push(out);
  }
  return { frames, restP: { hips: new T.Vector3(0, 0.917, 0) } };
}
const RW = (z, y) => ({ ...ARMS_DOWN, rightUpperArm: [0, 0, -40], rightLowerArm: [0, 95, z], head: [0, -8, 4], spine: [0, y, 0] });
const wave = () => keyed([[0, ARMS_DOWN], [0.45, RW(0, -4)], [0.75, RW(-25, -4)], [1.05, RW(20, -4)], [1.35, RW(-25, -4)],
  [1.65, RW(20, -4)], [2.2, ARMS_DOWN]]);
const UP = a => ({ leftUpperArm: [0, 0, a], rightUpperArm: [0, 0, -a], leftLowerArm: [0, 0, 6], rightLowerArm: [0, 0, -6], chest: [-7, 0, 0], head: [-12, 0, 0] });
const raiseArms = () => keyed([[0, ARMS_DOWN], [0.6, UP(75), 0.02], [1.9, UP(80), 0.03], [2.6, ARMS_DOWN]]);
const turnAround = () => keyed(Array.from({ length: 9 }, (_, i) => [i * 0.3, { ...ARMS_DOWN, hips: [0, i * 45, 0] }, Math.sin(i / 8 * Math.PI) * 0.02]));
const KISS = { ...ARMS_DOWN, rightUpperArm: [-60, 0, 20], rightLowerArm: [0, 120, 0], rightHand: [0, 0, -10], head: [6, 0, -6] };
const blowKiss = () => keyed([[0, ARMS_DOWN], [0.5, KISS], [0.9, KISS],
  [1.3, { ...ARMS_DOWN, rightUpperArm: [-80, 0, -30], rightLowerArm: [0, 20, 0], head: [-4, 0, 0] }], [2.0, ARMS_DOWN]]);

// ── write a .vrma (glTF binary with VRMC_vrm_animation) ──────────────────
function writeVrma(path, { frames, restP }, meta) {
  const used = BONES.filter(b => b === 'hips' || frames.some(f => f.rot[b]));
  const parentOf = b => { let p = PARENT[b]; while (p && !used.includes(p)) p = PARENT[p]; return p; };
  const nodes = [], idx = {};
  for (const b of used) {
    const p = restP[b], pp = restP[parentOf(b)];
    const tr = b === 'hips' ? [p.x, p.y, p.z] : (p && pp ? [p.x - pp.x, p.y - pp.y, p.z - pp.z] : [0, 0.05, 0]);
    idx[b] = nodes.length;
    nodes.push({ name: b, translation: tr });
  }
  for (const b of used) if (parentOf(b)) (nodes[idx[parentOf(b)]].children ||= []).push(idx[b]);
  const chunks = [], views = [], accessors = [];
  let off = 0;
  const add = (arr, type, minmax) => {
    const buf = Buffer.from(new Float32Array(arr).buffer);
    views.push({ buffer: 0, byteOffset: off, byteLength: buf.length });
    accessors.push({ bufferView: views.length - 1, componentType: 5126, count: arr.length / { SCALAR: 1, VEC3: 3, VEC4: 4 }[type], type, ...minmax });
    chunks.push(buf); off += buf.length;
    return accessors.length - 1;
  };
  const times = frames.map((_, i) => i / FPS);
  const tAcc = add(times, 'SCALAR', { min: [0], max: [times[times.length - 1]] });
  const samplers = [], channels = [];
  for (const b of used) {
    if (!frames.some(f => f.rot[b])) continue;
    samplers.push({ input: tAcc, output: add(frames.flatMap(f => f.rot[b] || [0, 0, 0, 1]), 'VEC4'), interpolation: 'LINEAR' });
    channels.push({ sampler: samplers.length - 1, target: { node: idx[b], path: 'rotation' } });
  }
  samplers.push({ input: tAcc, output: add(frames.flatMap(f => f.hips), 'VEC3'), interpolation: 'LINEAR' });
  channels.push({ sampler: samplers.length - 1, target: { node: idx.hips, path: 'translation' } });
  const bin = Buffer.concat(chunks);
  const gltf = {
    asset: { version: '2.0', generator: 'sentient-core tools/vrma/build_moves.mjs', copyright: meta.credit },
    extensionsUsed: ['VRMC_vrm_animation'],
    extensions: { VRMC_vrm_animation: { specVersion: '1.0', humanoid: { humanBones: Object.fromEntries(used.map(b => [b, { node: idx[b] }])) } } },
    scene: 0, scenes: [{ nodes: [idx.hips] }], nodes, buffers: [{ byteLength: bin.length }], bufferViews: views, accessors,
    animations: [{ name: meta.name, channels, samplers }],
  };
  let json = Buffer.from(JSON.stringify(gltf));
  json = Buffer.concat([json, Buffer.alloc((4 - json.length % 4) % 4, 0x20)]);
  const binP = Buffer.concat([bin, Buffer.alloc((4 - bin.length % 4) % 4)]);
  const head = Buffer.alloc(12); head.writeUInt32LE(0x46546c67, 0); head.writeUInt32LE(2, 4); head.writeUInt32LE(12 + 8 + json.length + 8 + binP.length, 8);
  const jh = Buffer.alloc(8); jh.writeUInt32LE(json.length, 0); jh.writeUInt32LE(0x4e4f534a, 4);
  const bh = Buffer.alloc(8); bh.writeUInt32LE(binP.length, 0); bh.writeUInt32LE(0x004e4942, 4);
  const out = Buffer.concat([head, jh, json, bh, binP]);
  writeFileSync(path, out);
  return { seconds: +(frames.length / FPS).toFixed(2), bytes: out.length };
}

const [ual1Path, ual2Path, outDir = 'sc/avatar/web/moves'] = process.argv.slice(2);
if (!ual1Path || !ual2Path) { console.error('usage: node tools/vrma/build_moves.mjs UAL1.glb UAL2.glb [OUTDIR]'); process.exit(2); }
mkdirSync(outDir, { recursive: true });
const ual1 = readGlb(ual1Path), ual2 = readGlb(ual2Path);
const Q = 'Quaternius, Universal Animation Library (CC0 1.0)', Q2 = 'Quaternius, Universal Animation Library 2 (CC0 1.0)';
const HAND = 'Keyframed for ATHENA (sentient-core), CC0';
const MOVES = [
  ['idle', () => retarget(ual1, MAP[1], ['Idle_Loop'], { pinHips: true }), Q],
  ['talk', () => retarget(ual1, MAP[1], ['Idle_Talking_Loop'], { pinHips: true }), Q],
  ['jump', () => retarget(ual1, MAP[1], ['Jump_Start', 'Jump_Loop', 'Jump_Land'], { pinHips: true }), Q],
  ['kneel', () => retarget(ual1, MAP[1], ['Fixing_Kneeling'], { pinHips: true }), Q],
  ['crouch', () => retarget(ual1, MAP[1], ['Crouch_Idle_Loop'], { pinHips: true }), Q],
  ['sit', () => retarget(ual1, MAP[1], ['Sitting_Enter', 'Sitting_Idle_Loop', 'Sitting_Idle_Loop', 'Sitting_Exit'], { pinHips: true }), Q],
  ['dance', () => retarget(ual1, MAP[1], ['Dance_Loop', 'Dance_Loop'], { pinHips: true }), Q],
  ['nod', () => retarget(ual2, MAP[2], ['Yes'], { pinHips: true }), Q2],
  ['fold-arms', () => retarget(ual2, MAP[2], ['Idle_FoldArms_Loop'], { pinHips: true }), Q2],
  ['spell', () => retarget(ual1, MAP[1], ['Spell_Simple_Enter', 'Spell_Simple_Shoot', 'Spell_Simple_Exit'], { pinHips: true }), Q],
  ['wave', wave, HAND],
  ['raise-arms', raiseArms, HAND],
  ['turn-around', turnAround, HAND],
  ['blow-kiss', blowKiss, HAND],
];
for (const [name, make, credit] of MOVES) {
  const r = writeVrma(join(outDir, `${name}.vrma`), make(), { name, credit });
  console.log(`${name.padEnd(12)} ${String(r.seconds).padStart(5)} s ${String(Math.round(r.bytes / 1024)).padStart(4)} KB  ${credit}`);
}
