// Avatars for ATHENA: reading a VRM's licence, making a big one lighter before it is added, and
// sending it to the Orin. The 3D model is drawn by this browser, so only the one on screen is loaded.

const GLB = 0x46546c67, JSON_CHUNK = 0x4e4f534a, BIN_CHUNK = 0x004e4942;

/** {json, bin} of a GLB (VRM), or null. */
export function readGlb(buf) {
  const dv = new DataView(buf);
  if (buf.byteLength < 28 || dv.getUint32(0, true) !== GLB || dv.getUint32(4, true) !== 2) return null;
  const jl = dv.getUint32(12, true);
  if (dv.getUint32(16, true) !== JSON_CHUNK || 20 + jl > buf.byteLength) return null;
  let json;
  try { json = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 20, jl))); } catch { return null; }
  let bin = new Uint8Array(0);
  if (28 + jl <= buf.byteLength && dv.getUint32(24 + jl, true) === BIN_CHUNK) {
    bin = new Uint8Array(buf, 28 + jl, Math.min(dv.getUint32(20 + jl, true), buf.byteLength - 28 - jl));
  }
  return { json, bin };
}

/** What the VRM's licence allows (the same reading as the Orin's sc-avatar does). */
export function licence(json) {
  const ext = json.extensions || {};
  if (ext.VRMC_vrm) {
    const m = ext.VRMC_vrm.meta || {};
    return { vrm: true, use: m.avatarPermission === 'everyone',
      modify: ['allowModification', 'allowModificationRedistribution'].includes(m.modification), name: m.name || '' };
  }
  if (ext.VRM) {
    const m = ext.VRM.meta || {}, url = String(m.otherPermissionUrl || m.otherLicenseUrl || '');
    const modify = url.includes('modification=') ? url.includes('modification=allow')
      : ['CC0', 'CC_BY', 'CC_BY_NC', 'CC_BY_SA', 'CC_BY_NC_SA'].includes(m.licenseName);
    return { vrm: true, use: m.allowedUserName === 'Everyone', modify, name: m.title || '' };
  }
  return { vrm: false, use: false, modify: false, name: '' };
}

async function shrinkImage(bytes, mime, limit) {
  const bmp = await createImageBitmap(new Blob([bytes], { type: mime }), { premultiplyAlpha: 'none', colorSpaceConversion: 'none' });
  const big = Math.max(bmp.width, bmp.height);
  if (big <= limit) { bmp.close(); return null; }
  const f = limit / big, w = Math.max(1, Math.round(bmp.width * f)), h = Math.max(1, Math.round(bmp.height * f));
  const canvas = typeof OffscreenCanvas !== 'undefined' ? new OffscreenCanvas(w, h)
    : Object.assign(document.createElement('canvas'), { width: w, height: h });
  const c = canvas.getContext('2d');
  c.imageSmoothingQuality = 'high';
  c.drawImage(bmp, 0, 0, w, h);
  bmp.close();
  const type = mime === 'image/jpeg' ? 'image/jpeg' : 'image/png';
  const blob = canvas.convertToBlob ? await canvas.convertToBlob({ type, quality: 0.9 })
    : await new Promise(r => canvas.toBlob(r, type, 0.9));
  return { bytes: new Uint8Array(await blob.arrayBuffer()), mime: type };
}

/** A lighter copy of a VRM for the Orin's slow WiFi: textures over maxPx are scaled down (the
 *  thumbnail to 256 px); meshes, expressions, springs and the licence metadata are kept as they are.
 *  Returns the original buffer when nothing would get smaller. Only use it when the licence allows edits. */
export async function lighten(buf, { maxPx = 1024, onstep = () => {} } = {}) {
  const glb = readGlb(buf);
  if (!glb || (glb.json.buffers || []).length !== 1 || glb.json.buffers[0].uri) return buf;
  const j = glb.json, views = j.bufferViews || [];
  const ext = j.extensions || {};
  const thumbTex = ext.VRM?.meta?.texture, thumbImg = ext.VRMC_vrm?.meta?.thumbnailImage
    ?? (Number.isInteger(thumbTex) && thumbTex >= 0 ? j.textures?.[thumbTex]?.source : undefined);
  const replaced = new Map();
  const images = j.images || [];
  for (let i = 0; i < images.length; i++) {
    const im = images[i], v = views[im.bufferView];
    if (!v) continue;
    onstep(`Making textures lighter… ${i + 1}/${images.length}`);
    const bytes = glb.bin.subarray(v.byteOffset || 0, (v.byteOffset || 0) + v.byteLength);
    try {
      const out = await shrinkImage(bytes, im.mimeType || 'image/png', i === thumbImg ? 256 : maxPx);
      if (out && out.bytes.length < bytes.length) { replaced.set(im.bufferView, out.bytes); im.mimeType = out.mime; }
    } catch { /* an image the browser can't decode stays as it is */ }
  }
  if (!replaced.size) return buf;
  const parts = [];
  let off = 0;
  views.forEach((v, k) => {
    const data = replaced.get(k) || glb.bin.subarray(v.byteOffset || 0, (v.byteOffset || 0) + v.byteLength);
    const pad = (4 - (off % 4)) % 4;
    if (pad) parts.push(new Uint8Array(pad));
    off += pad;
    v.byteOffset = off; v.byteLength = data.length;
    parts.push(data);
    off += data.length;
  });
  const binLen = off + ((4 - (off % 4)) % 4);
  j.buffers[0].byteLength = binLen;
  let js = new TextEncoder().encode(JSON.stringify(j));
  const jsLen = js.length + ((4 - (js.length % 4)) % 4);
  const total = 12 + 8 + jsLen + 8 + binLen;
  const out = new Uint8Array(total), dv = new DataView(out.buffer);
  dv.setUint32(0, GLB, true); dv.setUint32(4, 2, true); dv.setUint32(8, total, true);
  dv.setUint32(12, jsLen, true); dv.setUint32(16, JSON_CHUNK, true);
  out.fill(0x20, 20, 20 + jsLen); out.set(js, 20);
  dv.setUint32(20 + jsLen, binLen, true); dv.setUint32(24 + jsLen, BIN_CHUNK, true);
  let at = 28 + jsLen;
  for (const p of parts) { out.set(p, at); at += p.length; }
  js = null;
  return out.buffer;
}

/** Send a VRM to the Orin; resolves with the server's {avatar} or rejects with its message. */
export function upload(buf, name, onprogress = () => {}) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open('POST', `api/avatars/upload?name=${encodeURIComponent(name)}`);
    x.setRequestHeader('Content-Type', 'application/octet-stream');
    x.upload.onprogress = e => e.lengthComputable && onprogress(e.loaded / e.total);
    x.onload = () => {
      let j = {};
      try { j = JSON.parse(x.responseText); } catch { /* not JSON */ }
      if (x.status === 200 && j.avatar) resolve(j); else reject(new Error(j.error?.message || `the Orin answered ${x.status}`));
    };
    x.onerror = () => reject(new Error('the upload was cut off'));
    x.send(buf);
  });
}

export const postJson = (url, body) => fetch(url, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
}).then(async r => {
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error?.message || r.status);
  return j;
});
