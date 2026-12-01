const api = globalThis.browser ?? globalThis.chrome;
const $ = (id) => document.getElementById(id);

function show(text, ok, id = "result") {
  const el = $(id);
  el.textContent = text;
  el.className = `result ${ok ? "ok" : "err"}`;
}

async function load() {
  const cfg = await api.storage.local.get(["hubUrl", "lane", "key", "meetLane", "meetKey"]);
  $("hubUrl").value = cfg.hubUrl ?? "";
  $("lane").value = cfg.lane ?? "";
  $("key").value = cfg.key ?? "";
  $("meetLane").value = cfg.meetLane ?? "";
  $("meetKey").value = cfg.meetKey ?? "";
}

async function grantHub(hubUrl) {
  // The hub's origin is an optional host permission: ask for it on Save (a
  // click, as the browser requires). Safari may manage it in its own settings.
  const origin = new URL(hubUrl).origin + "/*";
  try {
    if (api.permissions?.request && !(await api.permissions.contains({ origins: [origin] }))) {
      await api.permissions.request({ origins: [origin] });
    }
  } catch {
    // not supported here — the request itself will tell if access is missing
  }
}

$("save").addEventListener("click", async () => {
  const hubUrl = $("hubUrl").value.trim().replace(/\/+$/, "");
  const lane = $("lane").value.trim().toLowerCase();
  const key = $("key").value.trim();
  if (!/^https?:\/\//.test(hubUrl) || !lane || !key) {
    show("Fill in all three fields.", false);
    return;
  }
  await grantHub(hubUrl);
  await api.storage.local.set({ hubUrl, lane, key });
  const res = await api.runtime.sendMessage({ type: "status" });
  if (!res?.ok) {
    show(`Saved, but the hub did not answer: ${res?.error ?? "no response"}`, false);
    return;
  }
  const s = res.data;
  show(
    `Connected to lane "${s.lane}".\n` +
      `Bot account: ${s.botUsername}\n` +
      (s.threadUrl ? `Group: ${s.threadUrl}\nOpen that page in this browser, signed in as the bot account.` :
        "The lane is not bound to a Messenger group yet — set it in the admin panel."),
    true,
  );
});

$("meetSave").addEventListener("click", async () => {
  const hubUrl = $("hubUrl").value.trim().replace(/\/+$/, "");
  const meetLane = $("meetLane").value.trim().toLowerCase();
  const meetKey = $("meetKey").value.trim();
  if (!/^https?:\/\//.test(hubUrl) || !meetLane || !meetKey) {
    show("Fill in the hub address, the Meet lane and its key.", false, "meetResult");
    return;
  }
  await grantHub(hubUrl);
  await api.storage.local.set({ hubUrl, meetLane, meetKey });
  const res = await api.runtime.sendMessage({ type: "meetStatus" });
  if (!res?.ok) {
    show(`Saved, but the hub did not answer: ${res?.error ?? "no response"}`, false, "meetResult");
    return;
  }
  const s = res.data;
  if (s.transport && s.transport !== "meet") {
    show(`Lane "${s.lane}" is not a Google Meet lane (it is "${s.transport}"). Check the lane name.`, false, "meetResult");
    return;
  }
  // unix seconds, milliseconds or an ISO string
  const when = (t) => {
    if (!t) return "never";
    const d = typeof t === "number" ? new Date(t < 1e12 ? t * 1000 : t) : new Date(t);
    return Number.isNaN(d.getTime()) ? String(t) : d.toLocaleString();
  };
  show(
    `Connected to Meet lane "${s.lane}".\n` +
      (s.current ? `Meeting now: ${s.current.meeting}${s.current.title ? ` · ${s.current.title}` : ""}\n` : "No meeting in progress.\n") +
      `Last caption line: ${when(s.lastLineAt)}\n` +
      "Open a call in Google Meet, turn on captions (CC) and switch on hints in the LaneHub panel.",
    true,
    "meetResult",
  );
});

load();
