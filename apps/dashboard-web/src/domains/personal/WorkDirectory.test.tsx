// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { formatSpan } from "@/primitives/span";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { writeWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import type { WorkspaceActions } from "./WorkspaceActions";
import type { ComponentProps } from "react";
vi.mock("./WorkspaceActions", () => ({
  WorkspaceActions: ({ renderActions }: ComponentProps<typeof WorkspaceActions>) => renderActions(<button role="menuitem">Pin</button>),
}));
import { WorkDirectory } from "./WorkDirectory";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";

it("refreshes activity, ties, membership and metadata from the current directory snapshot", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true; window.localStorage.clear();
  const row = (context_id: string, latest_activity_at: number | null): DashboardContextDirectoryItemViewOutput => ({ waits_only_for_reply: false, layer: "workspace", context_id, parent_context_id: null, availability: "available", title: context_id, instructions: null, lifecycle: "open", revision: 1, latest_activity_at, pending_request_count: 0, failed_inference_count: 0 });
  const container = document.createElement("div"); const root = createRoot(container);
  const render = async (items: readonly DashboardContextDirectoryItemViewOutput[]) => { await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId="personal" connectionId="remote" items={items} onOpen={vi.fn()} /></NoticeStoreProvider>)); };
  const ids = () => [...container.querySelectorAll("article")].map((article) => article.getAttribute("data-context-id"));
  try {
    const first = [row("empty", null), row("first-tie", 20), row("second-tie", 20), row("old", 10), row("personal", 100)];
    await render(first); expect(ids()).toEqual(["first-tie", "second-tie", "old", "empty"]);
    await render([first[2], { ...first[1], title: "Current title" }, row("empty", 30), row("added", 20)]);
    expect(ids()).toEqual(["empty", "second-tie", "first-tie", "added"]);
    expect([...container.querySelectorAll("article h2")].map((heading) => heading.textContent)).toEqual(["empty", "second-tie", "Current title", "added"]);
    await render([row("added", null), row("second-tie", null), row("first-tie", null)]);
    expect(ids()).toEqual(["added", "second-tie", "first-tie"]);
    await render([row("first-tie", null), row("second-tie", null), row("added", null)]);
    expect(ids()).toEqual(["first-tie", "second-tie", "added"]);
  } finally { await act(async () => root.unmount()); window.localStorage.clear(); }
});

describe("work owner availability", () => {
  it("opens the selected workspace card's actions from its menu button", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
    vi.stubGlobal("ResizeObserver", ResizeObserverStub);
    const container = document.body.appendChild(document.createElement("div")), root = createRoot(container);
    await act(async () => root.render(<WorkDirectory observedAt={110} receivedAt={Date.now()} personalContextId={null} connectionId="local" onOpen={vi.fn()} items={[{ waits_only_for_reply: false, layer: "workspace", context_id: "work", parent_context_id: null, availability: "available", title: "Research", instructions: null, lifecycle: "open", revision: 1 }]} />));
    try {
      const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="Work actions"]')!;
      await act(async () => trigger.click());
      expect(document.querySelector('[role="menu"] [role="menuitem"]')?.textContent).toBe("Pin");
    } finally { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); }
  });
  it("identifies an unavailable owner by its known name and preserves diagnostics separately", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    window.localStorage.clear();
    writeWorkDirectoryPreferences(window.localStorage, {
      pins: [{ connectionId: "local", contextId: "hidden" }],
    });
    const container = document.createElement("div");
    const root = createRoot(container);
    const onOpen = vi.fn();
    await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId={null} connectionId="remote" onOpen={onOpen} items={[{ waits_only_for_reply: false, layer: "workspace",
      context_id: "owner", parent_context_id: null, availability: "unavailable", title: "Research", instructions: "Prior goal", lifecycle: "open", revision: 2,
      pending_request_count: 0, failed_inference_count: 0, unavailable_reason: "Endpoint disconnected",
    }]} /></NoticeStoreProvider>));
    expect(container.querySelector("h2")?.textContent).toBe("Research");
    expect(container.querySelector("article p")?.textContent).toBe(t("personal.unavailable"));
    const diagnostics = container.querySelector(".personal-work-card-observations details");
    expect(diagnostics?.hasAttribute("open")).toBe(false);
    expect(diagnostics?.textContent).toContain("Endpoint disconnected");
    const open = Array.from(container.querySelectorAll("button")).find((button) => button.textContent?.trim() === t("personal.openWork"));
    await act(async () => open?.click());
    expect(onOpen).toHaveBeenCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: null });
    await act(async () => root.unmount());
  });

  it("filters the backend closed lifecycle into the archived group", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"), root = createRoot(container);
    const base = {waits_only_for_reply: false, layer: "workspace", parent_context_id:null, availability:"available", instructions:null, revision:1} as const;
    await act(async()=>root.render(<WorkDirectory observedAt={110} receivedAt={Date.now()} connectionId="remote" personalContextId={null} onOpen={vi.fn()} items={[{ ...base,context_id:"live",title:"Live",lifecycle:"open"},{ ...base,context_id:"archived",title:"Archived workspace",lifecycle:"closed"}]} />));
    expect([...container.querySelectorAll("article h2")].map(node=>node.textContent)).toEqual(["Live"]);
    await act(async()=>[...container.querySelectorAll<HTMLButtonElement>("button")].find(button=>button.textContent?.startsWith("Archived"))?.click());
    expect([...container.querySelectorAll("article h2")].map(node=>node.textContent)).toEqual(["Archived workspace"]);
    await act(async()=>root.unmount());
  });

  it("orders recent CodeRun activity first and keeps ties and empty timestamps stable through archive filtering", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    window.localStorage.clear();
    writeWorkDirectoryPreferences(window.localStorage, {
      pins: [],
    });
    const items = [
      { contextId: "empty-first", activity: null, archived: false }, { contextId: "archived-old", activity: 10, archived: true },
      { contextId: "old", activity: 10, archived: false }, { contextId: "tie-first", activity: 20, archived: false },
      { contextId: "archived-new", activity: 30, archived: true }, { contextId: "new", activity: 30, archived: false },
      { contextId: "tie-second", activity: 20, archived: false }, { contextId: "archived-tie", activity: 10, archived: true },
      { contextId: "empty-second", activity: null, archived: false }, { contextId: "archived-empty", activity: null, archived: true },
    ].map(({ contextId, activity }) => ({
      context_id: contextId, parent_context_id: null, layer: "workspace" as const, availability: "available" as const,
      title: contextId, waits_only_for_reply: false, instructions: null, lifecycle: contextId.startsWith("archived-") ? "closed" as const : "open" as const, revision: 1,
      pending_request_count: 0, failed_inference_count: 0, unavailable_reason: null, latest_activity_at: activity,
    }));
    const container = document.createElement("div");
    const root = createRoot(container);
    const titles = () => Array.from(container.querySelectorAll("article h2")).map((heading) => heading.textContent);
    await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId={null} connectionId="remote" items={items} onOpen={vi.fn()} /></NoticeStoreProvider>));
    await act(async () => window.dispatchEvent(new StorageEvent("storage", { key: "perdura.personal.work-pins" })));
    expect(titles()).toEqual(["new", "tie-first", "tie-second", "old", "empty-first", "empty-second"]);
    const archivedView = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Archived · 4");
    await act(async () => archivedView?.click());
    expect(titles()).toEqual(["archived-new", "archived-old", "archived-tie", "archived-empty"]);
    await act(async () => root.unmount());
    window.localStorage.clear();
  });
});

it("uses the personal Agent identity for directory exclusion and remains contactable after execution", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true; window.localStorage.clear();
  const item = { waits_only_for_reply: false, layer: "workspace" as const, parent_context_id: null, availability: "available" as const, title: "Same name", instructions: "Review sources", lifecycle: "open" as const, revision: 1, pending_request_count: null, failed_inference_count: null };
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId="personal" connectionId="native" onOpen={vi.fn()} items={[{ ...item, layer: "personal", context_id: "personal" }, { ...item, context_id: "work", latest_activity_at: 1700000000, latest_inference: { context_id: "work", inference_id: "run", name: "Source review", phase: "succeeded", admitted_at: 1, settled_at: 2 } }]} /></NoticeStoreProvider>));
  expect([...container.querySelectorAll("article")].map((card) => card.getAttribute("data-context-id"))).toEqual(["work"]);
  expect(container.querySelector(".personal-work-card-title [role=status]")?.textContent).toBe(t("personal.agentLine.idle"));
  expect(container.querySelector("time")?.textContent).toBe(t("personal.lastCodeRunActivity", { time: formatAbsoluteInstant(1700000000) }));
  expect(container.querySelector(".layout-stat-strip")?.textContent).toBe("");
  await act(async () => root.unmount());
});

it("renders canonical preview and known positive counts while keeping unknown observations quiet", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true; window.localStorage.clear();
  const container = document.createElement("div"); const root = createRoot(container);
  const base = { waits_only_for_reply: false, layer: "workspace" as const, parent_context_id: null, availability: "available" as const, instructions: "Check the original references", lifecycle: "open" as const, revision: 1, pending_request_count: 0, failed_inference_count: 0 };
  await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId={null} connectionId="remote" onOpen={vi.fn()} items={[
    { ...base, context_id: "decision-work", title: "Source review", contextual_preview: { context_id: "decision-work", channel_id: "operator", message_id: "choose", title: "Choose the primary source", description: "Two recorded sources disagree", permissions: [], asked_at: 1 }, active_work_item_count: 2, result_head_count: 1, pending_request_count: 1, latest_activity_at: 10 },
    { ...base, context_id: "unknown-work", title: "Unknown observations", contextual_preview: null, active_work_item_count: null, result_head_count: null, pending_request_count: null, failed_inference_count: null, latest_activity_at: null },
    { ...base, context_id: "empty-work", title: "No recorded counts", contextual_preview: null, active_work_item_count: 0, result_head_count: 0, latest_activity_at: null },
  ]} /></NoticeStoreProvider>));
  const cards = [...container.querySelectorAll("article")];
  expect(cards[0].querySelector(".personal-work-preview")?.hasAttribute("data-tooltip-truncated")).toBe(true);
  expect(cards[0].querySelector(".layout-stat-strip")?.textContent).toContain("2 active work items");
  expect(cards[0].querySelector(".layout-stat-strip")?.textContent).toMatch(/1 result(?!s)/);
  expect(cards[0].querySelector("time")?.getAttribute("dateTime")).toBe("1970-01-01T00:00:10.000Z");
  expect(cards[1].querySelector(".layout-stat-strip")?.textContent).toBe(cards[2].querySelector(".layout-stat-strip")?.textContent);
  expect(cards[1].querySelectorAll("time").length).toBe(0);
  expect(cards[0].querySelector('button[aria-label="Work actions"]')?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => root.unmount()); window.localStorage.clear();
});

it("offers manual creation in the directory and its empty state", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true; window.localStorage.clear();
  const create = vi.fn(); const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={Date.now()} observedAt={110} personalContextId="personal" connectionId="remote" onOpen={vi.fn()} onCreateWork={create} items={[]} /></NoticeStoreProvider>));
    const actions = [...container.querySelectorAll("button")].filter((button) => button.textContent === t("personal.createWork"));
    expect(actions).toHaveLength(2);
    await act(async () => actions[0]?.click()); expect(create).toHaveBeenCalledTimes(1);
    await act(async () => actions[1]?.click()); expect(create).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it("ticks a live work card from its server observation and fixes its duration when execution settles", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  const receivedAt = Date.now(); const container = document.createElement("div"); const root = createRoot(container);
  const item: DashboardContextDirectoryItemViewOutput = { waits_only_for_reply: false, layer: "workspace", context_id: "work", title: "Active work", instructions: "Review the report", lifecycle: "open", parent_context_id: null, revision: 1, availability: "available", latest_inference: { context_id: "work", inference_id: "run", name: "Review", phase: "running", admitted_at: 100, started_at: 100 } };
  const render = (row = item) => root.render(<NoticeStoreProvider><WorkDirectory receivedAt={receivedAt} observedAt={110} personalContextId={null} connectionId="remote" items={[row]} onOpen={vi.fn()} /></NoticeStoreProvider>);
  try {
    await act(async () => render());
    expect(container.querySelector("time")?.getAttribute("dateTime")).toBe("PT10S");
    expect(container.querySelector("time")?.textContent).toBe(t("personal.currentExecutionElapsed", { duration: formatSpan(10) }));
    await act(async () => vi.advanceTimersByTime(1000));
    expect(container.querySelector("time")?.getAttribute("dateTime")).toBe("PT11S");
    await act(async () => render({ ...item, latest_inference: { ...item.latest_inference!, phase: "queued", started_at: null } }));
    expect(container.querySelector("time")?.textContent).toBe(t("personal.currentExecutionAdmissionElapsed", { duration: formatSpan(11) }));
    await act(async () => render({ ...item, latest_inference: { ...item.latest_inference!, phase: "succeeded", settled_at: 112 } }));
    expect(container.querySelector("time")).toBeNull();
  } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
});
