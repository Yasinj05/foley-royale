import type { RoomMonitor } from "../game/types.js";

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function renderStatusPage(monitor: RoomMonitor): string {
  const rooms =
    monitor.entries.length === 0
      ? "<p>No one is playing right now.</p>"
      : `<ul>${monitor.entries
          .map((entry) => {
            const away =
              entry.players === entry.connected
                ? ""
                : ` <span>(${entry.players} joined)</span>`;
            return `<li><strong>${escapeHtml(entry.code)}</strong> · ${escapeHtml(entry.phase)} · ${entry.connected} here${away}<div>${escapeHtml(entry.names.join(", ") || "Empty")}</div></li>`;
          })
          .join("")}</ul>`;

  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="15">
  <title>Foley Royale rooms</title>
  <style>
    body { margin: 0; font: 18px/1.45 Nunito, sans-serif; background: #141a24; color: #f7f4ef; }
    main { max-width: 40rem; margin: 0 auto; padding: 2rem 1.25rem; }
    h1 { font-size: 2rem; margin: 0 0 0.25rem; }
    p, li { color: #c9d4e3; }
    strong { color: #f7f4ef; }
    ul { list-style: none; padding: 0; }
    li { margin: 0 0 1rem; padding: 1rem; border-radius: 1rem; background: #243044; }
    .count { font-size: 1.35rem; color: #2ec4b6; font-weight: 800; }
  </style>
</head>
<body>
  <main>
    <h1>Rooms</h1>
    <p class="count">${monitor.connected} playing · ${monitor.rooms} ${monitor.rooms === 1 ? "room" : "rooms"}</p>
    ${rooms}
  </main>
</body>
</html>`;
}
