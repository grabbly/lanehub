// Runs on meet.google.com. While the operator has hints switched on, it reads
// the call's live captions (only what Meet already shows on this screen) into
// the hub's Meet lane and shows the hub's hints in a small panel in the
// corner. It never turns captions on, never types into Meet and never sends
// anything to the people on the call.

// --- turning growing caption blocks into finished lines ---------------------
//
// Meet grows a speaker's block word by word and keeps rewriting its last
// words. A line goes to the hub only when it is done:
//   (a) a newer block appeared below it (the speaker changed) and it has not
//       changed for SETTLE_MS (Meet still fixes the last words for a moment);
//   (b) its text has not changed for QUIET_MS;
//   (c) it reached MAX_CHARS: cut at a sentence end (else a space), the rest
//       keeps growing as the next part;
//   (d) its block left the page, or reading stops (flush).
// Text already sent is never sent again: if the speaker goes on in the same
// block, the new text becomes the next part. Line id =
// "<meeting>:<block>" for the first part, "<meeting>:<block>:<part>" after.
// No DOM and no clock in here (time is passed in), so it can be tested alone.

globalThis.LaneHubMeetLines = (() => {
  const QUIET_MS = 2500;
  const MAX_CHARS = 400;
  const SETTLE_MS = 800;
  const RECENT_MS = 15000; // a block that left the page can come back this long
  const LEAD = /^[\s.,!?;:…\-–—]+/;

  // Letters and digits only, lower case, with each one's index in s.
  function norm(s) {
    let out = "";
    const idx = [];
    for (let i = 0; i < s.length; i++) {
      const c = s[i];
      if (!/[\p{L}\p{N}]/u.test(c)) continue;
      const lc = c.toLowerCase();
      out += lc;
      for (let k = 0; k < lc.length; k++) idx.push(i);
    }
    return { s: out, idx };
  }

  // Where the not-yet-sent part of `text` begins, given `done` — the text
  // already sent, as Meet showed it then. Meet may since have changed case
  // and punctuation, cut the start of a long block, or rewritten a word.
  function startOfNew(done, text) {
    if (!done) return 0;
    if (text.startsWith(done)) return done.length;
    const d = norm(done);
    const t = norm(text);
    if (!d.s) return 0;
    if (t.s.startsWith(d.s)) return t.idx[d.s.length - 1] + 1;
    // the start of the block was cut off: find the end of what was sent
    if (d.s.length >= 12) {
      const anchor = d.s.slice(-24);
      const pos = t.s.indexOf(anchor);
      if (pos >= 0) return t.idx[pos + anchor.length - 1] + 1;
    }
    // a word already sent was rewritten: resend from the start of that word
    let k = 0;
    while (k < d.s.length && k < t.s.length && d.s[k] === t.s[k]) k++;
    if (k >= t.s.length) return text.length;
    if (!k) return 0;
    let i = t.idx[k - 1] + 1;
    while (i > 0 && !/\s/.test(text[i - 1])) i--;
    return i;
  }

  // Where to cut a text longer than max: after the last sentence end, else
  // the last space, else at max.
  function cutAt(p, max = MAX_CHARS) {
    const head = p.slice(0, max);
    let best = -1;
    const re = /[.!?…]+["»”')\]]*\s/g;
    let m;
    while ((m = re.exec(head))) best = m.index + m[0].length;
    if (best >= max * 0.3) return best;
    const sp = head.lastIndexOf(" ");
    return sp >= max * 0.3 ? sp + 1 : max;
  }

  function create({ meeting, counter = 0, quietMs = QUIET_MS, maxChars = MAX_CHARS, settleMs = SETTLE_MS } = {}) {
    const blocks = new Map(); // key -> block state
    let recent = []; // blocks that left the page, newest last
    let out = [];

    function newBlock(item, now) {
      return { n: ++counter, part: 0, speaker: item.speaker, own: !!item.own, done: "", text: "", start: 0, pending: "", changedAt: now, since: 0, goneAt: 0 };
    }

    function setText(b, text, now) {
      if (text === b.text) return;
      b.text = text;
      b.changedAt = now;
      const start = startOfNew(b.done, text);
      b.done = text.slice(0, start);
      const rest = text.slice(start);
      const lead = rest.match(LEAD)?.[0].length ?? 0;
      b.start = start + lead;
      b.pending = text.slice(b.start).trim();
      if (b.pending && !b.since) b.since = now;
      if (!b.pending) b.since = 0;
    }

    function emit(b, text, now) {
      b.part += 1;
      out.push({
        id: `${meeting}:${b.n}${b.part > 1 ? `:${b.part}` : ""}`,
        from: (b.speaker || "?").slice(0, 200),
        text,
        date: Math.floor((b.since || now) / 1000),
        own: b.own,
      });
    }

    // Send what is waiting in b: all of it, or (cut) just the first piece.
    function send(b, now, cut = false) {
      if (!b.pending) return;
      const n = cut ? cutAt(b.pending, maxChars) : b.pending.length;
      const piece = b.pending.slice(0, n).trim();
      if (piece) emit(b, piece, now);
      // the pending text starts at b.start; trim() only removed leading spaces
      const leading = b.text.slice(b.start).length - b.text.slice(b.start).trimStart().length;
      const end = b.start + leading + n;
      b.done = b.text.slice(0, end);
      const rest = b.text.slice(end);
      const lead = rest.match(LEAD)?.[0].length ?? 0;
      b.start = end + lead;
      b.pending = b.text.slice(b.start).trim();
      b.since = b.pending ? now : 0;
    }

    function sendLong(b, now) {
      while (b.pending.length >= maxChars) send(b, now, true);
    }

    // A block element Meet replaced (or the captions area came back): the
    // same speaker, text that starts like a block that just left the page.
    function adopt(item, now) {
      const t = norm(item.text).s;
      for (let i = recent.length - 1; i >= 0; i--) {
        const b = recent[i];
        if (b.key === item.key) return recent.splice(i, 1)[0];
        if (now - b.goneAt > RECENT_MS || b.speaker !== item.speaker) continue;
        const head = norm(b.text).s.slice(0, 30);
        if (head.length >= 12 && t.startsWith(head)) return recent.splice(i, 1)[0];
      }
      return null;
    }

    function track(items, now, baseline) {
      const present = new Set(items.map((x) => x.key));
      for (const [key, b] of blocks) {
        if (present.has(key)) continue;
        blocks.delete(key);
        send(b, now); // (d) left the page
        b.goneAt = now;
        recent.push(b);
      }
      recent = recent.filter((b) => now - b.goneAt <= RECENT_MS).slice(-8);
      for (const item of items) {
        let b = blocks.get(item.key);
        if (b && item.speaker && b.speaker && item.speaker !== b.speaker) {
          send(b, now); // Meet reused the element for someone else
          b = null;
        }
        if (!b) {
          b = adopt(item, now) || newBlock(item, now);
          b.key = item.key;
          blocks.set(item.key, b);
        }
        if (item.speaker) b.speaker = item.speaker;
        b.own = !!item.own;
        if (baseline) {
          // already on screen when reading started: not ours to send
          b.text = item.text;
          b.done = item.text;
          b.start = item.text.length;
          b.pending = "";
          b.since = 0;
          b.changedAt = now;
        } else {
          setText(b, item.text, now);
        }
      }
    }

    return {
      // items: [{key, speaker, text, own}] in page order. Returns the lines
      // finished by this step.
      update(items, now) {
        track(items, now, false);
        items.forEach((item, i) => {
          const b = blocks.get(item.key);
          sendLong(b, now); // (c)
          const quiet = now - b.changedAt;
          if (quiet >= quietMs) send(b, now); // (b)
          else if (i < items.length - 1 && quiet >= settleMs) send(b, now); // (a)
        });
        const done = out;
        out = [];
        return done;
      },
      // What is on the page when reading starts is skipped.
      baseline(items, now) {
        track(items, now, true);
        out = [];
      },
      // Send everything still waiting (reading stops, the call ended).
      flush(now) {
        for (const b of blocks.values()) send(b, now);
        const done = out;
        out = [];
        return done;
      },
      get counter() {
        return counter;
      },
    };
  }

  return { create, startOfNew, cutAt, QUIET_MS, MAX_CHARS };
})();

// --- the content script ------------------------------------------------------

(() => {
  if (typeof document === "undefined" || !globalThis.LaneHubMeetParser) return; // loaded by a test
  const api = globalThis.browser ?? globalThis.chrome;
  const P = globalThis.LaneHubMeetParser;
  const L = globalThis.LaneHubMeetLines;

  const TICK_MS = 500; // read the captions
  const SEND_MS = 2000; // batch lines to the hub
  const HINT_POLL_MS = 5000;
  const PATH_MS = 1500; // Meet is a single-page app
  const BATCH_MAX = 500;
  const KEEP_STATE_DAYS = 3;
  const REMIND_MS = 3 * 60 * 1000;
  const LEFT_MS = 5000;

  let meeting = ""; // code of the meeting on this page, "" elsewhere
  let mstate = null; // {on, reminded, counter, lines} for this meeting, kept in storage
  let lines = null; // finalizer, while reading
  let started = false; // "start" went to the hub (or is queued) and "end" not yet
  let inCall = false;
  let outSince = 0; // when the hang-up button was last missing while reading
  let captions = false;
  let hubError = "";
  let configError = "";
  const queue = new Map(); // line id -> line, waiting to go to the hub
  const events = []; // {kind, meeting, title} waiting to go
  let sending = false;
  let hints = []; // open hints from the hub
  const hidden = new Set(); // hint ids the operator closed here
  const marked = new Set(); // hint ids already reported as shown
  let remindUntil = 0;

  function call(type, extra = {}) {
    return new Promise((resolve) => {
      try {
        api.runtime.sendMessage({ type, ...extra }, (res) => {
          resolve(res ?? { ok: false, error: api.runtime.lastError?.message ?? "no response" });
        });
      } catch (e) {
        resolve({ ok: false, error: String(e?.message ?? e) }); // extension reloaded
      }
    });
  }

  // --- per-meeting state (on/off, reminder shown, block counter) -------------

  const stateKey = (code) => `meet:${code}`;

  async function loadState(code) {
    const key = stateKey(code);
    const got = await api.storage.local.get([key, "meetRecent"]);
    // forget meetings older than a few days
    const recent = got.meetRecent || {};
    const cutoff = Date.now() - KEEP_STATE_DAYS * 86400 * 1000;
    const old = Object.keys(recent).filter((c) => recent[c] < cutoff);
    if (old.length) {
      old.forEach((c) => delete recent[c]);
      await api.storage.local.remove(old.map(stateKey));
    }
    recent[code] = Date.now();
    await api.storage.local.set({ meetRecent: recent });
    return { on: false, reminded: false, counter: 0, lines: 0, ...(got[key] || {}) };
  }

  function saveState() {
    if (!meeting || !mstate) return;
    if (lines) mstate.counter = lines.counter;
    api.storage.local.set({ [stateKey(meeting)]: mstate });
  }

  // --- talking to the hub -----------------------------------------------------

  function queueLines(list) {
    for (const line of list) queue.set(line.id, line);
  }

  async function sendNow() {
    if (sending) return;
    sending = true;
    try {
      while (events.length && events[0].kind === "start") {
        const ev = events[0];
        const res = await call("meetEvent", { payload: ev });
        if (!res.ok) return fail(res.error);
        events.shift();
      }
      while (queue.size) {
        const batch = [...queue.values()].slice(0, BATCH_MAX);
        const code = batch[0].id.split(":")[0];
        const res = await call("meetIngest", { payload: { meeting: code, title: P.meetingTitle(), lines: batch } });
        if (!res.ok) return fail(res.error);
        batch.forEach((l) => queue.get(l.id) === l && queue.delete(l.id));
        if (mstate && code === meeting) {
          mstate.lines += batch.length;
          saveState();
        }
      }
      while (events.length) {
        const res = await call("meetEvent", { payload: events[0] });
        if (!res.ok) return fail(res.error);
        events.shift();
      }
      hubError = "";
    } finally {
      sending = false;
      render();
    }
  }

  function fail(error) {
    hubError = error || "no answer";
    render();
  }

  // --- reading ------------------------------------------------------------------

  function begin() {
    started = true;
    lines = L.create({ meeting, counter: mstate.counter });
    lines.baseline(P.readCaptions(), Date.now());
    events.push({ meeting, kind: "start", title: P.meetingTitle() });
    sendNow();
  }

  // Leaving the call, switching hints off, another meeting: send what is
  // waiting, then "end".
  function finish() {
    if (!started) return;
    started = false;
    if (lines) queueLines(lines.flush(Date.now()));
    saveState();
    lines = null;
    events.push({ meeting, kind: "end", title: P.meetingTitle() });
    sendNow();
  }

  function tick() {
    if (!meeting || !mstate?.on || configError) return render();
    const now = Date.now();
    const seen = P.inCall();
    if (seen) outSince = 0;
    else if (!outSince) outSince = now;
    // left the call: the hang-up button has been gone for LEFT_MS (it may
    // vanish for a moment while Meet redraws its controls)
    inCall = seen || (started && now - outSince < LEFT_MS);
    if (inCall && !started) begin();
    if (!inCall && started) finish();
    if (started) {
      captions = P.captionsOn();
      const got = lines.update(P.readCaptions(), Date.now());
      if (got.length) {
        queueLines(got);
        saveState();
      }
    }
    render();
  }

  // --- hints ----------------------------------------------------------------------

  async function pollHints() {
    if (!meeting || !mstate?.on) return;
    if (configError) return checkConfig(); // settings may have been filled in since
    const res = await call("meetHints");
    if (!res.ok) return fail(res.error);
    hubError = "";
    hints = Array.isArray(res.data?.hints) ? res.data.hints : [];
    render();
  }

  function shownHints() {
    return hints.filter((h) => !hidden.has(h.id)).slice(-3);
  }

  function markShown(list) {
    for (const h of list) {
      if (h.status !== "pending" || marked.has(h.id)) continue;
      marked.add(h.id);
      call("meetHint", { id: h.id, status: "shown" });
    }
  }

  function dismiss(id) {
    hidden.add(id);
    call("meetHint", { id, status: "dismissed" }); // 409 if already closed: fine
    render();
  }

  // --- the corner panel (only this browser sees it) --------------------------------

  const CSS = `
    :host { all: initial; }
    .box { font: 12px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #f2f2f7;
      background: rgba(32, 33, 36, .94); border: 1px solid rgba(255,255,255,.14); border-radius: 10px;
      box-shadow: 0 4px 16px rgba(0,0,0,.35); width: 300px; max-width: calc(100vw - 32px); overflow: hidden; }
    .box.folded { width: auto; }
    .head { display: flex; align-items: center; gap: 6px; padding: 6px 8px; }
    .title { font-weight: 600; cursor: default; user-select: none; }
    .spacer { flex: 1; }
    button { font: inherit; color: inherit; background: rgba(255,255,255,.1); border: 0; border-radius: 6px;
      padding: 3px 8px; cursor: pointer; }
    button:hover { background: rgba(255,255,255,.2); }
    button.on { background: #1e8e3e; }
    button.x, button.fold { background: none; padding: 0 4px; font-size: 14px; line-height: 1; }
    .body { padding: 0 8px 8px; }
    .folded .body { display: none; }
    .status { color: #bdc1c6; }
    .status.warn { color: #fdd663; }
    .status.err { color: #f28b82; }
    .remind { margin-top: 6px; padding: 5px 7px; border-radius: 6px; background: rgba(253,214,99,.15); color: #fdd663;
      display: flex; gap: 6px; align-items: flex-start; }
    .remind[hidden] { display: none; }
    ul { list-style: none; margin: 6px 0 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
    li { display: flex; gap: 6px; align-items: flex-start; padding: 6px 7px; border-radius: 6px; background: rgba(138,180,248,.14); }
    li span, .remind span { flex: 1; white-space: pre-wrap; overflow-wrap: anywhere; }
  `;

  function el(tag, cls = "", ...children) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (tag === "button") node.type = "button";
    node.append(...children);
    return node;
  }

  let host = null;
  let ui = null;
  let hintsShown = ""; // what the list shows now, to rebuild it only on change
  let folded = false;
  let lastStatusText = "";

  function panel() {
    if (host) return ui;
    host = document.createElement("div");
    host.style.cssText = "position:fixed;left:16px;bottom:96px;z-index:2147483647;";
    const root = host.attachShadow({ mode: "closed" });
    // built element by element: Meet enforces Trusted Types, innerHTML is refused
    const style = el("style");
    style.textContent = CSS;
    ui = {
      box: el("div", "box"),
      title: el("span", "title", "LaneHub"),
      toggle: el("button", "toggle"),
      fold: el("button", "fold"),
      status: el("div", "status"),
      remind: el("div", "remind"),
      hints: el("ul", "hints"),
    };
    const remindX = el("button", "x", "×");
    remindX.title = "Скрыть";
    ui.remind.append(el("span", "", "Предупредите участников, что вы ведёте заметки с помощью ИИ."), remindX);
    ui.remind.hidden = true;
    ui.title.title = "LaneHub (Alt-клик: отладка в консоль)";
    ui.box.append(
      el("div", "head", ui.title, el("span", "spacer"), ui.toggle, ui.fold),
      el("div", "body", ui.status, ui.remind, ui.hints),
    );
    root.append(style, ui.box);
    ui.toggle.addEventListener("click", () => setOn(!mstate?.on));
    ui.fold.addEventListener("click", () => {
      folded = !folded;
      api.storage.local.set({ meetPanelFolded: folded });
      render();
    });
    remindX.addEventListener("click", () => {
      remindUntil = 0;
      render();
    });
    ui.title.addEventListener("click", (e) => {
      if (e.altKey) P.debug();
    });
    document.documentElement.appendChild(host);
    return ui;
  }

  function removePanel() {
    host?.remove();
    host = null;
    ui = null;
    hintsShown = "";
  }

  function plural(n, one, few, many) {
    const d = n % 10;
    const dd = n % 100;
    if (d === 1 && dd !== 11) return one;
    if (d >= 2 && d <= 4 && (dd < 12 || dd > 14)) return few;
    return many;
  }

  function statusLine() {
    if (!mstate?.on) return ["подсказки выключены", ""];
    if (configError) return [`не настроено: ${configError}`, "err"];
    if (hubError) return [`хаб недоступен (${hubError.slice(0, 80)})`, "err"];
    if (!inCall) return ["ждём начала звонка", ""];
    if (!captions) return ["субтитры выключены — включите CC", "warn"];
    return [`читаю субтитры · ${mstate.lines} ${plural(mstate.lines, "строка", "строки", "строк")}`, ""];
  }

  function render() {
    if (!meeting || !mstate) return removePanel();
    const u = panel();
    const on = !!mstate.on;
    u.box.classList.toggle("folded", folded);
    u.fold.textContent = folded ? "+" : "–";
    u.fold.title = folded ? "Развернуть" : "Свернуть";
    u.toggle.textContent = on ? "Подсказки: вкл" : "Подсказки: выкл";
    u.toggle.classList.toggle("on", on);
    const [text, tone] = statusLine();
    u.status.textContent = text;
    u.status.className = `status ${tone}`;
    if (text !== lastStatusText) {
      lastStatusText = text;
      api.storage.local.set({ lastMeetStatus: { text, tone, at: Date.now() } });
    }
    u.remind.hidden = !(on && Date.now() < remindUntil);
    const list = on ? shownHints() : [];
    const sig = JSON.stringify(list.map((h) => [h.id, h.text]));
    if (sig !== hintsShown) {
      hintsShown = sig;
      u.hints.replaceChildren(
        ...list.map((h) => {
          const x = el("button", "x", "×");
          x.title = "Скрыть";
          x.addEventListener("click", () => dismiss(h.id));
          return el("li", "", el("span", "", String(h.text ?? "")), x); // text nodes: never HTML
        }),
      );
    }
    if (!folded) markShown(list);
  }

  // --- on / off -------------------------------------------------------------------

  async function setOn(on) {
    if (!mstate) return;
    if (!on) {
      finish();
      mstate.on = false;
      hints = [];
      saveState();
      return render();
    }
    mstate.on = true;
    if (!mstate.reminded) {
      mstate.reminded = true;
      remindUntil = Date.now() + REMIND_MS;
    }
    saveState();
    await checkConfig();
    tick();
    pollHints();
  }

  async function checkConfig() {
    const res = await call("meetStatus");
    configError = !res.ok && /not configured/i.test(res.error || "") ? "откройте настройки расширения (Google Meet)" : "";
    hubError = res.ok || configError ? "" : res.error;
    render();
  }

  async function enter(code) {
    if (started) finish();
    meeting = code;
    mstate = null;
    hints = [];
    inCall = false;
    captions = false;
    if (!code) return render();
    const st = await loadState(code);
    if (meeting !== code) return; // moved on meanwhile
    mstate = st;
    if (mstate.on) await checkConfig();
    render();
    pollHints();
  }

  // Closing the tab: best effort, the background finishes the requests.
  window.addEventListener("pagehide", () => {
    if (!started) return;
    started = false;
    if (lines) queueLines(lines.flush(Date.now()));
    saveState();
    const batch = [...queue.values()].slice(0, BATCH_MAX);
    if (batch.length) {
      call("meetIngest", { payload: { meeting: batch[0].id.split(":")[0], title: P.meetingTitle(), lines: batch } });
    }
    call("meetEvent", { payload: { meeting, kind: "end", title: P.meetingTitle() } });
  });

  api.storage.local.get("meetPanelFolded").then(({ meetPanelFolded }) => {
    folded = !!meetPanelFolded;
  });

  let lastPath = null;
  function followPath() {
    if (location.pathname === lastPath) return;
    lastPath = location.pathname;
    const code = P.meetingCode();
    if (code !== meeting) enter(code);
  }
  followPath();
  setInterval(followPath, PATH_MS);
  setInterval(tick, TICK_MS);
  setInterval(() => queue.size || events.length ? sendNow() : null, SEND_MS);
  setInterval(() => pollHints(), HINT_POLL_MS);
})();
