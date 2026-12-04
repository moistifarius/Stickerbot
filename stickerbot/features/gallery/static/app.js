"use strict";
/* Sticker gallery front end: one file, no build step, no framework.
   Rules that keep it safe under a strict CSP and with untrusted text (pack titles, names and tags come from
   Telegram users): text from the server only ever goes through textContent / createElement; no inline script or
   style; every state-changing request goes through api(), which adds the CSRF header. */
(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...kids);
    return node;
  };
  const state = { items: new Map(), selected: new Set(), next: null, done: false, loading: false, gen: 0,
                  anchor: null, packs: [], me: null, undo: null };
  const ERRORS = [
    ["cancelled", "undone"], ["pack is full", "target pack is full"], ["room for", "target pack is full"],
    ["same-document", "moving is switched off: Telegram kept one file in both packs; the owner must look"],
    ["no archived file", "no archived file to restore from"], ["not-active", "the sticker was removed meanwhile"],
  ];

  // ---------------------------------------------------------------- network
  async function api(path, opts = {}) {
    const init = { credentials: "same-origin", cache: "no-store" };
    if (opts.body !== undefined) {
      init.method = opts.method || "POST";
      init.headers = { "Content-Type": "application/json", "X-Requested-With": "stickerbot-gallery" };
      init.body = JSON.stringify(opts.body);
    }
    let resp;
    try {
      resp = await fetch(path, init);
    } catch (e) {
      toast("Connection lost. Reload the page to sign in again.");
      throw e;
    }
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 && !opts.noAuthRedirect) {
      if (data.auth === "password") showLogin(); else location.reload();
      throw new Error("signed out");
    }
    if (!resp.ok) throw Object.assign(new Error(data.error || `HTTP ${resp.status}`), { status: resp.status, data });
    return data;
  }

  let toastTimer = 0;
  function toast(text, sticky = false, undo = null) {
    $("toasttext").textContent = text;
    $("toastundo").hidden = !undo;
    state.undo = undo;
    $("toast").hidden = false;
    clearTimeout(toastTimer);
    if (!sticky) toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4000);
  }
  $("toastundo").addEventListener("click", () => { if (state.undo) state.undo(); });

  // ---------------------------------------------------------------- sign in
  function showLogin() {
    $("app").hidden = true;
    $("login").hidden = false;
    $("password").value = "";
    $("password").focus();
  }
  async function signIn() {
    $("loginerror").textContent = "";
    try {
      await api("/api/login", { body: { token: $("password").value }, noAuthRedirect: true });
      location.replace("/");
    } catch (e) {
      if (e.status === 429) $("loginerror").textContent = `Too many attempts. Try again in ${e.data.retry_after} s.`;
      else if (e.status === 401) $("loginerror").textContent = "Wrong password.";
      else $("loginerror").textContent = e.message;
    }
  }
  $("signin").addEventListener("click", signIn);
  $("password").addEventListener("keydown", (e) => { if (e.key === "Enter") signIn(); });
  $("signout").addEventListener("click", async () => {
    try { await api("/api/logout", { body: {} }); } catch (e) { /* shown by api() */ }
    location.replace("/");
  });

  // ---------------------------------------------------------------- media
  const live = new WeakMap();
  function media(item, large) {
    const alt = item.emoji.join(" ");
    if (!item.media) {
      return el("div", { className: "plain", textContent: alt || "?" }, el("small", { textContent: "not archived yet" }));
    }
    if (item.format === "video") {
      if (!large && item.thumb) return thumbImg(item, alt, "▶");
      const v = el("video", { muted: true, loop: true, playsInline: true, preload: "none", ariaLabel: alt });
      v.dataset.src = item.media;
      return v;
    }
    if (item.format === "animated") {
      const box = el("div", { className: "lottie", ariaLabel: alt });
      box.dataset.src = item.lottie;
      return box;
    }
    if (large || !item.thumb) return el("img", { src: item.media, alt, loading: "lazy", decoding: "async" });
    return thumbImg(item, alt, null);
  }
  // a thumbnail that cannot be made (404): fall back to the original file, or to a plain mark for video
  function thumbImg(item, alt, mark) {
    const img = el("img", { src: item.thumb, alt, loading: "lazy", decoding: "async" });
    img.addEventListener("error", () => {
      if (mark === null && img.dataset.fell !== "1") { img.dataset.fell = "1"; img.src = item.media; }
      else if (mark !== null) img.replaceWith(el("div", { className: "plain", textContent: mark }));
    });
    return img;
  }

  async function wake(node) {
    if (node.tagName === "VIDEO") {
      if (!node.src) node.src = node.dataset.src;
      node.play().catch(() => {});
      return;
    }
    if (live.has(node) || node.dataset.busy) return;
    node.dataset.busy = "1";
    try {
      const data = await (await fetch(node.dataset.src, { credentials: "same-origin" })).json();
      if (node.isConnected && node.dataset.busy) {
        live.set(node, window.lottie.loadAnimation(
          { container: node, renderer: "svg", loop: true, autoplay: true, animationData: data }));
      }
    } catch (e) {
      node.textContent = "✦";
    } finally {
      delete node.dataset.busy;
    }
  }
  function sleep(node) {
    if (node.tagName === "VIDEO") { node.pause(); return; }
    delete node.dataset.busy;
    const anim = live.get(node);
    if (anim) { anim.destroy(); live.delete(node); }
  }
  // only animated tiles near the viewport run; the rest are torn down
  const lazy = new IntersectionObserver((entries) => {
    for (const e of entries) (e.isIntersecting ? wake : sleep)(e.target);
  }, { rootMargin: "200px" });

  // ---------------------------------------------------------------- grid
  const selectable = () => state.me && (state.me.can.retag || state.me.can.delete || state.me.can.move || state.me.can.restore);
  function tile(item) {
    const t = el("div", { className: "tile", tabIndex: 0, title: `${item.emoji.join(" ")} ${item.tags.join(", ")}` });
    t.dataset.id = item.id;
    t.setAttribute("role", "option");
    t.setAttribute("aria-selected", state.selected.has(item.id));
    t.classList.toggle("selected", state.selected.has(item.id));
    t.classList.toggle("pending", Boolean(item.pending));
    t.classList.toggle("removed", item.status === "removed");
    const badge = { video: "▶", animated: "✦" }[item.format] || "";
    t.append(media(item, false), el("span", { className: "badge", textContent: badge }),
             el("button", { type: "button", className: "open", textContent: "⤢", ariaLabel: "Details" }));
    t.querySelectorAll("[data-src]").forEach((n) => lazy.observe(n));
    return t;
  }
  const tileOf = (id) => $("grid").querySelector(`.tile[data-id="${Number(id)}"]`);
  const killTile = (t) => { t.querySelectorAll("[data-src]").forEach((n) => { lazy.unobserve(n); sleep(n); }); };

  async function loadMore() {
    if (state.loading || state.done || !state.me) return;
    state.loading = true;
    const gen = state.gen;
    const p = new URLSearchParams({ limit: "60", view: $("view").value });
    for (const key of ["q", "pack", "format"]) if ($(key).value.trim()) p.set(key, $(key).value.trim());
    if (state.next) p.set("cursor", state.next);
    try {
      const page = await api("/api/stickers?" + p);
      if (gen !== state.gen) return;
      for (const item of page.items) {
        if (state.items.has(item.id)) continue;
        state.items.set(item.id, item);
        $("grid").append(tile(item));
      }
      state.next = page.next;
      state.done = page.next === null;
      $("empty").hidden = state.items.size > 0;
    } catch (e) {
      toast(e.message);
      state.done = true;
    } finally {
      if (gen === state.gen) state.loading = false;
    }
    if (gen === state.gen && nearBottom()) loadMore();
  }
  const nearBottom = () => $("sentinel").getBoundingClientRect().top < window.innerHeight + 600;

  function reset() {
    state.gen += 1;
    Object.assign(state, { next: null, done: false, loading: false, anchor: null });
    state.items.clear();
    state.selected.clear();
    $("grid").querySelectorAll(".tile").forEach(killTile);
    $("grid").replaceChildren();
    updateBar();
    loadMore();
  }
  new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting)) loadMore();
  }, { rootMargin: "600px" }).observe($("sentinel"));

  // ---------------------------------------------------------------- selection
  function setSelected(id, on) {
    on ? state.selected.add(id) : state.selected.delete(id);
    const t = tileOf(id);
    if (t) { t.classList.toggle("selected", on); t.setAttribute("aria-selected", on); }
  }
  function updateBar() {
    const view = $("view").value, can = state.me ? state.me.can : {};
    $("bar").hidden = state.selected.size === 0 || !selectable();
    $("count").textContent = `${state.selected.size} selected`;
    const show = { retag: can.retag && view !== "removed", move: can.move && view !== "removed",
                   delete: can.delete && view !== "removed", restore: can.restore && view === "removed" };
    $("bar").querySelectorAll("[data-op]").forEach((b) => { b.hidden = !show[b.dataset.op]; });
  }
  function clearSelection() {
    [...state.selected].forEach((id) => setSelected(id, false));
    updateBar();
  }
  function toggle(t, range) {
    if (!selectable()) return;
    const id = Number(t.dataset.id);
    if (state.items.get(id)?.pending) return;
    if (range && state.anchor !== null && tileOf(state.anchor)) {
      const tiles = [...$("grid").children];
      const [a, b] = [tiles.indexOf(tileOf(state.anchor)), tiles.indexOf(t)].sort((x, y) => x - y);
      tiles.slice(a, b + 1).forEach((n) => { if (!state.items.get(Number(n.dataset.id))?.pending) setSelected(Number(n.dataset.id), true); });
    } else {
      setSelected(id, !state.selected.has(id));
      state.anchor = id;
    }
    updateBar();
  }
  $("grid").addEventListener("click", (e) => {
    const t = e.target.closest(".tile");
    if (!t) return;
    if (e.target.closest(".open")) showDetail(Number(t.dataset.id)); else toggle(t, e.shiftKey);
  });
  $("grid").addEventListener("keydown", (e) => {
    const t = e.target.closest(".tile");
    if (t && e.target === t && (e.key === " " || e.key === "Enter")) { e.preventDefault(); toggle(t, e.shiftKey); }
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !document.querySelector("dialog[open]")) clearSelection(); });
  $("clear").addEventListener("click", clearSelection);

  // ---------------------------------------------------------------- detail
  const when = (ts) => (ts === null || ts === undefined ? "unknown" : new Date(ts * 1000).toLocaleString());
  function showDetail(id) {
    const item = state.items.get(id);
    if (!item) return;
    const node = media(item, true);
    $("stage").replaceChildren(node);
    if (node.dataset.src) wake(node);
    const admin = state.me.role === "admin";
    const rows = [["Emoji", item.emoji.join(" ") || "unknown"], ["Tags", item.tags.join(", ") || "none"],
                  ["Telegram keywords", item.keywords.join(", ") || "none"],
                  ["Pack", item.pack || "none"], ["From pack", item.source_title || item.source_set || "unknown"],
                  ["Added by", item.added_by || "unknown"], ["Added", when(item.added_at)],
                  ["Kind", item.format || "unknown"], ["Used", `${item.uses} times`]];
    if (admin && item.caption) rows.push(["Caption", item.caption]);
    if (item.status === "removed") {
      rows.push(["Removed", `${when(item.removed_at)} by ${item.removed_by || "unknown"} (${item.removed_reason || "unknown"})`]);
      if (item.lingering) rows.push(["Still in Telegram", `yes, until pack ${item.pack} gets its next sticker`]);
    }
    const nodes = rows.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })]);
    if (item.similar_to !== null) {
      const b = el("button", { type: "button", textContent: `#${item.similar_to}` });
      b.addEventListener("click", async () => {
        try {
          const other = await api(`/api/stickers/${item.similar_to}`);
          state.items.set(other.id, other);
          showDetail(other.id);
        } catch (e) { toast(e.message); }
      });
      nodes.push(el("dt", { textContent: "Looks like" }), el("dd", {}, b));
    }
    $("facts").replaceChildren(...nodes);
    if (!$("detail").open) $("detail").showModal();
  }
  $("detail").addEventListener("close", () => {
    $("stage").querySelectorAll("[data-src]").forEach(sleep);
    $("stage").replaceChildren();
  });

  // ---------------------------------------------------------------- edits (all go to the bot's queue)
  const words = (s) => s.split(/[\s,]+/).filter(Boolean);
  const graphemes = (s) => {
    const parts = s.split(/\s+/).filter(Boolean);
    if (!window.Intl || !Intl.Segmenter) return parts;
    const seg = new Intl.Segmenter();
    return parts.flatMap((p) => [...seg.segment(p)].map((x) => x.segment));
  };
  function openEdit(op) {
    const ids = [...state.selected];
    if (!ids.length) return;
    if (op === "delete") {
      if (confirm(`Delete ${ids.length} sticker(s) from the packs? They are blocked from being added again. ` +
                  "An admin can bring them back from the Removed view. They may stay in people's recently used stickers.")) {
        submit("delete", {});
      }
      return;
    }
    if (op === "restore") { submit("restore", {}); return; }
    const form = $("editform"), one = ids.length === 1 ? state.items.get(ids[0]) : null;
    form.dataset.op = op;
    $("edittitle").textContent = `${op === "move" ? "Move" : "Retag"} ${ids.length} sticker(s)`;
    $("emojirow").hidden = op !== "retag";
    $("tagsrow").hidden = op !== "retag";
    $("removerow").hidden = op !== "retag" || Boolean(one);
    $("packrow").hidden = op !== "move";
    $("emojilabel").textContent = one ? "Emoji (space separated, 1-20)" : "Emoji (space separated, 1-20; empty = keep)";
    $("tagslabel").textContent = one ? "Tags (replaces the list)" : "Tags to add";
    form.emoji.value = one ? one.emoji.join(" ") : "";
    form.tags.value = one ? one.tags.join(", ") : "";
    form.remove.value = "";
    form.to_pack.replaceChildren(...state.packs.map((p) => el("option", {
      value: p.name, textContent: `${p.title} (${p.count}${p.full ? ", full" : ""}${p.frozen ? ", rebuilding" : ""})`,
      disabled: p.full || p.frozen })));
    $("editerror").textContent = "";
    $("edit").showModal();
  }
  $("bar").addEventListener("click", (e) => { if (e.target.dataset.op) openEdit(e.target.dataset.op); });
  $("editform").addEventListener("submit", async (e) => {
    if (e.submitter?.value !== "ok") return;
    e.preventDefault();
    const form = e.target, op = form.dataset.op, one = state.selected.size === 1;
    let body = {};
    if (op === "move") {
      body = { to_pack: form.to_pack.value };
    } else {
      if (graphemes(form.emoji.value).length) body.emoji = graphemes(form.emoji.value);
      if (one) body.tags = words(form.tags.value);
      else {
        if (words(form.tags.value).length) body.add_tags = words(form.tags.value);
        if (words(form.remove.value).length) body.remove_tags = words(form.remove.value);
      }
    }
    try {
      await submit(op, body);
      $("edit").close();
    } catch (err) {
      $("editerror").textContent = err.message;
    }
  });

  async function submit(op, body) {
    const ids = [...state.selected];
    const res = await api("/api/stickers/bulk", { body: { op, ids, ...body } });
    for (const id of ids) {
      const item = state.items.get(id);
      if (item) item.pending = op === "delete" ? "remove" : op;
      tileOf(id)?.classList.add("pending");
    }
    clearSelection();
    if (op === "delete" && res.grace > 0) {
      toast(`Deleting ${res.queued} in ${Math.round(res.grace)} s.`, true, () => undo(res.batch, res.queued, ids));
    } else {
      toast(`${res.queued} queued`, true);
    }
    watch(res.batch, ids, res.queued);
  }

  async function undo(batch, n, ids) {
    try {
      const r = await api(`/api/batches/${batch}/cancel`, { body: {} });
      toast(r.cancelled < n ? `Undone: ${r.cancelled} kept, ${n - r.cancelled} already deleted` : `Undone: ${r.cancelled} kept`);
      await Promise.all(ids.map(refresh));
    } catch (e) { toast(e.message); }
  }

  const reasons = (errors) => [...new Set(errors.map((x) => {
    const text = x.replace(/^#\d+: /, "");
    const hit = ERRORS.find(([needle]) => text.includes(needle));
    return hit ? hit[1] : text;
  }))].join("; ");

  async function watch(batch, ids, n) {
    try {
      for (;;) {
        await new Promise((r) => setTimeout(r, 1000));
        const b = await api(`/api/batches/${batch}`);
        if (b.done && b.cancelled > 0) break;      // undone: the Undo toast already said what happened
        let text = `${b.op}: ${b.ok + b.dup + b.failed} of ${b.total} done`;
        if (b.failed) text += `, ${b.failed} failed: ${reasons(b.errors)}`;
        if (!state.undo || b.done) toast(text, !b.done);
        if (b.done) break;
      }
    } catch (e) { /* shown by api() */ } finally {
      await Promise.all(ids.map(refresh));
      pollQueue();
    }
  }

  async function refresh(id) {
    try {
      const item = await api(`/api/stickers/${id}`);
      const old = tileOf(id);
      const mismatch = (item.status === "removed") !== ($("view").value === "removed");
      state.items.set(id, item);
      if (old && mismatch) { killTile(old); old.remove(); state.items.delete(id); }
      else if (old) { killTile(old); old.replaceWith(tile(item)); }
    } catch (e) {
      if (e.status !== 404) return;
      state.items.delete(id);
      const old = tileOf(id);
      if (old) { killTile(old); old.remove(); }
    }
  }

  // ---------------------------------------------------------------- queue indicator and activity
  async function pollQueue() {
    if (document.visibilityState !== "visible" || !state.me) return;
    try {
      const q = await api("/api/queue");
      let text = "";
      if (q.jobs || q.flood_until) {
        text = `Queue: ${q.jobs}`;
        if (q.flood_until) text += `, Telegram asked us to wait until ${new Date(q.flood_until * 1000).toLocaleTimeString()}`;
        if (q.rebuild) text += " · rebuild in progress";
      } else if (q.rebuild) text = "rebuild in progress";
      $("queue").textContent = text;
    } catch (e) { /* shown by api() */ }
  }
  setInterval(pollQueue, 5000);
  document.addEventListener("visibilitychange", pollQueue);

  $("activitybtn").addEventListener("click", async () => {
    try {
      const { items } = await api("/api/audit?limit=50");
      $("activitylist").replaceChildren(...items.map((r) =>
        el("li", { textContent: `${new Date(r.ts * 1000).toLocaleString()} ${r.who} ${r.op} ${r.n}` })));
      $("activity").showModal();
    } catch (e) { toast(e.message); }
  });

  // ---------------------------------------------------------------- start
  let debounce = 0;
  $("q").addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(reset, 250); });
  for (const id of ["pack", "format", "view"]) $(id).addEventListener("change", reset);

  async function start() {
    let me;
    try { me = await api("/api/me"); } catch (e) { return; }
    state.me = me;
    $("login").hidden = true;
    $("app").hidden = false;
    $("removedopt").hidden = me.role !== "admin";
    $("activitybtn").hidden = me.role !== "admin";
    $("signout").hidden = me.auth !== "password";
    try {
      const { packs } = await api("/api/packs");
      state.packs = packs;
      $("pack").append(...packs.map((p) => el("option", { value: p.name, textContent: `${p.title} (${p.count})` })));
    } catch (e) { /* shown by api() */ }
    reset();
    pollQueue();
  }
  start();
})();
