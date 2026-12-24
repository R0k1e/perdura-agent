// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { useStyledPage } from "@/styles/testUtils";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { createApiClient } from "@/infra/platform/apiClient";
import { ChannelChatSurface } from "./ChannelChatSurface";
import { ChannelThread } from "./ChannelThread";
import { PersonalWorkspaceFrame } from "@/shell/PersonalWorkspaceFrame";
import { WorkPageLayout, type WorkPageLabels } from "@/domains/personal/WorkPageLayout";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

// The interaction cards reach the composition root for their submit client. The
// geometry under test is what they render, not what they submit.
vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path, rootUrl: () => "http://localhost/" },
  }),
}));

const AGENT_BODY =
  "The deployment finished and the sandbox is idle again, so nothing else is "
  + "queued behind it and the operator channel is quiet.";
const OPERATOR_BODY = "Understood — leave it parked until the morning review.";
// One unbroken token of the kind a build log or a signed URL produces: the row
// kind that decides whether a column clips or scrolls.
const UNBREAKABLE_TOKEN =
  "https://storage.internal.example.com/artifacts/2026-08-04/deploy-4193/"
  + "changes-a83f1c92b47e5d60a1f8c3e7b95d2408.md?signature=Zm9vYmFyYmF6cXV4";

function baseEvent(
  messageId: string,
  overrides: Partial<ChannelChatEventViewModel>,
): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    channel: "channel:operator",
    id: `channel:${messageId}`,
    interactionLifecycle: null,
    interactionRequest: null,
    interactionResponse: null,
    kind: "agent",
    messageId,
    messageKind: "message",
    originatingCodeRun: null,
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "P",
    senderKey: "task:planner",
    senderName: "Planner",
    sentAt: 1_754_300_000_000,
    sentAtLabel: "Aug 4, 09:41",
    tagLabel: null,
    runInboxDeliveries: [],
    workItemIds: [],
    ...overrides,
  };
}

// Every row kind the thread can render, so a column is measured against what it
// actually has to hold rather than against text bubbles alone.
const THREAD_EVENTS: ChannelChatEventViewModel[] = [
  baseEvent("M1", { body: AGENT_BODY, replySummaryCount: 3 }),
  baseEvent("M2", {
    body: OPERATOR_BODY,
    kind: "user",
    replyToMessageId: "M1",
    senderAvatarLabel: "O",
    senderKey: "user:operator",
    senderName: "Operator",
  }),
  baseEvent("M3", { body: `Signed artifact: ${UNBREAKABLE_TOKEN}` }),
  baseEvent("M4", {
    attachments: [
      {
        id: "resource-1",
        kind: "file",
        meta: "text/markdown",
        name: "changes-by-module-and-owner.md",
        url: "http://localhost/api/v1/jobs/job-1/resources/resource-1",
      },
    ],
    body: "Change list attached.",
  }),
  baseEvent("M5", { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    interactionLifecycle: {
      delivery_id: "",
      error: null,
      provider_message_id: "",
      state: "awaiting_response",
    },
    interactionRequest: {goal_epoch:0,
      allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
      allow_comment: true,
      always_label: "Always allow for this task",
      approve_label: "Allow once",
      comment_placeholder: "Add context or an alternative path",
      deny_label: "Deny with a reason",
      intent: "approval",
      permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"Writing the generated change list back into the shared workspace so the "
          + "review can read it without a sandbox round trip."}],
      title: "Write the change list into the shared workspace",
    },
    messageKind: "request",
    tagLabel: "request",
  }),
  baseEvent("M6", { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    interactionLifecycle: {
      delivery_id: "",
      error: null,
      provider_message_id: "",
      state: "awaiting_response",
    },
    interactionRequest: {
      body: "The review needs a window and an owner before the task can resume.",
      fields: [
        {
          default: "",
          description: "Local time, in the operator's own timezone.",
          key: "window",
          label: "Review window",
          multiline: false,
          required: true,
        },
        {
          default: "",
          description: "Anything the reviewer should read first.",
          key: "notes",
          label: "Notes for the reviewer",
          multiline: true,
          required: false,
        },
      ],
      intent: "collect_input",
      submit_label: "",
      title: "Schedule the review",
    },
    messageKind: "request",
    tagLabel: "request",
  }),
  baseEvent("M7", { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    interactionLifecycle: {
      delivery_id: "",
      error: null,
      provider_message_id: "",
      state: "awaiting_response",
    },
    interactionRequest: {
      body: "Two ways to land the change list.",
      intent: "choose_one",
      options: [
        {
          description: "Writes into the shared workspace the review already reads.",
          label: "Shared workspace",
          preview: "artifacts/changes-by-module-and-owner.md",
          value: "shared",
        },
        {
          description: "Keeps it inside the sandbox until the review asks for it.",
          label: "Sandbox only",
          preview: "/tmp/perdura/task-4193/changes.md",
          value: "sandbox",
        },
      ],
      question: "Where should the change list land?",
      title: "Change list destination",
    },
    messageKind: "request",
    tagLabel: "request",
  }),
];

const labels: WorkPageLabels = { progress: "Progress", applications: "Applications", files: "Files", triggers: "Triggers", settings: "Settings" };
function conversationMarkup(reply: boolean) {
  const chat = createElement(ChannelChatSurface, {
    composer: { target: { connectionId: "remote", contextId: "owner", channelId: "channel" }, canAttach: true, disabled: false, draftScope: "owner/channel", error: null, onSend: async () => undefined, placeholder: "Send a message", sending: false },
    events: THREAD_EVENTS, emptyState: "No messages", heading: "Operator channel", historyExhausted: true, loading: false, resetKey: "native-layout", interactionContext: { contextId: "job-1", api: createApiClient("http://localhost") },
    ...(reply ? { thread: { anchorMessageId: "message", events: THREAD_EVENTS, loading: false, error: null, onClose: () => undefined, onRetry: () => undefined } } : {}),
  });
  // The conversation in the chat column docked beside a workspace page.
  const panel = createElement("aside", { className: "agent-panel" }, createElement("section", { className: "personal-agent-window" }, createElement("div", { className: "personal-agent-conversation" }, createElement("div", { className: "personal-conversation" }, chat))));
  return renderToStaticMarkup(createElement(PersonalWorkspaceFrame, { navigationRevision: 0, sidebar: () => "Home", title: "Work", chatToggle: null, panel, panelWidth: 390, inlineConversation: false, children: createElement(WorkPageLayout, { destination: "progress", labels, navigationLabel: "Work pages", onNavigate: () => undefined, children: "Overview" }) }));
}
describe("docked conversation container geometry", () => {
  const renderPage = useStyledPage();
  it.each([1440, 768, 390])("keeps the composer and viewport within the chat column at %spx", async (width) => {
    const page = await renderPage({ markup: conversationMarkup(false), viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const canvas = document.querySelector<HTMLElement>(".agent-panel .personal-agent-window")!;
      const surface = document.querySelector<HTMLElement>(".agent-chat-surface")!;
      const viewport = document.querySelector<HTMLElement>(".agent-thread-viewport")!;
      const composer = document.querySelector<HTMLElement>(".agent-message-composer")!;
      return { pageOverflow: getComputedStyle(canvas).overflowY, pageHeight: canvas.clientHeight, pageScrollHeight: canvas.scrollHeight, surfaceHeight: surface.clientHeight, viewportHeight: viewport.clientHeight, viewportOverflow: getComputedStyle(viewport).overflowY, composerBottom: composer.getBoundingClientRect().bottom, pageBottom: canvas.getBoundingClientRect().bottom, surfaceWidth: surface.clientWidth, surfaceScrollWidth: surface.scrollWidth };
    });
    expect(geometry.pageOverflow).toBe("hidden");
    expect(geometry.pageScrollHeight).toBeLessThanOrEqual(geometry.pageHeight + 1);
    expect(geometry.viewportHeight).toBeGreaterThan(0);
    expect(geometry.viewportOverflow).toBe("auto");
    expect(geometry.composerBottom).toBeLessThanOrEqual(geometry.pageBottom + 1);
    expect(geometry.surfaceScrollWidth).toBeLessThanOrEqual(geometry.surfaceWidth + 1);
  });
  it.each([1440, 768, 390])("replaces the conversation with one reply panel at %spx", async (width) => {
    const page = await renderPage({ markup: conversationMarkup(true), viewport: { width, height: 900 } });
    expect(await page.locator('.agent-chat-body[data-reply-layout="replace"]').count()).toBe(1);
    expect(await page.locator('.reply-thread-panel').count()).toBe(1);
    const geometry = await page.locator('.reply-thread-panel').evaluate((node) => ({ width: node.clientWidth, parentWidth: node.parentElement!.clientWidth, scroll: node.scrollWidth }));
    expect(geometry.width).toBeLessThanOrEqual(geometry.parentWidth);
    expect(geometry.scroll).toBeLessThanOrEqual(geometry.width + 1);
  });
});

// The thread's own rows inside the chat surface that sizes them; the surface
// virtualizes its rows, so a static render of it carries none.
function threadMarkup(events: ChannelChatEventViewModel[] = THREAD_EVENTS, surfaceClassName = "agent-chat-surface") {
  return renderToStaticMarkup(createElement("div", { className: surfaceClassName }, createElement(ChannelThread, {
    events, interactionContext: { contextId: "job-1", api: createApiClient("http://localhost") },
  })));
}

// An approval as the product labels it, beside the question cards of the thread.
const APPROVAL = THREAD_EVENTS.find((event) => event.messageId === "M5")!;
const APPROVAL_REQUEST = APPROVAL.interactionRequest;
if (APPROVAL_REQUEST?.intent !== "approval") throw new Error("the thread fixture lost its approval");
const DEFAULT_LABEL_CARDS: ChannelChatEventViewModel[] = [
  { ...APPROVAL, interactionRequest: { ...APPROVAL_REQUEST, approve_label: "Approve", always_label: "Always", deny_label: "Deny" } },
  ...THREAD_EVENTS.filter((event) => event.messageId === "M6" || event.messageId === "M7"),
];

describe("conversation cards fit their content", () => {
  const renderPage = useStyledPage();

  // A conversation, and the inline decision a workspace overview shows outside one.
  it.each([
    [1440, false, "agent-chat-surface"],
    [390, false, "agent-chat-surface"],
    [390, true, "agent-chat-surface"],
    [1440, false, "personal-inline-decision"],
    [390, false, "personal-inline-decision"],
  ])("gives every card action one height and one top edge per line at %spx with touch=%s in %s", async (width, hasTouch, surface) => {
    // Chinese labels exercise the compact decision rows.
    setLocale(Locale.ZH_CN);
    let markup: string;
    try {
      markup = threadMarkup(DEFAULT_LABEL_CARDS, surface);
    } finally {
      setLocale(Locale.EN);
    }
    const page = await renderPage({ markup, hasTouch, viewport: { width, height: 900 } });
    const rows = await page.locator(".agent-ask-actions").evaluateAll((nodes) => nodes.map((row) => ({
      approval: row.classList.contains("approval-actions"),
      controls: [...row.querySelectorAll<HTMLElement>(".btn")].map((control) => {
        const box = control.getBoundingClientRect();
        return { decision: control.dataset.decision ?? null, height: box.height, reach: parseFloat(getComputedStyle(control, "::after").minHeight) || 0, top: Math.round(box.top) };
      }),
    })));
    expect(rows.map((row) => row.approval)).toContain(true);
    expect(rows.filter((row) => !row.approval).length).toBeGreaterThan(0);
    for (const row of rows) {
      expect(new Set(row.controls.map((control) => control.height))).toEqual(new Set([32]));
      // A finger reaches each control through its reach layer, not a taller box.
      if (hasTouch) expect(row.controls.every((control) => control.reach >= 44)).toBe(true);
    }
    const approval = rows.find((row) => row.approval)!;
    const lineTops = [...new Set(approval.controls.map((control) => control.top))];
    const decisionTops = new Set(approval.controls.filter((control) => control.decision === "approve" || control.decision === "always").map((control) => control.top));
    expect(decisionTops.size).toBe(1);
    expect(approval.controls.some(control => control.decision === "deny")).toBe(true);
    expect(lineTops).toHaveLength(width < 480 ? 2 : 1);
  });

  it.each([1440, 390])("shows file attachments outside the text bubble at their own width at %spx", async (width) => {
    const file = (id: string, name: string, meta: string) => ({ id, kind: "file" as const, meta, name, url: `http://localhost/api/v1/jobs/job-1/resources/${id}` });
    const event = baseEvent("F1", { body: "Quotes and the supplier list.", attachments: [
      file("quotes", "quote-comparison-2026Q4.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
      file("suppliers", "suppliers.pdf", "application/pdf"),
    ] });
    const page = await renderPage({ markup: threadMarkup([event]), viewport: { width, height: 900 } });
    const geometry = await page.locator(".chat-attachment-list").evaluate((list) => {
      const row = list.closest<HTMLElement>(".chat-bubble-row")!;
      return {
        insideBubble: list.closest(".chat-bubble") !== null,
        // Each block's own box against the slot it occupies in the list.
        blocks: [...list.querySelectorAll<HTMLElement>(".chat-attachment-file-open")].map((block) => [block.getBoundingClientRect().width, block.parentElement!.getBoundingClientRect().width]),
        rowWidth: row.getBoundingClientRect().width,
      };
    });
    expect(geometry.insideBubble).toBe(false);
    expect(geometry.blocks).toHaveLength(2);
    for (const [block, slot] of geometry.blocks) {
      expect(block).toBeLessThanOrEqual(340);
      expect(block).toBeLessThan(geometry.rowWidth);
      expect(slot).toBeCloseTo(block, 0);
    }
  });
});
