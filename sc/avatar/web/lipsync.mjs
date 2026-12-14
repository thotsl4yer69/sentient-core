// Lip sync from the speech audio itself (any TTS: here sc-core's Piper voice).
//
// The whole reply sentence is decoded before it plays, so the mouth track is computed up front:
// every 10 ms, a 1024-sample window gives loudness and the energy in four bands. Loudness opens the
// jaw; where the energy sits picks the mouth shape (Oculus visemes, which the avatar's face has):
//   low/mid formants, low centroid  -> O / U (rounded)
//   centroid in the middle          -> aa (open)
//   high second formant             -> E / I (spread)
//   hiss above 4 kHz, little voice  -> SS / FF / CH (fricatives)
//   a quiet gap right before a burst -> PP (lips closed for p/b/m)
// Then attack/release smoothing, so shapes blend like a real mouth rather than flicker.

const HOP_S = 0.01;
const WIN = 1024;

function fft(re, im) { // in place, radix-2; re/im length WIN
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { [re[i], re[j]] = [re[j], re[i]]; [im[i], im[j]] = [im[j], im[i]]; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = -2 * Math.PI / len, wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cr = 1, ci = 0;
      for (let k = 0; k < len / 2; k++) {
        const a = i + k, b = a + len / 2;
        const tr = re[b] * cr - im[b] * ci, ti = re[b] * ci + im[b] * cr;
        re[b] = re[a] - tr; im[b] = im[a] - ti; re[a] += tr; im[a] += ti;
        const nr = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = nr;
      }
    }
  }
}

export const VISEMES = ['aa', 'E', 'I', 'O', 'U', 'PP', 'SS', 'FF', 'CH', 'kk', 'nn', 'DD', 'RR', 'TH'];

/** AudioBuffer -> {hop, frames: [{open, w: {viseme: weight}}]} */
export function analyse(buffer) {
  const data = buffer.getChannelData(0), rate = buffer.sampleRate;
  const hop = Math.max(1, Math.round(rate * HOP_S));
  const binHz = rate / WIN;
  const band = (lo, hi) => [Math.max(1, Math.floor(lo / binHz)), Math.min(WIN / 2 - 1, Math.ceil(hi / binHz))];
  const B = { low: band(250, 900), mid: band(900, 2000), high: band(2000, 3800), hiss: band(4000, Math.min(9000, rate / 2 - 100)) };
  const win = new Float32Array(WIN);
  for (let i = 0; i < WIN; i++) win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / (WIN - 1));
  const re = new Float32Array(WIN), im = new Float32Array(WIN);
  const raw = [];
  let peak = 1e-6;
  for (let start = 0; start < data.length; start += hop) {
    let sum = 0;
    for (let i = 0; i < WIN; i++) {
      const s = data[start + i - WIN / 2] || 0;
      re[i] = s * win[i]; im[i] = 0; sum += s * s;
    }
    const rms = Math.sqrt(sum / WIN);
    fft(re, im);
    const e = {};
    let cNum = 0, cDen = 0;
    for (const [name, [a, b]] of Object.entries(B)) {
      let t = 0;
      for (let k = a; k <= b; k++) {
        const m = re[k] * re[k] + im[k] * im[k];
        t += m;
        if (name !== 'hiss') { cNum += m * k * binHz; cDen += m; }
      }
      e[name] = t;
    }
    raw.push({ rms, e, centroid: cDen > 0 ? cNum / cDen : 0 });
    if (rms > peak) peak = rms;
  }
  // Loudness relative to this sentence (Piper's level varies a little between voices).
  const gate = peak * 0.08;
  const frames = [];
  let prevQuietRun = 0;
  for (let n = 0; n < raw.length; n++) {
    const { rms, e, centroid } = raw[n];
    const w = {};
    let open = rms <= gate ? 0 : Math.min(1, Math.pow((rms - gate) / (peak - gate), 0.6) * 1.15);
    const voiced = e.low + e.mid + e.high + 1e-9;
    const hissy = e.hiss / (voiced + e.hiss);
    if (open > 0.02) {
      if (hissy > 0.55) {
        // fricative: teeth close, lips spread (s, sh, f)
        const f = Math.min(1, open * 1.4);
        if (centroid > 2200) w.SS = f; else if (e.high > e.mid) w.CH = f * 0.9; else w.FF = f * 0.9;
        open *= 0.35;
      } else {
        const c = centroid; // 300..3000 Hz
        const round = Math.max(0, Math.min(1, (1300 - c) / 600));   // low centroid
        const spread = Math.max(0, Math.min(1, (c - 1500) / 700));  // high centroid
        const mid = Math.max(0, 1 - round - spread);
        w.aa = open * mid;
        w.O = open * round * (e.low > e.mid * 1.6 ? 0.45 : 0.85);
        w.U = open * round * (e.low > e.mid * 1.6 ? 0.75 : 0.25);
        w.E = open * spread * (e.high > e.mid ? 0.4 : 0.8);
        w.I = open * spread * (e.high > e.mid ? 0.75 : 0.3);
        // consonant flavour between vowels: a bit of nn/DD keeps the mouth from looking like one vowel
        if (open < 0.35) { w.nn = 0.25 * (0.35 - open) / 0.35; w.DD = w.nn * 0.6; }
      }
      if (prevQuietRun >= 3 && prevQuietRun <= 15) {
        // burst after a short closure: the lips were shut (p, b, m) just before it
        for (let k = 1; k <= 3 && frames.length - k >= 0; k++) frames[frames.length - k].w.PP = 0.9;
      }
      prevQuietRun = 0;
    } else {
      prevQuietRun++;
    }
    frames.push({ open, w });
  }
  // Smooth: fast attack (~30 ms), slower release (~70 ms), per viseme.
  const out = [];
  const state = Object.fromEntries(VISEMES.map(v => [v, 0]));
  let openS = 0;
  for (const f of frames) {
    for (const v of VISEMES) {
      const target = f.w[v] || 0, a = target > state[v] ? 0.55 : 0.25;
      state[v] += (target - state[v]) * a;
    }
    openS += (f.open - openS) * (f.open > openS ? 0.6 : 0.3);
    const w = {};
    for (const v of VISEMES) if (state[v] > 0.01) w[v] = +state[v].toFixed(3);
    out.push({ open: +openS.toFixed(3), w });
  }
  return { hop: hop / rate, frames: out };
}

/** The mouth at time t (seconds into the sentence), linearly interpolated. */
export function sample(track, t) {
  if (!track || t < 0) return null;
  const x = t / track.hop, i = Math.floor(x), f = x - i;
  const a = track.frames[i], b = track.frames[i + 1] || a;
  if (!a) return null;
  const w = {};
  for (const v of VISEMES) {
    const val = (a.w[v] || 0) * (1 - f) + (b.w[v] || 0) * f;
    if (val > 0.005) w[v] = val;
  }
  return { open: a.open * (1 - f) + b.open * f, w };
}
