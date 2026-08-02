/* ReDoc shell for /s/{server}/docs: derive the server from the page URL and
 * render its proxied schema. Plain script (not a module) — the vendored
 * redoc.standalone.js exposes a global `Redoc`. */
"use strict";
(function () {
  var el = document.getElementById("redoc");
  var m = location.pathname.match(/^\/s\/([^/]+)\/docs$/);
  if (!m) {
    el.textContent = "Open this page via /s/{server}/docs.";
    return;
  }
  var server = m[1];
  document.title = "nc-backup API docs — " + server;
  Redoc.init("/s/" + encodeURIComponent(server) + "/openapi.json", {}, el);
})();
