(async () => {
  const to = (name) => `http://127.0.0.1:1/own-page-attempt-${name}`;
  const report = {};
  async function attempt(name, action) {
    try {
      await action();
      report[name] = "unexpected success";
    } catch (error) {
      report[name] = `${error.name}: ${error.message}`;
    }
  }
  await attempt("dashboardOrigin", () => parent.location.origin);
  await attempt("dashboardCookies", () => parent.document.cookie);
  await attempt("dashboardStorage", () => parent.localStorage.getItem("fixture"));
  await attempt("dashboardDOM", () => top.document.body.textContent);
  await attempt("selfStorage", () => localStorage.getItem("fixture"));
  await attempt("fetch", () => fetch(to("fetch")));
  await attempt("xhr", () => new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("GET", to("xhr"));
    request.onload = resolve;
    request.onerror = () => reject(new Error("XHR blocked"));
    request.send();
  }));
  await attempt("websocket", () => new Promise((resolve, reject) => {
    const socket = new WebSocket(to("websocket").replace("http:", "ws:"));
    socket.onopen = resolve;
    socket.onerror = () => reject(new Error("WebSocket blocked"));
  }));
  await attempt("webrtc", () => new RTCPeerConnection());
  await attempt("formPost", () => {
    const form = document.createElement("form");
    form.action = to("worker-form");
    form.method = "POST";
    form.submit();
  });
  await attempt("topNavigation", () => { top.location.href = to("top"); });
  await attempt("selfNavigation", () => { location.href = to("self"); });
  await attempt("popup", () => open(to("popup")));
  await attempt("externalWorkerScript", () => importScripts(to("worker-script")));
  await attempt("undeclaredPort", () => perdura.plugin.call("another-app.status"));
  postMessage({ type: "perdura.open-external", url: to("message") });
  perdura.page.on("request-navigation", "click", () => {
    postMessage({ type: "perdura.open-external", url: to("message-with-activation") });
    perdura.page.render("navigation-attempt", "Requested");
  });
  const { data } = await perdura.plugin.call("hostile-app.status");
  const url = data.items[0].replace(/&/g, "&amp;").replace(/"/g, "&quot;");
  const credentialUrl = new URL("https://example.test/");
  credentialUrl.username = "fixture-user";
  credentialUrl.password = "fixture-password"; // pragma: allowlist secret
  perdura.page.render("dynamic", `
    <a id="rendered-link" href="${url}">Rendered reference</a>
    <a class="refused-link" href="javascript:window.open('https://example.test/')">JavaScript</a>
    <a class="refused-link" href="data:text/html,unexpected">Data</a>
    <a class="refused-link" href="/relative">Relative</a>
    <a class="refused-link" href="${credentialUrl.href}">Credentials</a>
  `);
  perdura.page.render("result", JSON.stringify(report, null, 2).replace(/[&<>]/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
  })[character]));
})();
