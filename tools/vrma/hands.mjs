// Where her hands go during a move, on Lillith's skeleton: a quick numeric check for hand-keyed moves
// (tools/vrma/preview.mjs draws them).
//
//   node tools/vrma/hands.mjs MOVE [STEP_SECONDS]
//
// MOVE is a keyed move from motion.mjs (built fresh over idle) or a file in sc/avatar/web/moves.
// Per time and per hand: where the fingertips are from that shoulder (out / up / forward, metres),
// how far the elbow bends, which way the palm faces (up = +1), and how far the fingertips are from
// her mouth.
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { T, fk, readVrma, readVrmSkeleton, FPS } from './vrma.mjs';
import { keyedMove, KEYED } from './motion.mjs';

const skel = readVrmSkeleton();
/** Hands of one frame (restY: the clip's rest hips height). */
export const handReport = (frame, restY) => {
  const { W, Q } = fk(skel, frame, restY);
  const mouth = W.head.clone().add(new T.Vector3(0, 0.035, 0.085).applyQuaternion(Q.head));
  const out = {};
  for (const s of ['left', 'right']) {
    const sign = s === 'left' ? 1 : -1; // her left is +X
    const tip = W[`${s}Hand`].clone().add(new T.Vector3(sign * 0.09, 0, 0).applyQuaternion(Q[`${s}Hand`]));
    const sh = W[`${s}UpperArm`], rel = tip.clone().sub(sh);
    const upper = W[`${s}LowerArm`].clone().sub(sh).normalize(), lower = W[`${s}Hand`].clone().sub(W[`${s}LowerArm`]).normalize();
    const palm = new T.Vector3(0, -1, 0).applyQuaternion(Q[`${s}Hand`]);
    out[s] = { out: rel.x * sign, up: rel.y, fwd: rel.z, elbow: Math.acos(Math.min(1, upper.dot(lower))) * 180 / Math.PI, palmUp: palm.y, palmFwd: palm.z, palmIn: -sign * palm.x, mouth: tip.distanceTo(mouth) };
  }
  return out;
};
const main = () => {
const name = process.argv[2], step = +(process.argv[3] || 0.1), dir = 'sc/avatar/web/moves';
const move = KEYED[name] ? keyedMove(KEYED[name], readVrma(join(dir, 'idle.vrma')), skel) : readVrma(join(dir, `${name}.vrma`));
const restY = move.restP.hips.y ?? move.restP.hips[1];
const f = n => (n >= 0 ? ' ' : '') + n.toFixed(2);
console.log('  t    | right: out    up   fwd elbow palmUp palmFwd mouth | left:  out    up   fwd elbow');
for (let t = 0; t <= (move.frames.length - 1) / FPS + 1e-6; t += step) {
  const r = handReport(move.frames[Math.round(t * FPS)], restY);
  const R = r.right, L = r.left;
  console.log(`${t.toFixed(2).padStart(5)}  |       ${f(R.out)} ${f(R.up)} ${f(R.fwd)} ${R.elbow.toFixed(0).padStart(4)} ${f(R.palmUp)}  ${f(R.palmFwd)}   ${R.mouth.toFixed(2)} |       ${f(L.out)} ${f(L.up)} ${f(L.fwd)} ${L.elbow.toFixed(0).padStart(4)}`);
}
};
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) main();
