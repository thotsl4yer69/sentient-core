// Motion clean-up and hand-keyed moves for ATHENA's move library (see vrma.mjs for the frame format).
//
//   groundLock   keeps her on the floor: no foot through it, no hovering (hips height only)
//   buildJump    a real jump from Quaternius's Jump_Start / Jump_Loop / Jump_Land: crouch, push off,
//                a ballistic flight, a landing that absorbs the fall, standing again
//   upright      sit her back up on a move that hunches over (the kneel)
//   keyedMove    a hand-keyed move layered on the idle clip: keys blend in from idle and back out,
//                smooth (Hermite) curves through the keys, idle's fingers and legs where not keyed
//   KEYED        wave, raise arms, turn around, blow a kiss, nod, cast a spell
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

// ── posture ──────────────────────────────────────────────────────────────
const lateral = (deg) => new T.Quaternion().setFromAxisAngle(new T.Vector3(1, 0, 0), deg * Math.PI / 180);
/**
 * Sit her up on a move that bends low (Quaternius's kneel hunches over her knee, head hanging):
 * the lower she is, the more her back is straightened toward `lean` degrees forward and her head
 * lifted toward `look` degrees down (idle's own), spread over spine, chest, upper chest, neck and
 * head. Legs and hips are untouched, so she stays on the floor.
 */
export function upright(move, skel, { lean = 8, look = 14 } = {}) {
  const restY = move.restP.hips.y, standY = move.frames[0].hips[1];
  const lowY = Math.min(...move.frames.map(f => f.hips[1]));
  const measure = f => {
    const { W, Q } = fk(skel, f, restY);
    const torso = W.neck.clone().sub(W.hips), face = new T.Vector3(0, 0, 1).applyQuaternion(Q.head);
    return { lean: Math.atan2(torso.z, torso.y) * 180 / Math.PI, look: Math.atan2(-face.y, Math.hypot(face.x, face.z)) * 180 / Math.PI };
  };
  const turn = (f, bone, deg) => { f.rot[bone] = lateral(-deg).multiply(quat(f.rot[bone] || [0, 0, 0, 1])).toArray(); };
  for (const f of move.frames) {
    const depth = smooth((standY - f.hips[1]) / Math.max(1e-6, standY - lowY));
    if (depth <= 0) continue;
    const back = Math.max(0, measure(f).lean - lean) * depth;
    turn(f, 'spine', 0.4 * back); turn(f, 'chest', 0.3 * back); turn(f, 'upperChest', 0.3 * back);
    const head = Math.max(0, measure(f).look - look) * depth;
    turn(f, 'neck', 0.4 * head); turn(f, 'head', 0.6 * head);
  }
  return move;
}

/** A held pose clip (it starts and ends already down, like Quaternius's crouch) gets a way in from
 *  standing and a way back up, so the page doesn't drop her into it in a 0.35 s cross-fade. */
export function easeInOutOf(move, idle, { down = 0.95, up = 0.9 } = {}) {
  const stand = idle.frames[0], first = move.frames[0], last = move.frames[move.frames.length - 1];
  const n1 = Math.round(down * FPS), n2 = Math.round(up * FPS);
  const into = Array.from({ length: n1 }, (_, i) => blendPose(stand, first, easeInOut(i / n1)));
  const out = Array.from({ length: n2 }, (_, i) => blendPose(last, stand, easeInOut((i + 1) / n2)));
  move.frames = [...into, ...move.frames, ...out];
  return move;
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
// Angles were checked with tools/vrma/hands.mjs (where the fingertips end up, how far the elbow bends,
// which way the palm faces) and drawn on both avatars. The left and right arms of idle are not mirror
// images, so two-handed poses are keyed per side rather than mirrored.
// an open hand: idle's fingers are curled into a loose fist, which reads wrong for a wave, a kiss or a
// spell. Fingers curl about Z (her right hand +Z, her left -Z); `curl` degrees per joint, thumb left to idle.
const FINGER_JOINTS = ['Index', 'Middle', 'Ring', 'Little'].flatMap(f => ['Proximal', 'Intermediate', 'Distal'].map(j => f + j));
const openHand = (side, curl = 6) => Object.fromEntries(FINGER_JOINTS.map(j => [`${side}${j}`, [0, 0, side === 'right' ? curl : -curl]]));
const wavePose = (fore, hand) => ({
  rightUpperArm: [0, 18, 12], rightLowerArm: [0, 0, fore], rightHand: [-75, 0, hand],
  rightShoulder: [0, 0, -6], chest: [0, 0, -2], upperChest: [0, -4, -2], head: [2, -4, 6], neck: [0, -3, 3],
  ...openHand('right', 4),
});
const waveKeys = (bone, fallback) => {
  const at = [[0.42, -100, 0], [0.68, -82, -18], [0.96, -120, 16], [1.24, -82, -18], [1.52, -120, 16], [1.78, -98, -4]];
  // then the arm comes down with the elbow still folded, so the hand doesn't swing out to her side
  const down = { ...wavePose(-110, 0), rightUpperArm: [0, 30, 45] };
  return [[0, null], ...at.map(([t, f, h]) => [t, wavePose(f, h)[bone] ?? fallback]), [2.1, down[bone]], [2.55, null]];
};
const WAVE_BONES = Object.keys(wavePose(0, 0));
export const wave = {
  dur: 2.6,
  bones: Object.fromEntries(WAVE_BONES.map(b => [b, waveKeys(b)])),
  hips: [[0, null], [0.5, [0.012, 0, 0]], [1.8, [0.012, 0, 0]], [2.55, null]], // weight onto her left foot
};

// a big stretch: a small dip, arms sweep up with the elbows trailing, up on her toes at the top,
// then the arms float back down
const up = (a, lean, elbow, knee, toes) => ({
  leftUpperArm: [0, 2, a], rightUpperArm: [0, 12, -a], leftLowerArm: [0, -elbow, 0], rightLowerArm: [0, elbow, 0],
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

// hand to her lips, a beat, then the kiss sent toward the camera: the hand opens out low and
// forward, palm up, elbow still bent (fingertips below her shoulder, never a raised straight arm),
// and drifts down as she lets it go
const kiss = {
  lips: { rightUpperArm: [-30, 70, 60], rightLowerArm: [-30, 135, 0], rightHand: [-60, 0, 0], head: [6, -6, -6], neck: [3, 0, -3], upperChest: [0, -4, 0], ...openHand('right', 12) },
  send: { rightUpperArm: [-30, 90, 62], rightLowerArm: [-90, 45, 0], rightHand: [-60, 0, 0], head: [-3, 0, -3], neck: [-1, 0, 0], upperChest: [-2, -6, 0], ...openHand('right', 4) },
  drift: { rightUpperArm: [-15, 70, 70], rightLowerArm: [-60, 75, 0], rightHand: [-60, 0, 0], head: [-2, 0, -2], neck: [0, 0, 0], upperChest: [-1, -3, 0], ...openHand('right', 10) },
};
const KISS_BONES = Object.keys(kiss.lips);
const kissKeys = b => [[0, null], [0.5, kiss.lips[b]], [0.95, kiss.lips[b]], [1.35, kiss.send[b]], [1.75, kiss.drift[b]], [2.45, null]];
export const blowKiss = {
  dur: 2.5,
  bones: Object.fromEntries(KISS_BONES.map(b => [b, kissKeys(b)])),
  hips: [[0, null], [1.35, [0, 0, 0.012]], [2.45, null]], // she leans into the kiss
};

// a nod: head and neck dip twice, the second smaller; arms stay in idle
const nodPose = (neck, head) => ({ neck: [neck, 0, 0], head: [head, 0, 0] });
const nodKeys = b => [[0, null], [0.3, nodPose(6, 12)[b]], [0.55, nodPose(-1, -3)[b]], [0.85, nodPose(5, 10)[b]], [1.15, nodPose(0, -1)[b]], [1.6, null]];
export const nod = {
  dur: 1.65,
  bones: Object.fromEntries(['neck', 'head'].map(b => [b, nodKeys(b)])),
};

// casting a spell: both hands gather in front of her chest as if holding a ball, turn it (right hand
// on top, palm down; left below, palm up) while she looks down at it, then open out to her sides,
// palms up, elbows bent, as she looks up
const arms = (r, l, curl = 14) => ({ rightUpperArm: r[0], rightLowerArm: r[1], rightHand: r[2], leftUpperArm: l[0], leftLowerArm: l[1], leftHand: l[2], ...openHand('right', curl), ...openHand('left', curl) });
const spellPose = {
  gather: { ...arms([[-15, 40, 70], [0, 90, 0], [-30, 0, 0]], [[0, -30, -60], [-30, -90, 0], [-30, 0, 0]]), head: [10, 0, 0], neck: [4, 0, 0], upperChest: [2, 0, 0] },
  turn: { ...arms([[-45, 30, 80], [30, 90, 0], [30, 0, 0]], [[30, -90, -40], [-90, -75, 0], [-60, 0, 0]]), head: [12, 0, 2], neck: [4, 0, 0], upperChest: [3, 0, 0] },
  release: { ...arms([[-60, 10, 80], [-60, 60, 0], [-30, 0, 0]], [[-45, -10, -50], [-90, -60, 0], [-30, 0, 0]], 4), head: [-6, 0, 0], neck: [-2, 0, 0], upperChest: [-4, 0, 0] },
};
const SPELL_BONES = Object.keys(spellPose.gather);
const spellKeys = b => [[0, null], [0.5, spellPose.gather[b]], [0.95, spellPose.turn[b]], [1.3, spellPose.turn[b]], [1.85, spellPose.release[b]], [2.15, spellPose.release[b]], [2.7, null]];
export const spell = {
  dur: 2.75,
  bones: Object.fromEntries(SPELL_BONES.map(b => [b, spellKeys(b)])),
  hips: [[0, null], [1.85, [0, 0, -0.01]], [2.7, null]], // a small step back as the spell goes out
};

export const KEYED = { wave, 'raise-arms': raiseArms, 'turn-around': turnAround, 'blow-kiss': blowKiss, nod, spell };

/** ['crouch', 'crouch', 'push', ...] -> { crouch: [0, 14], push: [15, 20], ... } (first and last frame) */
export function summarize(phases) {
  const out = {};
  phases.forEach((p, i) => { (out[p] ||= [i, i])[1] = i; });
  return out;
}
