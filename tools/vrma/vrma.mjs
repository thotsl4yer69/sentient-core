// Shared VRM Animation (.vrma) helpers for ATHENA's move tools: the VRM humanoid bone tree, reading
// and writing .vrma files, a VRM's rest skeleton and forward kinematics on it.
//
// A move is { frames, restP } at FPS frames a second. Each frame is
//   { rot: { bone: [x, y, z, w] }, hips: [x, y, z] }
// where rot holds normalized VRM bone rotations (local, relative to the T-pose rest; VRM 1.0 axes:
// she faces +Z, her left is +X, up is +Y) and hips is the hips position in the clip's own units.
// restP.hips is the clip's rest hips position: three-vrm-animation scales hips motion by
// (the avatar's rest hips height / restP.hips.y), so a clip fits any avatar's size.
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const T = await import(pathToFileURL(fileURLToPath(new URL('../../sc/avatar/web/vendor/three/three.module.min.js', import.meta.url))).href);
export const FPS = 30;
export const LILLITH = fileURLToPath(new URL('../../sc/avatar/web/models/lillith.vrm', import.meta.url));

export const FINGERS = [['Thumb', 'thumb', ['Metacarpal', 'Proximal', 'Distal']], ['Index', 'index', ['Proximal', 'Intermediate', 'Distal']],
  ['Middle', 'middle', ['Proximal', 'Intermediate', 'Distal']], ['Ring', 'ring', ['Proximal', 'Intermediate', 'Distal']],
  ['Little', 'pinky', ['Proximal', 'Intermediate', 'Distal']]];

// VRM humanoid parents (the VRMA node tree, and what "local" means for each rotation)
export const PARENT = {
  spine: 'hips', chest: 'spine', upperChest: 'chest', neck: 'upperChest', head: 'neck',
  leftShoulder: 'upperChest', leftUpperArm: 'leftShoulder', leftLowerArm: 'leftUpperArm', leftHand: 'leftLowerArm',
  rightShoulder: 'upperChest', rightUpperArm: 'rightShoulder', rightLowerArm: 'rightUpperArm', rightHand: 'rightLowerArm',
  leftUpperLeg: 'hips', leftLowerLeg: 'leftUpperLeg', leftFoot: 'leftLowerLeg', leftToes: 'leftFoot',
  rightUpperLeg: 'hips', rightLowerLeg: 'rightUpperLeg', rightFoot: 'rightLowerLeg', rightToes: 'rightFoot',
};
for (const side of ['left', 'right']) {
  for (const [f, , names] of FINGERS) names.forEach((n, i) => { PARENT[`${side}${f}${n}`] = i ? `${side}${f}${names[i - 1]}` : `${side}Hand`; });
}
export const BONES = ['hips', ...Object.keys(PARENT)];

// ── GLB ──────────────────────────────────────────────────────────────────
function readGlbFile(path) {
  const b = readFileSync(path);
  if (b.readUInt32LE(0) !== 0x46546c67) throw new Error(`${path} is not a GLB`);
  const jl = b.readUInt32LE(12), j = JSON.parse(b.slice(20, 20 + jl).toString());
  const binStart = 20 + jl + 8, bin = b.slice(binStart, binStart + b.readUInt32LE(20 + jl));
  const acc = i => {
    const a = j.accessors[i], v = j.bufferViews[a.bufferView], n = { SCALAR: 1, VEC3: 3, VEC4: 4 }[a.type];
    if (a.componentType !== 5126) throw new Error(`${path}: accessor ${i} is not float`);
    const off = bin.byteOffset + (v.byteOffset || 0) + (a.byteOffset || 0);
    return new Float32Array(bin.buffer.slice(off, off + a.count * n * 4));
  };
  return { j, acc };
}

function nodeWorld(j) {
  const parent = {};
  j.nodes.forEach((x, i) => (x.children || []).forEach(c => { parent[c] = i; }));
  const cache = {};
  const world = i => {
    if (cache[i]) return cache[i];
    const x = j.nodes[i];
    const m = x.matrix ? new T.Matrix4().fromArray(x.matrix)
      : new T.Matrix4().compose(new T.Vector3(...(x.translation || [0, 0, 0])), new T.Quaternion(...(x.rotation || [0, 0, 0, 1])), new T.Vector3(...(x.scale || [1, 1, 1])));
    return (cache[i] = parent[i] === undefined ? m : world(parent[i]).clone().multiply(m));
  };
  return { world, parent };
}

/** A VRM's rest skeleton: each humanoid bone's world position, in VRM 1.0 axes (a VRM 0.x is turned to face +Z). */
export function readVrmSkeleton(path = LILLITH) {
  const { j } = readGlbFile(path);
  const { world } = nodeWorld(j);
  const v0 = j.extensions?.VRM, v1 = j.extensions?.VRMC_vrm;
  const bones = v0 ? Object.fromEntries(v0.humanoid.humanBones.map(h => [h.bone, h.node]))
    : v1 ? Object.fromEntries(Object.entries(v1.humanoid.humanBones).map(([k, v]) => [k, v.node])) : null;
  if (!bones) throw new Error(`${path} is not a VRM`);
  const pos = {};
  for (const [b, n] of Object.entries(bones)) {
    const p = new T.Vector3().setFromMatrixPosition(world(n));
    if (v0) { p.x = -p.x; p.z = -p.z; }
    pos[b] = p;
  }
  const ground = Math.min(pos.leftFoot.y, pos.rightFoot.y, pos.leftToes?.y ?? 9, pos.rightToes?.y ?? 9);
  return { pos, ground };
}

/** Read a .vrma (as written by writeVrma: one animation, LINEAR, one shared time axis). */
export function readVrma(path) {
  const { j, acc } = readGlbFile(path);
  const hb = j.extensions?.VRMC_vrm_animation?.humanoid?.humanBones;
  if (!hb) throw new Error(`${path} is not a VRM animation`);
  const nodeBone = {};
  for (const [b, { node }] of Object.entries(hb)) nodeBone[node] = b;
  const an = j.animations[0], rot = {};
  let times = null, hips = null;
  for (const ch of an.channels) {
    const s = an.samplers[ch.sampler], b = nodeBone[ch.target.node];
    if (!b) continue;
    const t = acc(s.input);
    if (times && t.length !== times.length) throw new Error(`${path}: tracks have different key counts`);
    times = t;
    if (ch.target.path === 'rotation') rot[b] = acc(s.output);
    else if (ch.target.path === 'translation' && b === 'hips') hips = acc(s.output);
  }
  const hipsRest = j.nodes[hb.hips.node].translation || [0, 0, 0];
  const frames = [];
  for (let i = 0; i < times.length; i++) {
    const r = {};
    for (const b in rot) r[b] = Array.from(rot[b].subarray(i * 4, i * 4 + 4));
    frames.push({ rot: r, hips: hips ? Array.from(hips.subarray(i * 3, i * 3 + 3)) : [...hipsRest] });
  }
  const restP = {};
  const { world } = nodeWorld(j);
  for (const [b, { node }] of Object.entries(hb)) restP[b] = new T.Vector3().setFromMatrixPosition(world(node));
  return { frames, restP, meta: { name: an.name, credit: j.asset?.copyright || '', extras: j.asset?.extras || {} } };
}

/** Write a move as a .vrma (glTF binary with VRMC_vrm_animation). */
export function writeVrma(path, { frames, restP }, meta) {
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
  const asset = { version: '2.0', generator: 'sentient-core tools/vrma', copyright: meta.credit };
  if (meta.extras && Object.keys(meta.extras).length) asset.extras = meta.extras;
  const gltf = {
    asset,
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
  return { seconds: +((frames.length - 1) / FPS).toFixed(2), bytes: out.length };
}

// ── forward kinematics on a VRM's normalized skeleton ─────────────────────
const BODY = BONES.filter(b => !/Thumb|Index|Middle|Ring|Little/.test(b));
/** World position (W) and world rotation (Q) of each body bone for one frame, in the avatar's units. */
export function fk(skel, frame, restHipsY) {
  const { pos } = skel, scale = pos.hips.y / restHipsY, W = {}, Q = {};
  for (const b of BODY) {
    if (!pos[b]) continue;
    const r = frame.rot[b] ? new T.Quaternion(...frame.rot[b]) : new T.Quaternion();
    if (b === 'hips') { Q.hips = r; W.hips = new T.Vector3(...frame.hips).multiplyScalar(scale); continue; }
    let p = PARENT[b];
    while (p && !pos[p]) p = PARENT[p];
    Q[b] = Q[p].clone().multiply(r);
    W[b] = W[p].clone().add(pos[b].clone().sub(pos[p]).applyQuaternion(Q[p]));
  }
  return { W, Q, scale };
}

// Points that can touch the floor, and how far above the floor each sits when it does (avatar units):
// the ankle and the toe joints at their rest height, a knee at about half the leg's thickness.
export const KNEE_RADIUS = 0.055;
/** How far her lowest contact point is above the floor (negative: through it). */
export function clearance(skel, W) {
  const { pos } = skel;
  let lo = Infinity;
  for (const s of ['left', 'right']) {
    lo = Math.min(lo, W[`${s}Foot`].y - pos[`${s}Foot`].y);
    if (W[`${s}Toes`]) lo = Math.min(lo, W[`${s}Toes`].y - pos[`${s}Toes`].y);
    lo = Math.min(lo, W[`${s}LowerLeg`].y - KNEE_RADIUS - skel.ground);
  }
  return lo;
}
