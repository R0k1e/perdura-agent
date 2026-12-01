(() => {
  if (window.parent === window) return;

  const nonce = document.currentScript.nonce;
  // Load the bundled typeface from bytes so the frame needs no font URL access.
  const font = Uint8Array.from(atob(document.getElementById("app-font").textContent),
    (character) => character.charCodeAt(0));
  document.fonts.add(new FontFace("Inter Variable", font, { weight: "100 900" }));
  const files = JSON.parse(document.getElementById("app-package").textContent);
  const tags = new Set((
    "a article aside b blockquote br button caption code dd details div dl dt em fieldset " +
    "figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr i img input label legend li " +
    "main meter nav ol optgroup option output p pre progress section select small span strong " +
    "summary table tbody td textarea tfoot th thead time tr ul"
  ).split(" "));
  const attributes = new Set((
    "alt autocomplete checked class colspan datetime disabled for height hidden id max maxlength " +
    "min minlength multiple name open placeholder readonly required role rowspan selected step " +
    "tabindex title value width"
  ).split(" "));
  const inputTypes = new Set([
    "button", "checkbox", "date", "email", "number", "password", "radio", "range",
    "reset", "search", "submit", "tel", "text", "time", "url",
  ]);
  const links = new WeakMap();
  const root = document.createElement("div");
  const packageFile = (name) => {
    const path = name?.replace(/^\.\//, "");
    return Object.hasOwn(files, path) ? files[path] : undefined;
  };
  const parse = (html) => {
    const template = document.createElement("template");
    template.innerHTML = html;
    return template.content;
  };

  // The parser's template is inert. Only these newly created nodes enter the live DOM.
  function project(source, destination, depth = 0) {
    if (depth === 48) return;
    for (const node of source.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        destination.append(document.createTextNode(node.textContent));
        continue;
      }
      const tag = node.localName;
      if (!tags.has(tag) || node.namespaceURI !== "http://www.w3.org/1999/xhtml") continue;
      const element = document.createElement(tag);
      for (const { name, value } of node.attributes) {
        if (attributes.has(name) || name.startsWith("aria-") || name.startsWith("data-")) {
          element.setAttribute(name, value);
        }
      }
      const type = node.getAttribute("type");
      if (tag === "input" && inputTypes.has(type)) element.type = type;
      if (tag === "button" && ["button", "reset", "submit"].includes(type)) element.type = type;
      if (tag === "img") {
        const image = packageFile(node.getAttribute("src"));
        if (image?.startsWith("data:image/")) element.src = image;
      }
      if (tag === "a") {
        const raw = node.getAttribute("href");
        try {
          const url = new URL(raw);
          if (["https:", "http:"].includes(url.protocol) && !url.username && !url.password) {
            links.set(element, url.href);
            element.href = "#";
          }
        } catch {
          // Relative and malformed destinations have no link action.
        }
      }
      project(node, element, depth + 1);
      destination.append(element);
    }
  }

  const markup = parse(files["index.html"]);
  for (const link of markup.querySelectorAll('link[rel="stylesheet"][href$=".css"]')) {
    const css = packageFile(link.getAttribute("href"));
    if (css === undefined) continue;
    const style = document.createElement("style");
    style.nonce = nonce;
    style.textContent = css;
    document.head.append(style);
  }
  project(markup, root);
  document.body.append(root);

  root.addEventListener("click", (event) => {
    const link = event.target.closest("a");
    if (!links.has(link)) return;
    event.preventDefault();
    if (event.isTrusted && navigator.userActivation.isActive) {
      parent.postMessage({ type: "perdura.open-external", url: links.get(link) }, "*");
    }
  });

  // This function runs in the opaque frame's worker. Its global has no Window or DOM.
  function workerApi() {
    const replies = new Map();
    const listeners = new Map();
    let sequence = 0;
    self.addEventListener("message", ({ data }) => {
      if (data.type === "event") {
        listeners.get(`${data.id}:${data.event}`)?.(data.value);
        return;
      }
      const reply = replies.get(data.id);
      if (!reply) return;
      replies.delete(data.id);
      if (data.ok) reply.resolve(data.value);
      else reply.reject(Object.assign(new Error(data.message), { code: data.code, detail: data.detail }));
    });
    self.perdura = {
      page: {
        render(id, html) { self.postMessage({ type: "render", id, html }); },
        on(id, event, handler) { listeners.set(`${id}:${event}`, handler); },
      },
      plugin: {
        call(port, payload = {}) {
          return new Promise((resolve, reject) => {
            const id = sequence++;
            self.postMessage({ type: "call", id, port, payload });
            replies.set(id, { resolve, reject });
          });
        },
      },
    };
  }

  const call = window.perdura.plugin.call;
  window.addEventListener("message", function start({ source, data }) {
    if (source !== parent || data?.type !== "perdura.bridge.context") return;
    window.removeEventListener("message", start);
    const scripts = [...markup.querySelectorAll('script[src$=".js"]')]
      .map((script) => packageFile(script.getAttribute("src")))
      .filter((sourceText) => sourceText !== undefined);
    if (scripts.length === 0) return;
    const uri = URL.createObjectURL(new Blob(
      [`"use strict";\n(${workerApi.toString()})();\n`, scripts.join("\n;\n")],
      { type: "text/javascript" },
    ));
    const worker = new Worker(uri);
    URL.revokeObjectURL(uri);
    for (const event of ["click", "input", "change", "submit"]) {
      root.addEventListener(event, (action) => {
        if (event === "submit") action.preventDefault();
        if (!action.isTrusted) return;
        const target = action.target;
        const id = target.closest("[id]")?.id;
        if (id) worker.postMessage({
          type: "event", id, event,
          value: event === "submit"
            ? Object.fromEntries(new FormData(target))
            : target.type === "checkbox" ? target.checked : target.value,
        });
      });
    }
    worker.addEventListener("message", async ({ data: request }) => {
      if (request?.type === "render") {
        const { id, html } = request;
        if (typeof id !== "string" || !id || typeof html !== "string" || html.length > 262144) return;
        const target = root.querySelector(`#${CSS.escape(id)}`);
        if (!target) return;
        const fragment = document.createDocumentFragment();
        project(parse(html), fragment);
        target.replaceChildren(fragment);
      } else if (request?.type === "call" && Number.isSafeInteger(request.id) && typeof request.port === "string") {
        const { id, port, payload } = request;
        try {
          worker.postMessage({ id, ok: true, value: await call(port, payload) });
        } catch (error) {
          worker.postMessage({ id, ok: false, message: error.message, code: error.code, detail: error.detail });
        }
      }
    });
  });
})();
