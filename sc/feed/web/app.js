"use strict";
// sc-feed PWA. Feed text comes from third-party sources: it is only ever set
// with textContent, and only http(s) links are rendered.

(() => {
  const $ = (sel) => document.querySelector(sel);
  const KEY = { token: "scf.token", seen: "scf.seen", cache: "scf.cache." };
  const state = { tab: "latest", account: null, cursor: null, offset: 0, done: false, loading: false,
    accounts: {}, me: null, gen: 0 };

  // ── storage (can be unavailable: private mode, embedded views) ──────────
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* not persisted */ } },
    del(k) { try { localStorage.removeItem(k); } catch { /* nothing to do */ } },
  };
  let memToken = store.get(KEY.token);

  // ── API ─────────────────────────────────────────────────────────────────
  class AuthLost extends Error {}
  async function api(path, opts = {}) {
    const headers = Object.assign({ Authorization: `Bearer ${memToken}` }, opts.headers || {});
    if (opts.body && typeof opts.body !== "string") {
      headers["Content-Type"] = "application/json";
      opts = Object.assign({}, opts, { body: JSON.stringify(opts.body) });
    }
    const res = await fetch(path, Object.assign({}, opts, { headers, cache: "no-store" }));
    if (res.status === 401 || res.status === 403) throw new AuthLost(res.status === 403 ? "service token" : "token");
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try { msg = (await res.json()).error.message || msg; } catch { /* keep status */ }
      throw new Error(msg);
    }
    return res.json();
  }

  // ── helpers ─────────────────────────────────────────────────────────────
  function safeUrl(u) {
    try { const url = new URL(u); return url.protocol === "https:" || url.protocol === "http:" ? url.href : null; }
    catch { return null; }
  }
  function hue(s) { let h = 0; for (const c of s) h = (h * 31 + c.charCodeAt(0)) >>> 0; return h % 360; }
  function initials(name) {
    const parts = name.replace(/[^A-Za-z0-9 ]/g, " ").trim().split(/\s+/);
    return ((parts[0] || "?")[0] + (parts[1] ? parts[1][0] : (parts[0] || "")[1] || "")).toUpperCase();
  }
  function ago(ts) {
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return "now";
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    if (s < 86400) return `${Math.floor(s / 3600)}h`;
    if (s < 7 * 86400) return `${Math.floor(s / 86400)}d`;
    return new Date(ts * 1000).toLocaleDateString("en-AU", { day: "numeric", month: "short" });
  }
  function host(u) { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; } }
  function show(el, on) { el.hidden = !on; }

  // ── rendering ───────────────────────────────────────────────────────────
  const tpl = $("#post-tpl");
  function renderPost(p, opts = {}) {
    const node = tpl.content.firstElementChild.cloneNode(true);
    const name = p.account.name || p.account.handle;
    const av = node.querySelector(".avatar");
    av.textContent = initials(name);
    av.style.background = `hsl(${hue(p.account.handle)} 70% 62%)`;
    const nameBtn = node.querySelector(".name");
    nameBtn.textContent = name;
    nameBtn.addEventListener("click", () => setAccount(p.account.handle));
    node.querySelector(".handle").textContent = `@${p.account.handle}`;
    const when = node.querySelector(".when");
    when.textContent = ago(p.ts);
    when.dateTime = new Date(p.ts * 1000).toISOString();
    when.title = new Date((p.published || p.ts) * 1000).toLocaleString("en-AU");
    if (p.breaking) { node.querySelector(".breaking").hidden = false; node.classList.add("is-breaking"); }
    if (p.kind === "update") node.querySelector(".update").hidden = false;
    node.querySelector(".text").textContent = p.text;
    const link = safeUrl(p.url);
    const src = node.querySelector(".source");
    if (link) {
      src.href = link;
      const extra = (p.extra || "").split(" · http")[0];
      src.textContent = `${p.source} · ${host(link)}${extra ? " · " + extra : ""}`;
    } else src.remove();
    if (p.skeptic) {
      node.querySelector(".skeptic").hidden = false;
      node.querySelector(".skeptic-text").textContent = p.skeptic;
    }
    const thread = node.querySelector(".thread-btn");
    thread.textContent = `${p.n_sources} src${p.thread > 1 ? ` · ${p.thread} posts` : ""}`;
    if (opts.inThread) thread.remove();
    else thread.addEventListener("click", () => openThread(p.story_id));
    wireToggle(node.querySelector(".like"), p, "like", "liked", "♥", "♡");
    wireToggle(node.querySelector(".save"), p, "bookmark", "bookmarked", "⚑", "⚐");
    node.querySelector(".mute").addEventListener("click", () => muteAccount(p.account.handle, name));
    const via = node.querySelector(".via");
    via.textContent = p.via === "llm" ? "✎ written locally" : "headline";
    via.title = p.via === "llm" ? "Rephrased by the Orin's model from the sources, checked against them"
      : "The source's own headline";
    if (p.score) via.title += ` · score ${p.score.total} (recency ${p.score.recency}, coverage ${p.score.coverage}, `
      + `you ${p.score.affinity})`;
    return node;
  }
  function wireToggle(btn, p, kind, field, onGlyph, offGlyph) {
    const paint = () => { btn.textContent = p[field] ? onGlyph : offGlyph; btn.setAttribute("aria-pressed", String(!!p[field])); };
    paint();
    btn.addEventListener("click", async () => {
      p[field] = !p[field]; paint();
      try { await api(`/api/posts/${p.id}/${kind}`, { method: p[field] ? "PUT" : "DELETE" }); }
      catch (e) { p[field] = !p[field]; paint(); handle(e); }
    });
  }

  // ── timeline ────────────────────────────────────────────────────────────
  const timeline = $("#timeline");
  const more = $("#more");
  function reset() {
    state.gen += 1; state.cursor = null; state.offset = 0; state.done = false; state.loading = false;
    timeline.replaceChildren(); show($("#empty"), false);
  }
  function cacheKey() { return KEY.cache + state.tab + (state.account || ""); }

  async function load() {
    if (!memToken || state.loading || state.done) return;
    state.loading = true; show(more, true);
    const gen = state.gen;
    const first = timeline.childElementCount === 0;
    try {
      // Everything this request depends on is captured now, and a response that
      // arrives after a tab/filter switch (gen changed) touches no state at all.
      const tab = state.tab;
      let posts;
      if (tab === "saved") {
        const data = await api("/api/bookmarks");
        if (gen !== state.gen) return;
        posts = data.posts; state.done = true;
      } else {
        const q = new URLSearchParams({ mode: tab, limit: "25" });
        if (state.account) q.set("account", state.account);
        if (tab === "latest" && state.cursor) q.set("before", state.cursor);
        if (tab === "top") q.set("offset", String(state.offset));
        const data = await api(`/api/feed?${q}`);
        if (gen !== state.gen) return;
        posts = data.posts;
        if (tab === "latest") { state.cursor = data.next_before; state.done = !data.next_before; }
        else { state.offset = data.next_offset || 0; state.done = data.next_offset == null; }
      }
      if (first) { store.set(cacheKey(), JSON.stringify(posts.slice(0, 25))); setNet(true); }
      for (const p of posts) timeline.appendChild(renderPost(p));
      // A short page that isn't the end (mutes filtered most of it) won't move
      // the scroll sentinel, so ask for the next page straight away.
      if (!state.done && posts.length < 25) setTimeout(load, 0);
      if (first && posts.length === 0) {
        $("#empty").textContent = state.tab === "saved" ? "Nothing saved yet." : "No posts yet. The first fetch runs a "
          + "minute after sc-feed starts; tap ⟳ to run one now.";
        show($("#empty"), true);
      }
    } catch (e) {
      if (gen !== state.gen) return;
      if (e instanceof AuthLost) return handle(e);
      if (first) {
        const cached = store.get(cacheKey());
        if (cached) { try { JSON.parse(cached).forEach((p) => timeline.appendChild(renderPost(p))); } catch { /* bad cache */ } }
      }
      setNet(false); state.done = true;
    } finally {
      if (gen === state.gen) { state.loading = false; show(more, false); }
    }
  }
  new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) load(); },
    { rootMargin: "800px" }).observe($("#sentinel"));
  window.addEventListener("scroll", () => {
    if (window.innerHeight + window.scrollY > document.body.offsetHeight - 900) load();
  }, { passive: true });

  function setNet(ok) { show($("#net"), !ok); }
  function setTab(tab) {
    state.tab = tab;
    document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
    reset(); load();
  }
  function setAccount(acct) {
    state.account = acct;
    show($("#account-filter"), !!acct);
    if (acct) $("#account-filter-label").textContent = `Only @${acct}`;
    if (state.tab === "saved") state.tab = "latest";
    setTab(state.tab);
  }
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
  $("#account-filter-clear").addEventListener("click", () => setAccount(null));

  async function muteAccount(acct, name) {
    if (!window.confirm(`Mute ${name} (@${acct})? You can unmute in Settings.`)) return;
    try { await api("/api/mutes", { method: "POST", body: { kind: "account", value: acct } }); setTab(state.tab); }
    catch (e) { handle(e); }
  }

  // ── thread / catch-up sheet ─────────────────────────────────────────────
  const sheet = $("#thread");
  function openSheet(el) { el.hidden = false; el.scrollTop = 0; document.body.style.overflow = "hidden"; }
  function closeSheet(el) { el.hidden = true; document.body.style.overflow = ""; }
  async function openThread(storyId) {
    $("#thread-title").textContent = "Thread";
    $("#thread-posts").replaceChildren(); $("#thread-items").replaceChildren();
    show($("#thread-items").previousElementSibling, true);
    openSheet(sheet);
    try {
      const data = await api(`/api/story/${storyId}`);
      for (const p of data.posts) $("#thread-posts").appendChild(renderPost(p, { inThread: true }));
      for (const it of data.items.slice().reverse()) {
        const li = document.createElement("li");
        const url = safeUrl(it.url);
        const a = document.createElement(url ? "a" : "span");
        if (url) { a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer"; }
        a.textContent = it.title;
        const meta = document.createElement("small");
        meta.textContent = ` — ${it.source}${it.author ? " · " + it.author : ""} · ${ago(it.published)}`;
        li.append(a, meta);
        $("#thread-items").appendChild(li);
      }
    } catch (e) { handle(e); }
  }
  $("#thread-back").addEventListener("click", () => closeSheet(sheet));

  async function checkCatchup() {
    const seen = Number(store.get(KEY.seen) || 0);
    const now = Date.now() / 1000;
    store.set(KEY.seen, String(now));
    if (!seen || now - seen < 4 * 3600) return;
    try {
      const data = await api(`/api/catchup?since=${seen}&limit=15`);
      if (!data.total) return;
      const hours = Math.round((now - seen) / 3600);
      $("#catchup-text").textContent = `Away ${hours}h · ${data.total} stories moved`;
      show($("#catchup"), true);
      $("#catchup-open").onclick = () => {
        show($("#catchup"), false);
        $("#thread-title").textContent = `Catch-up · top ${data.posts.length} of ${data.total}`;
        $("#thread-posts").replaceChildren(...data.posts.map((p) => renderPost(p)));
        $("#thread-items").replaceChildren();
        show($("#thread-items").previousElementSibling, false);
        openSheet(sheet);
      };
    } catch (e) { if (e instanceof AuthLost) handle(e); }
  }
  $("#catchup-dismiss").addEventListener("click", () => show($("#catchup"), false));

  // ── settings ────────────────────────────────────────────────────────────
  const settings = $("#settings");
  async function openSettings() {
    openSheet(settings);
    $("#who").textContent = state.me ? `Signed in as ${state.me.user}. Posts are ${state.me.llm
      ? "written by the Orin's local model when it's free" : "source headlines (model lane off)"}.` : "";
    try {
      const [m, s] = await Promise.all([api("/api/mutes"), api("/api/status")]);
      const ul = $("#mutes"); ul.replaceChildren();
      if (!m.mutes.length) { const li = document.createElement("li"); li.className = "dim"; li.textContent = "Nothing muted."; ul.append(li); }
      for (const mu of m.mutes) {
        const li = document.createElement("li");
        const label = document.createElement("span");
        label.textContent = mu.kind === "account" ? `@${mu.value}` : `“${mu.value}”`;
        const b = document.createElement("button"); b.className = "link"; b.textContent = "unmute";
        b.addEventListener("click", async () => {
          try {
            await api(`/api/mutes?${new URLSearchParams({ kind: mu.kind, value: mu.value })}`, { method: "DELETE" });
            li.remove(); reset(); load();
          } catch (e) { handle(e); }
        });
        li.append(label, b); ul.append(li);
      }
      const lc = s.last_cycle;
      $("#cycle").textContent = lc ? `Last fetch ${ago(lc.started)} ago: ${lc.new_items} new items, ${lc.posts_llm} written, `
        + `${lc.posts_title} headlines, ${Object.keys(lc.errors || {}).length} failing. Store: ${s.store.posts} posts, `
        + `${s.store.stories} stories.` : "No fetch has run yet.";
      const src = $("#sources"); src.replaceChildren();
      for (const st of s.sources) {
        const li = document.createElement("li");
        const name = document.createElement("strong"); name.textContent = st.name;
        const info = document.createElement("small");
        info.textContent = st.fails ? ` — failing ×${st.fails}: ${st.last_error}` : ` — ok ${st.last_ok ? ago(st.last_ok) : "never"} · ${st.items_total} items`;
        if (st.fails) info.className = "bad";
        li.append(name, info); src.append(li);
      }
    } catch (e) { handle(e); }
  }
  $("#settings-btn").addEventListener("click", openSettings);
  $("#settings-back").addEventListener("click", () => closeSheet(settings));
  $("#mute-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const v = $("#mute-word").value.trim();
    if (v.length < 2) return;
    try { await api("/api/mutes", { method: "POST", body: { kind: "keyword", value: v } }); $("#mute-word").value = ""; await openSettings(); reset(); load(); }
    catch (e) { handle(e); }
  });
  $("#logout").addEventListener("click", () => { memToken = null; store.del(KEY.token); closeSheet(settings); boot(); });

  $("#refresh").addEventListener("click", async () => {
    const btn = $("#refresh"); btn.classList.add("spin");
    try { await api("/api/refresh", { method: "POST" }); } catch (e) { handle(e); }
    setTimeout(() => { btn.classList.remove("spin"); reset(); load(); }, 4000);
  });

  // ── auth ────────────────────────────────────────────────────────────────
  function handle(e) {
    if (e instanceof AuthLost) {
      memToken = null; store.del(KEY.token);
      $("#login-error").textContent = e.message === "service token" ? "That's a service token. Use your own line."
        : "That token wasn't accepted."; show($("#login-error"), true);
      boot();
    } else { setNet(false); console.warn(e); }
  }
  $("#login-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    memToken = $("#token").value.trim(); store.set(KEY.token, memToken); $("#token").value = "";
    boot();
  });

  async function boot() {
    const authed = !!memToken;
    show($("#login"), !authed); show(timeline, authed); show($("#top"), true);
    document.querySelectorAll(".tabs, #refresh, #settings-btn").forEach((el) => { el.hidden = !authed; });
    if (!authed) { reset(); return; }
    try {
      state.me = await api("/api/me");
      show($("#login-error"), false);
      document.title = state.me.title; $("#title").textContent = state.me.title;
      state.accounts = Object.fromEntries(state.me.accounts.map((a) => [a.handle, a]));
    } catch (e) { if (e instanceof AuthLost) return handle(e); setNet(false); }
    reset(); load(); checkCatchup();
  }

  // Poll for new posts while the tab is visible and scrolled to the top.
  setInterval(() => {
    if (document.visibilityState === "visible" && memToken && state.tab !== "saved" && window.scrollY < 50
        && $("#thread").hidden && $("#settings").hidden) { reset(); load(); }
  }, 5 * 60 * 1000);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && memToken) checkCatchup(); });

  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { /* http on LAN: no SW */ });
  boot();
})();
