// ATHENA screen: Cortana on the Orin. The avatar fills the screen, the chat sits over it, and everything
// else (voice, model, avatar, moves, the link to KEEP) is in Settings. The Orin's apps live in KEEP.
import { Avatar, Speaker } from './avatar.mjs';
import { licence, lighten, postJson, readGlb, upload } from './avatars.mjs';
import { isOrb, ORB_COLOR_KEY, ORB_COLORS, OrbStage } from './orb-stage.mjs';

const $ = id => document.getElementById(id);
const params = new URLSearchParams(location.search);
const settings = $('settings');
const HISTORY_KEY = 'athena.history.v2';
const MAX_TURNS = 16;

// This address used to serve the AIRI page, which left ~170 keys in this browser (some named like API
// keys), and athena.history.v1 holds old test chats. Only ATHENA's own settings are kept.
if (localStorage.getItem('athena.cleaned') !== '2') {
  for (const k of Object.keys(localStorage)) {
    if (!k.startsWith('athena.') || k === 'athena.history.v1') localStorage.removeItem(k);
  }
  localStorage.setItem('athena.cleaned', '2');
}

// ── avatar + voice ────────────────────────────────────────────────────────
const views = ['portrait', 'bust', 'full'];
let view = params.get('view') || localStorage.getItem('athena.view') || 'bust';
// Which avatar: ?model=…, else the one chosen on any screen (kept by the Orin), else the one chosen
// on this screen (when the Orin can't keep it), else the default.
const getJson = (u, d) => fetch(u, { cache: 'no-store' }).then(r => r.json()).catch(() => d);
const [avatarList, moveList] = await Promise.all([
  getJson('api/avatars', { avatars: [], default: 'models/lillith.vrm' }),
  getJson('api/moves', { moves: [] }),
]);
const known = avatarList.avatars.map(a => a.url);
let modelUrl = params.get('model') || (avatarList.can_add ? avatarList.default : localStorage.getItem('athena.avatar'));
if (!modelUrl || (known.length && !known.includes(modelUrl))) modelUrl = avatarList.default;
// While the model downloads (a 7 MB avatar takes ~40 s over the Orin's WiFi), show its picture.
const poster = $('poster');
const thumb = avatarList.avatars.find(a => a.url === modelUrl && a.thumb);
if (thumb) { poster.src = `api/avatar-thumb?url=${encodeURIComponent(modelUrl)}`; poster.hidden = false; }
const onstatus = s => {
  $('loading').textContent = s;
  if (!s) poster.classList.add('gone');
};
// A .orb preset is the 2D fairy orb: no 3D model, so the WebGL canvas and the framing button go.
const avatar = isOrb(modelUrl)
  ? new OrbStage($('viewport'), { model: modelUrl, color: localStorage.getItem(ORB_COLOR_KEY), onstatus })
  : new Avatar($('avatar'), { model: modelUrl, view, onstatus });
if (avatar.kind === 'orb') { $('avatar').style.display = 'none'; $('view').hidden = true; }
const speaker = new Speaker(avatar, {
  speechUrl: 'api/speech',
  onstate: s => { if (s === 'speaking') setState('speaking'); else if (!busy) setState('ready'); },
});
speaker.enabled = localStorage.getItem('athena.voice') !== 'off';
const viewLabel = { portrait: 'Close-up', bust: 'Half view', full: 'Full view' };
function paintView() { $('view').textContent = viewLabel[views[(views.indexOf(view) + 1) % views.length]]; }
$('view').onclick = () => {
  view = views[(views.indexOf(view) + 1) % views.length];
  localStorage.setItem('athena.view', view); avatar.setView(view); paintView();
};
paintView();
function paintSound() {
  $('sound').textContent = speaker.enabled ? 'Spoken replies: on' : 'Spoken replies: off';
  $('sound').setAttribute('aria-pressed', String(speaker.enabled));
}
$('sound').onclick = () => {
  speaker.enabled = !speaker.enabled;
  localStorage.setItem('athena.voice', speaker.enabled ? 'on' : 'off');
  if (!speaker.enabled) speaker.stop(); else speaker.unlock();
  paintSound();
};
paintSound();
// Any first touch unlocks audio (browsers keep sound off until the person interacts).
addEventListener('pointerdown', () => speaker.unlock(), { once: true });

// ── state chip ────────────────────────────────────────────────────────────
let busy = false, online = true;
const stateText = { ready: 'Ready', thinking: 'Thinking…', speaking: 'Speaking', listening: 'Listening…', offline: 'Offline' };
function setState(s) {
  if (!online && s !== 'offline') s = 'offline';
  $('chip-state').dataset.s = s;
  $('chip-state').textContent = stateText[s];
  avatar.setMood({ thinking: 'thinking', listening: 'listening', speaking: 'speaking' }[s] || 'idle');
}

// ── chat ──────────────────────────────────────────────────────────────────
let history = [];
try { history = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]').slice(-MAX_TURNS * 2); } catch { history = []; }
const messages = $('messages');
function bubble(role, text = '') {
  const el = document.createElement('div');
  el.className = `msg ${role}`;
  if (role === 'cortana') { const who = document.createElement('span'); who.className = 'who'; who.textContent = 'CORTANA'; el.append(who); }
  const body = document.createElement('span');
  body.className = 'body';
  body.textContent = text;
  el.append(body);
  messages.append(el);
  messages.scrollTop = messages.scrollHeight;
  return body;
}
for (const m of history) bubble(m.role === 'user' ? 'user' : 'cortana', m.content);
function save() { localStorage.setItem(HISTORY_KEY, JSON.stringify(history.slice(-MAX_TURNS * 2))); }
$('clear').onclick = () => {
  history = []; save();
  messages.querySelectorAll('.msg').forEach(e => e.remove());
  settings.close();
};

// Reasoning models may stream <think>…</think>: never shown or spoken.
function visible(text) {
  return text.replace(/<think>[\s\S]*?(<\/think>|$)/g, '')
    // a small model may echo the screen note: never show or speak it
    .replace(/\(?\s*Note from the ATHENA screen[^)]*\)?/gi, '').replace(/\[\s*ATHENA screen:\s*/gi, '').replace(/^\s+/, '');
}
// Sentence ends: speak each one as soon as it is complete, so the voice starts early.
function takeSentences(buf, final) {
  const out = [];
  const re = /[^.!?…\n]+(?:[.!?…]+["')\]]*|\n+)/g;
  let m, last = 0;
  while ((m = re.exec(buf))) {
    const s = m[0].trim();
    // keep very short pieces ("Hi.") together with what follows unless they end the reply
    if (s.length < 12 && re.lastIndex < buf.length - 1) continue;
    if (s) out.push(buf.slice(last, re.lastIndex).trim());
    last = re.lastIndex;
  }
  if (final && buf.slice(last).trim()) { out.push(buf.slice(last).trim()); last = buf.length; }
  return { out, rest: buf.slice(last) };
}

// ── moves: "jump", "can you kneel?", "do a backflip" ─────────────────────
const MOVES = moveList.moves.filter(m => !m.hidden);
const CUE = /\b(can you|could you|will you|would you|please|pls|show me|let'?s see|i want you to|go on|now|for me|again)\b|!/i;
const esc = w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
function findMove(text) {
  const t = ` ${text.toLowerCase().replace(/[^a-z' ]+/g, ' ').replace(/\s+/g, ' ')} `;
  const short = t.trim().split(' ').length <= 6;
  let best = null;
  for (const m of MOVES) {
    for (const w of m.words) {
      if (new RegExp(`\\b${esc(w.toLowerCase())}\\b`).test(t) && (short || CUE.test(text)) && (!best || w.length > best.w.length)) best = { m, w };
    }
  }
  if (best) return { move: best.m.name };
  const ask = text.toLowerCase().match(/\b(?:do|show me|try|perform|give me)\s+(?:a|an|the|some|your)\s+([a-z][a-z -]{1,24}?)(?:\s+for me)?\s*(?:[.!?]|$)/);
  if (ask && !/\b(favou?r|minute|second|search|summary|list|check|joke|story|song|poem)\b/.test(ask[1])) return { unknown: ask[1].trim() };
  return null;
}
const moveNames = () => MOVES.map(m => m.name.replace(/-/g, ' ')).join(', ');
function screenNote(found) {
  if (!found) return '';
  if (found.move) return `\n\n(Note from the ATHENA screen, for you only: your 3D body is doing the "${found.move.replace(/-/g, ' ')}" move right now because he asked. Answer him in your own words, one or two playful, flirty sentences. Don't quote or mention this note.)`;
  return `\n\n(Note from the ATHENA screen, for you only: your 3D body has no "${found.unknown}" move. Moves it can do: ${moveNames()}. Tease him playfully that you can't do that one yet and offer one you can. Don't quote or mention this note.)`;
}
async function doMove(name) {
  try { await avatar.play(name); } catch (e) { console.warn('move', name, e); }
}
// the Moves list in Settings (a tap closes Settings so the move can be seen)
if (MOVES.length && avatar.kind === 'vrm') {
  $('moves-menu').replaceChildren(...MOVES.map(m => {
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = m.name.replace(/-/g, ' ');
    b.onclick = () => { speaker.unlock(); settings.close(); doMove(m.name); };
    return b;
  }));
  $('moves-group').hidden = false;
}

let abort = null;
async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  speaker.unlock();
  speaker.stop();
  busy = true;
  $('send').hidden = true; $('stop').hidden = false;
  bubble('user', text);
  history.push({ role: 'user', content: text });
  save();
  const found = avatar.kind === 'vrm' ? findMove(text) : null; // only the 3D body has moves
  if (found?.move) doMove(found.move);
  const note = screenNote(found);
  setState('thinking');
  const body = bubble('cortana');
  const cursor = document.createElement('span'); cursor.className = 'typing'; body.after(cursor);
  abort = new AbortController();
  let full = '', spokenLen = 0;
  try {
    const r = await fetch('api/chat', {
      method: 'POST', signal: abort.signal, headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      // the screen note goes to Cortana with this turn only; the history keeps what was said
      body: JSON.stringify({ model: 'cortana', stream: true, messages: [...history.slice(-MAX_TURNS * 2, -1),
        { role: 'user', content: text + note }] }),
    });
    if (!r.ok) {
      let msg = `Cortana didn't answer (${r.status}).`;
      try { msg = (await r.json()).error?.message || msg; } catch { /* not JSON */ }
      throw new Error(msg);
    }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = '';
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        const event = buf.slice(0, i); buf = buf.slice(i + 2);
        for (const line of event.split('\n')) {
          if (!line.startsWith('data:')) continue;
          const data = line.slice(5).trim();
          if (data === '[DONE]') continue;
          let piece = '';
          try {
            const j = JSON.parse(data);
            if (j.error) throw new Error(j.error.message || 'error');
            piece = j.choices?.[0]?.delta?.content || '';
          } catch (e) { if (e.message && !(e instanceof SyntaxError)) throw e; }
          if (!piece) continue;
          full += piece;
          const shown = visible(full);
          body.textContent = shown;
          messages.scrollTop = messages.scrollHeight;
          const { out, rest } = takeSentences(shown.slice(spokenLen), false);
          for (const s of out) speaker.say(s);
          spokenLen = shown.length - rest.length;
        }
      }
    }
    const shown = visible(full).trim();
    const rest = shown.slice(spokenLen).trim();
    if (rest) speaker.say(rest);
    if (!shown) body.textContent = '…';
    history.push({ role: 'assistant', content: shown });
    save();
  } catch (e) {
    if (e.name === 'AbortError') {
      body.textContent = (body.textContent || '') + ' [stopped]';
      if (visible(full).trim()) { history.push({ role: 'assistant', content: visible(full).trim() }); save(); }
    } else {
      body.parentElement.classList.add('error');
      body.textContent = e.message || String(e);
      history.pop(); save();
    }
  } finally {
    cursor.remove();
    busy = false; abort = null;
    $('send').hidden = false; $('stop').hidden = true;
    setState(speaker.playing ? 'speaking' : 'ready');
  }
}
$('composer').onsubmit = e => { e.preventDefault(); const t = $('input').value; $('input').value = ''; grow(); send(t); };
$('input').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('composer').requestSubmit(); }
});
function grow() { const i = $('input'); i.style.height = 'auto'; i.style.height = Math.min(140, i.scrollHeight) + 'px'; }
$('input').addEventListener('input', grow);
$('stop').onclick = () => { abort?.abort(); speaker.stop(); };

// ── microphone (browsers allow it on https only) ──────────────────────────
// Hold to talk; a quick tap starts it and a second tap stops it.
let httpsUrl = `https://${location.hostname}:8781/`;
$('mic-link').href = httpsUrl;
$('mic-note').hidden = window.isSecureContext;
// The one address (SC_AVATAR_URL, Tailscale's): go there only if this device can reach it, so a PC or
// phone without Tailscale keeps the address it opened instead of landing on an error page.
(async () => {
  try {
    const w = await (await fetch('where.json', { cache: 'no-store' })).json();
    if (!w.url) return;
    const want = new URL(w.url);
    httpsUrl = w.url; $('mic-link').href = w.url;
    if (new URLSearchParams(location.search).has('here') || (location.host === want.host && location.protocol === want.protocol)) return;
    await fetch(new URL('healthz', want), { mode: 'no-cors', cache: 'no-store', signal: AbortSignal.timeout(2500) });
    location.replace(w.url);
  } catch { /* not reachable from here: stay */ }
})();
let rec = null, chunks = [], pressedAt = 0;
async function micStart() {
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    bubble('cortana', `The microphone only works on the secure address: ${httpsUrl}`);
    return;
  }
  speaker.unlock(); speaker.stop();
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    chunks = [];
    rec = new MediaRecorder(stream);
    rec.ondataavailable = e => e.data.size && chunks.push(e.data);
    rec.onstop = async () => {
      stream.getTracks().forEach(t => t.stop());
      $('mic').classList.remove('rec');
      if (!chunks.length) { setState('ready'); return; }
      setState('thinking');
      const form = new FormData();
      form.append('file', new Blob(chunks, { type: rec.mimeType || 'audio/webm' }), 'speech.webm');
      try {
        const r = await fetch('api/transcribe', { method: 'POST', body: form });
        const j = await r.json();
        if (!r.ok) throw new Error(j.error?.message || `transcription ${r.status}`);
        if (j.text) send(j.text); else { setState('ready'); bubble('cortana', "I didn't catch that."); }
      } catch (e) { setState('ready'); bubble('cortana', e.message); }
    };
    rec.start();
    $('mic').classList.add('rec');
    setState('listening');
  } catch (e) { bubble('cortana', `Microphone: ${e.message}`); }
}
function micStop() { if (rec && rec.state === 'recording') rec.stop(); }
const recording = () => rec && rec.state === 'recording';
$('mic').addEventListener('pointerdown', e => {
  e.preventDefault();
  if (recording()) { micStop(); return; }
  pressedAt = performance.now();
  micStart();
});
const release = () => { if (recording() && performance.now() - pressedAt > 450) micStop(); };
$('mic').addEventListener('pointerup', release);
$('mic').addEventListener('pointercancel', release);
$('mic').addEventListener('keydown', e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); recording() ? micStop() : micStart(); } });

// ── avatar picker: one avatar loaded at a time ───────────────────────────
{
  const grid = $('avatar-grid'), note = $('avatar-status');
  let list = avatarList.avatars, canAdd = !!avatarList.can_add, switching = false;
  const say = t => { note.textContent = t; };
  function card(a) {
    const el = document.createElement('div');
    el.className = 'av' + (a.url === modelUrl ? ' on' : '');
    const pick = document.createElement('button');
    pick.type = 'button'; pick.className = 'av-pick';
    pick.title = [a.name, a.author && `by ${a.author}`, a.licence].filter(Boolean).join(' · ');
    const pic = document.createElement(a.thumb ? 'img' : 'span');
    pic.className = 'av-pic';
    if (a.thumb) { pic.src = `api/avatar-thumb?url=${encodeURIComponent(a.url)}`; pic.alt = ''; pic.loading = 'lazy'; }
    else if (a.kind === 'orb') { pic.classList.add('orb'); pic.style.setProperty('--glow', a.orb?.glow || '#6fcbff'); }
    else pic.textContent = a.name.slice(0, 1);
    const name = document.createElement('b'); name.textContent = a.name;
    const small = document.createElement('small');
    small.textContent = `${a.kind === 'orb' ? '2D light' : `${a.mb} MB`}${a.added ? ' · added' : ''}${a.url === modelUrl ? ' · on screen' : ''}`;
    pick.append(pic, name, small);
    pick.onclick = () => useAvatar(a.url);
    el.append(pick);
    if (a.added) {
      const rm = document.createElement('button');
      rm.type = 'button'; rm.className = 'av-rm'; rm.title = `Remove ${a.name} from ATHENA`; rm.textContent = '✕';
      rm.onclick = () => removeAvatar(a);
      el.append(rm);
    }
    return el;
  }
  // colours for the orb on this screen (a new orb pick goes back to that orb's own colour)
  function paintColors() {
    const row = $('orb-colors');
    row.hidden = avatar.kind !== 'orb';
    if (row.hidden) return;
    row.replaceChildren(...Object.entries(ORB_COLORS).map(([id, c]) => {
      const b = document.createElement('button');
      b.type = 'button'; b.title = c.name; b.setAttribute('aria-label', `${c.name} light`);
      b.setAttribute('aria-pressed', String(avatar.color === id));
      b.style.setProperty('--glow', c.glow);
      b.onclick = () => { avatar.setColor(id); localStorage.setItem(ORB_COLOR_KEY, id); paintColors(); };
      return b;
    }));
  }
  function paint() {
    grid.replaceChildren(...list.map(card));
    $('avatar-add').hidden = !canAdd;
    paintColors();
  }
  async function refresh() {
    const j = await getJson('api/avatars', null);
    if (j) { list = j.avatars; canAdd = !!j.can_add; }
    paint();
  }
  async function useAvatar(url) {
    if (switching || url === modelUrl) return;
    const a = list.find(x => x.url === url), before = modelUrl;
    const remember = u => { localStorage.setItem('athena.avatar', u); return postJson('api/avatar', { url: u }).catch(() => null); };
    await remember(url); // remembered for every screen
    const sameKind = u => (avatar.kind === 'orb' ? isOrb(u) : avatar.kind === 'vrm' && /\.vrm$/i.test(u));
    const inPlace = sameKind(url);
    if (!inPlace || params.get('model')) { // the lighting differs (or ?model= pins one): reload, keeping the other settings
      const keep = new URLSearchParams(location.search); keep.delete('model');
      location.href = location.pathname + (keep.size ? `?${keep}` : '');
      return;
    }
    switching = true;
    speaker.stop();
    if (avatar.kind === 'orb') { localStorage.removeItem(ORB_COLOR_KEY); avatar.colorOverride = null; }
    modelUrl = url; paint();
    say(`Loading ${a?.name || 'avatar'}… ${a && a.mb > 15 ? 'big ones take a few minutes the first time over the Orin\'s WiFi.' : ''}`);
    try {
      await avatar.swap(url); avatar.setView(view); say('');
    } catch (e) {
      // put the one that worked back, so the screen isn't left empty and the next load isn't broken
      const back = before && before !== url && sameKind(before) ? before : '';
      modelUrl = back; paint();
      say(`${a?.name || 'That avatar'} didn't load (${e.message || e}).${back ? ' Putting the last one back.' : ''}`);
      if (back) { await remember(back); await avatar.swap(back).then(() => avatar.setView(view)).catch(() => null); }
    }
    switching = false;
  }
  async function removeAvatar(a) {
    if (!confirm(`Remove ${a.name} from ATHENA? You can add the file again later.`)) return;
    try {
      const j = await postJson('api/avatars/remove', { url: a.url });
      list = list.filter(x => x.url !== a.url);
      if (a.url === modelUrl) { modelUrl = ''; await useAvatar(j.default); } else paint();
      say(`${a.name} removed.`);
    } catch (e) { say(`Couldn't remove it: ${e.message}`); }
  }
  $('avatar-file').onchange = async e => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    $('avatar-add').disabled = true;
    try {
      let buf = await file.arrayBuffer();
      const glb = readGlb(buf), lic = glb ? licence(glb.json) : { vrm: false };
      if (!lic.vrm) throw new Error('that isn\'t a VRM avatar (download the .vrm file from VRoid Hub or similar)');
      if (!lic.use) throw new Error('its licence doesn\'t let just anyone use it as an avatar');
      const before = buf.byteLength;
      if (lic.modify && before > 12 << 20) buf = await lighten(buf, { onstep: say });
      const mb = n => (n / 1048576).toFixed(1);
      const lighter = buf.byteLength < before ? ` (made lighter: ${mb(before)} → ${mb(buf.byteLength)} MB)` : '';
      const j = await upload(buf, file.name, f => say(`Sending to the Orin… ${Math.round(f * 100)}%${lighter}`));
      say(`${j.avatar.name} added${lighter}. Tap it to load it.`);
      await refresh();
    } catch (err) { say(`Not added: ${err.message || err}.`); }
    $('avatar-add').disabled = false;
  };
  $('avatar-add').onclick = () => $('avatar-file').click();
  settings.addEventListener('open-settings', refresh);
  paint();
}

// ── model picker ──────────────────────────────────────────────────────────
let models = { models: [], current: null, busy: false, status: '' };
async function loadModels() {
  try {
    const r = await fetch('api/models', { cache: 'no-store' });
    models = await r.json();
    if (!r.ok) throw new Error(models.error?.message || r.status);
  } catch (e) {
    $('model-status').textContent = `Model picker not answering (${e.message || e}).`;
    return;
  }
  const sel = $('models'), keep = sel.value;
  sel.replaceChildren(...models.models.map(m => new Option(m.label + (m.id === models.current ? '  (loaded)' : ''), m.id)));
  sel.value = sel.matches(':focus') && keep ? keep : (models.current || '');
  const cur = models.models.find(m => m.id === models.current);
  $('chip-model').textContent = cur ? cur.label.replace(/\s*\(.*\)$/, '') : 'no model';
  $('model-summary').textContent = cur ? `Loaded now: ${cur.label}.` : '';
  $('model-status').textContent = models.status && models.status !== 'Ready' ? models.status : '';
  $('use-model').disabled = models.busy;
  clearTimeout(loadModels.t);
  loadModels.t = setTimeout(loadModels, models.busy ? 3000 : 30000);
}
$('use-model').onclick = async () => {
  const id = $('models').value;
  if (!id || id === models.current) { $('model-status').textContent = 'That model is already loaded.'; return; }
  $('use-model').disabled = true;
  $('model-status').textContent = 'Switching… Cortana is back in about a minute.';
  try {
    const r = await fetch('api/models', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id }) });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error?.message || r.status);
  } catch (e) { $('model-status').textContent = `Switch refused: ${e.message}`; }
  setTimeout(loadModels, 1500);
};

// ── Orin status (the apps themselves are on KEEP's Orin tab) ─────────────
async function loadApps() {
  try {
    const j = await fetch('api/apps', { cache: 'no-store' }).then(r => r.json());
    $('apps-summary').textContent = j.summary ? `Services: ${j.summary}. Details and controls are on KEEP's Orin tab.` : '';
  } catch { $('apps-summary').textContent = 'Service status is not available right now.'; }
  setTimeout(loadApps, 60000);
}
async function loadStatus() {
  try {
    const r = await fetch('api/status', { cache: 'no-store' });
    const j = await r.json();
    online = !!j.core;
    if (j.keep_url) $('keep-link').href = j.keep_url;
    const parts = [];
    if (j.mem_total_gb) parts.push(`RAM ${j.mem_used_gb.toFixed(1)} of ${j.mem_total_gb.toFixed(1)} GB`);
    if (j.gpu_pct != null) parts.push(`GPU ${Math.round(j.gpu_pct)}%`);
    if (j.temp_c) parts.push(`${Math.round(j.temp_c)}°C`);
    $('chip-orin').textContent = parts.join(' · ');
  } catch { online = false; }
  if (!busy && !speaker.playing) setState(online ? 'ready' : 'offline');
  setTimeout(loadStatus, 15000);
}

// ── settings sheet ────────────────────────────────────────────────────────
$('settings-btn').onclick = () => { settings.showModal(); settings.dispatchEvent(new Event('open-settings')); };
$('settings-close').onclick = () => settings.close();
settings.addEventListener('click', e => { // a tap on the dimmed screen outside the sheet closes it
  const r = settings.getBoundingClientRect();
  if (e.target === settings && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) settings.close();
});
loadStatus(); loadModels(); loadApps();

window.__athena = { avatar, speaker, send, findMove, moves: MOVES, history: () => history };
