// Bring the move files already in sc/avatar/web/moves/ up to the current motion clean-up, without
// Quaternius's source libraries (build_moves.mjs does the same from the sources):
//
//   node tools/vrma/refine_moves.mjs [MOVES_DIR]
//
//   * every retargeted move is put on the floor (groundLock: no foot through it, no hovering)
//   * jump.vrma written by the old build_moves.mjs (Jump_Start + 3.7 s of Jump_Loop + Jump_Land, which
//     left her hanging in the tuck pose at floor level) is rebuilt with buildJump
//   * crouch.vrma gets a way down and back up (easeInOutOf) and is lifted like the kneel
//   * fold-arms.vrma and dance.vrma ease in from standing and back out (they start mid-loop)
//   * kneel.vrma is sat up (upright): Quaternius's kneel hunches over her knee with her head hanging
//   * the hand-keyed moves (wave, raise arms, turn around, blow a kiss, nod, cast a spell) are made again over idle
// A file that has been through this carries asset.extras.athenaMotion and is not touched twice.
import { join } from 'node:path';
import { existsSync } from 'node:fs';
import { readVrma, writeVrma, readVrmSkeleton } from './vrma.mjs';
import { groundLock, splitOldJump, buildJump, keyedMove, upright, easeInOutOf, summarize, KEYED, MOTION_VERSION } from './motion.mjs';

const RETARGETED = ['idle', 'talk', 'kneel', 'crouch', 'sit', 'dance', 'fold-arms']; // nod and spell are keyed now
const HAND = 'Keyframed for ATHENA (sentient-core), CC0';

const dir = process.argv[2] || 'sc/avatar/web/moves';
const skel = readVrmSkeleton();
const done = m => (m.meta.extras.athenaMotion || 0) >= MOTION_VERSION;
const stamp = (m, extra = {}) => ({ name: m.meta.name, credit: m.meta.credit, extras: { ...m.meta.extras, athenaMotion: MOTION_VERSION, ...extra } });
const report = (name, r, note) => console.log(`${name.padEnd(12)} ${String(r.seconds).padStart(5)} s ${String(Math.round(r.bytes / 1024)).padStart(4)} KB  ${note}`);

for (const name of RETARGETED) {
  const path = join(dir, `${name}.vrma`);
  if (!existsSync(path)) continue;
  const m = readVrma(path);
  if (done(m)) { console.log(`${name.padEnd(12)} already refined`); continue; }
  report(name, writeVrma(path, groundLock({ frames: m.frames, restP: m.restP }, skel), stamp(m)), 'on the floor');
}

const kneelPath = join(dir, 'kneel.vrma');
if (existsSync(kneelPath)) {
  const m = readVrma(kneelPath);
  if ((m.meta.extras.athenaPosture || 0) >= 1) console.log('kneel        already upright');
  else report('kneel', writeVrma(kneelPath, groundLock(upright({ frames: m.frames, restP: m.restP }, skel), skel), stamp(m, { athenaPosture: 1 })), 'back straight, head up');
}

// crouch.vrma is Quaternius's held crouch: down from the first frame to the last, bent 39° with her
// face to the floor. Give it a way down and back up, and lift her chest and head.
const crouchPath = join(dir, 'crouch.vrma'), idlePath = join(dir, 'idle.vrma');
if (existsSync(crouchPath) && existsSync(idlePath)) {
  const m = readVrma(crouchPath);
  if ((m.meta.extras.athenaPosture || 0) >= 1) console.log('crouch       already eased and upright');
  else {
    const c = easeInOutOf({ frames: m.frames, restP: m.restP }, readVrma(idlePath));
    report('crouch', writeVrma(crouchPath, groundLock(upright(c, skel, { lean: 22, look: 12 }), skel), stamp(m, { athenaPosture: 1 })), 'down, hold, back up; chest and head up');
  }
}

// fold-arms and dance are cut from the middle of Quaternius's loops: arms already folded / mid-step
// on the first frame. Ease in from standing and back out, so the page's short cross-fade has nothing to snap.
for (const [name, down, up] of [['fold-arms', 0.6, 0.6], ['dance', 0.5, 0.6]]) {
  const path = join(dir, `${name}.vrma`);
  if (!existsSync(path) || !existsSync(idlePath)) continue;
  const m = readVrma(path);
  if (m.meta.extras.athenaEased) { console.log(`${name.padEnd(12)} already eased`); continue; }
  const e = easeInOutOf({ frames: m.frames, restP: m.restP }, readVrma(idlePath), { down, up });
  report(name, writeVrma(path, groundLock(e, skel), stamp(m, { athenaEased: 1 })), 'eased in from standing and back');
}

const jumpPath = join(dir, 'jump.vrma');
if (existsSync(jumpPath)) {
  const m = readVrma(jumpPath);
  if (done(m)) console.log('jump         already refined');
  else {
    const j = buildJump(splitOldJump(m.frames), m.restP, skel);
    report('jump', writeVrma(jumpPath, j, stamp(m, { phases: summarize(j.phases) })), 'crouch, push off, flight, landing');
  }
}

for (const [name, def] of Object.entries(KEYED)) {
  report(name, writeVrma(join(dir, `${name}.vrma`), keyedMove(def, readVrma(join(dir, 'idle.vrma')), skel), { name, credit: HAND, extras: { athenaMotion: MOTION_VERSION } }), 'keyed over idle');
}

