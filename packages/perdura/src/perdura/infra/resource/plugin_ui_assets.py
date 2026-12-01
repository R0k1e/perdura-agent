"""Shared Plugin iframe headers and browser bridge script."""

import secrets
from base64 import b64encode
from pathlib import Path

from perdura.app.plugin_scaffold import plugin_template_file

_PRIMARY_DASHBOARD_UI_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
}

_PLUGIN_BRIDGE_SDK = """<script nonce="{nonce}">
(() => {{
  window.litNonce = document.currentScript.nonce;
  window.addEventListener("keydown", event => {{
    if (event.key !== "Escape") return;
    queueMicrotask(() => {{
      if (!event.defaultPrevented) window.parent.postMessage({{ type: "perdura.preview.event", action: "escape" }}, "*");
    }});
  }});
  const openExternal = raw => {{
    let url;
    try {{ url = new URL(raw, window.location.href); }} catch (_) {{ return false; }}
    if ((url.protocol !== "http:" && url.protocol !== "https:") || url.origin === window.location.origin) return false;
    window.parent.postMessage({{ type: "perdura.open-external", url: url.href }}, "*");
    return true;
  }};
  document.addEventListener("click", event => {{
    const anchor = event.target instanceof Element ? event.target.closest("a[href]") : null;
    if (anchor && openExternal(anchor.href)) event.preventDefault();
  }}, true);
  const nativeOpen = window.open;
  window.open = function (url, ...rest) {{
    return url != null && openExternal(String(url)) ? null : nativeOpen.call(window, url, ...rest);
  }};
  const pending = new Map();
  let sequence = 0;
  const call = (port, payload) => new Promise((resolve, reject) => {{
    const id = `perdura-port-${{Date.now()}}-${{sequence++}}`;
    pending.set(id, {{ resolve, reject }});
    window.parent.postMessage({{ type: "perdura.port.call", id, port,
      payload: payload ?? {{}} }}, {target_origin});
  }});
  window.addEventListener("message", (event) => {{
    if (event.source !== window.parent || event.data?.type !== "perdura.port.result") return;
    const result = pending.get(event.data.id);
    if (!result) return;
    pending.delete(event.data.id);
    if (event.data.ok) {{ result.resolve(event.data.result); return; }}
    const problem = event.data.problem;
    const error = new Error(problem?.message || event.data.error || "Plugin port request failed");
    if (typeof problem?.code === "string") error.code = problem.code;
    if (problem?.detail) error.detail = problem.detail;
    result.reject(error);
  }});
  window.perdura = window.perdura || {{}};
  window.perdura.plugin = {{ call }};
}})();
</script>"""


def plugin_ui_asset(
    asset_content: bytes,
    media_type: str | None,
    *,
    dashboard_assets_dir: Path,
    command_app: bool = False,
    own_page: bool = False,
) -> tuple[bytes, dict[str, str]]:
    headers = dict(_PRIMARY_DASHBOARD_UI_HEADERS)
    if media_type != "text/html":
        return asset_content, headers
    nonce = secrets.token_urlsafe(24)
    if own_page:
        headers.update(
            {
                "Content-Security-Policy": (
                    "sandbox allow-scripts; default-src 'none'; "
                    f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                    "img-src data:; worker-src blob:; connect-src 'none'; "
                    "form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
                ),
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-DNS-Prefetch-Control": "off",
            }
        )
        bridge = _PLUGIN_BRIDGE_SDK.format(nonce=nonce, target_origin='"*"')
        renderer = plugin_template_file("own_page_frame.js")
        ui = dashboard_assets_dir / "plugin-ui"
        theme = (ui / "own-page.css").read_text(encoding="utf-8")
        font = b64encode((ui / "inter.woff2").read_bytes()).decode("ascii")
        style = f'<style nonce="{nonce}">{theme}</style>'.encode()
        scripts = (
            f'<script id="app-font" type="application/octet-stream">{font}</script>'
            f'{bridge}<script nonce="{nonce}">{renderer}</script>'
        ).encode()
        return (
            asset_content.replace(b"</head>", style + b"</head>", 1).replace(
                b"</body>", scripts + b"</body>", 1
            ),
            headers,
        )
    headers["Content-Security-Policy"] = (
        f"default-src 'self'; frame-ancestors 'self'; script-src 'self' 'nonce-{nonce}'; "
        f"style-src 'self' 'nonce-{nonce}'; img-src 'self' data:; "
        "font-src 'self' data:; "
        + (
            "connect-src data:; form-action 'none'; object-src 'none'; base-uri 'none'"
            if command_app
            else "connect-src 'self' data:"
        )
    )
    bridge = _PLUGIN_BRIDGE_SDK.format(
        nonce=nonce, target_origin="window.location.origin"
    ).encode("utf-8")
    return bridge + asset_content, headers
