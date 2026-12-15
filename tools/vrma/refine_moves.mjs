// Bring the move files already in sc/avatar/web/moves/ up to the current motion clean-up, without
// Quaternius's source libraries (build_moves.mjs does the same from the sources):
//
//   node tools/vrma/refine_moves.mjs [MOVES_DIR]
//
//   * every retargeted move is put on the floor (groundLock: no foot through it, no hovering)
//   * jump.vrma written by the old build_moves.mjs (Jump_Start + 3.7 s of Jump_Loop + Jump_Land, which
//     left her hanging in the tuck pose at floor level) is rebuilt with buildJump
//   * the hand-keyed moves (wave, raise arms, turn around, blow a kiss) are made again over idle
// A file that has been through this carries asset.extras.athenaMotion and is not touched twice.
import { join } from 'node:path';
import { existsSync } from 'node:fs';
import { readVrma, writeVrma, readVrmSkeleton } from './vrma.mjs';
import { groundLock, splitOldJump, buildJump, keyedMove, summarize, KEYED, MOTION_VERSION } from './motion.mjs';

const RETARGETED = ['idle', 'talk', 'kneel', 'crouch', 'sit', 'dance', 'nod', 'fold-arms', 'spell'];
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

