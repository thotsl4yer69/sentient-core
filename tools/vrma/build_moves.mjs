// Build ATHENA's move library: VRM Animation (.vrma) files for sc/avatar/web/moves/.
//
//   node tools/vrma/build_moves.mjs UAL1.glb UAL2.glb [OUTDIR]
//
// UAL1/UAL2 are Quaternius's Universal Animation Library 1 and 2, Standard (CC0 1.0):
//   https://opengameart.org/content/universal-animation-library      (AnimationLibrary_Godot_Standard.glb)
//   https://opengameart.org/content/universal-animation-library-2    (UAL2_Standard.glb)
// Their rigs rest in a T-pose facing +Z, the VRM 1.0 / VRMA convention, so each clip is retargeted by
// taking every bone's world rotation relative to its rest (that is the normalized VRM bone's
// rotation) and writing it as a VRMA humanoid track. Every move is then put on the floor for Lillith's
// skeleton (motion.mjs groundLock), the jump is assembled from Jump_Start / Jump_Loop / Jump_Land with a
// real crouch, flight and landing (motion.mjs buildJump), and the moves with no CC0 clip (wave, raise
// arms, turn around, blow a kiss) are keyframed over the idle (motion.mjs keyedMove). Any other .vrma
// dropped into moves/ is used as is. refine_moves.mjs applies the same clean-up to existing files.
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { T, FPS, FINGERS, PARENT, BONES, readVrmSkeleton, writeVrma } from './vrma.mjs';
import { groundLock, buildJump, keyedMove, summarize, KEYED, MOTION_VERSION } from './motion.mjs';

// ── VRM humanoid ← source rigs ───────────────────────────────────────────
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

const [ual1Path, ual2Path, outDir = 'sc/avatar/web/moves'] = process.argv.slice(2);
if (!ual1Path || !ual2Path) { console.error('usage: node tools/vrma/build_moves.mjs UAL1.glb UAL2.glb [OUTDIR]'); process.exit(2); }
mkdirSync(outDir, { recursive: true });
const ual1 = readGlb(ual1Path), ual2 = readGlb(ual2Path);
const skel = readVrmSkeleton();
const Q = 'Quaternius, Universal Animation Library (CC0 1.0)', Q2 = 'Quaternius, Universal Animation Library 2 (CC0 1.0)';
const HAND = 'Keyframed for ATHENA (sentient-core), CC0';
const r1 = (...clips) => groundLock(retarget(ual1, MAP[1], clips, { pinHips: true }), skel);
const r2 = (...clips) => groundLock(retarget(ual2, MAP[2], clips, { pinHips: true }), skel);
function jump() {
  const part = name => retarget(ual1, MAP[1], [name], { pinHips: true });
  const start = part('Jump_Start'), loop = part('Jump_Loop'), land = part('Jump_Land');
  return buildJump({ start: start.frames, loop: loop.frames, land: land.frames }, start.restP, skel);
}
const built = {};
const MOVES = [
  ['idle', () => r1('Idle_Loop'), Q],
  ['talk', () => r1('Idle_Talking_Loop'), Q],
  ['jump', jump, Q],
  ['kneel', () => r1('Fixing_Kneeling'), Q],
  ['crouch', () => r1('Crouch_Idle_Loop'), Q],
  ['sit', () => r1('Sitting_Enter', 'Sitting_Idle_Loop', 'Sitting_Idle_Loop', 'Sitting_Exit'), Q],
  ['dance', () => r1('Dance_Loop', 'Dance_Loop'), Q],
  ['nod', () => r2('Yes'), Q2],
  ['fold-arms', () => r2('Idle_FoldArms_Loop'), Q2],
  ['spell', () => r1('Spell_Simple_Enter', 'Spell_Simple_Shoot', 'Spell_Simple_Exit'), Q],
  ...Object.entries(KEYED).map(([name, def]) => [name, () => keyedMove(def, built.idle, skel), HAND]),
];
for (const [name, make, credit] of MOVES) {
  const move = built[name] = make();
  const extras = { athenaMotion: MOTION_VERSION, ...(move.phases ? { phases: summarize(move.phases) } : {}) };
  const r = writeVrma(join(outDir, `${name}.vrma`), move, { name, credit, extras });
  console.log(`${name.padEnd(12)} ${String(r.seconds).padStart(5)} s ${String(Math.round(r.bytes / 1024)).padStart(4)} KB  ${credit}`);
}
