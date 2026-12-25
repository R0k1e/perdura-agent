// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { Activity, act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { ChannelChatSurface } from "./ChannelChatSurface";
import type { ChannelSendSnapshot } from "./channelComposerModel";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import type {
  ChannelFlowCodeRunDetailRow,
  ChannelFlowEventFiringDetailRow,
  ChannelFlowSpawnRow,
} from "./flowRow";
import type { ReplyQuoteView } from "./ReplyQuote";

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path },
  }),
}));

// jsdom implements neither observer this surface depends on. Both stubs record
// which elements each live instance watches and deliver nothing on their own,
// so a test states exactly the notification a browser would have delivered.
// The attachment menu's AnchoredPopover also constructs a ResizeObserver to
// keep itself placed; it observes a different element and is never delivered to
// by these helpers.
class TestResizeObserver implements ResizeObserver {
  static readonly live = new Set<TestResizeObserver>();
  private readonly observed = new Set<Element>();
  private readonly callback: ResizeObserverCallback;

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
    TestResizeObserver.live.add(this);
  }

  observe(target: Element) {
    this.observed.add(target);
  }

  unobserve(target: Element) {
    this.observed.delete(target);
  }

  disconnect() {
    this.observed.clear();
    TestResizeObserver.live.delete(this);
  }

  deliverIfObserving(target: Element) {
    if (this.observed.has(target)) {
      this.callback([], this);
    }
  }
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
    // Only `isIntersecting` and `target` are read by the surface's own loader,
    // and jsdom computes no geometry to fill the rest of the entry with.
    const entry = { isIntersecting: true, target } as unknown as IntersectionObserverEntry;
    this.callback([entry], this as unknown as IntersectionObserver);
  }
}

/**
 * What the browser reports once the box holding the flow has changed height —
 * a merged `extraFlowRows` row arriving, a `events` row arriving, a local send
 * row opening, an image finishing its load. Stating the new `scrollHeight` on
 * the viewport before calling this is what makes the growth measurable, the
 * same way a real layout would have.
 */
function deliverFlowResize(container: HTMLElement): void {
  const content = container.querySelector<HTMLElement>(".agent-thread-content");
  if (content === null) {
    throw new Error("The chat surface rendered no .agent-thread-content to observe");
  }
  for (const observer of [...TestResizeObserver.live]) {
    observer.deliverIfObserving(content);
  }
}

/**
 * A viewport whose geometry jsdom would otherwise report as zero throughout.
 * `scrollTop` stays writable so the surface's own scrolling is observable, and
 * so a test can put the reader where the scenario needs them.
 */
function stateViewportGeometry(
  viewport: HTMLElement,
  geometry: { clientHeight: number; scrollHeight: number; scrollTop: number },
): void {
  Object.defineProperties(viewport, {
    clientHeight: { configurable: true, value: geometry.clientHeight },
    scrollHeight: { configurable: true, value: geometry.scrollHeight, writable: true },
    scrollTop: { configurable: true, value: geometry.scrollTop, writable: true },
  });
}

function stateFlowGrewTo(viewport: HTMLElement, scrollHeight: number): void {
  Object.defineProperty(viewport, "scrollHeight", {
    configurable: true,
    value: scrollHeight,
    writable: true,
  });
}

function requireViewport(container: HTMLElement): HTMLElement {
  const viewport = container.querySelector<HTMLElement>(".agent-thread-viewport");
  if (viewport === null) {
    throw new Error("The chat surface rendered no .agent-thread-viewport");
  }
  return viewport;
}

function spawnFlowRow(id: string, sentAt: number): ChannelFlowSpawnRow {
  return {
    kind: "spawn",
    id,
    sentAt,
    sentAtLabel: "09:12",
    spawnedContextId: `task-${id}`,
    spawnedContextLabel: "Collect the changed files",
    originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "step-1" },
  };
}

type SurfaceProps = Parameters<typeof ChannelChatSurface>[0];

/**
 * The smallest host a conversation needs: it owns the pending reply parent,
 * because a reply history panel a host places outside the surface has to bind
 * into the same one.
 */
function ControlledChatSurface(
  props: Omit<SurfaceProps, "onSelectReplyAnchor" | "replyAnchor">,
) {
  const [replyAnchor, setReplyAnchor] = useState<ReplyQuoteView | null>(null);
  return (
    <ChannelChatSurface interactionContext={interactionContext}
      {...props}
      onSelectReplyAnchor={setReplyAnchor}
      replyAnchor={replyAnchor}
    />
  );
}

function buildComposer(overrides?: Partial<Parameters<typeof ChannelChatSurface>[0]["composer"]>) {
  return {
    canAttach: true,
    disabled: false,
    draftScope: "conversation-1",
    error: null,
    onSend: vi.fn().mockResolvedValue(undefined),
    placeholder: "Type a message",
    sending: false,
    target: { connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" },
    ...overrides,
  };
}

// A controlled input needs the native value setter before the input event for
// React to observe the change — matching the pattern already established in
// WorkbenchJobOverview.test.tsx and TextField.test.tsx.
function setNativeValue(element: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const prototype = element instanceof HTMLTextAreaElement
    ? HTMLTextAreaElement.prototype
    : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
  setter?.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

// What a reader typing into the composer does: the draft is the surface's own
// state, so a scenario that starts from a written message writes it.
async function typeDraft(container: HTMLElement, text: string): Promise<void> {
  const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
  if (textarea === null) {
    throw new Error("The chat surface rendered no composer textarea to type into");
  }
  await act(async () => {
    setNativeValue(textarea, text);
  });
}

// `KeyboardEventInit` in jsdom does not reliably honor `isComposing`/`keyCode`
// passed to the constructor, so both are assigned afterward the same way the
// drag tests above assign `dataTransfer` onto a plain `Event`.
function keydownEvent(
  key: string,
  overrides: { isComposing?: boolean; keyCode?: number } = {},
): KeyboardEvent {
  const event = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key });
  if (overrides.isComposing !== undefined) {
    Object.defineProperty(event, "isComposing", { configurable: true, value: overrides.isComposing });
  }
  if (overrides.keyCode !== undefined) {
    Object.defineProperty(event, "keyCode", { configurable: true, value: overrides.keyCode });
  }
  return event;
}

function messageEvent(messageId: string): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "Unread message",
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
    sentAt: 1,
    sentAtLabel: "Now",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    tagLabel: null,
    workItemIds: [],
  };
}

function pendingApprovalEvent(): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    channel: "channel:group:planning",
    id: "request-1",
    interactionRequest: {goal_epoch:0,
      intent: "approval",
      title: "Workspace write",
      permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"A long justification that must remain visible beside the controls."}],
      allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
      allow_comment: true,
      comment_placeholder: "Add context or an alternative path",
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
    interactionResponse: null,
    kind: "agent",
    messageKind: "request",
    messageId: "request-msg-1",
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "P",
    senderKey: "agent://planner",
    senderName: "Planner",
    sentAt: 1,
    sentAtLabel: "Jun 30, 18:00",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    tagLabel: "request",
    workItemIds: [],
  };
}

describe("ChannelChatSurface", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    TestResizeObserver.live.clear();
    TestIntersectionObserver.live.clear();
    globalThis.ResizeObserver = TestResizeObserver;
    globalThis.IntersectionObserver =
      TestIntersectionObserver as unknown as typeof IntersectionObserver;
    HTMLElement.prototype.scrollIntoView = vi.fn();
    const dialogLayer = document.createElement("div");
    dialogLayer.id = "dialog-layer-root";
    document.body.appendChild(dialogLayer);
    vi.stubGlobal(
      "URL",
      Object.assign(globalThis.URL, {
        createObjectURL: vi.fn((file: File) => `blob:${file.name}`),
        revokeObjectURL: vi.fn(),
      }),
    );
  });

  afterEach(() => {
    document.body.innerHTML = "";
    window.localStorage.clear();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("retains its draft when Activity restores the same conversation and keeps each scope's own draft", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const renderSurface = (mode: "visible" | "hidden", draftScope: string) => (
      <Activity mode={mode}>
        <ControlledChatSurface
          composer={buildComposer({ draftScope })}
          emptyState={<p>Empty conversation.</p>}
          events={[]}
          heading={null}
          historyExhausted={true}
          loading={false}
          processingState="idle"
          resetKey={draftScope}
        />
      </Activity>
    );

    await act(async () => root.render(renderSurface("visible", "conversation-1")));
    await typeDraft(container, "Unsent personal message");
    await act(async () => root.render(renderSurface("hidden", "conversation-1")));
    await act(async () => root.render(renderSurface("visible", "conversation-1")));
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("Unsent personal message");

    await act(async () => root.render(renderSurface("visible", "conversation-2")));
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("");
    await typeDraft(container, "Another conversation draft");
    await act(async () => root.render(renderSurface("hidden", "conversation-2")));
    await act(async () => root.render(renderSurface("visible", "conversation-3")));
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("");
    await act(async () => root.render(renderSurface("visible", "conversation-2")));
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("Another conversation draft");

    // A remounted composer reads its conversation's draft back from this browser.
    await act(async () => root.unmount());
    const remounted = createRoot(container);
    await act(async () => remounted.render(renderSurface("visible", "conversation-1")));
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("Unsent personal message");
    await act(async () => remounted.unmount());
  });

  it("names the actual composer recipient and lets starters seed an editable draft without sending", async () => {
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    const onSend = vi.fn();
    await act(async () => root.render(<ControlledChatSurface composer={buildComposer({ onSend })} composerRecipient="Research workspace" takeStarterPrompt={() => "Compare the sources"} emptyState={null} events={[]} heading={null} historyExhausted loading={false} resetKey="starter-recipient" />));
    expect(container.querySelector(".channel-composer-recipient")?.textContent).toContain("Research workspace");
    expect(container.querySelector(".channel-composer-recipient")?.classList.contains("sr-only")).toBe(true);
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("Compare the sources");
    expect(document.activeElement).toBe(container.querySelector(".task-chat-textarea"));
    expect(onSend).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("names the Chinese composer by whom the message goes to", async () => {
    const previous = getLocale();
    setLocale(Locale.ZH_CN);
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(<ControlledChatSurface composer={buildComposer({ onSend: vi.fn() })} composerRecipient="Perdura" emptyState={null} events={[]} heading={null} historyExhausted loading={false} resetKey="zh-recipient" />));
      const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
      const labels = (textarea?.getAttribute("aria-labelledby") ?? "").split(" ").filter(Boolean).map(id => document.getElementById(id)?.textContent);
      expect(textarea?.hasAttribute("aria-label")).toBe(false);
      expect(labels).toEqual(["发送消息给 Perdura"]);
    } finally { await act(async () => root.unmount()); container.remove(); setLocale(previous); }
  });

  it("retains attachment previews and reply anchors across Activity and releases previews on removal", async () => {
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    const composer = buildComposer();
    const view = (mode: "visible" | "hidden") => <Activity mode={mode}><ControlledChatSurface composer={composer} emptyState="Empty" events={[messageEvent("anchor")]} heading={null} historyExhausted loading={false} resetKey="retained" /></Activity>;
    await act(async () => root.render(view("visible")));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]');
    Object.defineProperty(input, "files", { configurable: true, value: [new File(["image"], "retained.png", { type: "image/png" })] });
    await act(async () => input?.dispatchEvent(new Event("change", { bubbles: true })));
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="Reply"]')?.click());
    expect(container.querySelector(".agent-message-composer .chat-reply-quote")).not.toBeNull();
    await act(async () => root.render(view("hidden")));
    await act(async () => root.render(view("visible")));
    expect(container.querySelector(".chat-composer-attachment")?.textContent).toContain("retained.png");
    expect(container.querySelector(".agent-message-composer .chat-reply-quote")).not.toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(0);
    await act(async () => container.querySelector<HTMLButtonElement>(".chat-composer-attachment-remove")?.click());
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:retained.png");
    await act(async () => root.unmount());
  });

  it("owns the empty-thread loading indicator without a caller fallback", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.querySelector('[role="status"].loading-indicator')).not.toBeNull();
    expect(container.querySelector(".loading-indicator--block")).not.toBeNull();
    expect(container.textContent).not.toContain("Empty thread.");

    await act(async () => {
      root.unmount();
    });
  });

  it("reports a message as seen only once it has stayed in view for the dwell", async () => {
    vi.useFakeTimers();
    const observed: { callback: IntersectionObserverCallback; targets: Set<Element> }[] = [];
    vi.stubGlobal("IntersectionObserver", class {
      readonly targets = new Set<Element>();
      constructor(callback: IntersectionObserverCallback) { observed.push({ callback, targets: this.targets }); }
      observe(target: Element) { this.targets.add(target); }
      unobserve(target: Element) { this.targets.delete(target); }
      disconnect() { this.targets.clear(); }
    });
    const onMessageSeen = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <ControlledChatSurface composer={buildComposer()} emptyState={<p>Empty thread.</p>} events={[messageEvent("message-1")]}
            heading={<strong>Default channel</strong>} historyExhausted={false} loading={false} onMessageSeen={onMessageSeen} processingState="idle" resetKey="job-1:task-1" />,
        );
      });
      const observer = observed.at(-1);
      const row = [...(observer?.targets ?? [])].find((target) => target.getAttribute("data-chat-message-id") === "message-1");
      expect(row).toBeDefined();
      const report = (isIntersecting: boolean) => observer?.callback([{ target: row!, isIntersecting, intersectionRatio: isIntersecting ? 1 : 0, intersectionRect: row!.getBoundingClientRect(), rootBounds: null } as unknown as IntersectionObserverEntry], {} as IntersectionObserver);

      await act(async () => { report(true); vi.advanceTimersByTime(600); report(false); vi.advanceTimersByTime(1000); });
      expect(onMessageSeen).not.toHaveBeenCalled();

      await act(async () => { report(true); vi.advanceTimersByTime(1000); });
      expect(onMessageSeen.mock.calls).toEqual([["message-1"]]);
    } finally {
      await act(async () => { root.unmount(); });
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it("omits the composer for an archived read-only channel", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Retained history is empty.</p>}
          events={[]}
          heading={<strong>Archived channel</strong>}
          historyExhausted={false}
          hideComposer
          loading={false}
          processingState="idle"
          resetKey="archived-job:task-1"
        />,
      );
    });

    expect(container.querySelector(".agent-message-composer")).toBeNull();
    expect(container.querySelector(".task-chat-textarea")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("queues attachments, opens preview, closes preview, and removes pending files", async () => {
    const composer = buildComposer();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const addButton = container.querySelector<HTMLButtonElement>(".task-chat-tool");
    expect(addButton).not.toBeNull();
    await act(async () => {
      addButton?.click();
    });

    const input = container.querySelector<HTMLInputElement>('input[type="file"]');
    expect(input).not.toBeNull();
    const imageFile = new File(["binary"], "pasted.png", { type: "image/png" });
    Object.defineProperty(input, "files", {
      configurable: true,
      value: [imageFile],
    });
    await act(async () => {
      input?.dispatchEvent(new Event("change", { bubbles: true }));
    });

    expect(composer.onSend).not.toHaveBeenCalled();
    expect(container.textContent).toContain("pasted.png");
    expect(container.querySelector('[role="dialog"]')).toBeNull();

    const previewButton = container.querySelector<HTMLButtonElement>(
      ".chat-composer-attachment-preview.is-previewable",
    );
    expect(previewButton).not.toBeNull();
    await act(async () => {
      previewButton?.click();
    });

    const dialogRoot = document.getElementById("dialog-layer-root");
    expect(dialogRoot?.querySelector('[role="dialog"]')).not.toBeNull();
    expect(container.querySelector('[role="dialog"]')).toBeNull();
    const closePreviewButton = dialogRoot?.querySelector<HTMLButtonElement>(".dialog-head .btn");
    expect(closePreviewButton).not.toBeNull();
    await act(async () => {
      closePreviewButton?.click();
    });

    expect(dialogRoot?.querySelector('[role="dialog"]')).toBeNull();
    expect(container.textContent).toContain("pasted.png");

    const removeButton = container.querySelector<HTMLButtonElement>(
      ".chat-composer-attachment-remove",
    );
    expect(removeButton).not.toBeNull();
    await act(async () => {
      removeButton?.click();
    });

    expect(container.textContent).not.toContain("pasted.png");
    expect(container.querySelector(".chat-composer-attachment")).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:pasted.png");

    await act(async () => {
      root.unmount();
    });
  });

  it("opens the attachment menu as a dismissible popover and closes it on an outside press", async () => {
    const composer = buildComposer();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const addButton = container.querySelector<HTMLButtonElement>(".task-chat-tool");
    expect(addButton).not.toBeNull();
    await act(async () => {
      addButton?.click();
    });

    // The menu is portaled out of the composer, alongside the anchor button.
    const menu = document.querySelector<HTMLElement>('[role="menu"].task-chat-composer-menu-popover');
    expect(menu).not.toBeNull();
    expect(container.contains(menu)).toBe(false);

    await act(async () => {
      document.body.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true }));
    });

    expect(document.querySelector('[role="menu"].task-chat-composer-menu-popover')).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("queues pasted images, preserves text paste, and sends attachments only on submit", async () => {
    vi.useFakeTimers();
    const onSend = vi.fn().mockResolvedValue(undefined);
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "hello");

    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    expect(textarea).not.toBeNull();

    const pastedFile = new File(["image"], "clipboard.png", { type: "image/png" });
    const filePasteEvent = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(filePasteEvent, "clipboardData", {
      value: {
        items: [
          {
            getAsFile: () => pastedFile,
            kind: "file",
          },
        ],
      },
    });
    await act(async () => {
      textarea?.dispatchEvent(filePasteEvent);
    });

    expect(filePasteEvent.defaultPrevented).toBe(true);
    expect(container.textContent).toContain("clipboard.png");
    expect(onSend).not.toHaveBeenCalled();

    const textPasteEvent = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(textPasteEvent, "clipboardData", {
      value: {
        items: [],
      },
    });
    await act(async () => {
      textarea?.dispatchEvent(textPasteEvent);
    });
    expect(textPasteEvent.defaultPrevented).toBe(false);

    const sendButton = container.querySelector<HTMLButtonElement>(".task-chat-send");
    expect(sendButton).not.toBeNull();
    await act(async () => {
      sendButton?.click();
    });

    expect(onSend).toHaveBeenCalledTimes(1);
    const sentSnapshot = onSend.mock.calls[0]?.[0] as ChannelSendSnapshot;
    expect(sentSnapshot.message).toBe("hello");
    expect(sentSnapshot.target).toEqual({ connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" });
    expect(Array.isArray(sentSnapshot.attachments)).toBe(true);
    expect(sentSnapshot.attachments).toHaveLength(1);
    expect(sentSnapshot.attachments[0]?.name).toBe("clipboard.png");
    expect(textarea?.value).toBe("");
    expect(container.textContent).not.toContain("clipboard.png");

    await act(async () => {
      root.unmount();
    });
  });

  it("shows drag-drop highlight and queues dropped files without uploading immediately", async () => {
    const composer = buildComposer();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const composerNode = container.querySelector<HTMLDivElement>(".agent-message-composer");
    expect(composerNode).not.toBeNull();
    const droppedFile = new File(["binary"], "dragged.png", { type: "image/png" });
    const dragEnterEvent = new Event("dragenter", { bubbles: true, cancelable: true });
    Object.defineProperty(dragEnterEvent, "dataTransfer", {
      value: { types: ["Files"] },
    });
    await act(async () => {
      composerNode?.dispatchEvent(dragEnterEvent);
    });

    expect(composerNode?.classList.contains("is-drop-active")).toBe(true);
    expect(container.textContent).toContain("Drop files to attach");

    const dropEvent = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(dropEvent, "dataTransfer", {
      value: {
        files: [droppedFile],
        types: ["Files"],
      },
    });
    await act(async () => {
      composerNode?.dispatchEvent(dropEvent);
    });

    expect(container.textContent).toContain("dragged.png");
    expect(composer.onSend).not.toHaveBeenCalled();
    expect(composerNode?.classList.contains("is-drop-active")).toBe(false);

    await act(async () => {
      root.unmount();
    });
  });

  it("sends at once and leaves no local row or withdraw control", async () => {
    const onSend = vi.fn().mockResolvedValue(undefined);
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "Ship it");

    await act(async () => {
      container.querySelector<HTMLButtonElement>(".task-chat-send")?.click();
    });
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend.mock.calls[0]?.[0]).toMatchObject({ message: "Ship it" });
    // Nothing stands between the press and the request: the composer is
    // empty and the flow holds no local copy to withdraw.
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("");
    expect(container.querySelectorAll(".agent-thread-viewport .chat-bubble")).toHaveLength(0);

    // Once the caller's own `events` carries the committed Message, it
    // renders through the ordinary flow — exactly one row for it, never
    // beside a lingering local one.
    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("committed-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    expect(
      container.querySelectorAll('[data-chat-message-id="committed-1"]'),
    ).toHaveLength(1);

    await act(async () => {
      root.unmount();
    });
  });

  it("refuses a second send while one is still dispatching", async () => {
    const onSend = vi.fn().mockReturnValue(new Promise<void>(() => undefined));
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "First message");

    const sendButton = container.querySelector<HTMLButtonElement>(".task-chat-send");
    await act(async () => {
      sendButton?.click();
    });
    expect(onSend).toHaveBeenCalledTimes(1);

    // The composer accepts typing again, but the send button stays refused
    // until the first request answers.
    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    expect(textarea?.disabled).toBe(false);
    await act(async () => {
      setNativeValue(textarea!, "Second message, typed while the first is pending");
    });
    expect(sendButton?.disabled).toBe(true);
    await act(async () => {
      sendButton?.click();
    });

    expect(onSend).toHaveBeenCalledTimes(1);

    await act(async () => {
      root.unmount();
    });
  });

  it("keeps an uncertain send recoverable as a status without overwriting the composer", async () => {
    vi.useFakeTimers();
    const onSend = vi.fn().mockRejectedValue(new Error("network unavailable"));
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "Please retry the deploy");

    const sendButton = container.querySelector<HTMLButtonElement>(".task-chat-send");
    await act(async () => {
      sendButton?.click();
    });

    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    // The reader keeps writing while the failing request is in flight.
    await act(async () => {
      setNativeValue(textarea!, "An unrelated later draft");
    });

    expect(onSend).toHaveBeenCalledTimes(1);
    // An uncertain send retains its snapshot without a second message bubble.
    expect(textarea?.value).toBe("An unrelated later draft");
    const status = container.querySelector(".chat-send-status");
    expect(status).not.toBeNull();
    expect(status?.querySelector(".chat-message-copy")).toBeNull();
    // The one recovery is a retry with the frozen intent; there is no reopen.
    const retry = status!.querySelectorAll<HTMLButtonElement>("button");
    expect(retry).toHaveLength(1);
    await act(async () => retry[0]?.click());
    expect(onSend).toHaveBeenCalledTimes(2);
    expect(onSend.mock.calls[1]?.[0]).toBe(onSend.mock.calls[0]?.[0]);
    expect(textarea?.value).toBe("An unrelated later draft");

    await act(async () => {
      root.unmount();
    });
  });

  it.each(["confirmed", "uncertain"])("does not publish an old owner's deferred %s send status into its replacement", async (outcome) => {
    vi.useFakeTimers();
    let complete: ((receipt: { message_id: string }) => void) | undefined;
    let fail: ((error: Error) => void) | undefined;
    const onSend = vi.fn(() => new Promise<{ message_id: string }>((resolve, reject) => { complete = resolve; fail = reject; }));
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    const view = (owner: string) => <ControlledChatSurface composer={buildComposer({ onSend, draftScope: owner })} emptyState="Empty" events={[]} heading={null} historyExhausted loading={false} resetKey={owner} />;
    try {
      await act(async () => root.render(view("first-owner")));
      await typeDraft(container, "First owner send");
      await act(async () => container.querySelector<HTMLButtonElement>(".task-chat-send")?.click());
      expect(onSend).toHaveBeenCalledTimes(1);
      await act(async () => root.render(view("second-owner")));
      await typeDraft(container, "Second owner draft");
      await act(async () => { if (outcome === "confirmed") complete?.({ message_id: "first-owner-message" }); else fail?.(new Error("First owner outcome unknown")); });
      expect(container.querySelector(".chat-send-status")).toBeNull();
      expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.value).toBe("Second owner draft");
    } finally { await act(async () => root.unmount()); }
  });

  it("leaves an Enter that confirms an IME composition unsent", async () => {
    vi.useFakeTimers();
    const onSend = vi.fn().mockResolvedValue(undefined);
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "codex");

    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    expect(textarea).not.toBeNull();

    // Confirming a pinyin candidate: the browser reports the Enter keydown as
    // composing, so it must stay with the IME rather than submit the draft.
    await act(async () => {
      textarea?.dispatchEvent(keydownEvent("Enter", { isComposing: true }));
    });
    expect(onSend).not.toHaveBeenCalled();

    // Safari fires compositionend before this same keydown, so isComposing has
    // already gone false; keyCode 229 is the only remaining composition signal.
    await act(async () => {
      textarea?.dispatchEvent(keydownEvent("Enter", { keyCode: 229 }));
    });
    expect(onSend).not.toHaveBeenCalled();

    // An ordinary Enter, once composition has actually ended, still sends.
    await act(async () => {
      textarea?.dispatchEvent(keydownEvent("Enter"));
    });
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend).toHaveBeenCalledWith(
      expect.objectContaining({ message: "codex" }),
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("binds the selected Reply parent into the send and opens no reply panel", async () => {
    const onOpenReplyThread = vi.fn();
    const onSend = vi.fn().mockResolvedValue(undefined);
    const composer = buildComposer({
      onSend,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("parent-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onOpenReplyThread={onOpenReplyThread}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "Answer the parent");

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[aria-label="Reply"]')?.click();
    });
    expect(container.querySelector(".agent-message-composer")?.textContent).toContain(
      "Replying to Agent",
    );
    expect(onOpenReplyThread).not.toHaveBeenCalled();
    expect(container.querySelector(".reply-thread-panel")).toBeNull();

    await act(async () => {
      container.querySelector<HTMLButtonElement>(".task-chat-send")?.click();
    });

    expect(onSend).toHaveBeenCalledWith({
      attachments: [],
      message: "Answer the parent",
      replyAnchor: {
        messageId: "parent-1",
        preview: "Unread message",
        senderDisplayName: "Agent",
      },
      target: { connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" },
    });

    await act(async () => root.unmount());
  });

  it("lets the send consume the reply anchor", async () => {
    const composer = buildComposer();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("parent-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "Answer the parent");

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[aria-label="Reply"]')?.click();
    });
    expect(container.querySelector(".agent-message-composer")?.textContent).toContain(
      "Replying to Agent",
    );

    // The send froze the parent into its snapshot, so the composer stops
    // claiming a pending reply the moment the send is on its way.
    await act(async () => {
      container.querySelector<HTMLButtonElement>(".task-chat-send")?.click();
    });
    expect(container.querySelector(".agent-message-composer")?.textContent).not.toContain(
      "Replying to",
    );

    await act(async () => root.unmount());
  });

  it("opens reply history without binding a reply anchor", async () => {
    const onOpenReplyThread = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[{ ...messageEvent("root-1"), replySummaryCount: 3 }]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onOpenReplyThread={onOpenReplyThread}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[aria-label="3 replies"]')?.click();
    });

    expect(onOpenReplyThread).toHaveBeenCalledTimes(1);
    expect(onOpenReplyThread).toHaveBeenCalledWith("root-1");
    expect(container.querySelector(".chat-reply-quote--composer")).toBeNull();
    expect(container.textContent).not.toContain("Replying to");

    await act(async () => root.unmount());
  });

  it("keeps independent conversation and reply composers while the sibling panel is open", async () => {
    const onClose = vi.fn();
    const onOpenReplyThread = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("conversation-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onOpenReplyThread={onOpenReplyThread}
          processingState="idle"
          resetKey="job-1:task-1"
          thread={{
            anchorMessageId: "reply-2",
            events: [messageEvent("root-1"), messageEvent("reply-2")],
            loading: false,
            error: null,
            onClose,
            onRetry: vi.fn(),
          }}
        />,
      );
    });

    const panel = container.querySelector(".reply-thread-panel");
    const composerNode = container.querySelector(".agent-message-composer");
    expect(panel).not.toBeNull();
    expect(composerNode).not.toBeNull();
    expect(panel?.contains(composerNode)).toBe(false);
    expect(panel?.querySelector(".reply-thread-composer")).not.toBeNull();
    expect(container.querySelectorAll(".task-chat-textarea")).toHaveLength(2);
    expect(
      container.querySelector<HTMLTextAreaElement>(
        ".agent-message-composer .task-chat-textarea",
      )?.disabled,
    ).toBe(false);
    expect(
      panel?.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.disabled,
    ).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
    expect(onOpenReplyThread).not.toHaveBeenCalled();

    await act(async () => root.unmount());
  });

  it("targets pending requests through the shared bubble contract", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[pendingApprovalEvent()]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          interactionContext={interactionContext}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.querySelector('[data-chat-bubble-pending="true"]')).not.toBeNull();
    expect(container.querySelector(".agent-message-bubble")).toBeNull();
    expect(container.querySelector(".agent-next-pending-button")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  function outsideWriteEvent(messageId: string, path: string, inferenceId = "run-1"): ChannelChatEventViewModel {
    const event = pendingApprovalEvent();
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const folder = path.slice(0, path.lastIndexOf("/"));
    return {
      ...event,
      id: messageId,
      messageId,
      interactionOwner: { context_id: event.interactionOwner?.context_id ?? "job-1", inference_id: inferenceId },
      interactionRequest: {
        ...request,
        always_allow: [{ kind: "write-outside", target: path, extent: "exact" }],
        scope_options: [{ kind: "write-outside", target: folder, extent: "containing" }],
        permissions: [{
          boundaries: ["write-outside"],
          reason: "writing outside the writable roots",
          requirements: [{
            level: "read_write",
            object: { kind: "filesystem", instance_id: "instance", namespace: "host", owner_context_id: null, path, extent: "exact" },
          }],
        }],
      },
    };
  }

  async function renderApprovals(events: ChannelChatEventViewModel[], fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response(JSON.stringify({ status: "answered", context_id: "job-1", message_id: "answer", inference_id: "run-1" }), {
    headers: { "Content-Type": "application/json" },
  }))) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={events}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          interactionContext={{ ...interactionContext, api: { ...interactionContext.api, fetch } }}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    const sent = () => fetch.mock.calls.map(call => JSON.parse(String(call[1]?.body)) as { reply_to_message_id: string; response: Record<string, unknown> });
    return { container, root, sent };
  }

  async function chooseFolder(container: HTMLElement, own = "This request only") {
    const trigger = container.querySelector<HTMLButtonElement>('.approval-choice-row [aria-haspopup="listbox"]');
    if (trigger === null) throw new Error("The scope picker is not shown");
    await act(async () => trigger.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const options = Array.from(document.querySelectorAll<HTMLElement>('[role="option"]'));
    expect(options.map(option => option.textContent)).toEqual([own, "Everything in /outside/folder/"]);
    await act(async () => {
      options[1]?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      options[1]?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
  }

  it.each([
    ["approve", false, null],
    ["for_task", false, null],
    ["for_task", true, "/outside/folder"],
    ["always", true, "/outside/folder"],
  ])("answers %s on one click, with the folder chosen %s", async (decision, useFolder, scope) => {
    const { container, root, sent } = await renderApprovals([outsideWriteEvent("approval-1", "/outside/folder/report.txt")]);
    expect(Array.from(container.querySelectorAll("[data-decision]")).map(button => button.getAttribute("data-decision"))).toEqual(["approve", "for_task", "always", "deny"]);
    if (useFolder) await chooseFolder(container);
    await act(async () => container.querySelector<HTMLButtonElement>(`[data-decision="${decision}"]`)?.click());
    const [only] = sent();
    expect(sent()).toHaveLength(1);
    expect(only?.response).toMatchObject({ intent: "approval", decision });
    expect((only?.response.scope as { target?: string } | undefined)?.target ?? null).toBe(scope);
    await act(async () => root.unmount());
  });

  it("denies with what the person tells the Agent to do instead", async () => {
    const { container, root, sent } = await renderApprovals([outsideWriteEvent("approval-1", "/outside/folder/report.txt")]);
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="deny"]')?.click());
    expect(sent()).toHaveLength(0);
    const box = container.querySelector<HTMLTextAreaElement>("textarea");
    if (box === null) throw new Error("The deny message is not offered");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(box, "Write it into the workspace instead.");
      box.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="deny"]')?.click());
    expect(sent()).toEqual([expect.objectContaining({ response: expect.objectContaining({ decision: "deny", termination: "deny", comment: "Write it into the workspace instead." }) })]);
    await act(async () => root.unmount());
  });

  it("gathers the requests one Run waits on into one checklist and denies the unticked", async () => {
    const { container, root, sent } = await renderApprovals([
      outsideWriteEvent("approval-1", "/outside/folder/a.md"),
      outsideWriteEvent("approval-2", "/outside/folder/b.md"),
      outsideWriteEvent("approval-3", "/outside/folder/c.md"),
    ]);
    const boxes = Array.from(container.querySelectorAll<HTMLInputElement>('.approval-checklist input[type="checkbox"]'));
    expect(boxes).toHaveLength(3);
    expect(container.querySelectorAll("[data-decision='approve']")).toHaveLength(1);
    await act(async () => boxes[1]?.click());
    await chooseFolder(container, "Each ticked request");
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
    const answers = Object.fromEntries(sent().map(item => [item.reply_to_message_id, item.response]));
    expect(answers["approval-1"]).toMatchObject({ decision: "for_task", scope: { target: "/outside/folder", extent: "containing" } });
    expect(answers["approval-2"]).toMatchObject({ decision: "deny" });
    expect(answers["approval-3"]).toMatchObject({ decision: "for_task", scope: { target: "/outside/folder" } });
    await act(async () => root.unmount());
  });

  it("keeps approvals present on first view ticked and leaves approvals joining an open card unticked", async () => {
    const first = outsideWriteEvent("approval-1", "/outside/folder/a.md");
    const second = outsideWriteEvent("approval-2", "/outside/folder/b.md");
    const both = await renderApprovals([first, second]);
    const initialBoxes = Array.from(both.container.querySelectorAll<HTMLInputElement>('.approval-checklist input[type="checkbox"]'));
    expect(initialBoxes.map(box => box.checked)).toEqual([true, true]);
    expect(both.container.querySelector("[data-decision='approve']")?.textContent).toBe("Allow the 2 ticked requests");
    await act(async () => both.root.unmount());

    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const fetch = vi.fn().mockResolvedValue(new Response("{}", { status: 200 }));
    const liveContext = { ...interactionContext, api: { ...interactionContext.api, fetch } };
    const renderEvents = async (events: ChannelChatEventViewModel[]) => {
      await act(async () => {
        root.render(
          <ControlledChatSurface
            composer={buildComposer()}
            emptyState={<p>Empty thread.</p>}
            events={events}
            heading={<strong>Default channel</strong>}
            historyExhausted={false}
            interactionContext={liveContext}
            loading={false}
            processingState="idle"
            resetKey="job-1:task-1"
          />,
        );
      });
    };
    await renderEvents([first]);
    await renderEvents([first, second]);
    const joinedBoxes = Array.from(container.querySelectorAll<HTMLInputElement>('.approval-checklist input[type="checkbox"]'));
    expect(joinedBoxes.map(box => box.checked)).toEqual([true, false]);
    expect(container.querySelector("[data-decision='approve']")?.textContent).toBe("Allow the 1 ticked request");
    await act(async () => joinedBoxes[1]?.click());
    expect(container.querySelector("[data-decision='approve']")?.textContent).toBe("Allow the 2 ticked requests");
    await act(async () => container.querySelector<HTMLButtonElement>("[data-decision='approve']")?.click());
    const answers = Object.fromEntries(
      fetch.mock.calls.map(call => {
        const parsed = JSON.parse(String(call[1]?.body)) as { reply_to_message_id: string; response: Record<string, unknown> };
        return [parsed.reply_to_message_id, parsed.response];
      }),
    );
    expect(answers["approval-1"]).toMatchObject({ decision: "approve" });
    expect(answers["approval-2"]).toMatchObject({ decision: "approve" });
    await act(async () => root.unmount());
  });

  it("offers a command run as root only once or deny", async () => {
    const event = outsideWriteEvent("approval-1", "/outside/folder/report.txt");
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const command = { argv: ["brew", "install", "ffmpeg"], cwd: "/Users/someone", elevated: true };
    event.interactionRequest = {
      ...request,
      allow_task: false,
      allow_always: false,
      always_allow: [{ kind: "shell-external", target: "brew install ffmpeg", extent: "exact", command }],
      scope_options: [],
      permissions: [{
        boundaries: ["shell-external"],
        reason: "shell.external or sudo",
        action: { kind: "command", operation: "sudo", argv: command.argv, cwd: command.cwd, runs_as: "root", justification: "Install the missing encoder", runs_any_code: false },
        requirements: [{
          level: "read_write",
          object: { kind: "execution_environment", instance_id: "instance", context_id: "job-1", boundary: "elevated", principal_identity: "posix-euid:501", argv: command.argv, cwd: command.cwd },
        }],
      }],
    };
    const { container, root } = await renderApprovals([event]);
    expect(Array.from(container.querySelectorAll("[data-decision]")).map(button => button.getAttribute("data-decision"))).toEqual(["approve", "deny"]);
    expect(container.querySelector(".approval-fact--root")).not.toBeNull();
    expect(container.querySelector(".approval-why")?.textContent).toBe("Install the missing encoder");
    expect(container.textContent).toContain("Run a command as root under the current sandbox setting");
    expect(container.textContent).not.toContain("outside the sandbox");
    // Directory, identity and the once-only approval.
    expect(container.querySelectorAll(".approval-facts > span")).toHaveLength(3);
    await act(async () => root.unmount());
  });

  it("says that a sudo command without root runs under the current sandbox setting", async () => {
    const event = kindEvent("shell");
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const [permission] = request.permissions;
    if (permission?.action?.kind !== "command") throw new Error("Expected a command action");
    event.interactionRequest = { ...request, allow_task: false, allow_always: false, scope_options: [], permissions: [{ ...permission, action: { ...permission.action, operation: "sudo", runs_any_code: true } }] };
    const { container, root } = await renderApprovals([event]);
    expect(container.textContent).toContain("Run a command under the current sandbox setting");
    expect(container.textContent).not.toContain("outside the sandbox");
    expect(container.textContent).not.toContain("Allowing it for this task");
    await act(async () => root.unmount());
  });

  it("states root for an external command on a root Host and keeps its four choices", async () => {
    const event = kindEvent("shell");
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const [permission] = request.permissions;
    if (permission?.action?.kind !== "command") throw new Error("Expected a command action");
    event.interactionRequest = { ...request, permissions: [{ ...permission, action: { ...permission.action, runs_as: "root" } }] };
    const { container, root } = await renderApprovals([event]);
    expect(Array.from(container.querySelectorAll("[data-decision]")).map(button => button.getAttribute("data-decision"))).toEqual(["approve", "for_task", "always", "deny"]);
    expect(container.querySelector(".approval-fact--root")).not.toBeNull();
    // Directory and identity only: the card offers wider choices, so it does not say each time.
    expect(container.querySelectorAll(".approval-facts > span")).toHaveLength(2);
    await act(async () => root.unmount());
  });

  it("shows a piped script, counts its hidden lines and offers no stored grant for an interpreter", async () => {
    const event = outsideWriteEvent("approval-1", "/outside/folder/report.txt");
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const text = Array.from({ length: 23 }, (_, index) => `echo line-${index + 1}`).join("\n") + "\n";
    const command = { argv: ["bash"], cwd: "/Users/someone/repo", elevated: false, input_digest: "sha256:" + "ab".repeat(32) };
    event.interactionRequest = {
      ...request,
      allow_task: true,
      allow_always: false,
      always_allow: [{ kind: "shell-external", target: "bash < stdin sha256:abababababab", extent: "exact", command }],
      scope_options: [],
      permissions: [{
        boundaries: ["shell-external"],
        reason: "shell.external or sudo",
        action: { kind: "command", operation: "external", argv: command.argv, cwd: command.cwd, runs_as: "person", justification: "Check the release", runs_any_code: true, script: { source: "stdin", text, line_count: 23, omitted_characters: 0 } },
        requirements: [{
          level: "read_write",
          object: { kind: "execution_environment", instance_id: "instance", context_id: "job-1", boundary: "host", principal_identity: "posix-euid:501", argv: command.argv, cwd: command.cwd, input_digest: command.input_digest },
        }],
      }],
    };
    const { container, root } = await renderApprovals([event]);
    expect(container.textContent).toContain("Run a bash script outside the sandbox (23 lines)");
    expect(Array.from(container.querySelectorAll("[data-decision]")).map(button => button.getAttribute("data-decision"))).toEqual(["approve", "for_task", "deny"]);
    expect(container.querySelector('.approval-choice-row [aria-haspopup="listbox"]')).toBeNull();
    const script = container.querySelector(".approval-script-text");
    expect(script?.textContent?.split("\n")).toHaveLength(20);
    expect(script?.textContent).toContain("echo line-20");
    expect(script?.textContent).not.toContain("echo line-21");
    expect(container.textContent).toContain("Script on standard input (23 lines)");
    expect(container.textContent).toContain("… 3 more lines not shown");
    expect(container.querySelector(".approval-runs-code")?.textContent).toContain("runs any code");
    const expand = Array.from(container.querySelectorAll("button")).find(button => button.textContent === "Show all 23 lines");
    await act(async () => expand?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(container.querySelector(".approval-script-text")?.textContent).toContain("echo line-23");
    expect(container.textContent).not.toContain("more lines not shown");
    await act(async () => root.unmount());
  });

  /** One pending card of each item kind a person answers with the four choices. */
  function kindEvent(kind: "plugin" | "file" | "web" | "shell" | "folder"): ChannelChatEventViewModel {
    const event = outsideWriteEvent(`approval-${kind}`, "/outside/folder/report.txt");
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    if (kind === "file") return event;
    const replaced = (fields: Partial<typeof request>): ChannelChatEventViewModel => ({ ...event, interactionRequest: { ...request, ...fields } });
    if (kind === "plugin") return replaced({
      always_allow: [{ kind: "plugin-change", target: "hn-top10", extent: "exact" }],
      scope_options: [],
      permissions: [{ boundaries: ["plugin-change"], reason: "installing or enabling a plugin", requirements: [{ level: "read_write", object: { kind: "plugin_binding", instance_id: "local", context_id: "job-1", package_name: "hn-top10" } }], plugin: { action: "install", display_name: "Hn Top10", description: "Top stories", version: "0.1.0", source: "workspace", content_digest: "ab".repeat(32) } }],
    });
    if (kind === "web") return replaced({
      always_allow: [{ kind: "network", target: "news.example:443", extent: "exact" }],
      scope_options: [{ kind: "network", target: "news.example", extent: "containing" }],
      permissions: [{ boundaries: ["network"], reason: "using the network while it is turned off", action: { kind: "web_request", method: "GET", url: "https://news.example/top" }, requirements: [{ level: "read", object: { kind: "network_endpoint", instance_id: "instance", namespace: "task", host: "news.example", port: 443 } }] }],
    });
    if (kind === "shell") {
      const command = { argv: ["git", "fetch", "origin"], cwd: "/Users/someone/repo", elevated: false };
      return replaced({
        always_allow: [{ kind: "shell-external", target: "git fetch origin", extent: "exact", command }],
        scope_options: [{ kind: "shell-external", target: "git fetch *", extent: "containing", command: { ...command, argv: ["git", "fetch"] } }],
        permissions: [{ boundaries: ["shell-external"], reason: "shell.external or sudo", action: { kind: "command", operation: "external", argv: command.argv, cwd: command.cwd, runs_as: "person", justification: "Update the branch", runs_any_code: false }, requirements: [{ level: "read_write", object: { kind: "execution_environment", instance_id: "instance", context_id: "job-1", boundary: "host", principal_identity: "posix-euid:501", argv: command.argv, cwd: command.cwd } }] }],
      });
    }
    return replaced({
      title: "Permission required for workspace.open",
      always_allow: [],
      scope_options: [],
      permissions: [{ boundaries: [], reason: "Open a workspace in this folder: /Users/someone/Documents/MindAtlas", requirements: [{ level: "read_write", object: { kind: "runtime_resource", instance_id: "instance", context_id: "job-1", resource_kind: "workspace_folder", resource_identity: "/Users/someone/Documents/MindAtlas" } }] }],
    });
  }

  const scopeLabels: Record<string, string> = { file: "Everything in /outside/folder/", web: "Any address on news.example", shell: "Commands starting with git fetch" };

  it.each((["plugin", "file", "web", "shell", "folder"] as const).flatMap(kind => [
    [kind, "approve", false],
    [kind, "for_task", false],
    [kind, "always", false],
    ...(kind in scopeLabels ? [[kind, "for_task", true], [kind, "always", true]] as const : []),
  ] as const))("answers a %s card with %s (wider scope %s) and collapses it to its record", async (kind, decision, wider) => {
    const event = kindEvent(kind);
    const request = event.interactionRequest;
    if (request?.intent !== "approval") throw new Error("Expected an approval request");
    const { container, root, sent } = await renderApprovals([event]);
    expect(Array.from(container.querySelectorAll("[data-decision]")).map(button => button.getAttribute("data-decision"))).toEqual(["approve", "for_task", "always", "deny"]);
    if (wider) {
      const trigger = container.querySelector<HTMLButtonElement>('.approval-choice-row [aria-haspopup="listbox"]');
      await act(async () => trigger?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      const option = Array.from(document.querySelectorAll<HTMLElement>('[role="option"]')).find(item => item.textContent === scopeLabels[kind]);
      if (option === undefined) throw new Error(`The ${kind} card offers no wider scope`);
      await act(async () => {
        option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
        option.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
    }
    await act(async () => container.querySelector<HTMLButtonElement>(`[data-decision="${decision}"]`)?.click());
    expect(sent()).toEqual([{ channel_id: event.channel, reply_to_message_id: event.messageId, response: expect.objectContaining({ intent: "approval", decision }) }]);
    const scope = sent()[0]?.response.scope as { target?: string } | undefined;
    expect(scope?.target ?? null).toBe(wider ? request.scope_options[0]?.target : null);
    expect(container.querySelector("[data-decision]")).toBeNull();
    const record = container.querySelector(".approval-decision");
    expect(record?.querySelector(".approval-decision-mark.is-allowed")).not.toBeNull();
    expect(record?.textContent).toContain(t(decision === "approve" ? "chat.interactionCards.approvalDecision.allowedOnce" : decision === "for_task" ? "chat.interactionCards.approvalDecision.allowedForTask" : "chat.interactionCards.approvalDecision.alwaysAllowed"));
    await act(async () => root.unmount());
  });

  it("names the folder of a workspace.open card in the approval design", async () => {
    const { container, root } = await renderApprovals([kindEvent("folder")]);
    expect(container.querySelector(".agent-ask-title")?.textContent).toBe(t("chat.interactionCards.sandbox.title.workspace-folder"));
    expect(container.querySelector(".approval-object")?.textContent).toBe("~/Documents/MindAtlas");
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
    expect(container.querySelector(".approval-decision-object")?.textContent).toBe("MindAtlas");
    await act(async () => root.unmount());
  });

  it("states a request that no longer applies once, without choices or a pending count", async () => {
    const stale = { ...kindEvent("folder"), interactionLifecycle: { state: "unanswerable" as const, delivery_id: "", provider_message_id: "", error: null } };
    const { container, root } = await renderApprovals([stale]);
    expect(container.querySelector("[data-decision]")).toBeNull();
    expect(container.querySelector(".agent-next-pending-button")).toBeNull();
    expect(container.textContent?.split(t("chat.interactionCards.unanswerableDetail")).length).toBe(2);
    await act(async () => root.unmount());
  });

  it("shows the pending state on the chosen option only", async () => {
    let release: (response: Response) => void = () => undefined;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(() => new Promise<Response>((resolve) => { release = resolve; }));
    const { container, root } = await renderApprovals([kindEvent("plugin")], fetch);
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
    const busy = Array.from(container.querySelectorAll<HTMLButtonElement>("[data-decision]")).filter(button => button.getAttribute("aria-busy") === "true");
    expect(busy.map(button => button.dataset.decision)).toEqual(["for_task"]);
    expect(container.querySelector('[data-decision="approve"]')?.classList.contains("btn--primary")).toBe(false);
    await act(async () => release(new Response(JSON.stringify({ status: "ok", context_id: "job-1", message_id: "answer", inference_id: "run-1" }), { headers: { "Content-Type": "application/json" } })));
    expect(container.querySelector(".approval-decision")).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("shows why an answer failed and leaves the card answerable", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>()
      .mockImplementationOnce(async () => { throw new TypeError("Failed to fetch"); })
      .mockImplementation(async () => new Response(JSON.stringify({ status: "ok", context_id: "job-1", message_id: "answer", inference_id: "run-1" }), { headers: { "Content-Type": "application/json" } }));
    const { container, root, sent } = await renderApprovals([kindEvent("plugin")], fetch);
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
    expect(container.querySelector(".approval-decision")).toBeNull();
    expect(container.querySelector(".approval-sandbox .failure-note")).not.toBeNull();
    const buttons = Array.from(container.querySelectorAll<HTMLButtonElement>("[data-decision]"));
    expect(buttons.every(button => !button.disabled && button.getAttribute("aria-busy") !== "true")).toBe(true);
    await act(async () => container.querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
    expect(sent()).toHaveLength(2);
    expect(container.querySelector(".approval-decision")).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("does not mount an empty action rail when the thread is pinned", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("message-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.querySelector(".agent-chat-action-rail")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("counts pending requests without repeating their titles", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const question = (messageId: string, title: string, state: "awaiting_response" | "answered"): ChannelChatEventViewModel => ({
      ...pendingApprovalEvent(),
      id: messageId,
      messageId,
      interactionRequest: { intent: "confirmation", title, body: "", comment_placeholder: "" },
      interactionLifecycle: { state, delivery_id: "", provider_message_id: "", error: null },
    }) as ChannelChatEventViewModel;
    const surface = (events: ChannelChatEventViewModel[]) => (
      <ControlledChatSurface
        composer={buildComposer()}
        emptyState={<p>Empty thread.</p>}
        events={events}
        heading={<strong>Default channel</strong>}
        historyExhausted={false}
        loading={false}
        processingState="idle"
        resetKey="job-1:task-1"
      />
    );
    const chip = () => container.querySelector<HTMLButtonElement>(".agent-next-pending-button");
    const label = () => chip()?.textContent ?? "";

    await act(async () => { root.render(surface([question("older", "Which suppliers?", "awaiting_response"), question("newer", "Who reads it?", "answered")])); });
    expect(chip()?.dataset.pendingCount).toBe("1");
    expect(label()).not.toContain("Which suppliers?");
    const singleQuestionLabel = label();

    const longPackage = "perdura.plugins.quote-tracker.workspace.supplier.package-binding.quote-tracker-read-write";
    await act(async () => { root.render(surface([question("only", longPackage, "awaiting_response")])); });
    expect(label()).toBe(singleQuestionLabel);

    await act(async () => { root.render(surface([question("first", "First open question", "awaiting_response"), question("second", "Second open question", "awaiting_response")])); });
    expect(chip()?.dataset.pendingCount).toBe("2");
    expect(label()).toContain("2");

    await act(async () => { root.render(surface([pendingApprovalEvent()])); });
    expect(chip()?.dataset.pendingCount).toBe("1");
    expect(label()).not.toContain("Workspace write");
    expect(label()).not.toBe(singleQuestionLabel);

    await act(async () => { root.unmount(); });
  });

  it("keeps chat actions outside the scrolling thread viewport", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[pendingApprovalEvent()]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const viewport = container.querySelector<HTMLElement>(".agent-thread-viewport");
    const status = container.querySelector<HTMLElement>(".chat-composer-status");
    const pendingButton = container.querySelector(".agent-next-pending-button");

    expect(viewport).not.toBeNull();
    expect(status?.contains(pendingButton)).toBe(true);
    expect(viewport?.contains(pendingButton)).toBe(false);
    expect(status?.nextElementSibling?.classList.contains("agent-message-composer")).toBe(true);

    await act(async () => {
      root.unmount();
    });
  });

  it("shows and handles scroll-to-latest only outside the message viewport", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("message-1"), messageEvent("message-2")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const viewport = container.querySelector<HTMLElement>(".agent-thread-viewport");
    expect(viewport).not.toBeNull();
    Object.defineProperties(viewport, {
      clientHeight: { configurable: true, value: 400 },
      scrollHeight: { configurable: true, value: 800 },
      scrollTop: { configurable: true, value: 0, writable: true },
    });

    await act(async () => {
      viewport?.dispatchEvent(new Event("scroll"));
    });

    const actionRail = container.querySelector<HTMLElement>(".agent-chat-action-rail");
    const scrollButton = container.querySelector<HTMLButtonElement>(".agent-scroll-bottom-button");
    expect(actionRail).not.toBeNull();
    expect(scrollButton).not.toBeNull();
    expect(actionRail?.contains(scrollButton)).toBe(true);
    expect(viewport?.contains(scrollButton)).toBe(false);

    await act(async () => {
      scrollButton?.click();
    });
    expect(viewport?.scrollTop).toBe(800);

    Object.defineProperty(viewport, "scrollTop", { configurable: true, value: 400, writable: true });
    await act(async () => {
      viewport?.dispatchEvent(new Event("scroll"));
    });
    expect(container.querySelector(".agent-scroll-bottom-button")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("follows a row that grew the flow without ever touching events", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    // The reader's whole conversation, unchanged from first render to last: the
    // row that arrives below is a spawn, which reaches this surface through
    // `extraFlowRows` and leaves `events` exactly as long as it was.
    const conversation = [messageEvent("message-1")];

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={conversation}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const viewport = requireViewport(container);
    stateViewportGeometry(viewport, { clientHeight: 400, scrollHeight: 800, scrollTop: 0 });
    await act(async () => {
      deliverFlowResize(container);
    });
    expect(viewport.scrollTop).toBe(800);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={conversation}
          extraFlowRows={[spawnFlowRow("flow-spawn-1", 2_000)]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    stateFlowGrewTo(viewport, 1_400);
    await act(async () => {
      deliverFlowResize(container);
    });

    expect(container.querySelector('[data-flow-row-kind="spawn"]')).not.toBeNull();
    expect(viewport.scrollTop).toBe(1_400);

    await act(async () => {
      root.unmount();
    });
  });

  it("leaves a reader who scrolled away exactly where they are, whatever arrives", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const conversation = [messageEvent("message-1")];

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={conversation}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const viewport = requireViewport(container);
    stateViewportGeometry(viewport, { clientHeight: 400, scrollHeight: 800, scrollTop: 0 });
    await act(async () => {
      deliverFlowResize(container);
    });

    const readerScrollTop = 100;
    viewport.scrollTop = readerScrollTop;
    await act(async () => {
      viewport.dispatchEvent(new Event("scroll"));
    });
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    // Both sources at once, and a taller flow than either alone would make.
    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[...conversation, messageEvent("message-2")]}
          extraFlowRows={[spawnFlowRow("flow-spawn-1", 2_000)]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    stateFlowGrewTo(viewport, 2_600);
    await act(async () => {
      deliverFlowResize(container);
    });

    expect(container.querySelector('[data-flow-row-kind="spawn"]')).not.toBeNull();
    expect(viewport.scrollTop).toBe(readerScrollTop);
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("returns a reader who scrolled away to the foot when they send themselves", async () => {
    const composer = buildComposer();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("message-1")]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    await typeDraft(container, "Ship it");

    const viewport = requireViewport(container);
    stateViewportGeometry(viewport, { clientHeight: 400, scrollHeight: 800, scrollTop: 0 });
    await act(async () => {
      deliverFlowResize(container);
    });
    viewport.scrollTop = 100;
    await act(async () => {
      viewport.dispatchEvent(new Event("scroll"));
    });
    expect(container.querySelector(".agent-scroll-bottom-button")).not.toBeNull();

    await act(async () => {
      container.querySelector<HTMLButtonElement>(".task-chat-send")?.click();
    });

    expect(viewport.scrollTop).toBe(800);
    expect(container.querySelector(".agent-scroll-bottom-button")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("dispatches a send at once to its submit-time target, untouched by a later resetKey", async () => {
    const onSend = vi.fn().mockResolvedValue(undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer({
            onSend,
            target: { connectionId: "connection-1", contextId: "job-a", channelId: "channel-1" },
          })}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-a:task-a"
        />,
      );
    });
    await typeDraft(container, "Keep target A");

    const sendButton = container.querySelector<HTMLButtonElement>(".task-chat-send");
    expect(sendButton).not.toBeNull();
    await act(async () => {
      sendButton?.click();
    });

    expect(onSend).toHaveBeenCalledTimes(1);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer({
            onSend,
            target: { connectionId: "connection-1", contextId: "job-b", channelId: "channel-1" },
          })}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-b:task-b"
        />,
      );
    });

    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend).toHaveBeenCalledWith({
      attachments: [],
      message: "Keep target A",
      replyAnchor: null,
      target: { connectionId: "connection-1", contextId: "job-a", channelId: "channel-1" },
    });
    expect(container.textContent).not.toContain("Keep target A");

    await act(async () => {
      root.unmount();
    });
  });

  it("loads older pages before consuming a missing message target", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onLoadOlder = vi.fn().mockResolvedValue(undefined);
    const onMessageLocated = vi.fn();

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("newer")]}
          hasOlder
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onLoadOlder={onLoadOlder}
          onMessageLocated={onMessageLocated}
          resetKey="job-1:task-1"
          scrollToMessageId="first-unread"
        />,
      );
    });

    expect(onLoadOlder).toHaveBeenCalledTimes(1);
    expect(onMessageLocated).not.toHaveBeenCalled();

    const viewport = container.querySelector<HTMLElement>(".agent-thread-viewport");
    if (viewport === null) throw new Error("The conversation has no viewport");
    stateViewportGeometry(viewport, { clientHeight: 400, scrollHeight: 800, scrollTop: 0 });

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("first-unread"), messageEvent("newer")]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onLoadOlder={onLoadOlder}
          onMessageLocated={onMessageLocated}
          resetKey="job-1:task-1"
          scrollToMessageId="first-unread"
        />,
      );
    });

    expect(onMessageLocated).toHaveBeenCalledWith("first-unread");
    expect(
      container
        .querySelector('[data-chat-message-id="first-unread"]')
        ?.classList.contains("is-jump-target"),
    ).toBe(true);

    await act(async () => {
      root.unmount();
    });
  });

  it("keeps an exact message target pending while the current history is loading", async () => {
    const viewportHeight = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onMessageLocated = vi.fn();
    const onMessageNotFound = vi.fn();
    const render = (events: ChannelChatEventViewModel[], loading: boolean) => root.render(
      <ControlledChatSurface composer={buildComposer()} emptyState={<p>Empty thread.</p>}
        events={events} heading={<strong>Default channel</strong>} loading={loading}
        historyExhausted hasOlder={false} resetKey="loading-target"
        onMessageLocated={onMessageLocated} onMessageNotFound={onMessageNotFound}
        scrollToMessageId="arriving-target" />,
    );
    await act(async () => { render([], true); });
    expect(onMessageNotFound).not.toHaveBeenCalled();
    await act(async () => { render([messageEvent("arriving-target")], false); });
    expect(onMessageLocated).toHaveBeenCalledWith("arriving-target");
    expect(container.querySelector('[data-chat-message-id="arriving-target"]')?.classList.contains("is-jump-target")).toBe(true);
    await act(async () => { root.unmount(); });
    viewportHeight.mockRestore();
  });

  it("reports a missing message only after its owner marks history exhausted", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onMessageNotFound = vi.fn();

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onMessageNotFound={onMessageNotFound}
          resetKey="job-1:task-1"
          scrollToMessageId="missing-message"
        />,
      );
    });

    expect(onMessageNotFound).not.toHaveBeenCalled();

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted
          loading={false}
          onMessageNotFound={onMessageNotFound}
          resetKey="job-1:task-1"
          scrollToMessageId="missing-message"
        />,
      );
    });

    expect(onMessageNotFound).toHaveBeenCalledTimes(1);
    expect(onMessageNotFound).toHaveBeenCalledWith("missing-message");

    await act(async () => {
      root.unmount();
    });
  });

  // Attention's pending target is always an interaction request — it is the only
  // branch of attention_summary that fills first_pending_request_message_id — so
  // a request that cannot be located makes every pending jump fail, not some.
  it("locates an interaction request, the one kind attention always jumps to", async () => {
    const viewportHeight = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onMessageLocated = vi.fn();
    const onMessageNotFound = vi.fn();

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[pendingApprovalEvent()]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          onMessageLocated={onMessageLocated}
          onMessageNotFound={onMessageNotFound}
          resetKey="job-1:task-1"
          scrollToMessageId="request-msg-1"
        />,
      );
    });

    expect(onMessageNotFound).not.toHaveBeenCalled();
    expect(onMessageLocated).toHaveBeenCalledWith("request-msg-1");

    await act(async () => {
      root.unmount();
    });
    viewportHeight.mockRestore();
  });

  it("anchors every row kind it renders, not only plain messages", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("plain-msg-1"), pendingApprovalEvent()]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    for (const messageId of ["plain-msg-1", "request-msg-1"]) {
      expect(
        container.querySelector(`[data-chat-message-id="${messageId}"]`),
      ).not.toBeNull();
    }

    await act(async () => {
      root.unmount();
    });
  });

  it("full activity interleaves a CodeRun row with messages by recorded time; conversation-only still hides it", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    const earlyMessage: ChannelChatEventViewModel = {
      ...messageEvent("interleave-cr-early"),
      sentAt: 1_000,
    };
    const lateMessage: ChannelChatEventViewModel = {
      ...messageEvent("interleave-cr-late"),
      sentAt: 3_000,
    };
    const codeRunRow: ChannelFlowCodeRunDetailRow = {
      kind: "code_run",
      folded: false,
      id: "flow-code-run-interleave",
      number: 9,
      sentAt: 2_000,
      sentAtLabel: "12:45",
      title: "Select affected tests for this change.",
      headCallLabel: "tests.select()",
      executionMs: 242_000,
      status: "succeeded",
      origin: "inference",
      wakeKind: "code",
      changes: [],
      namespaceChangesRecorded: true,
      codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: "cr-9" },
    };

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[earlyMessage, lateMessage]}
          extraFlowRows={[codeRunRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-cr"
        />,
      );
    });

    expect(container.querySelector('[data-flow-row-kind="code_run"]')).toBeNull();
    expect(container.querySelector('[data-chat-message-id="interleave-cr-early"]')).not.toBeNull();
    expect(container.querySelector('[data-chat-message-id="interleave-cr-late"]')).not.toBeNull();

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          density="full_activity"
          emptyState={<p>Empty thread.</p>}
          events={[earlyMessage, lateMessage]}
          extraFlowRows={[codeRunRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-cr"
        />,
      );
    });

    const rows = Array.from(
      container.querySelectorAll<HTMLElement>("[data-chat-message-id], [data-flow-row-kind]"),
    );
    const order = rows.map((row) => row.dataset.chatMessageId ?? row.dataset.flowRowKind);
    const earlyIndex = order.indexOf("interleave-cr-early");
    const codeRunIndex = order.indexOf("code_run");
    const lateIndex = order.indexOf("interleave-cr-late");
    expect(earlyIndex).toBeGreaterThanOrEqual(0);
    expect(codeRunIndex).toBeGreaterThan(earlyIndex);
    expect(lateIndex).toBeGreaterThan(codeRunIndex);

    await act(async () => {
      root.unmount();
    });
  });

  it("full activity interleaves a firing with messages by recorded time; conversation-only still hides it", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    const earlyMessage: ChannelChatEventViewModel = {
      ...messageEvent("interleave-early"),
      sentAt: 1_000,
    };
    const lateMessage: ChannelChatEventViewModel = {
      ...messageEvent("interleave-late"),
      sentAt: 3_000,
    };
    const firingRow: ChannelFlowEventFiringDetailRow = {
      kind: "event_firing", folded: false, id: "flow-firing-interleave", activityId: "flow-firing-interleave", sentAt: 2_000, sentAtLabel: "12:45",
      subscriptionId: "sub-1", subscriptionLabel: "Nightly rebuild", outcome: "succeeded", cadence: false,
    };

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[earlyMessage, lateMessage]}
          extraFlowRows={[firingRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    // Conversation-only (the default density): the firing is absent while both
    // messages still render.
    expect(container.querySelector('[data-flow-row-kind="event_firing"]')).toBeNull();
    expect(container.querySelector('[data-chat-message-id="interleave-early"]')).not.toBeNull();
    expect(container.querySelector('[data-chat-message-id="interleave-late"]')).not.toBeNull();

    // `density` is a fully controlled prop:
    // this surface renders no switch of its own, so the caller re-renders
    // with the new position exactly the way `WorkbenchTaskHead`'s own switch
    // (over `WorkbenchWorkspaceProvider`'s `useScopeContentFilter` state)
    // would drive it in production.
    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          density="full_activity"
          emptyState={<p>Empty thread.</p>}
          events={[earlyMessage, lateMessage]}
          extraFlowRows={[firingRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    // Full activity: the firing appears, interleaved by recorded time between
    // the two messages — not appended after them, and not hidden.
    const rows = Array.from(
      container.querySelectorAll<HTMLElement>("[data-chat-message-id], [data-flow-row-kind]"),
    );
    const order = rows.map((row) => row.dataset.chatMessageId ?? row.dataset.flowRowKind);
    const earlyIndex = order.indexOf("interleave-early");
    const firingIndex = order.indexOf("event_firing");
    const lateIndex = order.indexOf("interleave-late");
    expect(earlyIndex).toBeGreaterThanOrEqual(0);
    expect(firingIndex).toBeGreaterThan(earlyIndex);
    expect(lateIndex).toBeGreaterThan(firingIndex);

    await act(async () => {
      root.unmount();
    });
  });

  // The flow is the union of the rows it draws, not the Messages among them. A
  // Task that recorded firings and spawns and exchanged no Message has a flow,
  // and asking `events.length` whether to draw one answered about the wrong
  // list: every `extraFlowRows` row was discarded behind the empty state.
  it("draws the flow for a Task that recorded rows but exchanged no Message", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    const spawnRow: ChannelFlowSpawnRow = {
      kind: "spawn",
      id: "flow-spawn-only",
      sentAt: 1_000,
      sentAtLabel: "09:12",
      spawnedContextId: "task-2",
      spawnedContextLabel: "Collect the changed files",
      originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "step-1" },
    };
    const firingRow: ChannelFlowEventFiringDetailRow = {
      kind: "event_firing", folded: false, id: "flow-firing-only", activityId: "flow-firing-only", sentAt: 2_000, sentAtLabel: "09:13",
      subscriptionId: "sub-1", subscriptionLabel: "Nightly rebuild", outcome: "succeeded", cadence: false,
    };

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          extraFlowRows={[spawnRow, firingRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    // Conversation-only, the default: the spawn is interaction and renders
    // here; the firing does not, exactly as it would beside a Message. What must not happen is the empty state standing in
    // for the whole flow.
    expect(container.textContent).not.toContain("Empty thread.");
    expect(container.querySelector('[data-flow-row-kind="spawn"]')).not.toBeNull();
    expect(container.querySelector('[data-flow-row-kind="event_firing"]')).toBeNull();

    // Fully controlled `density` (see the interleave test above for why).
    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          density="full_activity"
          emptyState={<p>Empty thread.</p>}
          events={[]}
          extraFlowRows={[spawnRow, firingRow]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.textContent).not.toContain("Empty thread.");
    expect(container.querySelector('[data-flow-row-kind="event_firing"]')).not.toBeNull();
    expect(container.querySelector('[data-flow-row-kind="spawn"]')).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  // The empty state still belongs to a flow with nothing in it at all.
  it("keeps the empty state for a Task with neither Messages nor rows", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          extraFlowRows={[]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.textContent).toContain("Empty thread.");

    await act(async () => {
      root.unmount();
    });
  });

  it("renders no density switch of its own, for a heading and non-empty flow", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("identity-head-msg")]}
          hasOlder={false}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.querySelectorAll('[role="switch"]')).toHaveLength(0);

    await act(async () => {
      root.unmount();
    });
  });

  it("renders no identity band at all when heading is null", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={buildComposer()}
          emptyState={<p>Empty thread.</p>}
          events={[messageEvent("headless-msg")]}
          hasOlder={false}
          heading={null}
          historyExhausted={false}
          loading={false}
          resetKey="job-1:task-1"
        />,
      );
    });

    expect(container.querySelector(".agent-chat-head")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  // The composer's "+" menu grows a second entry that assembles a structured
  // request and sends it through the exact same queued-send path a hand-typed
  // message takes — no new Task-creation authority, just a more structured
  // way into the one that already exists.
  it("opens a delegation form from the + menu and sends the assembled request through the normal send path", async () => {
    vi.useFakeTimers();
    const onSend = vi.fn().mockResolvedValue(undefined);
    const composer = buildComposer({ onSend });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ControlledChatSurface
          composer={composer}
          emptyState={<p>Empty thread.</p>}
          events={[]}
          heading={<strong>Default channel</strong>}
          historyExhausted={false}
          loading={false}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });

    const menuButton = container.querySelector<HTMLButtonElement>(".task-chat-tool");
    if (menuButton === null) {
      throw new Error("Expected the composer's + menu button.");
    }
    await act(async () => {
      menuButton.click();
    });

    const menuItems = Array.from(document.querySelectorAll('[role="menu"] button'));
    expect(menuItems.map((item) => item.textContent)).toEqual([
      "Add from file",
      "Delegate work",
    ]);

    const delegateWorkItem = menuItems[1];
    if (!(delegateWorkItem instanceof HTMLButtonElement)) {
      throw new Error("Expected the Delegate work menu item.");
    }
    await act(async () => {
      delegateWorkItem.click();
    });

    const delegationForm = document.querySelector(".task-chat-delegation-form");
    if (delegationForm === null) {
      throw new Error("Expected the delegation form to be open.");
    }
    const goalField = delegationForm.querySelector("textarea");
    const argsField = delegationForm.querySelector('input[type="text"]');
    if (!(goalField instanceof HTMLTextAreaElement) || !(argsField instanceof HTMLInputElement)) {
      throw new Error("Expected the delegation form's goal and arguments fields.");
    }
    await act(async () => {
      setNativeValue(goalField, "Aggregate last week's error logs");
      setNativeValue(argsField, "range=7d");
    });

    const submitButton = Array.from(document.querySelectorAll("button")).find(
      (button) => button.textContent === "Send to assistant",
    );
    if (submitButton === undefined) {
      throw new Error("Expected the delegation form's submit button.");
    }
    await act(async () => {
      submitButton.click();
    });

    expect(onSend).toHaveBeenCalledTimes(1);
    const sentSnapshot = onSend.mock.calls[0]?.[0] as ChannelSendSnapshot;
    expect(sentSnapshot.message).toBe(
      "Please start a child Context: Aggregate last week's error logs (arguments: range=7d)",
    );
    expect(sentSnapshot.target).toEqual({ connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" });
    expect(sentSnapshot.attachments).toEqual([]);

    // The form closed and reset after submitting.
    expect(document.querySelector(".task-chat-delegation-form")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });
});


it("removes first-use content through local send, confirmation and canonical delivery", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", TestResizeObserver);
  vi.stubGlobal("IntersectionObserver", TestIntersectionObserver);
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  let confirmSend: ((receipt: { message_id: string }) => void) | undefined;
  const composer = buildComposer({ onSend: vi.fn(() => new Promise<{ message_id: string }>(resolve => { confirmSend = resolve; })) });
  const view = (events: ChannelChatEventViewModel[]) => <ChannelChatSurface composer={composer} composerIntroduction={<h1>First conversation</h1>} events={events} emptyState={null} heading={null} historyExhausted loading={false} resetKey="first-use-send" />;
  try {
    await act(async () => root.render(view([])));
    expect(container.querySelectorAll("h1")).toHaveLength(1);
    await typeDraft(container, "Start the project");
    await act(async () => container.querySelector<HTMLButtonElement>(".task-chat-send")?.click());
    expect(composer.onSend).toHaveBeenCalledOnce();
    expect(container.querySelectorAll("h1")).toHaveLength(0);
    await act(async () => confirmSend?.({ message_id: "sent-question" }));
    expect(container.querySelectorAll("h1")).toHaveLength(0);
    await act(async () => root.render(view([messageEvent("sent-question")])));
    expect(container.querySelectorAll("h1")).toHaveLength(0);
    expect(container.querySelectorAll(".task-chat-textarea")).toHaveLength(1);
  } finally { await act(async () => root.unmount()); container.remove(); }
});

it("prefills editable starter drafts once and preserves unfinished text without sending", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", TestResizeObserver);
  vi.stubGlobal("IntersectionObserver", TestIntersectionObserver);
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const composer = buildComposer();
  const view = (takeStarterPrompt: () => string, disabled = false) => <ChannelChatSurface composer={{ ...composer, disabled }} composerIntroduction={<div className="personal-first-use-guide"><h1>What would you like to work on?</h1></div>} takeStarterPrompt={takeStarterPrompt} events={[]} emptyState={null} heading={null} historyExhausted loading={false} resetKey="starter-owner" />;
  try {
    const firstPrompt = () => "Summarize these files";
    await act(async () => root.render(view(firstPrompt, true)));
    const textarea = container.querySelector<HTMLTextAreaElement>("textarea")!;
    expect(textarea.value).toBe("");
    await act(async () => root.render(view(firstPrompt)));
    expect(textarea.value).toBe("Summarize these files");
    expect(container.querySelectorAll("textarea")).toHaveLength(1);
    const guide = container.querySelector(".personal-first-use-guide")!;
    expect(guide.compareDocumentPosition(textarea) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await typeDraft(container, "My unfinished request");
    await act(async () => root.render(view(firstPrompt)));
    expect(textarea.value).toBe("My unfinished request");
    await act(async () => root.render(view(() => "Summarize these files")));
    expect(textarea.value).toBe("My unfinished request\n\nSummarize these files");
    expect(document.activeElement).toBe(textarea);
    expect(composer.onSend).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); }
});
