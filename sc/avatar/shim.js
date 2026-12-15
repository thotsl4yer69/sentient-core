/* sc-avatar shim. Runs before AIRI's own scripts (sc-avatar adds it to index.html).
 *
 * 1. Plain HTTP makes the page an insecure context, and browsers then hide some APIs AIRI
 *    uses. Fill-ins, only where the browser lacks the real thing:
 *      AudioWorklet  - AIRI's lip sync (wLipSync) runs as an AudioWorklet. Here the worklet
 *                      code runs on the page instead, fed 128 frames at a time from a
 *                      ScriptProcessorNode, so it computes the same mouth shapes.
 *      Web Locks     - one tab's worth: exclusive and shared locks, ifAvailable, signal.
 *      crypto.randomUUID, navigator.mediaDevices (no microphone over HTTP: an empty device
 *                      list, and getUserMedia refuses with a clear message).
 * 2. First visit in a browser: point AIRI at sc-core (chat + speech through /airi/v1/), pick
 *    the Neon Siren VRM, skip onboarding. Later changes made in AIRI's settings are kept.
 * 3. When sc-avatar's fixes to AIRI files change, refetch those files once past the browser cache.
 * 4. On HTTPS (port 8781), turn on AIRI's microphone and point its hearing at the Orin's whisper.
 */
(function () {
  'use strict';
  var CFG = window.__SC_AVATAR__ || {};

  // ── files sc-avatar patches: replace copies cached before the patch ─────
  // assets/ used to be served "immutable", so a browser that opened the avatar before a fix kept
  // the old file. Once per patch revision: fetch those files past the cache (that stores the new
  // copy), then reload if this page load already ran an old copy from the cache. A browser that
  // has never opened the avatar has nothing stale and only records the revision.
  try {
    var REV_KEY = 'sc/avatar/patch-rev';
    var files = CFG.patched || [];
    if (CFG.patchRev && localStorage.getItem(REV_KEY) !== CFG.patchRev) {
      if (!localStorage.getItem('sc/avatar/settings-v1') || !files.length || !window.fetch) {
        localStorage.setItem(REV_KEY, CFG.patchRev);
      } else {
        if (performance.setResourceTimingBufferSize) performance.setResourceTimingBufferSize(2000);
        Promise.all(files.map(function (f) {
          return fetch(f, { cache: 'reload' }).then(function (r) {
            if (!r.ok) throw new Error(f + ' answered ' + r.status);
            return r.arrayBuffer();
          });
        })).then(function () {
          localStorage.setItem(REV_KEY, CFG.patchRev);
          var ranOld = files.some(function (f) {
            return performance.getEntriesByName(new URL(f, location.origin).href).some(function (e) {
              return e.initiatorType !== 'fetch' && e.transferSize === 0 && e.decodedBodySize > 0;
            });
          });
          if (ranOld) location.reload();
        }).catch(function (err) { console.warn('[sc-avatar] could not refresh patched files:', err); });
      }
    }
  } catch (err) {
    console.warn('[sc-avatar] patched-file refresh skipped:', err);
  }

  // ── crypto.randomUUID ───────────────────────────────────────────────────
  if (window.crypto && typeof crypto.randomUUID !== 'function') {
    crypto.randomUUID = function () {
      var b = crypto.getRandomValues(new Uint8Array(16));
      b[6] = (b[6] & 15) | 64;
      b[8] = (b[8] & 63) | 128;
      var h = Array.prototype.map.call(b, function (x) { return (x + 256).toString(16).slice(1); }).join('');
      return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
    };
  }

  // ── crypto.subtle.digest('SHA-256') ─────────────────────────────────────
  // AIRI hashes its voice catalog key and query cache keys; crypto.subtle is HTTPS-only.
  if (window.crypto && !crypto.subtle) {
    var K = new Uint32Array([
      0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
      0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
      0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
      0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
      0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
      0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
      0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
      0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
    var sha256 = function (bytes) {
      var n = bytes.length, total = ((n + 9 + 63) >> 6) << 6, m = new Uint8Array(total), dv = new DataView(m.buffer);
      m.set(bytes); m[n] = 0x80;
      dv.setUint32(total - 8, Math.floor(n / 0x20000000)); dv.setUint32(total - 4, (n << 3) >>> 0);
      var h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
      var w = new Uint32Array(64), ror = function (x, r) { return (x >>> r) | (x << (32 - r)); };
      for (var off = 0; off < total; off += 64) {
        for (var i = 0; i < 16; i++) w[i] = dv.getUint32(off + i * 4);
        for (i = 16; i < 64; i++) {
          var a0 = w[i - 15], a1 = w[i - 2];
          w[i] = (w[i - 16] + (ror(a0, 7) ^ ror(a0, 18) ^ (a0 >>> 3)) + w[i - 7] + (ror(a1, 17) ^ ror(a1, 19) ^ (a1 >>> 10))) >>> 0;
        }
        var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
        for (i = 0; i < 64; i++) {
          var t1 = (hh + (ror(e, 6) ^ ror(e, 11) ^ ror(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i]) >>> 0;
          var t2 = ((ror(a, 2) ^ ror(a, 13) ^ ror(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
          hh = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
      }
      var out = new DataView(new ArrayBuffer(32));
      for (i = 0; i < 8; i++) out.setUint32(i * 4, h[i]);
      return out.buffer;
    };
    var toBytes = function (data) {
      if (data instanceof ArrayBuffer) return new Uint8Array(data);
      if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
      throw new TypeError('digest: data must be an ArrayBuffer or a view');
    };
    var subtle = {
      digest: function (algorithm, data) {
        var name = String((algorithm && algorithm.name) || algorithm).toUpperCase();
        if (name !== 'SHA-256') return Promise.reject(new DOMException(name + ' needs HTTPS here', 'NotSupportedError'));
        try { return Promise.resolve(sha256(toBytes(data))); } catch (err) { return Promise.reject(err); }
      },
    };
    Object.defineProperty(crypto, 'subtle', { value: subtle, configurable: true });
  }

  // ── Web Locks (single tab) ──────────────────────────────────────────────
  if (!navigator.locks) {
    var lockState = Object.create(null);
    var stateFor = function (name) {
      return lockState[name] || (lockState[name] = { held: [], queue: [] });
    };
    var compatible = function (s, mode) {
      return s.held.length === 0 || (mode === 'shared' && s.held.every(function (h) { return h.mode === 'shared'; }));
    };
    var pump = function (name) {
      var s = stateFor(name);
      while (s.queue.length && compatible(s, s.queue[0].mode)) {
        var next = s.queue.shift();
        s.held.push(next);
        next.grant();
      }
    };
    var locks = {
      request: function (name, options, callback) {
        if (typeof options === 'function') { callback = options; options = {}; }
        options = options || {};
        var mode = options.mode === 'shared' ? 'shared' : 'exclusive';
        var s = stateFor(String(name));
        if (options.ifAvailable && !(s.queue.length === 0 && compatible(s, mode))) {
          return Promise.resolve().then(function () { return callback(null); });
        }
        return new Promise(function (resolve, reject) {
          var signal = options.signal;
          var entry = { name: String(name), mode: mode };
          if (signal && signal.aborted) { reject(signal.reason || new DOMException('Aborted', 'AbortError')); return; }
          entry.grant = function () {
            Promise.resolve()
              .then(function () { return callback({ name: entry.name, mode: mode }); })
              .then(resolve, reject)
              .then(function () {
                var i = s.held.indexOf(entry);
                if (i >= 0) s.held.splice(i, 1);
                pump(entry.name);
              });
          };
          if (signal) {
            signal.addEventListener('abort', function () {
              var i = s.queue.indexOf(entry);
              if (i >= 0) { s.queue.splice(i, 1); reject(signal.reason || new DOMException('Aborted', 'AbortError')); }
            }, { once: true });
          }
          if (options.steal) s.held.length = 0;
          s.queue.push(entry);
          pump(entry.name);
        });
      },
      query: function () {
        var held = [], pending = [];
        Object.keys(lockState).forEach(function (n) {
          lockState[n].held.forEach(function (e) { held.push({ name: n, mode: e.mode }); });
          lockState[n].queue.forEach(function (e) { pending.push({ name: n, mode: e.mode }); });
        });
        return Promise.resolve({ held: held, pending: pending });
      },
    };
    Object.defineProperty(navigator, 'locks', { value: locks, configurable: true });
  }

  // ── navigator.mediaDevices (no microphone over plain HTTP) ──────────────
  if (!navigator.mediaDevices) {
    var md = new EventTarget();
    var refuse = function () {
      return Promise.reject(new DOMException(
        'The microphone needs HTTPS and this page is plain HTTP. Type, or talk to the Orin\'s speakerphone.',
        'NotAllowedError'));
    };
    md.enumerateDevices = function () { return Promise.resolve([]); };
    md.getUserMedia = refuse;
    md.getDisplayMedia = refuse;
    md.getSupportedConstraints = function () { return {}; };
    Object.defineProperty(navigator, 'mediaDevices', { value: md, configurable: true });
  }

  // ── AudioWorklet on the main thread ─────────────────────────────────────
  // Chrome still defines AudioWorkletNode on insecure pages; it is BaseAudioContext.audioWorklet
  // that is missing, and without it no processor can ever be registered.
  var Ctx = window.BaseAudioContext || window.AudioContext;
  if (Ctx && !('audioWorklet' in Ctx.prototype) && typeof window.ScriptProcessorNode !== 'undefined') {
    var perContext = new WeakMap();
    var stateOf = function (ctx) {
      var st = perContext.get(ctx);
      if (!st) { st = { processors: Object.create(null), time: 0, frame: 0 }; perContext.set(ctx, st); }
      return st;
    };
    var pendingPort = null;
    var AudioWorkletProcessor = function AudioWorkletProcessor() { this.port = pendingPort; };

    var Worklet = function (ctx) { this._ctx = ctx; };
    Worklet.prototype.addModule = function (url) {
      var ctx = this._ctx, st = stateOf(ctx);
      return fetch(String(url)).then(function (res) {
        if (!res.ok) throw new DOMException('AudioWorklet module failed to load (' + res.status + ')', 'AbortError');
        return res.text();
      }).then(function (code) {
        // Worklet modules are ES modules; the ones AIRI ships only end in an empty export list.
        code = code.replace(/^\s*export\s*\{[^}]*\}\s*;?\s*$/gm, '');
        var scope = Object.create(null);
        Object.defineProperties(scope, {
          registerProcessor: { value: function (name, cls) { st.processors[name] = cls; } },
          AudioWorkletProcessor: { value: AudioWorkletProcessor },
          sampleRate: { get: function () { return ctx.sampleRate; } },
          currentTime: { get: function () { return st.time; } },
          currentFrame: { get: function () { return st.frame; } },
        });
        // Not strict, so `with` can supply the worklet scope's globals (sampleRate, currentTime...).
        new Function('__scope', 'with (__scope) {\n' + code + '\n}')(scope); // eslint-disable-line no-new-func
      });
    };
    Object.defineProperty(Ctx.prototype, 'audioWorklet', {
      configurable: true,
      get: function () { return this.__scWorklet || (this.__scWorklet = new Worklet(this)); },
    });

    var QUANTUM = 128, BUFFER = 512;
    var makeParam = function (d, initial) {
      return {
        value: initial, defaultValue: d.defaultValue || 0, automationRate: d.automationRate || 'a-rate',
        minValue: d.minValue === undefined ? -3.4028234663852886e38 : d.minValue,
        maxValue: d.maxValue === undefined ? 3.4028234663852886e38 : d.maxValue,
        setValueAtTime: function (v) { this.value = v; return this; },
        linearRampToValueAtTime: function (v) { this.value = v; return this; },
        exponentialRampToValueAtTime: function (v) { this.value = v; return this; },
        setTargetAtTime: function (v) { this.value = v; return this; },
        setValueCurveAtTime: function (c) { this.value = c[c.length - 1]; return this; },
        cancelScheduledValues: function () { return this; },
        cancelAndHoldAtTime: function () { return this; },
      };
    };

    // `class X extends AudioWorkletNode` works: this returns a real ScriptProcessorNode whose
    // prototype chain is set to X.prototype -> AudioWorkletNode.prototype -> ScriptProcessorNode.
    var AudioWorkletNodeShim = function AudioWorkletNode(ctx, name, options) {
      options = options || {};
      var st = stateOf(ctx), Proc = st.processors[name];
      if (!Proc) throw new DOMException('AudioWorkletNode: no processor named "' + name + '"', 'InvalidStateError');
      var nIn = options.numberOfInputs === undefined ? 1 : options.numberOfInputs;
      var nOut = options.numberOfOutputs === undefined ? 1 : options.numberOfOutputs;
      var outCh = (options.outputChannelCount && options.outputChannelCount[0]) || options.channelCount || 2;
      var node = ctx.createScriptProcessor(BUFFER, options.channelCount || 2, outCh);
      var channel = new MessageChannel();
      var params = new Map(), data = options.parameterData || {};
      (Proc.parameterDescriptors || []).forEach(function (d) {
        params.set(d.name, makeParam(d, d.name in data ? data[d.name] : (d.defaultValue || 0)));
      });
      pendingPort = channel.port2;
      var proc;
      try {
        proc = new Proc({ numberOfInputs: nIn, numberOfOutputs: nOut, outputChannelCount: options.outputChannelCount,
                          processorOptions: options.processorOptions || {}, parameterData: data });
      } finally { pendingPort = null; }
      var alive = true;
      node.onaudioprocess = function (e) {
        if (!alive) return;
        var inBuf = e.inputBuffer, outBuf = e.outputBuffer, ins = [], outs = [], c, k;
        for (c = 0; c < inBuf.numberOfChannels; c++) ins.push(inBuf.getChannelData(c));
        for (c = 0; c < outBuf.numberOfChannels; c++) outs.push(outBuf.getChannelData(c));
        var values = {};
        params.forEach(function (p, key) { values[key] = new Float32Array([p.value]); });
        var t0 = typeof e.playbackTime === 'number' ? e.playbackTime : ctx.currentTime;
        for (k = 0; k < inBuf.length; k += QUANTUM) {
          st.time = t0 + k / ctx.sampleRate;
          st.frame = Math.round(st.time * ctx.sampleRate);
          var i = nIn ? [ins.map(function (a) { return a.subarray(k, k + QUANTUM); })] : [];
          var o = nOut ? [outs.map(function (a) { return a.subarray(k, k + QUANTUM); })] : [];
          try {
            if (proc.process(i, o, values) === false) alive = false;
          } catch (err) {
            alive = false;
            console.error('[sc-avatar] AudioWorklet stand-in stopped:', err);
            return;
          }
        }
      };
      // A ScriptProcessorNode only runs while something pulls it: a silent path to the speakers.
      var sink = ctx.createGain();
      sink.gain.value = 0;
      node.connect(sink);
      sink.connect(ctx.destination);
      node.port = channel.port1;
      node.parameters = params;
      Object.setPrototypeOf(node, (new.target || AudioWorkletNodeShim).prototype);
      return node;
    };
    AudioWorkletNodeShim.prototype = Object.create(ScriptProcessorNode.prototype, {
      constructor: { value: AudioWorkletNodeShim, writable: true, configurable: true },
    });
    window.AudioWorkletNode = AudioWorkletNodeShim;
    window.__scAvatarWorkletShim = true;
  }

  // ── first visit: AIRI talks to sc-core ──────────────────────────────────
  try {
    var MARK = 'sc/avatar/settings-v1';
    if (!localStorage.getItem(MARK)) {
      var base = new URL('/airi/v1/', location.origin).href;
      var read = function (key) { try { return JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch (e) { return {}; } };
      var configured = read('settings/providers/configured');
      var added = read('settings/providers/added');
      var voice = CFG.voice || 'alba';
      // The page never holds a token: sc-avatar adds it on the way to sc-core.
      configured['openai-compatible'] = {
        id: 'openai-compatible', definitionId: 'openai-compatible',
        config: { apiKey: 'sc-avatar', baseUrl: base }, status: 'configured', configuredBy: 'user',
      };
      configured['openai-compatible-audio-speech'] = {
        id: 'openai-compatible-audio-speech', definitionId: 'openai-compatible-audio-speech',
        config: { apiKey: 'sc-avatar', baseUrl: base, model: 'piper', voice: voice },
        status: 'configured', configuredBy: 'user',
      };
      added['openai-compatible'] = true;
      added['openai-compatible-audio-speech'] = true;
      var set = {
        'settings/providers/configured': JSON.stringify(configured),
        'settings/providers/added': JSON.stringify(added),
        'settings/consciousness/active-provider': 'openai-compatible',
        'settings/consciousness/active-model': CFG.model || 'cortana',
        'settings/speech/active-provider': 'openai-compatible-audio-speech',
        'settings/speech/active-model': 'piper',
        'settings/speech/voice': voice,
        'settings/audio/input/enabled': 'false',
        'settings/hearing/auto-send-enabled': 'false',
        'settings/stage/model': 'preset-vrm-2', // AIRI Neon Siren · Night, as on the previous build
        'settings/theme/colors/hue': '318',
        'onboarding/skipped': 'true',
      };
      Object.keys(set).forEach(function (k) { localStorage.setItem(k, set[k]); });
      localStorage.setItem(MARK, new Date().toISOString());
    }
  } catch (err) {
    console.error('[sc-avatar] could not write first-visit settings:', err);
  }

  // ── HTTPS: the microphone works, so AIRI listens (once per browser) ────
  // Speech goes to /airi/v1/audio/transcriptions: ffmpeg, then the Orin's whisper (sc-stt).
  try {
    var MIC = 'sc/avatar/mic-v1';
    if (window.isSecureContext && !localStorage.getItem(MIC)) {
      var readMic = function (key) { try { return JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch (e) { return {}; } };
      var conf = readMic('settings/providers/configured');
      var add = readMic('settings/providers/added');
      conf['openai-compatible-audio-transcription'] = {
        id: 'openai-compatible-audio-transcription', definitionId: 'openai-compatible-audio-transcription',
        config: { apiKey: 'sc-avatar', baseUrl: new URL('/airi/v1/', location.origin).href, model: 'whisper' },
        status: 'configured', configuredBy: 'user',
      };
      add['openai-compatible-audio-transcription'] = true;
      localStorage.setItem('settings/providers/configured', JSON.stringify(conf));
      localStorage.setItem('settings/providers/added', JSON.stringify(add));
      localStorage.setItem('settings/hearing/active-provider', 'openai-compatible-audio-transcription');
      localStorage.setItem('settings/hearing/active-model', 'whisper');
      localStorage.setItem('settings/hearing/auto-send-enabled', 'true');
      localStorage.setItem('settings/audio/input/enabled', 'true');
      localStorage.setItem(MIC, new Date().toISOString());
    }
  } catch (err) {
    console.error('[sc-avatar] could not write microphone settings:', err);
  }
})();
