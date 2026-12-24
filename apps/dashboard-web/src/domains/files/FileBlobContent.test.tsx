// @vitest-environment jsdom
import { Blob as NodeBlob } from "node:buffer";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FileBlobContent } from "./FileBlobContent";
import { FileDownloadLink } from "./FileDownloadLink";

afterEach(() => vi.unstubAllGlobals());

describe("canonical file content", () => {
  it("renders Markdown with relative links anchored to the selected file and revokes replaced blobs", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("Blob", NodeBlob);
    const created = vi.fn().mockReturnValueOnce("blob:first").mockReturnValueOnce("blob:second");
    const revoked = vi.fn();
    class BlobUrl extends URL { static createObjectURL = created; static revokeObjectURL = revoked; }
    vi.stubGlobal("URL", BlobUrl);
    const container = document.createElement("div");
    const root = createRoot(container);
    const open = vi.fn();
    const markdown = new Blob(["# Guide\n\n[next](../reference/api.md)\n"], { type: "text/markdown" });
    await act(async () => root.render(<FileBlobContent blob={markdown} path="docs/guides/setup.md" onOpenFile={open} />));
    const toolbar = container.querySelector(".file-preview-mode");
    expect(container.querySelector(".file-preview-toolbar")).toBeNull();
    expect(container.querySelector(".markdown-block-source-toggle")).toBeNull();
    expect(container.querySelector(".file-preview-document .markdown-block h1")).not.toBeNull();
    const link = container.querySelector("a:not([download])");
    expect(link?.textContent).toBe("next");
    await act(async () => link?.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })));
    expect(open).toHaveBeenCalledWith("docs/reference/api.md");
    const source = [...(toolbar?.querySelectorAll("button") ?? [])].find(button => button.getAttribute("aria-pressed") === "false");
    await act(async () => source?.click());
    expect(container.querySelector(".file-preview-document .markdown-block")).toBeNull();
    expect(container.querySelector(".file-preview-document pre")?.textContent).toContain("../reference/api.md");
    const rendered = [...(toolbar?.querySelectorAll("button") ?? [])].find(button => button.getAttribute("aria-pressed") === "false");
    await act(async () => rendered?.click());
    expect(container.querySelector("a:not([download])")?.textContent).toBe("next");
    const image = new Blob(["image"], { type: "image/png" });
    await act(async () => root.render(<FileBlobContent blob={image} path="plot.png" />));
    expect(container.querySelector("img")?.getAttribute("src")).toBe("blob:second");
    expect(revoked).toHaveBeenCalledWith("blob:first");
    await act(async () => root.unmount());
    expect(revoked).toHaveBeenCalledWith("blob:second");
  });

  it("keeps binary files downloadable without interpreting their bytes as text", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("Blob", NodeBlob);
    class BlobUrl extends URL { static createObjectURL = () => "blob:archive"; static revokeObjectURL = vi.fn(); }
    vi.stubGlobal("URL", BlobUrl);
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<FileDownloadLink blob={new Blob(["archive"], { type: "application/zip" })} name="data.zip" />));
    const download = container.querySelector("a[download]");
    expect(download?.getAttribute("href")).toBe("blob:archive");
    expect(download?.getAttribute("download")).toBe("data.zip");
    await act(async () => root.unmount());
  });
});

it.each([["report.csv", "text/csv", "name,value\nalpha,1"], ["report.md", "text/markdown", "# Result"], ["report.html", "text/html", "<h1>Result</h1>"]])("keeps the original %s downloadable beside its preview", async (path, type, content) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("Blob", NodeBlob);
  class BlobUrl extends URL { static createObjectURL = () => "blob:original"; static revokeObjectURL = vi.fn(); }
  vi.stubGlobal("URL", BlobUrl);
  const container = document.createElement("div");
  const root = createRoot(container);
  const blob = new Blob([content], { type });
  await act(async () => root.render(<><FileDownloadLink blob={blob} name={path} /><FileBlobContent blob={blob} path={path} /></>));
  const download = container.querySelector("a[download]");
  expect(download?.getAttribute("href")).toBe("blob:original");
  expect(download?.getAttribute("download")).toBe(path);
  expect(container.querySelector("pre,h1,iframe")).not.toBeNull();
  await act(async () => root.unmount());
});

it("shows a JSON file in the CodeRun code view with line numbers, colour and a wrap toggle", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("Blob", NodeBlob);
  class BlobUrl extends URL { static createObjectURL = () => "blob:json"; static revokeObjectURL = vi.fn(); }
  vi.stubGlobal("URL", BlobUrl);
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => root.render(<FileBlobContent blob={new Blob(['{\n  "items": [1, 2]\n}'], { type: "application/json" })} path="hn_daily/briefs.json" />));
  expect(container.querySelector(".file-preview-mode")).toBeNull();
  expect(container.querySelector(".code-block--numbered")).not.toBeNull();
  expect(container.querySelector(".code-block--toolbar")).not.toBeNull();
  expect(container.querySelector(".code-block [class*='hljs']")).not.toBeNull();
  await act(async () => root.unmount());
});

it("opens an SVG as an image and switches to its source", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("Blob", NodeBlob);
  class BlobUrl extends URL { static createObjectURL = () => "blob:svg"; static revokeObjectURL = vi.fn(); }
  vi.stubGlobal("URL", BlobUrl);
  const container = document.createElement("div");
  const root = createRoot(container);
  const svg = '<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>';
  const blob = new Blob([svg], { type: "image/svg+xml" });
  try {
    await act(async () => root.render(<FileBlobContent blob={blob} path="scan.svg" />));
    expect(container.querySelector("img")?.alt).toBe("scan.svg");
    const buttons = [...container.querySelectorAll("button")];
    await act(async () => buttons.find(button => button.textContent === "Source")?.click());
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("pre")?.textContent).toContain(svg);
    await act(async () => buttons.find(button => button.textContent === "Rendered")?.click());
    expect(container.querySelector("img")?.alt).toBe("scan.svg");
  } finally { await act(async () => root.unmount()); }
});
