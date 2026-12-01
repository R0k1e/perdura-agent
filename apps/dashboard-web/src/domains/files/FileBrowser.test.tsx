// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { FileBreadcrumb, FileBrowser } from "./FileBrowser";

describe("controlled folder navigation", () => {
  it("requests a new directory and renders only the directory selected by its owner", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const onOpenDirectory = vi.fn();
    const onSelect = vi.fn();
    const levelsByDir = {
      "": { nodes: [{ kind: "dir" as const, name: "reports", path: "reports", size: null }], isLoading: false, isError: false, failure: null },
      reports: { nodes: [{ kind: "file" as const, name: "report.md", path: "reports/report.md", size: 10 }], isLoading: false, isError: false, failure: null },
    };
    await act(async () => root.render(<FileBrowser currentDirectory="" levelsByDir={levelsByDir} selected={null} onOpenDirectory={onOpenDirectory} onSelect={onSelect} />));
    await act(async () => container.querySelector<HTMLButtonElement>(".files-browser-row")?.click());
    expect(onOpenDirectory).toHaveBeenCalledWith("reports");
    expect(container.querySelector(".files-browser-row .files-node-name")?.textContent).toBe("reports");
    await act(async () => root.render(<FileBrowser currentDirectory="reports" levelsByDir={levelsByDir} selected={null} onOpenDirectory={onOpenDirectory} onSelect={onSelect} />));
    await act(async () => container.querySelector<HTMLButtonElement>(".files-browser-row")?.click());
    expect(onSelect).toHaveBeenCalledWith({ path: "reports/report.md", name: "report.md" });
    await act(async () => root.unmount());
  });

  it("states the location below the root once, each segment opening its folder", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const onOpenDirectory = vi.fn();
    await act(async () => root.render(<FileBreadcrumb directory="" onOpenDirectory={onOpenDirectory} />));
    expect(container.querySelector(".files-breadcrumb")).toBeNull();
    await act(async () => root.render(<FileBreadcrumb directory="memory/deep" onOpenDirectory={onOpenDirectory} />));
    const segments = [...container.querySelectorAll<HTMLButtonElement>(".files-breadcrumb button")];
    expect(segments.map(segment => segment.textContent)).toEqual(["memory", "deep"]);
    expect(container.querySelector('[aria-current="location"]')?.textContent).toBe("deep");
    await act(async () => segments[0]?.click());
    expect(onOpenDirectory).toHaveBeenCalledWith("memory");
    await act(async () => root.unmount());
  });

  it("lists each entry's name, recorded size and recorded modification time", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const levelsByDir = { "": { nodes: [{ kind: "dir" as const, name: "notes", path: "notes", size: null, modified_at: null }, { kind: "file" as const, name: "changes.csv", path: "changes.csv", size: 2048, modified_at: "2026-10-27T03:31:00Z" }], isLoading: false, isError: false, failure: null } };
    await act(async () => root.render(<FileBrowser currentDirectory="" levelsByDir={levelsByDir} selected={null} onOpenDirectory={vi.fn()} onSelect={vi.fn()} />));
    const rows = [...container.querySelectorAll(".files-browser-row")];
    expect(rows.map((row) => row.querySelector(".files-node-size")?.textContent)).toEqual(["", "2.0 KB"]);
    expect(rows.map((row) => (row.querySelector(".files-node-modified")?.textContent ?? "").length > 0)).toEqual([false, true]);
    await act(async () => root.unmount());
  });
});
