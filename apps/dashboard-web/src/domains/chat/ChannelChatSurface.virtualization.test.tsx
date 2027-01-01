// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };
const rows = { interactionContext };

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelChatSurface } from "./ChannelChatSurface";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import type { ChannelFlowCodeRunDetailRow } from "./flowRow";

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path },
  }),
}));

// The flow-windowing scenarios (LCR-S1 to LCR-S8), through the real ChannelChatSurface. jsdom lays nothing
// out, so this file states the geometry a browser would have computed: the
// viewport is VIEWPORT_HEIGHT tall, every measured row has a declared height,
// the scrolled content is as tall as the one sized box inside it, and a
// positioned row sits where its own inline offset puts it. Every assertion is a
// count of mounted rows or a row's offset from the viewport top; none reads
// time.

const VIEWPORT_HEIGHT = 600;
let measuredViewportHeight = VIEWPORT_HEIGHT;
const VIEWPORT_WIDTH = 800;
const MESSAGE_HEIGHT = 60;
const CARD_HEIGHT = 200;
// The rows that fit the viewport at the smallest declared row height, plus a
// generous allowance for the window's overscan on both sides and for rows kept
// mounted on purpose. A window that grows with the conversation exceeds it by
// orders of magnitude.
const MOUNTED_ROW_BOUND = Math.ceil(VIEWPORT_HEIGHT / MESSAGE_HEIGHT) + 30;

const declaredMessageHeights = new Map<string, number>();

function declaredRowHeight(element: Element): number {
  if (element.querySelector(".step-group-head") !== null) {
    return MESSAGE_HEIGHT;
  }
  const message = element.querySelector<HTMLElement>("[data-chat-message-id]");
  if (message !== null) {
    const messageId = message.dataset.chatMessageId ?? "";
    const declared = declaredMessageHeights.get(messageId);
    if (declared !== undefined) {
      return declared;
    }
    return message.querySelector('[data-chat-bubble-pending="true"]') === null
      ? MESSAGE_HEIGHT
      : CARD_HEIGHT;
  }
  return MESSAGE_HEIGHT;
}

// The one element a virtual window measures carries `data-index`, the marker
// the window's measuring contract names; every other element has no box of
// its own in this model.
function isMeasuredRow(element: Element): boolean {
  return element.hasAttribute("data-index");
}

function isViewport(element: Element): boolean {
  return element.classList.contains("agent-thread-viewport");
}

// The scrolled content is as tall as the window inside the viewport, which
// states its own height. Every scroll read asks for it, so it is found by name.
function contentHeight(viewport: Element): number {
  const sized = viewport.querySelector<HTMLElement>(".chat-flow-window");
  return sized === null ? 0 : Number.parseFloat(sized.style.height);
}

const scrollTops = new WeakMap<Element, number>();

function maxScrollTop(viewport: Element): number {
  return Math.max(0, contentHeight(viewport) - measuredViewportHeight);
}

const originalDescriptors = new Map<string, PropertyDescriptor | undefined>();

function stateGeometry(): void {
  for (const name of ["offsetHeight", "offsetWidth", "clientHeight", "clientWidth", "scrollHeight", "scrollTop"]) {
    originalDescriptors.set(name, Object.getOwnPropertyDescriptor(HTMLElement.prototype, name)
      ?? Object.getOwnPropertyDescriptor(Element.prototype, name));
  }
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get(this: HTMLElement) {
      return isMeasuredRow(this) ? declaredRowHeight(this) : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
    configurable: true,
    get(this: HTMLElement) {
      return isMeasuredRow(this) ? VIEWPORT_WIDTH : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get(this: HTMLElement) {
      return isViewport(this) ? measuredViewportHeight : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get(this: HTMLElement) {
      return isViewport(this) ? VIEWPORT_WIDTH : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
    configurable: true,
    get(this: HTMLElement) {
      return isViewport(this) ? Math.max(contentHeight(this), measuredViewportHeight) : 0;
    },
  });
  // A browser clamps a scroll position to what the content allows, and so
  // does this one.
  Object.defineProperty(HTMLElement.prototype, "scrollTop", {
    configurable: true,
    get(this: HTMLElement) {
      return isViewport(this) ? Math.min(scrollTops.get(this) ?? 0, maxScrollTop(this)) : 0;
    },
    set(this: HTMLElement, value: number) {
      if (isViewport(this)) {
        scrollTops.set(this, Math.max(0, Math.min(value, maxScrollTop(this))));
      }
    },
  });
}

function restoreGeometry(): void {
  for (const [name, descriptor] of originalDescriptors) {
    if (descriptor === undefined) {
      Reflect.deleteProperty(HTMLElement.prototype, name);
    } else {
      Object.defineProperty(HTMLElement.prototype, name, descriptor);
    }
  }
  originalDescriptors.clear();
}

// A ResizeObserver that reports what a browser's would: each observed box
// once when first observed, and again whenever its height changes.
class LayoutResizeObserver implements ResizeObserver {
  static readonly live = new Set<LayoutResizeObserver>();
  private readonly reported = new Map<Element, number | null>();
  private readonly callback: ResizeObserverCallback;

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
    LayoutResizeObserver.live.add(this);
  }

  observe(target: Element) {
    if (!this.reported.has(target)) {
      this.reported.set(target, null);
    }
  }

  unobserve(target: Element) {
    this.reported.delete(target);
  }

  disconnect() {
    this.reported.clear();
    LayoutResizeObserver.live.delete(this);
  }

  deliverChanges(): boolean {
    const entries: ResizeObserverEntry[] = [];
    for (const [target, last] of this.reported) {
      if (!target.isConnected) {
        continue;
      }
      const height = boxHeight(target);
      if (height !== last) {
        this.reported.set(target, height);
        entries.push({ target } as unknown as ResizeObserverEntry);
      }
    }
    if (entries.length > 0) {
      this.callback(entries, this);
    }
    return entries.length > 0;
  }
}

function boxHeight(target: Element): number {
  if (isMeasuredRow(target)) {
    return declaredRowHeight(target);
  }
  if (isViewport(target)) {
    return measuredViewportHeight;
  }
  if (target.classList.contains("agent-thread-content")) {
    const viewport = target.closest(".agent-thread-viewport");
    return viewport === null ? 0 : contentHeight(viewport);
  }
  return 0;
}

class TestIntersectionObserver {
  static readonly live = new Set<TestIntersectionObserver>();
  private readonly observed = new Set<Element>();
  private readonly callback: IntersectionObserverCallback;

  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback;
    TestIntersectionObserver.live.add(this);
  }

  observe(target: Element) {
    this.observed.add(target);
  }

  unobserve(target: Element) {
    this.observed.delete(target);
  }

  disconnect() {
    this.observed.clear();
    TestIntersectionObserver.live.delete(this);
  }

  deliverIntersecting(target: Element) {
    if (!this.observed.has(target)) {
      return;
    }
    const entry = { isIntersecting: true, target } as unknown as IntersectionObserverEntry;
    this.callback([entry], this as unknown as IntersectionObserver);
  }
}

type Harness = {
  container: HTMLElement;
  root: Root;
};

const lastScrollEventTop = new WeakMap<Element, number>();

function viewportOf(container: HTMLElement): HTMLElement {
  const viewport = container.querySelector<HTMLElement>(".agent-thread-viewport");
  if (viewport === null) {
    throw new Error("The chat surface rendered no .agent-thread-viewport");
  }
  return viewport;
}

/**
 * Runs the browser's frame loop until nothing changes any more: the scroll
 * event a moved scroll position emits, then resize observations for every box
 * whose height changed, then the end of scrolling.
 */
async function settle(container: HTMLElement): Promise<void> {
  const viewport = viewportOf(container);
  for (let frame = 0; frame < 100; frame += 1) {
    let changed = false;
    await act(async () => {
      if (viewport.scrollTop !== (lastScrollEventTop.get(viewport) ?? 0)) {
        lastScrollEventTop.set(viewport, viewport.scrollTop);
        viewport.dispatchEvent(new Event("scroll"));
        changed = true;
      }
    });
    await act(async () => {
      for (const observer of [...LayoutResizeObserver.live]) {
        changed = observer.deliverChanges() || changed;
      }
    });
    await act(async () => {
      vi.advanceTimersByTime(250);
    });
    if (!changed) {
      return;
    }
  }
  throw new Error("The flow never settled");
}

/** The reader moves the scroll position themselves. */
async function readerScrollsTo(container: HTMLElement, top: number, options = { settle: true }) {
  const viewport = viewportOf(container);
  viewport.scrollTop = top;
  await act(async () => {
    lastScrollEventTop.set(viewport, viewport.scrollTop);
    viewport.dispatchEvent(new Event("scroll"));
  });
  if (options.settle) {
    await settle(container);
  }
}

/**
 * The reader scrolls up from where they are, a third of a viewport at a time,
 * until a row matching `selector` sits in the upper half of the viewport. Each
 * step settles a full frame loop, so a walk costs one settle per third of a
 * viewport travelled: start it near its target, not across the conversation.
 */
async function readerScrollsUpUntil(container: HTMLElement, selector: string): Promise<HTMLElement> {
  const viewport = viewportOf(container);
  while (true) {
    const row = container.querySelector<HTMLElement>(selector);
    if (row !== null) {
      const top = rowTop(container, row);
      if (top >= 0 && top < VIEWPORT_HEIGHT / 2) {
        return row;
      }
    }
    if (viewport.scrollTop <= 0) {
      break;
    }
    await readerScrollsTo(container, Math.max(0, viewport.scrollTop - VIEWPORT_HEIGHT / 3));
  }
  throw new Error(`No row matching ${selector} came into view`);
}

/** Gives each row its box in the viewport, below a bar of `barHeight` over the rows. */
function placeRows(barHeight = 0) {
  return vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const viewport = this.closest<HTMLElement>(".agent-thread-viewport");
    const row = this.closest<HTMLElement>("[data-index]");
    const offset = row?.style.transform.match(/translateY\((-?[\d.]+)px\)/)?.[1];
    const placed = offset === undefined ? 0 : Number(offset) - (viewport?.scrollTop ?? 0);
    const top = this.classList.contains("chat-flow-window") ? barHeight : placed;
    const height = isViewport(this) ? measuredViewportHeight : isMeasuredRow(this) ? declaredRowHeight(this) : 0;
    return { top, bottom: top + height, left: 0, right: VIEWPORT_WIDTH, width: VIEWPORT_WIDTH, height, x: 0, y: top, toJSON: () => ({}) };
  });
}

// Where a row sits relative to the viewport's top edge: the offset its
// positioned box was given, less how far the viewport is scrolled.
function rowTop(container: HTMLElement, element: Element): number {
  const positioned = element.closest<HTMLElement>("[data-index]");
  if (positioned === null) {
    throw new Error("The row is not placed inside the flow's window");
  }
  const match = /translateY\((-?[\d.]+)px\)/.exec(positioned.style.transform);
  if (match === null) {
    throw new Error("The row's box states no offset");
  }
  return Number.parseFloat(match[1] ?? "0") - viewportOf(container).scrollTop;
}

function rowBottom(container: HTMLElement, element: Element): number {
  const positioned = element.closest<HTMLElement>("[data-index]");
  if (positioned === null) {
    throw new Error("The row is not placed inside the flow's window");
  }
  return rowTop(container, element) + declaredRowHeight(positioned);
}

function messageRow(container: HTMLElement, messageId: string): HTMLElement | null {
  return container.querySelector<HTMLElement>(`[data-chat-message-id="${messageId}"]`);
}

function requireMessageRow(container: HTMLElement, messageId: string): HTMLElement {
  const row = messageRow(container, messageId);
  if (row === null) {
    throw new Error(`Message ${messageId} is not mounted`);
  }
  return row;
}

function mountedRows(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      ".chat-flow [data-chat-message-id], .chat-flow [data-flow-row-kind], .chat-flow .step-group-head",
    ),
  );
}

function isFullyVisible(container: HTMLElement, element: Element): boolean {
  return rowTop(container, element) >= 0 && rowBottom(container, element) <= VIEWPORT_HEIGHT;
}

// The row whose top is the first at or below the viewport's top edge.
function firstVisibleMessage(container: HTMLElement): HTMLElement {
  const visible = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id]"))
    .map((row) => ({ row, top: rowTop(container, row) }))
    .filter(({ top }) => top >= 0 && top < VIEWPORT_HEIGHT)
    .sort((left, right) => left.top - right.top);
  const first = visible[0];
  if (first === undefined) {
    throw new Error("No message is visible");
  }
  return first.row;
}

function messageEvent(messageId: string, sentAt: number): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: `Message ${messageId}`,
    channel: "channel-1",
    id: `channel:${messageId}`,
    interactionRequest: null,
    interactionLifecycle: null,
    interactionResponse: null,
    kind: "agent",
    messageId,
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "A",
    senderKey: "task-1",
    senderName: "Agent",
    sentAt,
    sentAtLabel: "Now",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    tagLabel: null,
    workItemIds: [],
  };
}

function codeRunRow(codeRunId: string, sentAt: number): ChannelFlowCodeRunDetailRow {
  return {
    kind: "code_run",
    folded: false,
    id: `code_run:${codeRunId}`,
    number: 1,
    sentAt,
    sentAtLabel: "10:00",
    title: `Execution ${codeRunId}`,
    headCallLabel: "work.step()",
    executionMs: 120,
    status: "succeeded",
    origin: "inference",
    wakeKind: "code",
    changes: [{ changeClass: "variables", count: 1 }],
    namespaceChangesRecorded: true,
    codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: codeRunId },
  };
}

function messages(prefix: string, count: number, firstSentAt = 1): ChannelChatEventViewModel[] {
  return Array.from({ length: count }, (_, index) =>
    messageEvent(`${prefix}-${index}`, firstSentAt + index * 10),
  );
}

function pendingApprovalEvent(messageId: string, sentAt: number): ChannelChatEventViewModel {
  return {
    ...messageEvent(messageId, sentAt),
    body: "",
    id: `request:${messageId}`,
    interactionRequest: {goal_epoch:0,
      intent: "approval",
      title: "Workspace write",
      permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"Write the report."}],
      allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
      allow_comment: true,
      comment_placeholder: "Add context",
      approve_label: "Approve",
      always_label: "Always",
      deny_label: "Deny",
    },
    interactionLifecycle: {
      state: "awaiting_response",
      delivery_id: "",
      provider_message_id: "",
      error: null,
    },
    messageKind: "request",
    tagLabel: "request",
  };
}

type SurfaceProps = Parameters<typeof ChannelChatSurface>[0];

function surfaceProps(overrides: Partial<SurfaceProps>): SurfaceProps {
  return {
    composer: {
      canAttach: true,
      disabled: false,
      draftScope: "conversation-1",
      error: null,
      onSend: vi.fn().mockResolvedValue(undefined),
      sending: false,
      target: { connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" },
    },
    // One conversation per scenario, so no scenario returns to another's.
    conversationOwner: `connection-1:${overrides.resetKey ?? "job-1:task-1"}`,
    emptyState: <p>Empty thread.</p>,
    events: [],
    historyExhausted: false,
    rows,
    loading: false,
    resetKey: "job-1:task-1",
    ...overrides,
  };
}

async function mount(props: SurfaceProps): Promise<Harness> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<ChannelChatSurface {...props} />);
  });
  await settle(container);
  return { container, root };
}

async function rerender(harness: Harness, props: SurfaceProps): Promise<void> {
  await act(async () => {
    harness.root.render(<ChannelChatSurface {...props} />);
  });
  await settle(harness.container);
}

async function unmount(harness: Harness): Promise<void> {
  await act(async () => {
    harness.root.unmount();
  });
}

describe("ChannelChatSurface — a long conversation renders what is visible", () => {
  beforeEach(() => {
    measuredViewportHeight = VIEWPORT_HEIGHT;
    vi.useFakeTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    LayoutResizeObserver.live.clear();
    TestIntersectionObserver.live.clear();
    declaredMessageHeights.clear();
    vi.stubGlobal("ResizeObserver", LayoutResizeObserver);
    vi.stubGlobal("IntersectionObserver", TestIntersectionObserver);
    HTMLElement.prototype.scrollIntoView = vi.fn();
    const dialogLayer = document.createElement("div");
    dialogLayer.id = "dialog-layer-root";
    document.body.appendChild(dialogLayer);
    stateGeometry();
  });

  afterEach(() => {
    restoreGeometry();
    document.body.innerHTML = "";
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("takes a reader in history to the bottom of a newer message taller than the viewport", async () => {
    const conversation = messages("latest", 60);
    const latest = "latest-59";
    declaredMessageHeights.set(latest, VIEWPORT_HEIGHT * 2);
    const props = surfaceProps({ events: conversation, resetKey: "explicit-latest" });
    const harness = await mount(props);
    try {
      await readerScrollsTo(harness.container, 0);
      const viewport = viewportOf(harness.container);
      expect(viewport.scrollTop).toBe(0);
      await rerender(harness, { ...props, onScrollToLatest: () => undefined });
      expect(viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop).toBeLessThanOrEqual(1);
      expect(requireMessageRow(harness.container, latest).classList.contains("is-jump-target")).toBe(false);
    } finally {
      await unmount(harness);
    }
  });

  it("LCR-S1 mounts the same bounded window at any length and density", async () => {
    const counts: number[] = [];
    for (const length of [1_000, 10_000]) {
      const conversation = messages(`m${length}`, length);
      const harness = await mount(surfaceProps({ events: conversation, resetKey: `s1-${length}` }));
      const rows = mountedRows(harness.container);
      counts.push(rows.length);
      expect(rows.length).toBeLessThanOrEqual(MOUNTED_ROW_BOUND);
      const newest = requireMessageRow(harness.container, `m${length}-${length - 1}`);
      expect(isFullyVisible(harness.container, newest)).toBe(true);
      for (const row of harness.container.querySelectorAll<HTMLElement>("[aria-posinset]")) {
        expect(row.getAttribute("aria-setsize")).toBe(String(length));
      }
      expect(harness.container.querySelectorAll("[aria-posinset]").length).toBe(rows.length);
      await unmount(harness);
    }
    expect(counts[0]).toBe(counts[1]);

    // Full activity: three CodeRuns in four rows, every group collapsed.
    const fullActivityCounts: number[] = [];
    for (const length of [1_000, 10_000]) {
      const quarter = length / 4;
      const conversation = Array.from({ length: quarter }, (_, index) =>
        messageEvent(`fa${length}-${index}`, index * 100),
      );
      const codeRuns = Array.from({ length: quarter * 3 }, (_, index) =>
        codeRunRow(`fa${length}-cr-${index}`, Math.floor(index / 3) * 100 + 10 + (index % 3)),
      );
      const harness = await mount(
        surfaceProps({
          density: "full_activity",
          events: conversation,
          extraFlowRows: codeRuns,
          resetKey: `s1-fa-${length}`,
        }),
      );
      const rows = mountedRows(harness.container);
      fullActivityCounts.push(rows.length);
      expect(rows.length).toBeLessThanOrEqual(MOUNTED_ROW_BOUND);
      expect(harness.container.querySelectorAll('[data-flow-row-kind="code_run"]')).toHaveLength(0);
      expect(harness.container.querySelectorAll(".step-group-head").length).toBeGreaterThan(0);
      await unmount(harness);
    }
    expect(fullActivityCounts[0]).toBe(fullActivityCounts[1]);
  });

  it("LCR-S2 windows an open group of 2,000 CodeRuns and keeps it open off screen", async () => {
    const before = messages("s2-before", 5, 1);
    const after = messages("s2-after", 40, 100_000);
    const codeRuns = Array.from({ length: 2_000 }, (_, index) =>
      codeRunRow(`s2-cr-${index}`, 1_000 + index),
    );
    const props = surfaceProps({
      density: "full_activity",
      events: [...before, ...after],
      extraFlowRows: codeRuns,
      resetKey: "s2",
    });
    const harness = await mount(props);
    const { container } = harness;

    await readerScrollsTo(container, 0);
    const header = container.querySelector<HTMLElement>(".step-group-head");
    if (header === null) {
      throw new Error("The CodeRun group's header is not mounted");
    }
    const headerTop = rowTop(container, header);
    expect(headerTop).toBe(5 * MESSAGE_HEIGHT);

    await act(async () => {
      header.click();
    });
    await settle(container);
    const openedHeader = container.querySelector<HTMLElement>(".step-group-head");
    if (openedHeader === null) {
      throw new Error("The CodeRun group's header left the window when it opened");
    }
    expect(rowTop(container, openedHeader)).toBe(headerTop);
    const openRuns = container.querySelectorAll('[data-flow-row-kind="code_run"]').length;
    expect(openRuns).toBeGreaterThan(0);
    expect(mountedRows(container).length).toBeLessThanOrEqual(MOUNTED_ROW_BOUND);

    for (const top of [10_000, 30_000, 50_000]) {
      await readerScrollsTo(container, top);
      expect(container.querySelectorAll('[data-flow-row-kind="code_run"]').length).toBeGreaterThan(0);
      expect(mountedRows(container).length).toBeLessThanOrEqual(MOUNTED_ROW_BOUND);
    }

    // Out of the window entirely, then back.
    const viewport = viewportOf(container);
    await readerScrollsTo(container, viewport.scrollHeight);
    expect(container.querySelector(".step-group-head")).toBeNull();
    await readerScrollsTo(container, 0);
    const returnedHeader = container.querySelector<HTMLElement>(".step-group-head");
    if (returnedHeader === null) {
      throw new Error("The CodeRun group's header did not come back into the window");
    }
    expect(rowTop(container, returnedHeader)).toBe(headerTop);
    expect(container.querySelectorAll('[data-flow-row-kind="code_run"]').length).toBeGreaterThan(0);

    await unmount(harness);
  });

  it("LCR-S3 follows only from the foot", async () => {
    let conversation = messages("s3", 60);
    const props = (events: ChannelChatEventViewModel[]) =>
      surfaceProps({ events, resetKey: "s3" });
    const harness = await mount(props(conversation));
    const { container } = harness;

    // At the foot: an arrival, then the newest row growing.
    conversation = [...conversation, messageEvent("s3-arrived-1", 10_000)];
    await rerender(harness, props(conversation));
    expect(isFullyVisible(container, requireMessageRow(container, "s3-arrived-1"))).toBe(true);
    declaredMessageHeights.set("s3-arrived-1", 240);
    await settle(container);
    expect(isFullyVisible(container, requireMessageRow(container, "s3-arrived-1"))).toBe(true);

    // In history.
    await readerScrollsTo(container, 1_230);
    const anchor = firstVisibleMessage(container);
    const anchorId = anchor.dataset.chatMessageId ?? "";
    const anchorTop = rowTop(container, anchor);
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    conversation = [...conversation, messageEvent("s3-arrived-2", 20_000)];
    await rerender(harness, props(conversation));
    expect(rowTop(container, requireMessageRow(container, anchorId))).toBe(anchorTop);
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    // A mounted row wholly above the viewport's top edge grows.
    const index = Number.parseInt(anchorId.replace("s3-", ""), 10);
    declaredMessageHeights.set(`s3-${index - 2}`, 180);
    await settle(container);
    expect(rowTop(container, requireMessageRow(container, anchorId))).toBe(anchorTop);

    // Rows above that were never mounted are measured as the reader scrolls up
    // to them, and are taller than estimated.
    for (let older = 0; older < index; older += 1) {
      if (messageRow(container, `s3-${older}`) === null) {
        declaredMessageHeights.set(`s3-${older}`, 137);
      }
    }
    const viewport = viewportOf(container);
    await readerScrollsTo(container, viewport.scrollTop - 400, { settle: false });
    const movedAnchor = firstVisibleMessage(container);
    const movedAnchorId = movedAnchor.dataset.chatMessageId ?? "";
    const movedAnchorTop = rowTop(container, movedAnchor);
    await settle(container);
    expect(rowTop(container, requireMessageRow(container, movedAnchorId))).toBe(movedAnchorTop);
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    await unmount(harness);
  });

  it("LCR-S4 jumps to the latest row of a 10,000-row conversation", async () => {
    let conversation = messages("s4", 10_000);
    const props = (events: ChannelChatEventViewModel[]) =>
      surfaceProps({ events, resetKey: "s4" });
    const harness = await mount(props(conversation));
    const { container } = harness;

    await readerScrollsTo(container, 1_000);
    const jump = container.querySelector<HTMLButtonElement>(".agent-scroll-bottom-button");
    if (jump === null) {
      throw new Error("Jump-to-latest is not shown in history");
    }
    await act(async () => {
      jump.click();
    });
    await settle(container);

    expect(isFullyVisible(container, requireMessageRow(container, "s4-9999"))).toBe(true);
    expect(container.querySelector(".agent-scroll-bottom-button")).toBeNull();
    expect(mountedRows(container).length).toBeLessThanOrEqual(MOUNTED_ROW_BOUND);

    conversation = [...conversation, messageEvent("s4-arrived", 1_000_000)];
    await rerender(harness, props(conversation));
    expect(isFullyVisible(container, requireMessageRow(container, "s4-arrived"))).toBe(true);

    await unmount(harness);
  });

  it("LCR-S5 keeps the row being read in place when a taller older page arrives", async () => {
    const onLoadOlder = vi.fn().mockResolvedValue(undefined);
    const newest = messages("s5-new", 40, 10_000);
    const older = messages("s5-old", 40, 1);
    for (const event of older) {
      declaredMessageHeights.set(event.messageId, 133);
    }
    const props = (events: ChannelChatEventViewModel[], loadingOlder: boolean) =>
      surfaceProps({
        events,
        hasOlder: true,
        loadingOlder,
        onLoadOlder,
        resetKey: "s5",
      });
    const harness = await mount(props(newest, false));
    const { container } = harness;

    await readerScrollsTo(container, 45);
    const anchor = firstVisibleMessage(container);
    const anchorId = anchor.dataset.chatMessageId ?? "";
    const anchorTop = rowTop(container, anchor);

    const sentinel = container.querySelector(".agent-thread-older-sentinel");
    if (sentinel === null) {
      throw new Error("The flow rendered no older-page sentinel");
    }
    await act(async () => {
      for (const observer of [...TestIntersectionObserver.live]) {
        observer.deliverIntersecting(sentinel);
      }
    });
    expect(onLoadOlder).toHaveBeenCalledTimes(1);

    await rerender(harness, props(newest, true));
    await rerender(harness, props([...older, ...newest], true));
    await rerender(harness, props([...older, ...newest], false));

    expect(rowTop(container, requireMessageRow(container, anchorId))).toBe(anchorTop);

    // The restored place is where the reader is: what arrives next does not
    // pull them to a foot they never scrolled to.
    await rerender(harness, props([...older, ...newest, messageEvent("s5-arrived", 50_000)], false));
    expect(rowTop(container, requireMessageRow(container, anchorId))).toBe(anchorTop);
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    await unmount(harness);
  });

  it("locates an initial target after its viewport becomes measurable", async () => {
    measuredViewportHeight = 0;
    const onMessageLocated = vi.fn();
    const harness = await mount(surfaceProps({
      events: messages("initial-target", 100, 1),
      onMessageLocated,
      scrollToMessageId: "initial-target-40",
    }));
    expect(onMessageLocated).not.toHaveBeenCalled();

    measuredViewportHeight = VIEWPORT_HEIGHT;
    await settle(harness.container);
    const target = requireMessageRow(harness.container, "initial-target-40");
    expect(isFullyVisible(harness.container, target)).toBe(true);
    expect(target.classList.contains("is-jump-target")).toBe(true);
    expect(onMessageLocated).toHaveBeenCalledWith("initial-target-40");
    await unmount(harness);
  });

  it("reaches a located message below rows taller than estimated and a late bar above them", async () => {
    // The bar over the rows gets its height in the commit that locates.
    const geometry = placeRows(45);
    const above = messages("above-target", 40, 1);
    for (const event of above) {
      declaredMessageHeights.set(event.messageId, VIEWPORT_HEIGHT);
    }
    const onMessageLocated = vi.fn();
    const harness = await mount(surfaceProps({
      events: [...above, ...messages("late-bar", 40, 100)],
      onMessageLocated,
      scrollToMessageId: "late-bar-10",
    }));
    const target = requireMessageRow(harness.container, "late-bar-10");
    expect(isFullyVisible(harness.container, target)).toBe(true);
    expect(target.classList.contains("is-jump-target")).toBe(true);
    expect(onMessageLocated).toHaveBeenCalledWith("late-bar-10");
    await unmount(harness);
    geometry.mockRestore();
  });

  // One render of a link whose target lies below rows taller than estimated:
  // the first scroll has ended short and the row is not there yet.
  async function halfWayToALinkedMessage(prefix: string) {
    const geometry = placeRows(45);
    const above = messages(`${prefix}-above`, 40, 1);
    for (const event of above) {
      declaredMessageHeights.set(event.messageId, VIEWPORT_HEIGHT);
    }
    const onMessageLocated = vi.fn();
    const events = [...above, ...messages(prefix, 40, 1_000)];
    const props = (overrides: Partial<SurfaceProps>) =>
      surfaceProps({ events, onMessageLocated, resetKey: prefix, ...overrides });
    const harness = await mount(props({}));
    await readerScrollsTo(harness.container, 0);
    await act(async () => {
      harness.root.render(<ChannelChatSurface {...props({ scrollToMessageId: `${prefix}-10` })} />);
    });
    expect(messageRow(harness.container, `${prefix}-10`)).toBeNull();
    expect(onMessageLocated).not.toHaveBeenCalled();
    return { events, geometry, harness, onMessageLocated, props };
  }

  it.each(["wheel", "touchstart", "pointerdown", "keydown"])(
    "lets the reader's %s win over a linked message still on its way",
    async (input) => {
      const { events, geometry, harness, onMessageLocated, props } = await halfWayToALinkedMessage(`reader-${input}`);
      const { container } = harness;
      const viewport = viewportOf(container);
      await act(async () => {
        viewport.dispatchEvent(new Event(input, { bubbles: true }));
      });
      await readerScrollsTo(container, 700);
      const kept = firstVisibleMessage(container).dataset.chatMessageId ?? "";
      const top = rowTop(container, requireMessageRow(container, kept));

      // Neither the link nor the newest message takes the position back.
      await rerender(harness, props({
        events: [...events, messageEvent(`reader-${input}-arrived`, 50_000)],
        scrollToMessageId: `reader-${input}-10`,
      }));
      expect(rowTop(container, requireMessageRow(container, kept))).toBe(top);
      expect(container.querySelector(".is-jump-target")).toBeNull();
      expect(onMessageLocated).toHaveBeenCalledTimes(1);
      await unmount(harness);
      geometry.mockRestore();
    },
  );

  it("gives up a linked message whose row leaves the conversation on the way", async () => {
    const { events, geometry, harness, onMessageLocated, props } = await halfWayToALinkedMessage("leaves");
    const { container } = harness;
    const scrollToMessageId = "leaves-10";
    const remaining = events.filter((event) => event.messageId !== scrollToMessageId);
    await rerender(harness, props({ events: remaining, scrollToMessageId }));
    expect(onMessageLocated).toHaveBeenCalledTimes(1);

    const top = viewportOf(container).scrollTop;
    await rerender(harness, props({
      events: [...remaining, messageEvent("leaves-arrived", 50_000)],
      scrollToMessageId,
    }));
    expect(viewportOf(container).scrollTop).toBe(top);
    await readerScrollsTo(container, 700);
    const kept = firstVisibleMessage(container);
    const keptTop = rowTop(container, kept);
    await settle(container);
    expect(rowTop(container, kept)).toBe(keptTop);
    await unmount(harness);
    geometry.mockRestore();
  });

  it("reaches a linked message near the foot while the rows below it grow", async () => {
    const { geometry, harness, props } = await halfWayToALinkedMessage("foot");
    const { container } = harness;
    await rerender(harness, props({ scrollToMessageId: "foot-39" }));
    const target = requireMessageRow(container, "foot-39");
    expect(isFullyVisible(container, target)).toBe(true);
    expect(target.classList.contains("is-jump-target")).toBe(true);
    await unmount(harness);
    geometry.mockRestore();
  });

  it("reveals the beginning of a located message taller than its viewport", async () => {
    declaredMessageHeights.set("tall-target-40", VIEWPORT_HEIGHT + 200);
    const onMessageLocated = vi.fn();
    const harness = await mount(surfaceProps({
      events: messages("tall-target", 100, 1),
      onMessageLocated,
      scrollToMessageId: "tall-target-40",
    }));
    const target = requireMessageRow(harness.container, "tall-target-40");
    expect(rowTop(harness.container, target)).toBe(0);
    expect(target.classList.contains("is-jump-target")).toBe(true);
    expect(onMessageLocated).toHaveBeenCalledWith("tall-target-40");
    await unmount(harness);
  });

  it("keeps a located row reachable as the viewport shrinks, until the reader scrolls", async () => {
    const geometry = placeRows();
    const harness = await mount(surfaceProps({
      events: messages("resize-target", 100, 1),
      scrollToMessageId: "resize-target-40",
    }));
    measuredViewportHeight = 100;
    await settle(harness.container);
    const target = requireMessageRow(harness.container, "resize-target-40");
    expect(rowTop(harness.container, target)).toBeGreaterThanOrEqual(0);
    expect(rowBottom(harness.container, target)).toBeLessThanOrEqual(measuredViewportHeight);

    await readerScrollsTo(harness.container, viewportOf(harness.container).scrollTop + 100);
    const readerTop = viewportOf(harness.container).scrollTop;
    measuredViewportHeight = 150;
    await settle(harness.container);
    expect(viewportOf(harness.container).scrollTop).toBe(readerTop);
    await unmount(harness);
    geometry.mockRestore();
  });

  it("LCR-S6 locates rows outside the window from the conversation, not the page", async () => {
    const onLoadOlder = vi.fn().mockResolvedValue(undefined);
    const onMessageLocated = vi.fn();
    const conversation = [
      ...messages("s6-a", 5, 1),
      pendingApprovalEvent("s6-ask", 100),
      ...messages("s6-b", 1_000, 1_000),
    ];
    const props = (overrides: Partial<SurfaceProps>) =>
      surfaceProps({
        events: conversation,
        hasOlder: true,
        onLoadOlder,
        onMessageLocated,
        resetKey: "s6",
        ...overrides,
      });
    const harness = await mount(props({}));
    const { container } = harness;
    expect(messageRow(container, "s6-b-100")).toBeNull();

    await rerender(harness, props({ scrollToMessageId: "s6-b-100" }));
    const located = requireMessageRow(container, "s6-b-100");
    expect(isFullyVisible(container, located)).toBe(true);
    expect(located.classList.contains("is-jump-target")).toBe(true);
    expect(onMessageLocated).toHaveBeenCalledWith("s6-b-100");
    expect(onLoadOlder).not.toHaveBeenCalled();
    await rerender(harness, props({ scrollToMessageId: null }));

    // The next pending ask, far outside the window.
    await readerScrollsTo(container, viewportOf(container).scrollHeight);
    expect(messageRow(container, "s6-ask")).toBeNull();
    const nextPending = container.querySelector<HTMLButtonElement>(".agent-next-pending-button");
    if (nextPending === null) {
      throw new Error("The flow offers no jump to the pending ask");
    }
    await act(async () => {
      nextPending.click();
    });
    await settle(container);
    const ask = requireMessageRow(container, "s6-ask");
    expect(rowTop(container, ask)).toBeGreaterThanOrEqual(0);
    expect(rowTop(container, ask)).toBeLessThan(VIEWPORT_HEIGHT);

    // Not loaded yet: older pages load first; it is found once one holds it.
    await rerender(harness, props({ scrollToMessageId: "s6-older" }));
    expect(onLoadOlder).toHaveBeenCalled();
    const withOlder = [messageEvent("s6-older", 0), ...conversation];
    await rerender(
      harness,
      props({ events: withOlder, hasOlder: false, scrollToMessageId: "s6-older" }),
    );
    expect(isFullyVisible(container, requireMessageRow(container, "s6-older"))).toBe(true);
    expect(onMessageLocated).toHaveBeenCalledWith("s6-older");
    await rerender(harness, props({ events: withOlder, hasOlder: false, scrollToMessageId: null }));

    await unmount(harness);
  });

  it("LCR-S7 keeps a row in use mounted while it is out of view", async () => {
    const conversation = [
      ...messages("s7-a", 3, 1),
      pendingApprovalEvent("s7-ask", 100),
      ...messages("s7-b", 300, 1_000),
    ];
    const harness = await mount(surfaceProps({ events: conversation, resetKey: "s7" }));
    const { container } = harness;

    await readerScrollsTo(container, 0);
    // The reader opens the note the decision will carry.
    const note = [...requireMessageRow(container, "s7-ask").querySelectorAll<HTMLButtonElement>(".approval-actions > button[aria-expanded]")].at(-1);
    await act(async () => {
      note?.click();
    });
    const comment = requireMessageRow(container, "s7-ask").querySelector<HTMLTextAreaElement>("textarea");
    if (comment === null) {
      throw new Error("The decision card offers no comment field");
    }
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      setter?.call(comment, "Only the reports folder");
      comment.dispatchEvent(new Event("input", { bubbles: true }));
    });

    await readerScrollsTo(container, viewportOf(container).scrollHeight);
    expect(comment.isConnected).toBe(true);
    expect(messageRow(container, "s7-a-0")).toBeNull();
    await readerScrollsTo(container, 0);
    expect(comment.isConnected).toBe(true);
    expect(comment.value).toBe("Only the reports folder");

    // A focused control inside a row that leaves the window.
    const focusedRow = requireMessageRow(container, "s7-a-1");
    const control = focusedRow.querySelector<HTMLButtonElement>("button");
    if (control === null) {
      throw new Error("The message row offers no control to focus");
    }
    await act(async () => {
      control.focus();
    });
    expect(document.activeElement).toBe(control);
    await readerScrollsTo(container, viewportOf(container).scrollHeight);
    expect(messageRow(container, "s7-a-0")).toBeNull();
    expect(control.isConnected).toBe(true);
    expect(document.activeElement).toBe(control);

    await unmount(harness);
  });

  describe("LCR-S8 a reader leaves a conversation and returns", () => {
    const taskA = [...messages("s8-a", 80, 1), ...messages("s8-a-late", 20, 100_000)];
    const taskB = messages("s8-b", 50, 1);
    // The page remembers where a conversation was left, so each case has its own.
    let reader = 0;
    beforeEach(() => {
      reader += 1;
    });
    const propsA = (overrides: Partial<SurfaceProps> = {}) =>
      surfaceProps({
        conversationOwner: `connection-1:job-1:task-a-${reader}`,
        events: taskA,
        resetKey: `job-1:task-a-${reader}`,
        ...overrides,
      });
    const propsB = () =>
      surfaceProps({
        conversationOwner: `connection-1:job-1:task-b-${reader}`,
        events: taskB,
        resetKey: `job-1:task-b-${reader}`,
      });

    it("holds the row they were reading and the group they had opened", async () => {
      const activity: Partial<SurfaceProps> = {
        density: "full_activity",
        extraFlowRows: Array.from({ length: 6 }, (_, index) => codeRunRow(`s8-a-cr-${index}`, 1_000 + index)),
      };
      const harness = await mount(propsA(activity));
      const { container } = harness;
      // Read back from the foot to the CodeRun group above the later Messages
      // and open it. The older Messages above stay outside the window and are
      // never measured, so the return below must hold the row while they are.
      const header = await readerScrollsUpUntil(container, ".step-group-head");
      await act(async () => {
        header.click();
      });
      await settle(container);
      const anchor = firstVisibleMessage(container);
      const anchorId = anchor.dataset.chatMessageId ?? "";
      const anchorTop = rowTop(container, anchor);

      await rerender(harness, propsB());
      expect(isFullyVisible(container, requireMessageRow(container, "s8-b-49"))).toBe(true);
      await rerender(harness, propsA(activity));
      expect(rowTop(container, requireMessageRow(container, anchorId))).toBe(anchorTop);
      expect(container.querySelectorAll('[data-flow-row-kind="code_run"]').length).toBeGreaterThan(0);
      expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();
      await unmount(harness);
    });

    it("opens at the foot at first, and again when they left it there", async () => {
      const harness = await mount(propsA());
      const { container } = harness;
      expect(isFullyVisible(container, requireMessageRow(container, "s8-a-late-19"))).toBe(true);

      await readerScrollsTo(container, 40 * MESSAGE_HEIGHT);
      const jump = container.querySelector<HTMLButtonElement>(".agent-scroll-bottom-button");
      expect(jump).not.toBeNull();
      await act(async () => {
        jump?.click();
      });
      await settle(container);
      await rerender(harness, propsB());
      await rerender(harness, propsA());
      expect(isFullyVisible(container, requireMessageRow(container, "s8-a-late-19"))).toBe(true);
      expect(container.querySelector(".agent-scroll-bottom-button")).toBeNull();
      await unmount(harness);
    });

    it("shows a located Message rather than the position they left", async () => {
      const harness = await mount(propsA());
      const { container } = harness;
      await readerScrollsTo(container, 40 * MESSAGE_HEIGHT);
      await rerender(harness, propsB());
      await rerender(harness, propsA({ scrollToMessageId: "s8-a-20" }));
      expect(isFullyVisible(container, requireMessageRow(container, "s8-a-20"))).toBe(true);
      await unmount(harness);
    });
  });
});
