// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { ContextFilesRoute } from "./ContextFilesRoute";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ api: createApiClient("https://files.example") }) };
});
const scope = vi.hoisted(() => ({ memoryRoot: "memory" as string | null, nodes: [{ name: "papers", path: "papers", kind: "dir", size: null }] as Array<{ name: string; path: string; kind: string; size: number | null }>, folder: null as { path: string; git_repository: boolean } | null, roots: [{ root: "user", access: "read_only" }] }));
vi.mock("@/domains/memory/contextMemoryQueries", () => ({ useContextMemoryQuery: () => ({ isPending: false, data: scope.memoryRoot === null ? { available: false, memory_root: null } : { available: true, memory_root: scope.memoryRoot } }) }));
vi.mock("./contextFilesQueries", () => ({
  useContextWorkspaceFolder: () => scope.folder,
  useContextFileRoots: () => ({ isError: false, isPending: false, data: { roots: scope.roots } }),
  useContextFileTree: () => ({ isError: false, isPending: false, error: null, data: { nodes: scope.nodes } }),
}));


describe("native Context Files", () => {
  it("opens a recorded file link with its frozen root and follows relative Markdown links", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response("[Source](source.txt)", { headers: { "Content-Type": "text/markdown" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:notes");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<ContextFilesRoute target={{ connectionId: "remote", contextId: "research", inferenceId: "frozen-run" }} focus={{ kind: "file", root: "user", path: "papers/notes.md" }} onNavigate={vi.fn()} />));
      expect(container.querySelector('[role="dialog"] .markdown-block')).not.toBeNull();
      const first = new URL(String(fetch.mock.calls[0]?.[0]));
      expect(first.pathname).toBe("/ui-api/v1/contexts/research/inferences/frozen-run/files/content");
      expect(Object.fromEntries(first.searchParams)).toEqual({ root: "user", path: "papers/notes.md" });
      await act(async () => container.querySelector<HTMLAnchorElement>('[role="dialog"] .markdown-block a')?.click());
      expect(new URL(String(fetch.mock.calls[1]?.[0])).searchParams.get("path")).toBe("papers/source.txt");
    } finally { await act(async () => root.unmount()); container.remove(); vi.restoreAllMocks(); }
  });
  it("commits a directory with the actual frozen root identity", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const navigate = vi.fn();
    const target = { connectionId: "remote", contextId: "research", inferenceId: "frozen-run" };
    await act(async () => root.render(<ContextFilesRoute target={target} focus={{ kind: "directory", root: "user", path: "" }} onNavigate={navigate} />));
    const directory = container.querySelector<HTMLButtonElement>(".files-node.is-dir");
    await act(async () => directory?.click());
    expect(navigate).toHaveBeenCalledWith(target, "files", { kind: "directory", root: "user", path: "papers" });
    await act(async () => root.unmount());
  });
  it("offers exactly the backend's roots, each described, with no separate Memory button", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    const target = { connectionId: "remote", contextId: "research", inferenceId: null };
    await act(async () => root.render(<ContextFilesRoute target={target} focus={null} onNavigate={vi.fn()} />));
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-haspopup="listbox"]')?.click());
    expect([...document.querySelectorAll(".select-option__description")].map((node) => node.textContent)).toEqual([t("personal.fileRootDescriptions.user")]);
    expect(container.querySelector(".layout-filter-toolbar button:not([aria-haspopup])")).toBeNull();
    await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals();
  });
  it("lists memory as its real folder and lands a memory index link in it", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    scope.roots = [{ root: "workspace", access: "read_write" }]; scope.memoryRoot = "memory"; scope.nodes = [{ name: "memory", path: "memory", kind: "dir", size: null }, { name: ".perdura", path: ".perdura", kind: "dir", size: null }];
    const container = document.createElement("div");
    const root = createRoot(container);
    const navigate = vi.fn();
    const target = { connectionId: "remote", contextId: "site", inferenceId: null };
    try {
      await act(async () => root.render(<ContextFilesRoute target={target} focus={null} onNavigate={navigate} />));
      expect([...container.querySelectorAll(".files-node-name")].map((node) => node.textContent)).toEqual(["memory", ".perdura"]);
      scope.memoryRoot = ".perdura/memory"; scope.nodes = [{ name: "a.md", path: ".perdura/memory/a.md", kind: "file", size: 1 }];
      await act(async () => root.render(<ContextFilesRoute target={target} focus={{ kind: "memory_index" }} onNavigate={navigate} />));
      expect(container.querySelector(".files-browser")).not.toBeNull();
      await act(async () => container.querySelector<HTMLButtonElement>(".files-node:not(.is-dir)")?.click());
      expect(navigate).toHaveBeenLastCalledWith(target, "files", { kind: "memory", path: "a.md" });
    } finally { await act(async () => root.unmount()); scope.roots = [{ root: "user", access: "read_only" }]; scope.memoryRoot = "memory"; scope.nodes = [{ name: "papers", path: "papers", kind: "dir", size: null }]; }
  });
  it("shows an existing folder's real path and its git hint on the workspace root", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    scope.roots = [{ root: "workspace", access: "read_write" }];
    const container = document.createElement("div");
    const root = createRoot(container);
    const target = { connectionId: "remote", contextId: "site", inferenceId: null };
    try {
      scope.folder = { path: "/srv/site", git_repository: false };
      await act(async () => root.render(<ContextFilesRoute target={target} focus={null} onNavigate={vi.fn()} />));
      expect(container.querySelector(".context-files-folder code")?.textContent).toBe("/srv/site");
      expect(container.querySelector(".context-files-folder p")).toBeNull();
      scope.folder = { path: "/srv/site", git_repository: true };
      await act(async () => root.render(<ContextFilesRoute target={target} focus={null} onNavigate={vi.fn()} />));
      expect(container.querySelector(".context-files-folder p")?.textContent).toBe(t("personal.workspaceFolderGitHint"));
    } finally { await act(async () => root.unmount()); scope.folder = null; scope.roots = [{ root: "user", access: "read_only" }]; }
  });
});
