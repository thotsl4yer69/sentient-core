// The fairy orb on ATHENA's stage. It answers to the same calls athena.mjs and Speaker make on the
// 3D Avatar (kind, ready, setView, setMood, mouth, play, swap), so the page treats both alike.
// A .orb file in models/ is a small JSON preset: {"name", "design", "color", "glow"}.
import { COLORS, DESIGNS, OrbAvatar } from './orb.mjs';

export const ORB_COLOR_KEY = 'athena.orbColor';
export const isOrb = url => /\.orb(\?|$)/i.test(url || '');
export { COLORS as ORB_COLORS, DESIGNS as ORB_DESIGNS };

const MOODS = { idle: 'idle', listening: 'listening', thinking: 'thinking', speaking: 'speaking' };

async function readPreset(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`preset ${r.status}`);
  const p = await r.json();
  if (!DESIGNS[p.design]) throw new Error(`unknown orb design "${p.design}"`);
  return p;
}

export class OrbStage {
  constructor(container, { model, onstatus = () => {}, color = null } = {}) {
    this.kind = 'orb';
    this.container = container;
    this.onstatus = onstatus;
    this.colorOverride = COLORS[color] ? color : null;
    this.mouth = null;   // Speaker sets {current() -> {open}} while a sentence plays
    this.orb = null;
    this._poll = this._poll.bind(this);
    onstatus('Waking the fairy…');
    this.ready = this._load(model).catch(e => {
      onstatus(`The orb didn't load (${e.message || e}). Chat still works.`);
      throw e;
    });
  }

  async _load(url) {
    const p = await readPreset(url);
    this.preset = p;
    this.orb = new OrbAvatar({ design: p.design, color: this.colorOverride || p.color });
    await this.orb.load(this.container);
    requestAnimationFrame(this._poll);
    this.onstatus('');
  }

  // Speaker's lip-sync track drives the glow: loudness in, brightness and wing speed out.
  _poll() {
    if (!this.orb?.loaded) return;
    const m = this.mouth?.current?.();
    if (m) this.orb.setLevel(Math.min(1, (m.open || 0) * 1.3));
    requestAnimationFrame(this._poll);
  }

  setView() { /* the orb has no camera framings */ }

  setMood(mood) { this.orb?.setState(MOODS[mood] || 'idle'); }

  setColor(name) {
    if (!COLORS[name]) return;
    this.colorOverride = name;
    this.orb?.setColor(name);
  }

  get color() { return this.orb?.color || this.colorOverride || this.preset?.color; }

  // "Moves" for the orb: a quick dart across the screen and back.
  play() { return this.orb ? this.orb.dart() : Promise.resolve(); }

  // Orb to orb is instant: change the design (and colour, unless one was picked on this screen).
  swap(url) {
    this.ready = this.ready.catch(() => null).then(async () => {
      const p = await readPreset(url);
      this.preset = p;
      this.orb.setDesign(p.design);
      if (!this.colorOverride && COLORS[p.color]) this.orb.setColor(p.color);
    });
    return this.ready;
  }
}
