// Reads Google Meet's page. Everything that depends on meet.google.com's
// markup lives here, so a Meet redesign means fixing this file only.
// lanehubMeetDebug() (see the bottom) prints what it sees.
//
// Meet's class names are generated and change between builds, so this file
// leans on what is meant for screen readers and on the shape of the page,
// and uses class names only as a first guess:
//
//   [role=region][aria-label="Captions"]   the captions area ("Субтитры" in
//                                         Russian; REGION_LABEL lists more).
//                                         Present only while captions (CC)
//                                         are on.
//     block, one per speaker turn         avatar <img> + speaker name + text
//                                         that grows (and is rewritten) while
//                                         the person speaks
//   button[aria-label*="captions"]        the CC button; aria-pressed tells
//                                         whether captions are on
//   button[aria-label*="Leave call"]      the red hang-up button: we are in
//                                         the call (not the lobby, not the
//                                         "you left" page)
//
// Blocks are found in this order:
//   1. BLOCK_HINTS — class names seen in Meet builds of 2023–2025. A guess:
//      not checked against the current build.
//   2. avatar climb — from each <img> in the region go up while the parent
//      still holds only that one image: the highest such element is one
//      speaker's block. Works as long as every block has its own avatar.
//   3. the children of the first element in the region that has more than
//      one child.
// Inside a block: SPEAKER_HINTS / TEXT_HINTS when both match; otherwise the
// block's visible text, first line = speaker, the rest = what was said.

globalThis.LaneHubMeetParser = (() => {
  const LABEL =
    /\bcaptions?\b|\bsubtitles?\b|субтитр|untertitel|sous-titres|subt[ií]tulos|legendas|napisy|sottotitoli|ondertiteling/i;
  const REGION_HINTS = ['[jsname="dsyhDe"]', ".a4cQT"];
  const BLOCK_HINTS = [".nMcdL", ".TBMuR"];
  const SPEAKER_HINTS = [".NWpY1d", ".KcIKyf", ".zs7s8d", ".xoMHSc"];
  const TEXT_HINTS = [".ygicle", ".bh44bd", ".iTTPOb", ".VbkSUe"];
  const LEAVE_LABEL =
    /leave call|end call|hang up|покинуть (встречу|звонок|видеовстречу)|выйти из (встречи|звонка)|завершить (звонок|встречу)|anruf verlassen|quitter l.appel|salir de la llamada|sair da chamada/i;
  // How Meet labels the operator's own captions.
  const OWN_NAMES = new Set(["you", "вы", "ви", "ти", "ty", "du", "ich", "vous", "moi", "você", "jij"]);

  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const visible = (el) => !!el && el.getClientRects().length > 0;

  // "abc-defg-hij" from https://meet.google.com/abc-defg-hij?authuser=0
  function meetingCode() {
    const m = location.pathname.match(/^\/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:\/|$)/);
    return m ? m[1] : "";
  }

  // The calendar event's name when Meet shows one, else "".
  function meetingTitle() {
    const code = meetingCode();
    const attr = clean(document.querySelector("[data-meeting-title]")?.getAttribute("data-meeting-title"));
    if (attr && attr !== code) return attr.slice(0, 200);
    const t = clean(document.title)
      .replace(/^(google\s+)?meet\s*[-–—:|]\s*/i, "")
      .replace(/\s*[-–—|]\s*(google\s+)?meet$/i, "");
    if (!t || t === code || /^(google\s+)?meet$/i.test(t)) return "";
    return t.slice(0, 200);
  }

  function regionInfo() {
    for (const el of document.querySelectorAll('[role="region"][aria-label]')) {
      if (LABEL.test(el.getAttribute("aria-label"))) return { el, via: `[role=region][aria-label="${el.getAttribute("aria-label")}"]` };
    }
    for (const sel of REGION_HINTS) {
      const el = document.querySelector(sel);
      if (el) return { el, via: sel };
    }
    return { el: null, via: "" };
  }

  function captionsRegion() {
    const { el } = regionInfo();
    return visible(el) ? el : null;
  }

  // "on" / "off" from the CC button, "" when there is no such button.
  function ccButtonState() {
    for (const b of document.querySelectorAll("button[aria-label], [role=button][aria-label]")) {
      const label = b.getAttribute("aria-label");
      if (!LABEL.test(label)) continue;
      const pressed = b.getAttribute("aria-pressed");
      if (pressed === "true") return "on";
      if (pressed === "false") return "off";
      if (/turn off captions|выключить субтитры|отключить субтитры|hide captions|скрыть субтитры/i.test(label)) return "on";
      if (/turn on captions|включить субтитры|show captions|показать субтитры/i.test(label)) return "off";
    }
    return "";
  }

  // Captions are on when their area is on screen, or the CC button says so
  // (the area may appear only once someone speaks).
  function captionsOn() {
    return !!captionsRegion() || ccButtonState() === "on";
  }

  // In the call itself: the hang-up button is there. The lobby and the
  // "You left the meeting" page have none.
  function inCall() {
    for (const b of document.querySelectorAll("button[aria-label], [role=button][aria-label]")) {
      if (LEAVE_LABEL.test(b.getAttribute("aria-label"))) return true;
    }
    // the hang-up icon is a ligature in Google's symbol font
    for (const i of document.querySelectorAll("button i, button span[class*='symbol' i], button span[class*='icon' i]")) {
      if ((i.textContent || "").trim() === "call_end") return true;
    }
    return false;
  }

  function blockEls(region) {
    for (const sel of BLOCK_HINTS) {
      const els = [...region.querySelectorAll(sel)];
      if (els.length) return { els, via: sel };
    }
    const els = [];
    const seen = new Set();
    for (const img of region.querySelectorAll("img")) {
      let el = img;
      while (el.parentElement && el.parentElement !== region && el.parentElement.querySelectorAll("img").length === 1) {
        el = el.parentElement;
      }
      if (el !== img && !seen.has(el)) {
        seen.add(el);
        els.push(el);
      }
    }
    if (els.length) return { els, via: "avatar" };
    let box = region;
    while (box.children.length === 1) box = box.children[0];
    return { els: [...box.children].filter((c) => clean(c.innerText)), via: "children" };
  }

  function pick(el, sels) {
    for (const sel of sels) {
      const found = el.querySelector(sel);
      if (found) return found;
    }
    return null;
  }

  function readBlock(el) {
    const nameEl = pick(el, SPEAKER_HINTS);
    const textEl = pick(el, TEXT_HINTS);
    if (nameEl && textEl && !nameEl.contains(textEl) && !textEl.contains(nameEl)) {
      return { speaker: clean(nameEl.innerText), text: clean(textEl.innerText), via: "hints" };
    }
    const lines = (el.innerText || "").split("\n").map(clean).filter(Boolean);
    return { speaker: lines[0] || "", text: lines.slice(1).join(" "), via: "lines" };
  }

  // A stable key per block element, for the line finalizer.
  const keys = new WeakMap();
  let nextKey = 1;
  function keyOf(el) {
    if (!keys.has(el)) keys.set(el, `b${nextKey++}`);
    return keys.get(el);
  }

  function isOwnName(name) {
    return OWN_NAMES.has(clean(name).toLowerCase());
  }

  // [{key, speaker, text, own, el}] in page order; blocks with no text yet
  // are left out.
  function readCaptions() {
    const region = captionsRegion();
    if (!region) return [];
    const out = [];
    for (const el of blockEls(region).els) {
      const { speaker, text } = readBlock(el);
      if (!text) continue;
      out.push({ key: keyOf(el), speaker, text, own: isOwnName(speaker), el });
    }
    return out;
  }

  // An outline of the captions area: tags, roles, labels, jsname and class
  // names, so new selectors can be picked from the console output.
  function outline(el, depth = 0, max = 6, lines = []) {
    if (!el || depth > max || lines.length > 120) return lines;
    const attrs = ["role", "aria-label", "aria-live", "jsname"]
      .map((a) => (el.getAttribute(a) ? `${a}="${el.getAttribute(a)}"` : ""))
      .filter(Boolean)
      .join(" ");
    const cls = typeof el.className === "string" && el.className ? "." + el.className.trim().split(/\s+/).join(".") : "";
    const own = [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => clean(n.textContent)).join(" ");
    lines.push(`${"  ".repeat(depth)}<${el.tagName.toLowerCase()}${cls}${attrs ? " " + attrs : ""}>${own ? " " + JSON.stringify(own.slice(0, 60)) : ""}`);
    for (const c of el.children) outline(c, depth + 1, max, lines);
    return lines;
  }

  function debug() {
    const { el: region, via } = regionInfo();
    const blocks = region ? blockEls(region) : { els: [], via: "" };
    const report = {
      meetingCode: meetingCode(),
      meetingTitle: meetingTitle(),
      inCall: inCall(),
      ccButton: ccButtonState() || "(no CC button found)",
      captionsRegion: region ? `${via}${visible(region) ? "" : " (hidden)"}` : "(not found)",
      blocksFoundBy: blocks.via || "-",
      blocks: blocks.els.map((el) => {
        const b = readBlock(el);
        return { key: keyOf(el), speaker: b.speaker, own: isOwnName(b.speaker), readBy: b.via, text: b.text.slice(0, 160) };
      }),
    };
    console.log("[LaneHub Meet] what the parser sees:", report);
    if (region) console.log("[LaneHub Meet] captions area outline:\n" + outline(region).join("\n"));
    else console.log("[LaneHub Meet] no captions area: turn on captions (CC) and let someone speak, then run again.");
    return report;
  }

  return { meetingCode, meetingTitle, captionsOn, inCall, readCaptions, debug };
})();

// In DevTools pick the extension's context in the console's context menu
// ("top" → LaneHub reader), then run lanehubMeetDebug(). Alt-click on the
// panel's "LaneHub" title runs it too and prints into the page's console.
globalThis.lanehubMeetDebug = () => globalThis.LaneHubMeetParser.debug();
