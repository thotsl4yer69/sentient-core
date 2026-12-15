// Contact sheet of a move as stick figures on an avatar's skeleton, to check a move without a browser.
//
//   node tools/vrma/preview.mjs MOVE.vrma OUT.svg [--every SECONDS] [--vrm AVATAR.vrm]
//
// Each sample shows her from the front (as the camera sees her) and from her left side (facing
// right). Red ticks are the palms' normals; the grey line is the floor; numbers are seconds, the
// hips height above the floor and her lowest point's clearance (cm, negative = through the floor).
import { writeFileSync } from 'node:fs';
import { T, PARENT, readVrma, readVrmSkeleton, fk, clearance, LILLITH } from './vrma.mjs';

const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); if (i < 0) return dflt; const v = args[i + 1]; args.splice(i, 2); return v; };
const every = +opt('--every', '0.2'), vrmPath = opt('--vrm', LILLITH);
const [movePath, outPath] = args;
if (!movePath || !outPath) { console.error('usage: node tools/vrma/preview.mjs MOVE.vrma OUT.svg [--every SECONDS] [--vrm AVATAR.vrm]'); process.exit(2); }

const skel = readVrmSkeleton(vrmPath), move = readVrma(movePath), restY = move.restP.hips.y;
const LINKS = Object.entries(PARENT).filter(([b, p]) => skel.pos[b] && skel.pos[p] && !/Thumb|Index|Middle|Ring|Little/.test(b));
const S = 120, CELL = 2 * S + 20, ROWH = 1.9 * S + 40, PER_ROW = 4;
const step = Math.max(1, Math.round(every * 30)), picks = [];
for (let i = 0; i < move.frames.length; i += step) picks.push(i);
if (picks[picks.length - 1] !== move.frames.length - 1) picks.push(move.frames.length - 1);
const rows = Math.ceil(picks.length / PER_ROW), W = PER_ROW * CELL + 20, H = rows * ROWH + 40;
const out = [`<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" font-family="sans-serif" font-size="11">`,
  `<rect width="100%" height="100%" fill="#fff"/>`, `<text x="10" y="18" font-size="14">${movePath.split('/').pop()} (${move.frames.length} frames)</text>`];
picks.forEach((i, n) => {
  const { W: P, Q } = fk(skel, move.frames[i], restY);
  const ox = 10 + (n % PER_ROW) * CELL, oy = 40 + Math.floor(n / PER_ROW) * ROWH, floorY = oy + 1.8 * S;
  const view = (side) => {
    const cx = ox + (side ? 1.5 : 0.5) * S + (side ? 10 : 0);
    const pt = v => [cx + (side ? v.z : v.x) * S * 0.9, floorY - (v.y - skel.ground) * S * 0.9];
    const g = [`<line x1="${cx - S * 0.45}" y1="${floorY}" x2="${cx + S * 0.45}" y2="${floorY}" stroke="#bbb"/>`];
    for (const [b, p] of LINKS) {
      const [x1, y1] = pt(P[p]), [x2, y2] = pt(P[b]);
      const col = b.startsWith('left') ? '#1565c0' : b.startsWith('right') ? '#2e7d32' : '#333';
      g.push(`<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="${col}" stroke-width="2.2" stroke-linecap="round"/>`);
    }
    const [hx, hy] = pt(P.head.clone().add(new T.Vector3(0, 0.09, 0).applyQuaternion(Q.head)));
    g.push(`<circle cx="${hx.toFixed(1)}" cy="${hy.toFixed(1)}" r="${(0.1 * S * 0.9).toFixed(1)}" fill="none" stroke="#333" stroke-width="1.5"/>`);
    const [nx, ny] = pt(P.head.clone().add(new T.Vector3(0, 0.09, 0.12).applyQuaternion(Q.head)));
    g.push(`<line x1="${hx.toFixed(1)}" y1="${hy.toFixed(1)}" x2="${nx.toFixed(1)}" y2="${ny.toFixed(1)}" stroke="#333"/>`); // where she faces
    for (const s of ['left', 'right']) {
      const h = P[`${s}Hand`]; if (!h) continue;
      const [ax, ay] = pt(h), [bx, by] = pt(h.clone().add(new T.Vector3(0, -0.08, 0).applyQuaternion(Q[`${s}Hand`])));
      g.push(`<line x1="${ax.toFixed(1)}" y1="${ay.toFixed(1)}" x2="${bx.toFixed(1)}" y2="${by.toFixed(1)}" stroke="#d32f2f" stroke-width="2"/>`);
    }
    return g.join('');
  };
  const clr = clearance(skel, P) * 100;
  out.push(view(false), view(true),
    `<text x="${ox}" y="${floorY + 16}">${(i / 30).toFixed(2)} s  hips ${(P.hips.y - skel.ground).toFixed(2)} m  floor ${clr.toFixed(1)} cm</text>`);
});
out.push('</svg>');
writeFileSync(outPath, out.join('\n'));
console.log(`${outPath}: ${picks.length} samples`);
