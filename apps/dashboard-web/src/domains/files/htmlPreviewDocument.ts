const DOCUMENT_UI = `(() => {
  window.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    queueMicrotask(() => {
      if (!event.defaultPrevented) parent.postMessage({ type: "perdura.preview.event", action: "escape" }, "*");
    });
  });
  window.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || !(event.target instanceof Element)) return;
    const anchor = event.target.closest("a[href]");
    if (anchor === null || anchor.hasAttribute("download")) return;
    const href = anchor.getAttribute("href");
    if (href === null || href.startsWith("#")) return;
    try { new URL(href, document.baseURI); }
    catch {
      event.preventDefault();
      parent.postMessage({ type: "perdura.preview.event", action: "unsupported-link" }, "*");
    }
  });
})();`;

/** A standalone resource has no implicit relationship to the Dashboard URL. */
export function htmlPreviewDocument(source: string): string {
  const document = new DOMParser().parseFromString(source, "text/html");
  if (document.querySelector("base[href]") === null) {
    const base = document.createElement("base");
    base.setAttribute("href", "about:srcdoc");
    document.head.prepend(base);
  }
  const script = document.createElement("script");
  script.textContent = DOCUMENT_UI;
  document.head.append(script);
  const doctype = document.doctype === null ? "" : `${new XMLSerializer().serializeToString(document.doctype)}\n`;
  return doctype + document.documentElement.outerHTML;
}
