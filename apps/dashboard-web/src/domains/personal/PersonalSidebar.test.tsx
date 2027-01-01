// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
const buildActions = vi.hoisted(() => vi.fn(() => <span data-workspace-actions />));
vi.mock("./WorkspaceActions", () => ({ WorkspaceActions: buildActions }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: null, connectionId: null }) }));
import { PersonalSidebar } from "./PersonalSidebar";

describe("personal sidebar destinations", () => {
  it("opens pinned Context identity and renders the supplied space footer", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const openWork = vi.fn();
    const navigate = vi.fn();
    const openResults = vi.fn();
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={{ connectionId: "remote", contextId: "ctx-1" }} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[{ connectionId: "remote", contextId: "ctx-1", title: "Research" }, { connectionId: "local", contextId: "ctx-1", title: "Local work" }]} onOpenResults={openResults} dailyDestination="receipts" onNavigate={navigate} onOpenWork={openWork} footer={<span>Connected</span>} />));
    expect(container.querySelector(".personal-sidebar-pins .sidebar-group-label")?.textContent).toBe("Pinned2");
    const buttons = Array.from(container.querySelectorAll("button"));
    await act(async () => buttons.find((button) => button.textContent === "Research")?.click());
    expect(openWork).toHaveBeenCalledWith({ connectionId: "remote", contextId: "ctx-1" }, null);
    expect(buttons.find((button) => button.textContent === "Research")?.getAttribute("aria-current")).toBe("true");
    expect(container.querySelector("footer")?.textContent).toBe("Connected");
    expect(buttons.find((button) => button.textContent === "Local work")?.getAttribute("aria-current")).toBeNull();
    expect(buttons.map((button) => button.textContent)).toEqual(["Search", "Home", "Receipts", "Apps", "Research", "Local work"]);
    await act(async () => buttons.find(button => button.textContent === "Receipts")?.click());
    expect(openResults).toHaveBeenCalledOnce();
    expect(buttons.find(button => button.textContent === "Receipts")?.getAttribute("aria-current")).toBe("true");
    await act(async () => root.unmount());
  });


});

it("builds no actions for closed workspace rows", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const root = createRoot(document.createElement("div"));
  const entries = Array.from({ length: 100 }, (_, index) => ({
    waits_only_for_reply: false, context_id: String(index), title: `Work ${index}`, parent_context_id: null,
    layer: "workspace", instructions: "Goal", revision: 1, availability: "available", lifecycle: "open",
  } as const));
  buildActions.mockClear();
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active="home" activeTarget={null}
      labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]}
      entries={entries} connectionId="remote" onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} />));
    expect(buildActions).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it("opens the canonical workspace directory from its heading", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container), open = vi.fn(), navigate = vi.fn();
  const item = { waits_only_for_reply: false, layer: "workspace", parent_context_id: null, instructions: "Deliver a report", revision: 1, availability: "available" } as const;
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active="home" activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} onNavigate={navigate} onOpenWork={open} footer={null} connectionId="remote" personalContextId="personal" entries={[{ ...item, layer: "personal", context_id: "personal", title: "Personal", lifecycle: "open" }, { ...item, context_id: "root-work", title: "Top-level workspace", lifecycle: "open" }, { ...item, context_id: "old-work", title: "Archived workspace", lifecycle: "closed" }]} />));
    const group = container.querySelector(".personal-sidebar-pins");
    expect([...group?.querySelectorAll(".sidebar-row") ?? []].map(button => button.textContent)).toEqual(["Top-level workspace"]);
    expect(group?.querySelector(".sidebar-row")?.getAttribute("aria-label")).toContain("Top-level workspace");
    const heading = group?.querySelector<HTMLButtonElement>(".personal-workspace-overview");
    expect(heading?.textContent).toBe("Work");
    await act(async () => heading?.click());
    expect(navigate).toHaveBeenCalledExactlyOnceWith("work");
    expect(open).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it("marks ordinary and pinned workspaces current only for the exact connection and Context", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const item = { waits_only_for_reply: false, context_id: "same-context", title: "Ordinary workspace", parent_context_id: null, layer: "workspace", instructions: "Goal", revision: 1, availability: "available", lifecycle: "open" } as const;
  const render = (connectionId: string, pinnedHere: boolean) => <PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={{ connectionId, contextId: "same-context" }} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[{ connectionId: pinnedHere ? "remote" : "other", contextId: "same-context", title: "Pinned workspace" }]} connectionId="remote" personalContextId="personal" entries={[item]} onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} />;
  try {
    await act(async () => root.render(render("remote", false)));
    expect([...container.querySelectorAll('[aria-current="true"]')].map(button => button.textContent)).toEqual(["Ordinary workspace"]);
    expect(container.querySelectorAll(".sidebar-row-shell.is-active")).toHaveLength(1);
    await act(async () => root.render(render("other", false)));
    expect([...container.querySelectorAll('[aria-current="true"]')].map(button => button.textContent)).toEqual(["Pinned workspace"]);
    await act(async () => root.render(render("remote", true)));
    expect([...container.querySelectorAll('[aria-current="true"]')].map(button => button.textContent)).toEqual(["Pinned workspace"]);
    expect(container.querySelectorAll(".personal-sidebar-pins .sidebar-row")).toHaveLength(1);
    await act(async () => root.render(render("third", false)));
    expect([...container.querySelectorAll('[aria-current="true"]')]).toEqual([]);
  } finally { await act(async () => root.unmount()); }
});

beforeEach(() => { const layer = document.createElement("div"); layer.id = "dialog-layer-root"; document.body.append(layer); });
afterEach(() => document.getElementById("dialog-layer-root")?.remove());


it("names an unavailable workspace without claiming it is idle and preserves its exact destination", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container), openWork = vi.fn();
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} connectionId="remote" entries={[{ waits_only_for_reply: false, layer: "workspace", context_id: "opaque-owner", parent_context_id: null, availability: "unavailable", title: null, instructions: null, lifecycle: null, revision: null }]} onNavigate={vi.fn()} onOpenWork={openWork} footer={null} />));
    const row = container.querySelector<HTMLButtonElement>(".personal-sidebar-pins .sidebar-row");
    expect(row?.querySelector(".personal-workspace-name")?.textContent).toBe("Work source");
    expect(row?.querySelector(".personal-workspace-unavailable")?.textContent).toBe("Unavailable");
    expect(row?.getAttribute("aria-label")).toBe("Work source · Unavailable");
    await act(async () => row?.click());
    expect(openWork).toHaveBeenCalledWith({ connectionId: "remote", contextId: "opaque-owner", inferenceId: null }, null);
  } finally { await act(async () => root.unmount()); }
});


it("offers creation directly beside the workspace heading", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container), create = vi.fn();
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} connectionId="remote" onNavigate={vi.fn()} onOpenWork={vi.fn()} onCreateWork={create} footer={null} />));
    const action = container.querySelector<HTMLButtonElement>('.personal-workspace-create[aria-label="Create work"]');
    expect(action?.closest('[role="menu"]')).toBeNull();
    expect(action).not.toBeNull();
    await act(async () => action?.click());
    expect(create).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});

it.each([
  [{ phase: "running" }, 0, "is-active"],
  [{ phase: "queued" }, 0, "is-active"],
  [{ phase: "waiting" }, 0, "is-wait"],
  [{ phase: "paused" }, 0, "is-wait"],
  [{ phase: "running" }, 1, "is-attention"],
  [{ phase: "failed" }, 0, "is-danger"],
  [{ phase: "succeeded" }, 0, "is-neutral"],
] as const)("marks a workspace with run $0.phase and $1 requests as $2", async ({ phase }, pending, marker) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const run = { context_id: "work", inference_id: "run", name: "Run", phase, admitted_at: 1, started_at: 1, settled_at: null, failure: null, wait_reason: null };
  const item = { waits_only_for_reply: false, context_id: "work", title: "Work", parent_context_id: null, layer: "workspace", instructions: "Goal", revision: 1, availability: "available", lifecycle: "open", pending_request_count: pending, failed_inference_count: phase === "failed" ? 1 : 0, latest_inference: run } as const;
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} entries={[item]} connectionId="remote" personalContextId="personal" onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} />));
    expect(container.querySelector(`.personal-sidebar-pins .status-dot.${marker}`)).not.toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ["succeeded", 1_900_000_000, true],
  ["waiting", 1_900_000_000, true],
  ["failed", 1_900_000_000, false],
  ["succeeded", null, false],
] as const)("marks a workspace whose run is %s with next timer fire %s by a clock: %s", async (phase, next, clock) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const run = { context_id: "work", inference_id: "run", name: "Run", phase, admitted_at: 1, started_at: 1, settled_at: null, failure: null, wait_reason: null };
  const item = { waits_only_for_reply: false, context_id: "work", title: "Work", parent_context_id: null, layer: "workspace", instructions: "Goal", revision: 1, availability: "available", lifecycle: "open", pending_request_count: 0, failed_inference_count: phase === "failed" ? 1 : 0, latest_inference: run, next_timer_fire_at: next, unread_count: 0, first_unread: null } as const;
  try {
    await act(async () => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} entries={[item]} connectionId="remote" personalContextId="personal" onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} />));
    expect(container.querySelector(".personal-sidebar-pins .personal-sidebar-timer") !== null).toBe(clock);
    expect(container.querySelector(".personal-sidebar-pins .status-dot") === null).toBe(clock);
  } finally { await act(async () => root.unmount()); }
});

it("marks a workspace with unread messages from its directory entry and opens it at the first one", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container), openWork = vi.fn();
  const read = { waits_only_for_reply: false, context_id: "unread", title: "Unread work", parent_context_id: null, layer: "workspace", instructions: "Goal", revision: 1, availability: "available", pending_request_count: 0, lifecycle: "open", unread_count: 0, first_unread: null } as const;
  const unread = { ...read, unread_count: 2, first_unread: { channel_id: "operator", message_id: "first-unread" } } as const;
  const fetch = vi.spyOn(globalThis, "fetch");
  const render = (item: typeof read | typeof unread) => root.render(<PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} connectionId="local" entries={[item]} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[{ connectionId: "local", contextId: "unread", title: "Unread work" }]} onNavigate={vi.fn()} onOpenWork={openWork} footer={null} />);
  const row = () => container.querySelector<HTMLButtonElement>(".personal-sidebar-pins .sidebar-row");
  try {
    await act(async () => render(read));
    const label = row()?.getAttribute("aria-label");
    expect(container.querySelectorAll(".unread-dot")).toHaveLength(0);
    await act(async () => row()?.click());
    expect(openWork).toHaveBeenLastCalledWith({ connectionId: "local", contextId: "unread" }, null);
    await act(async () => render(unread));
    expect(container.querySelectorAll(".unread-dot")).toHaveLength(1);
    expect(row()?.getAttribute("aria-label")).not.toBe(label);
    await act(async () => row()?.click());
    expect(openWork).toHaveBeenLastCalledWith({ connectionId: "local", contextId: "unread" }, { channel_id: "operator", message_id: "first-unread" });
    expect(fetch).not.toHaveBeenCalled();
  } finally { fetch.mockRestore(); await act(async () => root.unmount()); }
});

it("shows the unread dot only on the navigation rows that hold something new", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const render = (marks: { home: boolean; results: boolean; apps: boolean }) => <PersonalSidebar brand="Perdura" brandAction={null} active={null} activeTarget={null} labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]} marks={marks} onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} onOpenResults={vi.fn()} onOpenApps={vi.fn()} />;
  const marked = () => Array.from(container.querySelectorAll<HTMLButtonElement>(".sidebar-row")).filter((row) => row.querySelector(".unread-dot") !== null).map((row) => row.textContent);
  try {
    await act(async () => root.render(render({ home: true, results: false, apps: true })));
    expect(marked()).toEqual(["Home", "Apps"]);
    await act(async () => root.render(render({ home: false, results: false, apps: false })));
    expect(marked()).toEqual([]);
  } finally { await act(async () => root.unmount()); }
});
