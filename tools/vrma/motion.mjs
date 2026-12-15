// Motion clean-up and hand-keyed moves for ATHENA's move library (see vrma.mjs for the frame format).
//
//   groundLock   keeps her on the floor: no foot through it, no hovering (hips height only)
//   buildJump    a real jump from Quaternius's Jump_Start / Jump_Loop / Jump_Land: crouch, push off,
//                a ballistic flight, a landing that absorbs the fall, standing again
//   keyedMove    a hand-keyed move layered on the idle clip: keys blend in from idle and back out,
//                smooth (Hermite) curves through the keys, idle's fingers and legs where not keyed
//   KEYED        wave, raise arms, turn around, blow a kiss
import { T, FPS, fk, clearance } from './vrma.mjs';

/** asset.extras.athenaMotion of a move that has been through this file's clean-up */
export const MOTION_VERSION = 2;
const G = 9.81; // m/s², in the avatar's units (VRoid avatars are life size, metres)
const clamp01 = x => Math.min(1, Math.max(0, x));
export const smooth = x => { x = clamp01(x); return x * x * x * (x * (x * 6 - 15) + 10); }; // smootherstep
const easeInOut = x => 0.5 - 0.5 * Math.cos(Math.PI * clamp01(x));
const easeIn = x => 1 - Math.cos(Math.PI / 2 * clamp01(x));
const easeOut = x => Math.sin(Math.PI / 2 * clamp01(x));
const quat = a => new T.Quaternion(...a);

// ── poses ────────────────────────────────────────────────────────────────
export function blendPose(a, b, w) {
  if (w <= 0) return clonePose(a);
  if (w >= 1) return clonePose(b);
  const rot = {};
  for (const k of new Set([...Object.keys(a.rot), ...Object.keys(b.rot)])) {
    rot[k] = quat(a.rot[k] || [0, 0, 0, 1]).slerp(quat(b.rot[k] || [0, 0, 0, 1]), w).toArray();
  }
  return { rot, hips: a.hips.map((v, i) => v + (b.hips[i] - v) * w) };
}
export const clonePose = p => ({ rot: Object.fromEntries(Object.entries(p.rot).map(([k, v]) => [k, [...v]])), hips: [...p.hips] });
/** The pose at a fractional frame index (clamped to the clip). */
export function poseAt(frames, i) {
  const n = frames.length - 1, x = Math.min(n, Math.max(0, i)), a = Math.floor(x), b = Math.min(n, a + 1);
  return blendPose(frames[a], frames[b], x - a);
}

const ARMS = ['leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand', 'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand'];
const isFinger = b => /Thumb|Index|Middle|Ring|Little/.test(b);
/** Finger tracks low-passed (retargeted thumbs can flip 30-50° in one frame where clips meet). */
export function smoothFingers(frames, passes = 3) {
  for (let n = 0; n < passes; n++) {
    const prev = frames.map(f => ({ ...f.rot }));
    frames.forEach((f, i) => {
      if (i === 0 || i === frames.length - 1) return;
      for (const b of Object.keys(f.rot)) {
        if (!isFinger(b) || !prev[i - 1][b] || !prev[i + 1][b]) continue;
        const mid = quat(prev[i - 1][b]).slerp(quat(prev[i + 1][b]), 0.5);
        f.rot[b] = quat(prev[i][b]).slerp(mid, 0.5).toArray();
      }
    });
  }
  return frames;
}

// ── on the floor ─────────────────────────────────────────────────────────
/** Raise or lower the hips of every frame (except those in `skip`) so her lowest point rests on the floor. */
export function groundLock(move, skel, skip = new Set()) {
  const restY = move.restP.hips.y;
  move.frames.forEach((f, i) => {
    if (skip.has(i)) return;
    const { W, scale } = fk(skel, f, restY);
    f.hips[1] -= clearance(skel, W) / scale;
  });
  return move;
}

/**
 * Pick source positions so the hips follow a height curve: pose(src) is a pose for a source position,
 * src running a..b; heights(u) gives the wanted grounded hips height (avatar units) for u in 0..1 over
 * n frames. The source's own height along a..b is made monotonic, then inverted.
 */
function byHeight(pose, a, b, height, n, wanted) {
  const steps = 200, src = [], h = [];
  for (let k = 0; k <= steps; k++) { src.push(a + (b - a) * k / steps); h.push(height(pose(src[k]))); }
  const up = h[steps] >= h[0];
  for (let k = 1; k <= steps; k++) h[k] = up ? Math.max(h[k], h[k - 1]) : Math.min(h[k], h[k - 1]);
  const out = [];
  let at = a;
  for (let k = 1; k <= n; k++) {
    const y = h[0] + (h[steps] - h[0]) * wanted(k / n);
    let j = 1;
    while (j < steps && (up ? h[j] < y : h[j] > y)) j++;
    const span = h[j] - h[j - 1], f = Math.abs(span) < 1e-9 ? 1 : (y - h[j - 1]) / span;
    at = src[j - 1] + (src[j] - src[j - 1]) * clamp01(f);
    out.push(pose(at));
  }
  out.at = at; // the source position it ended on
  return out;
}

// ── the jump ─────────────────────────────────────────────────────────────
/**
 * Split the jump.vrma that build_moves.mjs used to write (Jump_Start, Jump_Loop and Jump_Land run
 * back to back) into its three clips: Jump_Start rises from a crouch to standing in a few frames,
 * Jump_Land begins where the hips leap up to the touch-down pose.
 */
export function splitOldJump(frames) {
  const y = frames.map(f => f.hips[1]), top = Math.max(...y.slice(0, 10));
  const startEnd = y.findIndex(v => v >= top - 0.01);
  let landStart = -1;
  for (let i = Math.max(30, startEnd + 2); i < y.length; i++) if (y[i] - y[i - 1] > 0.04) { landStart = i; break; }
  if (startEnd < 1 || startEnd > 8 || landStart < 0) throw new Error('jump.vrma does not look like Jump_Start + Jump_Loop + Jump_Land');
  return { start: frames.slice(0, startEnd + 1), loop: frames.slice(startEnd + 1, landStart), land: frames.slice(landStart) };
}

/**
 * Build the jump. start / loop / land are frame lists from the same rig (restP), already retargeted.
 * height: how far the hips rise above the take-off point, in metres; landDepth: how much of Jump_Land's
 * squat to keep (also for the crouch before take-off); tuckAmount: how much of Jump_Loop's knees-up tuck;
 * armsIn: how far the arms come back in from Jump_Loop's arms-out flight pose.
 * Returns { frames, restP, air } where air is the set of airborne frame indices.
 */
export function buildJump({ start, loop, land }, restP, skel, { height = 0.3, landDepth = 0.6, tuckAmount = 0.5, armsIn = 0.5 } = {}) {
  const restY = restP.hips.y;
  const groundedY = f => { const { W, scale } = fk(skel, f, restY); return f.hips[1] * scale - clearance(skel, W); }; // avatar units
  // landing: touch-down (0), the deepest point of the crouch, standing again, the settled end
  const ly = land.map(f => f.hips[1]);
  let deep = 0;
  for (let i = 1; i < Math.min(land.length, 20); i++) if (ly[i] < ly[deep]) deep = i;
  const end = land[land.length - 1];
  let stand = land.length - 1;
  for (let i = deep + 1; i < land.length; i++) if (ly[i] >= ly[land.length - 1] - 0.004) { stand = i; break; }
  // a hop doesn't need Jump_Land's full squat: pull the crouch partway back toward standing, most at
  // the deepest point (landDepth 1 = Jump_Land's own squat)
  const soften = (f, i) => blendPose(f, end, (1 - landDepth) * (i <= deep ? smooth(i / Math.max(1, deep)) : 1 - smooth((i - deep) / Math.max(1, stand - deep))));
  const out = [];

  // 1. anticipation: from standing, bend down into the take-off crouch (Jump_Land's recovery, reversed)
  const nA = Math.round(0.5 * FPS);
  for (let k = 0; k < nA; k++) {
    const u = k / (nA - 1), src = stand - easeInOut(u) * (stand - deep);
    out.push({ ...blendPose(soften(poseAt(land, src), src), start[0], smooth((u - 0.4) / 0.6)), phase: 'crouch' });
  }
  // 2. push-off: legs extend, speeding up (Jump_Start), timed so the hips leave the floor at the
  // speed the flight starts with (no jerk at take-off)
  const crouchY = groundedY(out[out.length - 1]), y0 = groundedY(start[start.length - 1]), y1 = groundedY(land[0]);
  const top = Math.max(y0, y1) + height, v0 = Math.sqrt(2 * G * (top - y0)), v1 = Math.sqrt(2 * G * (top - y1));
  const nP = Math.max(4, Math.round(Math.PI / 2 * Math.max(0.05, y0 - crouchY) / v0 * FPS));
  for (const f of byHeight(s => poseAt(start, s), 0, start.length - 1, groundedY, nP, easeIn)) out.push({ ...f, phase: 'push' });
  // 3. flight: tuck (Jump_Loop's first 0.3 s), then reach for the floor (Jump_Land's touch-down pose)
  const tAir = (v0 + v1) / G, nF = Math.max(6, Math.round(tAir * FPS));
  const tuck = Math.min(loop.length - 1, Math.round(0.3 * FPS)), takeoff = start[start.length - 1];
  const airIdx = new Set(), airY = {};
  for (let k = 1; k < nF; k++) {
    const u = k / nF, t = u * tAir;
    const tucked = blendPose(poseAt(loop, easeInOut(u / 0.5) * tuck), land[0], 1 - tuckAmount);
    const p = blendPose(tucked, land[0], smooth((u - 0.5) / 0.5));
    // Jump_Loop flings the arms out level (a star jump): keep them nearer her sides
    for (const b of ARMS) if (p.rot[b] && takeoff.rot[b]) p.rot[b] = quat(p.rot[b]).slerp(quat(takeoff.rot[b]), armsIn).toArray();
    airIdx.add(out.length);
    airY[out.length] = y0 + v0 * t - G * t * t / 2;
    out.push({ ...p, phase: 'air' });
  }
  // 4. landing: absorb the fall: the hips keep the touch-down speed at first and slow to a stop at the
  // deepest point (the squat slows down, it doesn't speed up), then she stands
  const landPose = s => soften(poseAt(land, s), s);
  const drop = Math.max(0.05, y1 - groundedY(landPose(deep)));
  const nL = Math.max(4, Math.round(Math.PI / 2 * drop / v1 * FPS));
  out.push({ ...landPose(0), phase: 'land' });
  const fall = byHeight(landPose, 0, deep, groundedY, nL, easeOut);
  for (const f of fall) out.push({ ...f, phase: 'land' });
  for (let i = Math.floor(fall.at) + 1; i < land.length; i++) out.push({ ...soften(land[i], i), phase: 'land' });

  const frames = smoothFingers(out.map(({ rot, hips }) => ({ rot, hips: [...hips] })));
  const move = groundLock({ frames, restP }, skel, airIdx);
  for (const i of airIdx) {
    const f = frames[i], { W, scale } = fk(skel, { ...f, hips: [f.hips[0], airY[i] / (skel.pos.hips.y / restY), f.hips[2]] }, restY);
    const lift = Math.max(0, -clearance(skel, W)); // never through the floor while airborne
    f.hips[1] = (airY[i] + lift) / scale;
  }
  return { ...move, air: airIdx, phases: out.map(f => f.phase) };
}

// ── hand-keyed moves, layered on idle ────────────────────────────────────
const D2R = Math.PI / 180;
const eulerQ = e => new T.Quaternion().setFromEuler(new T.Euler(e[0] * D2R, e[1] * D2R, e[2] * D2R, 'XYZ'));

/** Hermite curve through keys [[t, [..]|null], ...] (null = idle's own value). Returns {value, weight} at t. */
function curve(keys, t) {
  let i = 0;
  while (i < keys.length - 2 && keys[i + 1][0] <= t) i++;
  const [t0, a] = keys[i], [t1, b] = keys[i + 1];
  const u = clamp01((t - t0) / (t1 - t0));
  if (!a && !b) return { value: null, weight: 0 };
  if (!a) return { value: b, weight: smooth(u) };
  if (!b) return { value: a, weight: 1 - smooth(u) };
  const tan = j => {
    const p = keys[j - 1], n = keys[j + 1];
    if (!p || !n || !p[1] || !n[1]) return a.map(() => 0);
    return keys[j][1].map((_, c) => (n[1][c] - p[1][c]) / (n[0] - p[0]));
  };
  const m0 = tan(i), m1 = tan(i + 1), h = t1 - t0, u2 = u * u, u3 = u2 * u;
  const value = a.map((_, c) => (2 * u3 - 3 * u2 + 1) * a[c] + (u3 - 2 * u2 + u) * h * m0[c] + (-2 * u3 + 3 * u2) * b[c] + (u3 - u2) * h * m1[c]);
  return { value, weight: 1 };
}

/**
 * A hand-keyed move on top of the idle clip.
 * def: { dur, bones: { bone: [[t, [x, y, z] degrees | null], ...] }, hips: [[t, [dx, dy, dz] metres | null], ...] }
 * Bone keys are normalized local rotations (Euler XYZ; VRM 1.0: facing +Z, her left +X); null = idle's.
 * hips keys move her sideways or forward from where idle has her (her height comes from the legs: with
 * skel, the move is put on the floor). Every track should start and end on null, so the move leaves
 * idle and comes back to it without a jump.
 */
export function keyedMove(def, idle, skel = null) {
  const frames = [], n = Math.round(def.dur * FPS), idleDur = (idle.frames.length - 1) / FPS;
  for (let k = 0; k <= n; k++) {
    const t = k / FPS, base = poseAt(idle.frames, ((t % idleDur) / idleDur) * (idle.frames.length - 1));
    const rot = { ...base.rot };
    for (const [bone, keys] of Object.entries(def.bones)) {
      const { value, weight } = curve(keys, t);
      if (!value) continue;
      rot[bone] = quat(base.rot[bone] || [0, 0, 0, 1]).slerp(eulerQ(value), weight).toArray();
    }
    const hips = [...base.hips];
    if (def.hips) {
      const { value, weight } = curve(def.hips, t);
      if (value) value.forEach((v, c) => { hips[c] += v * weight; }); // clip units ≈ metres
    }
    frames.push({ rot, hips });
  }
  const move = { frames, restP: idle.restP };
  return skel ? groundLock(move, skel) : move;
}

// ── the keyed moves ──────────────────────────────────────────────────────
// Angles were checked with tools/vrma/preview.mjs (where the hands end up, which way the palm faces).
const wavePose = (fore, hand) => ({
  rightUpperArm: [0, 18, 12], rightLowerArm: [0, 0, fore], rightHand: [-75, 0, hand],
  rightShoulder: [0, 0, -6], chest: [0, 0, -2], upperChest: [0, -4, -2], head: [2, -4, 6], neck: [0, -3, 3],
});
const waveKeys = (bone, fallback) => {
  const at = [[0.42, -100, 0], [0.68, -82, -18], [0.96, -120, 16], [1.24, -82, -18], [1.52, -120, 16], [1.78, -98, -4]];
  return [[0, null], ...at.map(([t, f, h]) => [t, wavePose(f, h)[bone] ?? fallback]), [2.45, null]];
};
const WAVE_BONES = Object.keys(wavePose(0, 0));
export const wave = {
  dur: 2.5,
  bones: Object.fromEntries(WAVE_BONES.map(b => [b, waveKeys(b)])),
  hips: [[0, null], [0.5, [0.012, 0, 0]], [1.8, [0.012, 0, 0]], [2.45, null]], // weight onto her left foot
};

// a big stretch: a small dip, arms sweep up with the elbows trailing, up on her toes at the top,
// then the arms float back down
const up = (a, lean, elbow, knee, toes) => ({
  leftUpperArm: [0, -12, a], rightUpperArm: [0, 12, -a], leftLowerArm: [0, -elbow, 0], rightLowerArm: [0, elbow, 0],
  leftHand: [0, 0, 8], rightHand: [0, 0, -8], spine: [-lean * 0.3, 0, 0], chest: [-lean * 0.4, 0, 0], upperChest: [-lean * 0.3, 0, 0],
  head: [-lean * 0.8, 0, 0],
  leftUpperLeg: [-knee, 0, 0], rightUpperLeg: [-knee, 0, 0], leftLowerLeg: [knee * 2, 0, 0], rightLowerLeg: [knee * 2, 0, 0],
  leftFoot: [toes - knee, 0, 0], rightFoot: [toes - knee, 0, 0],
});
const UP_BONES = Object.keys(up(0, 0, 0, 0, 0));
const upKeys = b => [[0, null], [0.3, up(-50, -4, 25, 9, 0)[b]], [0.95, up(76, 10, 10, 0, 14)[b]], [1.45, up(84, 14, 4, 0, 18)[b]],
  [1.9, up(80, 11, 10, 0, 12)[b]], [2.35, up(-40, 2, 28, 3, 0)[b]], [2.8, null]];
export const raiseArms = {
  dur: 2.85,
  bones: Object.fromEntries(UP_BONES.map(b => [b, upKeys(b)])),
};

// a full turn on the spot: she winds up the other way, spins (hips lead, head looks back then
// whips round), arms lift a little with the spin, and she settles facing the camera again
const spin = (hipsY, chestY, headY, arms, lift) => ({
  hips: [0, hipsY, 0], chest: [0, chestY, 0], head: [0, headY, 0],
  leftUpperArm: [0, -8, -72 + arms], rightUpperArm: [0, 8, 72 - arms], leftLowerArm: [0, -15, 0], rightLowerArm: [0, 15, 0],
  leftUpperLeg: [-lift, 0, 0], rightUpperLeg: [-lift, 0, 0], leftLowerLeg: [lift * 2, 0, 0], rightLowerLeg: [lift * 2, 0, 0],
  leftFoot: [-lift, 0, 0], rightFoot: [-lift, 0, 0],
});
const SPIN_BONES = Object.keys(spin(0, 0, 0, 0, 0));
const spinKeys = b => [[0, null], [0.35, spin(-18, -10, 6, 4, 3)[b]], [0.8, spin(70, 12, -35, 18, 0)[b]],
  [1.25, spin(200, 14, -10, 24, 0)[b]], [1.65, spin(318, 8, 28, 18, 0)[b]], [2.0, spin(362, -2, 4, 6, 2)[b]],
  [2.3, spin(360, 0, 0, 0, 0)[b]], [2.6, null]];
export const turnAround = {
  dur: 2.65,
  bones: Object.fromEntries(SPIN_BONES.map(b => [b, spinKeys(b)])),
};

// hand to her lips, a beat, then the kiss sent toward the camera with the arm opening out
const kiss = {
  lips: { rightUpperArm: [-14, 62, 52], rightLowerArm: [0, 128, 0], rightHand: [0, -18, -20], head: [6, -6, -6], neck: [3, 0, -3], upperChest: [0, -4, 0] },
  send: { rightUpperArm: [-30, 70, 0], rightLowerArm: [0, 25, 0], rightHand: [0, 0, 10], head: [-5, 0, -3], neck: [-2, 0, 0], upperChest: [-3, -6, 0] },
};
const KISS_BONES = Object.keys(kiss.lips);
const kissKeys = b => [[0, null], [0.55, kiss.lips[b]], [0.95, kiss.lips[b]], [1.35, kiss.send[b]], [1.7, kiss.send[b]], [2.35, null]];
export const blowKiss = {
  dur: 2.4,
  bones: Object.fromEntries(KISS_BONES.map(b => [b, kissKeys(b)])),
  hips: [[0, null], [1.35, [0, 0, 0.012]], [2.35, null]], // she leans into the kiss
};

export const KEYED = { wave, 'raise-arms': raiseArms, 'turn-around': turnAround, 'blow-kiss': blowKiss };

/** ['crouch', 'crouch', 'push', ...] -> { crouch: [0, 14], push: [15, 20], ... } (first and last frame) */
export function summarize(phases) {
  const out = {};
  phases.forEach((p, i) => { (out[p] ||= [i, i])[1] = i; });
  return out;
}
