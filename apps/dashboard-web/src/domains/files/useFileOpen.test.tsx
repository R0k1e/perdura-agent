// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { setApiCredential } from "@/infra/platform/apiCredentials";
import { useFileOpen } from "./useFileOpen";

function Surface({ name }: { name: string }) {
  const { openFile, dialog } = useFileOpen(createApiClient("https://host.example"));
  return <><button onClick={() => { void openFile("https://host.example/ui-api/v1/contexts/owner/resources/report", name); }}>{name}</button>{dialog}</>;
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); setApiCredential("https://host.example", null); });

it.each([["report.html", "text/html", "<button>Report</button>", "iframe"], ["report.htm", "application/octet-stream", "<button>Report</button>", "iframe"], ["report.csv", "text/csv", "a,b", "pre"], ["report.md", "text/markdown", "# Recorded report", ".markdown-block"], ["report.txt", "text/plain", "Recorded report", "pre"], ["report.pdf", "application/pdf", "PDF", "iframe"], ["report.png", "image/png", "image", "img"]])("previews %s in the shared detail dialog", async (name, type, body, selector) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(window, "open").mockReturnValue(window);
  setApiCredential("https://host.example", "file-token");
  const request = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(body, { headers: { "Content-Type": type } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(request));
  URL.createObjectURL = vi.fn(() => "blob:report"); URL.revokeObjectURL = vi.fn();
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<Surface name={name} />));
    await act(async () => container.querySelector("button")?.click());
    expect(container.querySelector(`[role="dialog"] ${selector}`)).not.toBeNull();
    expect(container.querySelector<HTMLAnchorElement>('a[download]')?.download).toBe(name);
    expect(new Headers(request.mock.calls[0]?.[1]?.headers).get("Authorization")).toBe("Bearer file-token");
    expect(request).toHaveBeenCalledOnce();
    if (name.endsWith(".md")) {
      expect(container.querySelector(".markdown-block-source-toggle")).toBeNull();
      expect(container.querySelector(".dialog-head a[download]")).not.toBeNull();
      expect(container.querySelector(".file-preview-toolbar a[download]")).toBeNull();
      expect(container.querySelector(".dialog-head .file-preview-mode")).not.toBeNull();
      expect(container.querySelector(".dialog-head .dialog-view-switch")).not.toBeNull();
      expect(container.querySelector(".file-preview .file-preview-mode")).toBeNull();
      expect(container.querySelector(".file-preview-document .markdown-block h1")?.textContent).toBe("Recorded report");
    }
    if (!name.endsWith(".md")) expect(container.querySelector(".file-preview-mode")).toBeNull();
    if (/\.html?$/.test(name)) {
      expect(container.querySelector("iframe")?.getAttribute("sandbox")).toBe("allow-scripts allow-downloads");
      const document = new DOMParser().parseFromString(container.querySelector("iframe")?.srcdoc ?? "", "text/html");
      expect(document.body.innerHTML).toBe(body);
      expect(document.querySelector("base")?.getAttribute("href")).toBe("about:srcdoc");
    }
  } finally { await act(async () => root.unmount()); container.remove(); }
});

it("names a nested file by its filename and keeps the path with the download", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(window, "open").mockReturnValue(window);
  const request = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response("# Nested\n\n[next](other.md)\n", { headers: { "Content-Type": "text/markdown" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(request));
  URL.createObjectURL = vi.fn(() => "blob:nested"); URL.revokeObjectURL = vi.fn();
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<Surface name="docs/guides/setup.md" />));
    await act(async () => container.querySelector("button")?.click());
    const dialog = container.querySelector("[role='dialog']");
    expect(dialog?.querySelector("h2")?.textContent).toBe("setup.md");
    expect(dialog?.querySelectorAll("h2")).toHaveLength(1);
    expect(dialog?.querySelector(".file-preview-toolbar strong")).toBeNull();
    expect(dialog?.querySelector(".dialog-head .file-preview-path")?.textContent).toBe("docs/guides/setup.md");
    expect(dialog?.querySelector("a[download]")?.getAttribute("download")).toBe("setup.md");
    expect(dialog?.querySelector(".dialog-head a[download]")).not.toBeNull();
    expect(dialog?.querySelector(".file-preview-toolbar a[download]")).toBeNull();
  } finally { await act(async () => root.unmount()); container.remove(); }
});

it("downloads other types on click", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(window, "open").mockReturnValue(window);
  const businessFetch1 = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response("archive", { headers: { "Content-Type": "application/zip" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch1));
  URL.createObjectURL = vi.fn(() => "blob:archive"); URL.revokeObjectURL = vi.fn();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { expect(this.download).toBe("report.zip"); });
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<Surface name="report.zip" />));
    await act(async () => container.querySelector("button")?.click());
    expect(click).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});
