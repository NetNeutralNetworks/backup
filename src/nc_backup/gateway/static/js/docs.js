/* ReDoc shell for /s/{server}/docs: derive the server from the page URL and
 * render its proxied schema with the vendored ReDoc (an ES module). */
import { init } from "/vendor/redoc.standalone.js";

const el = document.getElementById("redoc");
const m = location.pathname.match(/^\/s\/([^/]+)\/docs$/);
if (!m) {
  el.textContent = "Open this page via /s/{server}/docs.";
} else {
  const server = m[1];
  document.title = "nc-backup API docs — " + server;
  // Telemetry off: nothing leaves this origin (the CSP blocks it regardless).
  init("/s/" + encodeURIComponent(server) + "/openapi.json", { disableTelemetry: true, router: "hash" }, el);
}
