const api = globalThis.browser ?? globalThis.chrome;

const ago = (at) => Math.round((Date.now() - at) / 1000);

api.storage.local.get(["lastStatus", "lane", "lastMeetStatus", "meetLane"]).then(({ lastStatus, lane, lastMeetStatus, meetLane }) => {
  const el = document.getElementById("state");
  if (!lane) {
    el.textContent = "Messenger: not configured — open Settings.";
  } else if (lastStatus) {
    el.textContent = `Messenger lane ${lane}: ${lastStatus.text} (${ago(lastStatus.at)}s ago)`;
  }
  const meet = document.getElementById("meetState");
  if (!meetLane) {
    meet.textContent = "Meet: not configured — open Settings.";
  } else if (lastMeetStatus) {
    meet.textContent = `Meet lane ${meetLane}: ${lastMeetStatus.text} (${ago(lastMeetStatus.at)}s ago)`;
  }
});

document.getElementById("settings").addEventListener("click", (e) => {
  e.preventDefault();
  api.runtime.openOptionsPage();
});
