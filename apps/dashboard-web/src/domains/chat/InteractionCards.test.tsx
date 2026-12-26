// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InteractionCard, InteractionReplyCard } from "./InteractionCards";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

const { submitChannelInteractionResponse, submitSecretInteractionResponse, reviewRecordedBlock, readContextPermissions } = vi.hoisted(() => ({
  submitChannelInteractionResponse: vi.fn(
    async (..._args: unknown[]) => ({ status: "ok" }),
  ),
  submitSecretInteractionResponse: vi.fn(
    async (..._args: unknown[]) => ({ status: "ok" }),
  ),
  reviewRecordedBlock: vi.fn(
    async (..._args: unknown[]) => ({ status: "ok", revision: 5, rule_id: "rule-1", writer_context_id: "ancestor-1" }),
  ),
  readContextPermissions: vi.fn(async (): Promise<unknown> => {
    throw new Error("permissions unavailable");
  }),
}));

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path, fetch: vi.fn() },
  }),
}));

vi.mock("@/generated/ui/client", () => ({
  dashboardInteractionsRespond: (contextId: string, payload: { channel_id: string; reply_to_message_id: string; response: unknown }) => {
    const { channel_id, ...body } = payload;
    return submitChannelInteractionResponse({ url: vi.fn() }, contextId, channel_id, body);
  },
  dashboardInteractionsRespondSecret: submitSecretInteractionResponse,
  dashboardInteractionsReviewBlock: reviewRecordedBlock,
  readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet: readContextPermissions,
}));

// The secret-scope picker renders through the shared `Select`
// primitive, which positions its popover through floating-ui (observes
// element size) and scrolls the active option into view on open — jsdom
// implements neither, so both are stubbed the same way primitives/Select.test.tsx
// stubs them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = TestResizeObserver;
Element.prototype.scrollIntoView = vi.fn();


function setNativeInputValue(input: HTMLInputElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  );
  descriptor?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function setNativeTextareaValue(input: HTMLTextAreaElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(
    HTMLTextAreaElement.prototype,
    "value",
  );
  descriptor?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function notePanel(container: ParentNode): HTMLDetailsElement | null {
  return container.querySelector("form details:has(textarea)");
}

function toggleNote(container: ParentNode) {
  const panel = notePanel(container);
  if (panel === null) throw new Error("Missing optional note disclosure");
  panel.open = !panel.open;
}

function buildEvent(
  overrides: Partial<ChannelChatEventViewModel> = {},
): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    id: "request-1",
    kind: "agent",
    messageKind: "request",
    replyParent: null,
    replyToMessageId: null,
    interactionRequest: {
      intent: "choose_one",
      title: "UI Intake",
      body: "Collect the constraints before implementation.",
      question: "Which layout direction fits best?",
      options: [
        { value: "dashboard", label: "Dashboard", description: "", preview: "" },
        { value: "slideover", label: "Slide-over", description: "", preview: "" },
      ],
    },
    interactionResponse: null,
    senderAvatarLabel: "PL",
    senderKey: "task:planner",
    senderKind: "task",
    senderName: "Planner",
    senderSourceLabel: null,
    sentAt: 1,
    sentAtLabel: "Jun 30, 18:00",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    workItemIds: [],
    tagLabel: "request",
    channel: "channel:group:planning",
    messageId: "request-msg-1",
    ...overrides,
    interactionLifecycle: overrides.interactionLifecycle ?? {
      state: "awaiting_response",
      delivery_id: "",
      provider_message_id: "",
      error: null,
    },
  };
}

beforeEach(() => { interactionContext.api = { ...interactionContext.api }; });

describe("InteractionCard", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
    submitChannelInteractionResponse.mockClear();
    submitSecretInteractionResponse.mockClear();
    reviewRecordedBlock.mockReset();
    reviewRecordedBlock.mockResolvedValue({ status: "ok", revision: 5, rule_id: "rule-1", writer_context_id: "ancestor-1" });
    readContextPermissions.mockReset();
    readContextPermissions.mockRejectedValue(new Error("permissions unavailable"));
  });

  it("renders request cards without a task id", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={buildEvent()} footer={<small>time</small>} />);
    });

    expect(container.textContent).toContain("UI Intake");
    expect(container.textContent).toContain("Planner");
    expect(container.querySelector(".chat-bubble-sender-name")?.textContent).toBe("Planner");
    expect(container.querySelector(".chat-bubble-avatar")?.textContent).toBe("PL");
    expect(container.querySelector(".chat-bubble--interaction")).not.toBeNull();
    expect(container.querySelector('[data-chat-bubble-pending="true"]')).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("renders terminal delivery failure without response controls", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <InteractionCard
          context={interactionContext}
          event={buildEvent({
            interactionLifecycle: {
              state: "delivery_failed",
              delivery_id: "delivery-1",
              provider_message_id: "",
              error: {
                category: "provider_rejection",
                detail: "Card rejected by provider",
                possibly_delivered: false,
              },
            },
          })}
          footer={<small>time</small>}
        />,
      );
    });

    expect(container.textContent).toContain("Delivery failed");
    expect(container.textContent).toContain("Card rejected by provider");
    expect(container.querySelector("button")).toBeNull();
    expect(container.querySelector("textarea")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("preserves multiline permission reasons in the approval card", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <InteractionCard
          context={interactionContext}
          event={buildEvent({
            interactionRequest: { goal_epoch: 0,
              intent: "approval",
              title: "Workspace access",
              permissions: [{boundaries:[],requirements:[{object:{kind:"context",instance_id:"instance",context_id:"shared-work"},level:"read_write"}],reason:"Read the manifest.\nCompare the declared files."}],
              allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
              allow_comment: true,
              comment_placeholder: "",
              approve_label: "Allow for this task",
              always_label: "Allow continuing",
              deny_label: "Decline",
            },
          })}
          footer={<small>time</small>}
        />,
      );
    });

    expect(container.querySelector(".agent-ask-reason")?.textContent).toContain(
      "Read the manifest.\nCompare the declared files.",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it.each([Locale.EN, Locale.ZH_CN])("states a sandbox leaving's boundary from its typed kind in %s", async (locale) => {
    setLocale(locale);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <InteractionCard
            context={interactionContext}
            event={buildEvent({
              interactionRequest: { goal_epoch: 0,
                intent: "approval",
                permissions: [{requirements:[{object:{kind:"context",instance_id:"instance",context_id:"shared-work"},level:"read_write"}],reason:"writing outside the writable roots",boundaries:["write-outside"]}],
                title: "writing outside the writable roots",
                allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "write-outside", target: "/tmp/out", extent: "exact" }], blocks: [], waits_for_decision: true,
                allow_comment: true,
                comment_placeholder: "",
                approve_label: "Allow once",
                always_label: "Always allow",
                deny_label: "Deny",
              },
            })}
            footer={<small>time</small>}
          />,
        );
      });

      const heading = container.querySelector(".agent-ask-title")?.textContent ?? "";
      expect(container.querySelector(".agent-ask-reason")).toBeNull();
      expect(heading).toBe(t("chat.interactionCards.sandbox.title.write-outside"));
      // The recorded sentence is neither shown nor transformed into the heading.
      expect(heading).not.toBe("writing outside the writable roots");
      if (locale === Locale.EN) expect(heading[0]).toBe(heading[0]?.toUpperCase());
    } finally {
      await act(async () => root.unmount());
      setLocale(Locale.EN);
    }
  });

  it.each([Locale.EN, Locale.ZH_CN])("states what Allow once covers for a watch in %s", async (locale) => {
    setLocale(locale);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const folder = "/Users/someone/.ssh/drops";
    try {
      await act(async () => {
        root.render(
          <InteractionCard
            context={interactionContext}
            event={buildEvent({
              interactionRequest: { goal_epoch: 0,
                intent: "approval",
                permissions: [{
                  requirements: [{ object: { kind: "filesystem", instance_id: "instance", namespace: "host", owner_context_id: null, path: folder, extent: "directory" }, level: "read" }],
                  reason: "reading a protected path",
                  boundaries: ["read-protected"],
                  action: { kind: "subscription", source: "file", target: folder },
                }],
                title: "Watch a protected folder",
                allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "read-protected", target: folder, extent: "exact" }], blocks: [], waits_for_decision: true,
                allow_comment: true,
                comment_placeholder: "",
                approve_label: "Allow once",
                always_label: "Always allow",
                deny_label: "Deny",
              },
            })}
            footer={<small>time</small>}
          />,
        );
      });

      expect(container.querySelector(".agent-ask-title")?.textContent).toBe(t("chat.interactionCards.sandbox.title.watchProtected"));
      expect(container.querySelector(".approval-object")?.textContent).toBe("~/.ssh/drops");
      expect(container.querySelector(".approval-facts")?.textContent).toBe(t("chat.interactionCards.sandbox.onceCoversWatch"));
      expect(container.querySelector('[data-decision="approve"]')?.textContent).toBe(t("chat.interactionCards.sandbox.allowOnce"));
    } finally {
      await act(async () => root.unmount());
      setLocale(Locale.EN);
    }
  });

  it.each([Locale.EN, Locale.ZH_CN])("states what Allow once covers for a page in %s", async (locale) => {
    setLocale(locale);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const url = "https://docs.example.com/start";
    try {
      await act(async () => {
        root.render(
          <InteractionCard
            context={interactionContext}
            event={buildEvent({
              interactionRequest: { goal_epoch: 0,
                intent: "approval",
                permissions: [{
                  requirements: [{ object: { kind: "network_endpoint", instance_id: "instance", namespace: "host", host: "docs.example.com", port: 443 }, level: "read_write" }],
                  reason: "network while network is turned off",
                  boundaries: ["network"],
                  action: { kind: "page", url, host: "docs.example.com" },
                }],
                title: "Connect to a website while the network is off",
                allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "network", target: "docs.example.com:443", extent: "exact" }], blocks: [], waits_for_decision: true,
                allow_comment: true,
                comment_placeholder: "",
                approve_label: "Allow once",
                always_label: "Always allow",
                deny_label: "Deny",
              },
            })}
            footer={<small>time</small>}
          />,
        );
      });

      expect(container.querySelector(".approval-object")?.textContent).toBe(url);
      expect(container.querySelector(".approval-facts")?.textContent).toBe(
        t("chat.interactionCards.sandbox.networkOff") + t("chat.interactionCards.sandbox.onceCoversPage", { host: "docs.example.com" }),
      );
    } finally {
      await act(async () => root.unmount());
      setLocale(Locale.EN);
    }
  });

  it.each([Locale.EN, Locale.ZH_CN])("states what Allow once covers for a file code opens in %s", async (locale) => {
    setLocale(locale);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const file = "/Users/someone/notes/log.txt";
    try {
      await act(async () => {
        root.render(
          <InteractionCard
            context={interactionContext}
            event={buildEvent({
              interactionRequest: { goal_epoch: 0,
                intent: "approval",
                permissions: [{
                  requirements: [{ object: { kind: "filesystem", instance_id: "instance", namespace: "host", owner_context_id: null, path: file, extent: "exact" }, level: "read_write" }],
                  reason: "writing outside the writable roots",
                  boundaries: ["write-outside"],
                  action: { kind: "file", path: file },
                }],
                title: "Write a file outside the writable folders",
                allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "write-outside", target: file, extent: "exact" }], blocks: [], waits_for_decision: true,
                allow_comment: true,
                comment_placeholder: "",
                approve_label: "Allow once",
                always_label: "Always allow",
                deny_label: "Deny",
              },
            })}
            footer={<small>time</small>}
          />,
        );
      });

      expect(container.querySelector(".approval-object")?.textContent).toBe("~/notes/log.txt");
      expect(container.querySelector(".approval-facts")?.textContent).toBe(
        t("chat.interactionCards.sandbox.access.read_write") + t("chat.interactionCards.sandbox.onceCoversFile"),
      );
    } finally {
      await act(async () => root.unmount());
      setLocale(Locale.EN);
    }
  });

  it.each([Locale.EN, Locale.ZH_CN])("names the scheduled command and the path it was refused in %s", async (locale) => {
    setLocale(locale);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const note = "/Users/someone/vault/log.md";
    const command = "bash -c 'printf tick >> /Users/someone/vault/log.md'";
    try {
      await act(async () => {
        root.render(
          <InteractionCard
            context={interactionContext}
            event={buildEvent({
              interactionRequest: { goal_epoch: 0,
                intent: "approval",
                permissions: [{
                  requirements: [{ object: { kind: "filesystem", instance_id: "instance", namespace: "host", owner_context_id: null, path: note, extent: "exact" }, level: "read_write" }],
                  reason: "writing outside the writable roots",
                  boundaries: ["write-outside"],
                  action: { kind: "subscription", source: "scheduled_command", target: command, subscription: "vault note" },
                }],
                title: "Scheduled command: Write a file outside the writable folders",
                allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "write-outside", target: note, extent: "exact" }], blocks: [], waits_for_decision: true,
                allow_comment: true,
                comment_placeholder: "",
                approve_label: "Allow once",
                always_label: "Always allow",
                deny_label: "Deny",
              },
            })}
            footer={<small>time</small>}
          />,
        );
      });

      expect(container.querySelector(".agent-ask-title")?.textContent).toBe(t("chat.interactionCards.sandbox.title.scheduledCommand", { action: t("chat.interactionCards.sandbox.title.write-outside") }));
      expect(container.querySelector(".approval-object")?.textContent).toBe("~/vault/log.md");
      expect(container.querySelector(".approval-scheduled-command")?.textContent).toBe(t("chat.interactionCards.sandbox.scheduledCommand", { name: "vault note", command }));
      expect([...container.querySelectorAll(".approval-facts")].map(node => node.textContent)).toContain(t("chat.interactionCards.sandbox.onceCoversScheduledCommand"));
      expect(container.querySelector('[data-decision="approve"]')?.textContent).toBe(t("chat.interactionCards.sandbox.allowOnce"));
    } finally {
      await act(async () => root.unmount());
      setLocale(Locale.EN);
    }
  });

  it("carries a denial message to the agent with the decision", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: { goal_epoch: 0,
        intent: "approval",
        title: "Publish plugin",
        permissions: [{boundaries:[],requirements:[{object:{kind:"context",instance_id:"instance",context_id:"shared-work"},level:"read_write"}],reason:"Expose the reviewed package."}],
        allow_always: false, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
        comment_placeholder: "Add review context",
        approve_label: "Allow for this task",
        always_label: "Allow continuing",
        deny_label: "Decline",
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });
    expect(notePanel(container)?.open).toBe(false);
    await act(async () => toggleNote(container));
    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe("Add review context");
    await act(async () => setNativeTextareaValue(textarea, "Reviewed ports and grants."));
    await act(async () =>
      container.querySelector<HTMLButtonElement>('[data-decision="deny"]')?.click(),
    );

    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "approval",
          decision: "deny",
          comment: "Reviewed ports and grants.",
          rule_changes: [],
          termination: "deny",
        },
      },
    );
    await act(async () => root.unmount());
  });

  it("submits choice answers as a response message to the same channel, no task id", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={buildEvent()} footer={<small>time</small>} />);
    });

    const radio = container.querySelector('input[type="radio"]') as HTMLInputElement | null;
    expect(radio).not.toBeNull();
    await act(async () => {
      radio?.click();
    });

    const submit = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Submit",
    );
    expect(submit).toBeDefined();
    await act(async () => {
      submit?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "choose_one",
          selected_value: "dashboard",
          custom_text: "",
        },
      },
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("reveals a free-text field on demand and submits typed text with no selection", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={buildEvent()} footer={<small>time</small>} />);
    });

    const submit = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Submit",
    ) as HTMLButtonElement | undefined;
    expect(notePanel(container)?.open).toBe(false);
    await act(async () => toggleNote(container));
    const textareas = container.querySelectorAll("textarea");
    expect(textareas).toHaveLength(1);
    expect(notePanel(container)?.open).toBe(true);
    expect(submit?.disabled).toBe(true);

    await act(async () => {
      setNativeTextareaValue(textareas[0] as HTMLTextAreaElement, "   ");
    });
    expect(submit?.disabled).toBe(true);

    await act(async () => {
      setNativeTextareaValue(textareas[0] as HTMLTextAreaElement, "  A split view  ");
    });
    expect(submit?.disabled).toBe(false);
    await act(async () => {
      submit?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "choose_one",
          selected_value: null,
          custom_text: "A split view",
        },
      },
    );

    await act(async () => root.unmount());
  });

  it("submits a multiple choice answered by typed text alone with no selected values", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const base = buildEvent();

    await act(async () => {
      root.render(
        <InteractionCard
          context={interactionContext}
          event={buildEvent({
            interactionRequest: {
              intent: "choose_many",
              title: "UI Intake",
              body: "Collect the constraints before implementation.",
              question: "Which layouts fit?",
              options: base.interactionRequest?.intent === "choose_one" ? base.interactionRequest.options : [],
            },
          })}
          footer={<small>time</small>}
        />,
      );
    });

    expect(container.querySelectorAll('input[type="checkbox"]')).toHaveLength(2);
    await act(async () => toggleNote(container));
    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    await act(async () => {
      setNativeTextareaValue(textarea, "Neither");
    });
    const submit = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Submit",
    );
    await act(async () => {
      submit?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "choose_many",
          selected_values: [],
          custom_text: "Neither",
        },
      },
    );

    await act(async () => root.unmount());
  });

  it("shows a choice answered by typed text alone as one row holding the text", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const typed = "A split view";

    await act(async () => {
      root.render(
        <InteractionReplyCard
          duplicateResponseIds={["response-msg-1"]}
          event={buildEvent({ interactionOwner: { context_id: "job-1", inference_id: "run-1" },
            id: "response-1",
            interactionRequest: null,
            interactionResponse: { intent: "choose_one", selected_value: null, custom_text: typed },
            messageId: "response-msg-1",
            messageKind: "response",
            replyToMessageId: "request-msg-1",
          })}
          footer={<small>time</small>}
          parent={buildEvent()}
        />,
      );
    });

    const rows = Array.from(container.querySelectorAll(".agent-form-reply-item dd"));
    expect(rows.map((row) => row.textContent)).toEqual([typed]);

    await act(async () => root.unmount());
  });

  it("submits a selected choice when Enter is pressed", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={buildEvent()} footer={<small>time</small>} />);
    });
    const radio = container.querySelector<HTMLInputElement>('input[type="radio"]');
    expect(radio).not.toBeNull();
    await act(async () => radio?.click());
    await act(async () => {
      radio?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key: "Enter" }));
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "choose_one",
          selected_value: "dashboard",
          custom_text: "",
        },
      },
    );

    await act(async () => root.unmount());
  });

  it("keeps single-line and multiline collection values stable under StrictMode updater replay", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_input",
        title: "Implementation details",
        body: "Provide both values.",
        submit_label: "",
        fields: [
          {
            key: "name",
            label: "Name",
            description: "",
            default: "",
            required: true,
            multiline: false,
          },
          {
            key: "notes",
            label: "Notes",
            description: "",
            default: "",
            required: true,
            multiline: true,
          },
        ],
      },
    });

    await act(async () => {
      root.render(
        <StrictMode>
          <InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />
        </StrictMode>,
      );
    });

    const input = container.querySelector<HTMLInputElement>('input[type="text"]');
    const textarea = container.querySelector<HTMLTextAreaElement>("textarea");
    expect(input).not.toBeNull();
    expect(textarea).not.toBeNull();

    await act(async () => {
      setNativeInputValue(input!, "Dashboard");
      setNativeTextareaValue(textarea!, "Keep the target owner stable.");
    });

    expect(input?.value).toBe("Dashboard");
    expect(textarea?.value).toBe("Keep the target owner stable.");
    const submit = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Submit",
    );
    expect(submit?.disabled).toBe(false);

    await act(async () => {
      submit?.click();
    });
    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "collect_input",
          answers: [
            { field_key: "name", value: "Dashboard" },
            { field_key: "notes", value: "Keep the target owner stable." },
          ],
          rejected: false,
          comment: "",
        },
      },
    );

    await act(async () => {
      root.unmount();
    });
  });

  it.each(["Provide the timezone.", "Provide the timezone. ".repeat(50)])("submits a collection form directly with Enter regardless of body length (%#)", async body => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_input",
        title: "Timezone",
        body,
        submit_label: "",
        fields: [
          {
            key: "timezone",
            label: "Timezone",
            description: "IANA timezone",
            default: "",
            required: true,
            multiline: false,
          },
        ],
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });
    const input = container.querySelector<HTMLInputElement>('input[type="text"]');
    expect(input).not.toBeNull();
    await act(async () => {
      input?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key: "Enter" }));
    });
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();

    await act(async () => {
      setNativeInputValue(input!, "Asia/Shanghai");
      input?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key: "Enter" }));
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "collect_input",
          answers: [{ field_key: "timezone", value: "Asia/Shanghai" }],
          rejected: false,
          comment: "",
        },
      },
    );

    await act(async () => root.unmount());
  });

  it("submits a multiline collection on Enter and preserves Shift+Enter for a newline", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_input",
        title: "Notes",
        body: "Provide notes.",
        submit_label: "",
        fields: [
          {
            key: "notes",
            label: "Notes",
            description: "Details",
            default: "",
            required: true,
            multiline: true,
          },
        ],
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });
    const textarea = container.querySelector<HTMLTextAreaElement>("textarea");
    expect(textarea).not.toBeNull();
    await act(async () => {
      setNativeTextareaValue(textarea!, "First line");
      textarea?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key: "Enter" }));
    });
    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);

    submitChannelInteractionResponse.mockClear();
    const shiftEnter = new KeyboardEvent("keydown", {
      bubbles: true,
      cancelable: true,
      key: "Enter",
      shiftKey: true,
    });
    await act(async () => textarea?.dispatchEvent(shiftEnter));
    expect(shiftEnter.defaultPrevented).toBe(false);
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();

    await act(async () => root.unmount());
  });

  it("submits untouched ordinary field defaults as current values", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_input",
        title: "BTC quote settings",
        body: "Confirm the query settings.",
        submit_label: "",
        fields: [
          {
            key: "timezone",
            label: "Timezone",
            description: "IANA timezone",
            default: "Asia/Shanghai",
            required: true,
            multiline: false,
          },
          {
            key: "currency",
            label: "Currency",
            description: "Quote currency",
            default: "CNY",
            required: true,
            multiline: false,
          },
        ],
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });

    const inputs = Array.from(container.querySelectorAll<HTMLInputElement>('input[type="text"]'));
    expect(inputs.map((input) => input.value)).toEqual(["Asia/Shanghai", "CNY"]);
    expect(inputs.every((input) => input.getAttribute("placeholder") === null)).toBe(true);
    const submit = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Submit",
    );
    expect(submit?.disabled).toBe(false);

    await act(async () => {
      setNativeInputValue(inputs[0], "");
    });
    expect(submit?.disabled).toBe(true);
    await act(async () => {
      setNativeInputValue(inputs[0], "Asia/Shanghai");
    });
    expect(submit?.disabled).toBe(false);

    await act(async () => {
      submit?.click();
    });

    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: {
          intent: "collect_input",
          answers: [
            { field_key: "timezone", value: "Asia/Shanghai" },
            { field_key: "currency", value: "CNY" },
          ],
          rejected: false,
          comment: "",
        },
      },
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("submits plaintext secrets only through the dashboard secret boundary", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_secret",
        title: "Credentials",
        body: "Provide credentials",
        submit_label: "",
        proposed_scope: "context",
        fields: [
          {
            key: "api_key",
            label: "API key",
            description: "",
            required: true,
          },
        ],
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });

    expect(container.querySelector(".agent-ask-meta")?.textContent).toBe("This work");

    const input = container.querySelector('input[type="password"]') as HTMLInputElement;
    await act(async () => {
      setNativeInputValue(input, "plaintext-value");
    });
    const buttons = Array.from(container.querySelectorAll("button"));
    expect(buttons.some((button) => button.textContent === "Reject")).toBe(false);
    const submit = buttons.find((button) => button.textContent === "Submit");
    await act(async () => {
      submit?.click();
    });

    expect(submitSecretInteractionResponse).toHaveBeenCalledWith(
      "job-1",
      {
        channel_id: "channel:group:planning",
        reply_to_message_id: "request-msg-1",
        scope: "context",
        answers: [{ field_key: "api_key", value: "plaintext-value" }],
        rejected: false,
        comment: "",
      },
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      expect.any(Function),
    );
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();

    await act(async () => {
      root.unmount();
    });
  });

  it("declines a secret request with an empty answer list", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: {
        intent: "collect_secret",
        title: "Credentials",
        body: "Provide credentials",
        submit_label: "",
        proposed_scope: "context",
        fields: [
          {
            key: "api_key",
            label: "API key",
            description: "",
            required: true,
          },
        ],
      },
    });

    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={event} footer={<small>time</small>} />);
    });
    const decline = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === t("chat.interactionCards.declineForm"),
    );
    await act(async () => {
      decline?.click();
    });

    expect(submitSecretInteractionResponse).toHaveBeenCalledWith(
      "job-1",
      {
        channel_id: "channel:group:planning",
        reply_to_message_id: "request-msg-1",
        scope: null,
        answers: [],
        rejected: true,
        comment: "",
      },
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      expect.any(Function),
    );

    await act(async () => {
      root.unmount();
    });
  });
});

describe("approval card decisions", () => {
  beforeEach(() => {
    submitChannelInteractionResponse.mockClear();
    reviewRecordedBlock.mockReset();
    reviewRecordedBlock.mockResolvedValue({ status: "ok", revision: 5, rule_id: "rule-1", writer_context_id: "ancestor-1" });
    readContextPermissions.mockReset();
    readContextPermissions.mockResolvedValue({ revision: 4, effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 4 }, permissions: { rules: [{ id: "rule-1", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null }] } }] });
  });

  function fileRequest(overrides: Record<string, unknown> = {}) {
    return buildEvent({
      interactionRequest: { goal_epoch: 0,
        intent: "approval",
        title: "Read the reports directory",
        permissions: [{boundaries:[],requirements:[{object:{namespace:"host",owner_context_id:null,kind:"filesystem",instance_id:"instance",path:"/srv/reports",extent:"directory"},level:"read"}],reason:"需要读取报表目录来生成月报"}],
        allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
        comment_placeholder: "",
        approve_label: "Allow for this task",
        always_label: "Allow continuing",
        deny_label: "Decline",
        ...overrides,
      },
    });
  }

  async function renderCard(event: ReturnType<typeof buildEvent>) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <InteractionCard
          context={interactionContext}
          event={event}
          footer={<small>time</small>}
        />,
      );
    });
    return { container, root };
  }

  it("says that an approval still runs after the code that asked has ended", async () => {
    const note = "The code that asked has ended. If you allow this, it still runs and the Agent reads the result.";
    const waiting = { state: "awaiting_response" as const, delivery_id: "", provider_message_id: "", error: null };
    const ended = await renderCard({ ...fileRequest(), interactionLifecycle: { ...waiting, asker: "code_ended" } });
    expect(ended.container.textContent).toContain(note);
    expect(ended.container.querySelector(".approval-actions button[data-decision]")).not.toBeNull();
    const still = await renderCard({ ...fileRequest(), interactionLifecycle: waiting });
    expect(still.container.textContent).not.toContain(note);
    await act(async () => { ended.root.unmount(); still.root.unmount(); });
  });

  it.each([
    ["code_ended", "only that code could use this. Nothing was done."],
    ["taken_back", "The Agent no longer asks for this. Nothing was done."],
  ] as const)("says why an approval closed when it is %s", async (asker, reason) => {
    const { container, root } = await renderCard({ ...fileRequest(), interactionLifecycle: { state: "unanswerable", delivery_id: "", provider_message_id: "", error: null, asker } });
    expect(container.textContent).toContain(reason);
    expect(container.querySelector(".approval-actions")).toBeNull();
    await act(async () => root.unmount());
  });

  it("renders the approval card in the final single-card hierarchy", async () => {
    const { container, root } = await renderCard(fileRequest({ title: null }));

    const status = container.querySelector(".agent-ask-status");
    expect(container.querySelector(".agent-ask-title")?.textContent?.trim().endsWith("?")).toBe(true);
    expect(status?.querySelector(".agent-ask-reason")?.textContent).toBe("需要读取报表目录来生成月报");
    expect(status?.querySelector(".approval-scope")?.textContent).toContain("/srv/reports");
    expect(container.querySelector(".agent-ask-heading")).not.toBeNull();
    expect([...container.querySelectorAll<HTMLButtonElement>(".approval-actions button[data-decision]")].map(button => button.dataset.decision)).toEqual(["approve", "always", "deny"]);
    expect(container.querySelector(".agent-ask-authority")).toBeNull();
    expect(notePanel(container)?.open).toBe(false);

    await act(async () => root.unmount());
  });

  it.each([Locale.EN, Locale.ZH_CN])("reads a plugin install as the plugin and hides its internal identity in %s", async (locale) => {
    setLocale(locale);
    const context = "c".repeat(64);
    const permission = { boundaries: ["plugin-change"], reason: "Installing or enabling a plugin", requirements: [{ level: "read_write", object: { kind: "plugin_binding", instance_id: "local", context_id: context, package_name: "ledger_book" } }], plugin: { action: "install", display_name: "Ledger Book", description: "Keeps a small double-entry ledger", version: "0.1.0", source: "workspace", content_digest: "ab".repeat(32) } };
    const { container, root } = await renderCard(fileRequest({ title: null, permissions: [permission] }));
    const card = container.textContent ?? "";
    expect(container.querySelector(".agent-ask-title")?.textContent).toContain("Ledger Book");
    expect(card).toContain("Keeps a small double-entry ledger");
    expect(card).toContain("0.1.0");
    const visible = container.cloneNode(true) as HTMLElement;
    visible.querySelectorAll(".plugin-request-details").forEach(node => node.remove());
    expect(visible.textContent).not.toContain("ledger_book");
    expect(visible.textContent).not.toContain(context);
    expect(container.querySelector(".approval-scope")).toBeNull();
    expect(container.querySelector(".access-badge")).toBeNull();
    expect([...container.querySelectorAll<HTMLButtonElement>(".approval-actions button[data-decision]")].map(button => button.dataset.decision)).toEqual(["approve", "always", "deny"]);
    setLocale(Locale.EN);
    await act(async () => root.unmount());
    container.remove();
  });

  // Located by decision rather than by copy, so the assertions hold in either locale.
  function optionFor(container: ParentNode, decision: string): HTMLElement | null {
    return container.querySelector<HTMLElement>(
      `button[data-decision="${decision}"]`,
    );
  }

  it("renders an answered approval without its response as one row", async () => {
    const { container, root } = await renderCard({
      ...fileRequest({ title: null }),
      interactionLifecycle: { state: "answered", delivery_id: "", provider_message_id: "", error: null },
    });
    expect(container.querySelector(".approval-decision")?.textContent).toContain("/srv/reports");
    expect(container.querySelector(".agent-ask-actions")).toBeNull();
    await act(async () => root.unmount());
    container.remove();
  });

  it.each(["approve", "always", "deny"] as const)("submits %s to the exact owning request", async (decision) => {
    const { container, root } = await renderCard(fileRequest());
    await act(async () => optionFor(container, decision)?.click());
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(
      expect.anything(), "job-1", "channel:group:planning",
      { reply_to_message_id: "request-msg-1", response: { intent: "approval", decision, comment: "", rule_changes: [], ...(decision === "deny" ? { termination: "deny" } : {}) } },
    );
    expect([...container.querySelectorAll<HTMLButtonElement>(".approval-actions button[data-decision]")].every(button => button.disabled)).toBe(true);
    await act(async () => root.unmount());
  });

  it.each(["approve", "always", "deny"] as const)("opens the recorded %s requirements, reason, note and time", async (decision) => {
    const parent = fileRequest();
    const event = buildEvent({ messageKind: "response", messageId: "response-1", replyToMessageId: parent.messageId, interactionRequest: null,
      interactionResponse: { intent: "approval", decision, comment: "Keep the original target", rule_changes: [] },
      interactionLifecycle: { state: "answered", delivery_id: "delivery", provider_message_id: "response-1", error: null },
    });
    const container = document.createElement("div"), root = createRoot(container);
    await act(async () => root.render(<InteractionReplyCard duplicateResponseIds={[]} event={event} parent={parent} footer={null} />));
    const disclosure = container.querySelector<HTMLButtonElement>(".approval-decision");
    expect(disclosure?.getAttribute("aria-expanded")).toBe("false");
    expect(disclosure?.querySelector("time")?.textContent).toBe(event.sentAtLabel);
    await act(async () => disclosure?.click());
    expect(disclosure?.getAttribute("aria-expanded")).toBe("true");
    const detail = document.getElementById(disclosure?.getAttribute("aria-controls") ?? "") ?? container.querySelector(".approval-decision-detail");
    expect(detail?.textContent).toContain("/srv/reports");
    expect(detail?.textContent).toContain("需要读取报表目录来生成月报");
    expect(detail?.textContent).toContain("Keep the original target");
    expect(detail?.textContent).toContain(t(decision === "deny" ? "chat.interactionCards.approvalDecision.declineEffect" : decision === "always" ? "personal.permissionLifetimes.continuing" : "personal.permissionLifetimes.task"));
    await act(async () => root.unmount());
  });

  it("preserves an authored request title", async () => {
    const { container, root } = await renderCard(fileRequest({ title: "Review the monthly report inputs" }));
    expect(container.querySelector(".agent-ask-title")?.textContent).toBe("Review the monthly report inputs");
    await act(async () => root.unmount());
  });

  it("distinguishes a policy answer without inventing an operator lifetime", async () => {
    const parent = fileRequest();
    const event = buildEvent({ messageKind: "response", messageId: "response-1", replyToMessageId: parent.messageId, interactionRequest: null,
      interactionResponse: { intent: "approval", decision: "approve", comment: "", rule_changes: [] }, interactionDecision: { answeredByPolicy: true },
    });
    const container = document.createElement("div"), root = createRoot(container);
    await act(async () => root.render(<InteractionReplyCard duplicateResponseIds={[]} event={event} parent={parent} footer={null} />));
    const disclosure = container.querySelector<HTMLButtonElement>(".approval-decision");
    expect(disclosure?.textContent).toContain(t("chat.interactionCards.approvalDecision.allowedByPolicy"));
    await act(async () => disclosure?.click());
    expect([...container.querySelectorAll(".approval-decision-detail dt")].map(term => term.textContent)).not.toContain(t("chat.interactionCards.approvalDecision.lifetime"));
    await act(async () => root.unmount());
  });

  it("keeps every canonical requirement visible without substituting its target", async () => {
    const { container, root } = await renderCard(fileRequest({ permissions: [{ boundaries: [], reason: "Read inputs and contact the service", requirements: [
      { object: {namespace:"host",owner_context_id:null, kind: "filesystem", instance_id: "instance", path: "/srv/inputs", extent: "directory" }, level: "read" },
      { object: { kind: "network_endpoint", instance_id: "instance", namespace: "host", host: "api.example.com", port: 8443 }, level: "read_write" },
    ] }] }));
    expect(container.querySelector(".approval-scope")?.textContent).toContain("/srv/inputs");
    expect(container.querySelector(".approval-scope")?.textContent).toContain("api.example.com");
    expect(container.querySelector(".approval-scope")?.textContent).toContain("8443");
    await act(async () => root.unmount());
  });

  const mailbox = {
    kind: "messaging_account" as const,
    instance_id: "instance",
    platform: "email",
    profile_name: "vendor",
    account_identity: `${"vendor-owner".repeat(12)}@example.test`,
    service_identity: "mailbox",
    owner: { scope: "context" as const, owner_id: "job-1" },
  };

  function blockedRequest(broader = false) {
    return fileRequest({
      title: null,
      permissions: [{ boundaries: [], reason: "Connect the mailbox", requirements: [{ object: mailbox, level: "read_write" }] }],
      blocks: [{
        rule_id: "rule-1",
        writer_context_id: "ancestor-1",
        writer_revision: 4,
        object: mailbox,
        level: "none",
        lifetime: "continuing",
        broader,
        requesting_context_id: "job-1",
      }],
    });
  }

  it("replaces a recorded refusal instead of granting over it", async () => {
    const { container, root } = await renderCard(blockedRequest());
    expect(container.textContent).toContain("ancestor-1");
    expect(container.textContent).toContain(mailbox.account_identity);
    expect(optionFor(container, "deny")?.textContent).toBe(t("chat.interactionCards.keepBlocked"));
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(
      expect.anything(), "job-1", "channel:group:planning",
      { reply_to_message_id: "request-msg-1", response: { intent: "approval", decision: "always", comment: "", rule_changes: [{ acknowledged_broader: false, expected_revision: 4, level: "read_write", lifetime: "continuing", rule_id: "rule-1", writer_context_id: "ancestor-1" }] } },
    );
    await act(async () => root.unmount());
  });

  it("keeps a wider refusal until the operator accepts its reach", async () => {
    const { container, root } = await renderCard(blockedRequest(true));
    expect(optionFor(container, "always")?.hasAttribute("disabled")).toBe(true);
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    const acknowledgement = container.querySelector<HTMLInputElement>(".approval-acknowledge input");
    expect(acknowledgement).not.toBeNull();
    await act(async () => acknowledgement?.click());
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(
      expect.anything(), "job-1", "channel:group:planning",
      expect.objectContaining({ response: expect.objectContaining({ decision: "always", rule_changes: [expect.objectContaining({ acknowledged_broader: true, lifetime: "continuing", level: "read_write" })] }) }),
    );
    await act(async () => root.unmount());
  });

  it("says that a question nobody confirmed may have arrived", async () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(<InteractionCard context={interactionContext} event={buildEvent({ interactionLifecycle: { state: "delivery_failed", delivery_id: "delivery-1", provider_message_id: "", error: { category: "timeout", detail: "the provider did not answer", possibly_delivered: true } } })} footer={<small>time</small>} />);
    });
    expect(container.textContent).toContain("may or may not have been delivered (timeout): the provider did not answer");
    expect(container.textContent).not.toContain("Delivery failed");
    await act(async () => root.unmount());
  });

  it("says that an approval nobody confirmed may have arrived", async () => {
    const event = { ...fileRequest(), interactionLifecycle: { state: "delivery_failed" as const, delivery_id: "cut-delivery", provider_message_id: "", error: { category: "timeout", detail: "the provider did not answer", possibly_delivered: true } } };
    const { container, root } = await renderCard(event);
    expect(container.querySelector(".failure-note")?.textContent).toContain("may or may not have been delivered");
    await act(async () => root.unmount());
  });

  it("can answer the canonical approval when its native notification failed", async () => {
    const request = fileRequest();
    const event = { ...request, interactionLifecycle: { state: "delivery_failed" as const, delivery_id: "failed-delivery", provider_message_id: "", error: { category: "transport", detail: "The connected carrier is offline", possibly_delivered: false } } };
    const { container, root } = await renderCard(event);
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    await act(async () => root.unmount());
  });

  it("shows a changed rule and requires a fresh acknowledged choice", async () => {
    readContextPermissions.mockResolvedValue({ revision: 9, effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 9 }, permissions: { rules: [{ id: "rule-1", object: mailbox, level: "read", lifetime: "task", goal_epoch: 0 }] } }] });
    const { container, root } = await renderCard(blockedRequest(true));
    await act(async () => container.querySelector<HTMLInputElement>(".approval-acknowledge input")?.click());
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    expect(container.querySelector<HTMLInputElement>(".approval-acknowledge input")?.checked).toBe(false);
    expect(container.querySelector(".failure-note")).toBeNull();
    await act(async () => container.querySelector<HTMLInputElement>(".approval-acknowledge input")?.click());
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(expect.anything(), "job-1", "channel:group:planning", expect.objectContaining({ response: expect.objectContaining({ rule_changes: [expect.objectContaining({ expected_revision: 9, lifetime: "continuing", level: "read_write", acknowledged_broader: true })] }) }));
    await act(async () => root.unmount());
  });

  it("uses the current writer revision for an unchanged blocking rule", async () => {
    const request = blockedRequest();
    readContextPermissions.mockResolvedValue({ revision: 9, effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 9 }, permissions: { rules: [{ id: "rule-1", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null }] } }] });
    const { container, root } = await renderCard(request);
    await act(async () => optionFor(container, "always")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(expect.anything(), "job-1", "channel:group:planning", expect.objectContaining({ response: expect.objectContaining({ rule_changes: [expect.objectContaining({ writer_context_id: "ancestor-1", rule_id: "rule-1", expected_revision: 9 })] }) }));
    await act(async () => root.unmount());
  });

  it("keeps a blocked refusal without storing a grant", async () => {
    const { container, root } = await renderCard(blockedRequest());
    await act(async () => optionFor(container, "deny")?.click());
    expect(submitChannelInteractionResponse).toHaveBeenLastCalledWith(
      expect.anything(), "job-1", "channel:group:planning",
      { reply_to_message_id: "request-msg-1", response: { intent: "approval", decision: "deny", comment: "", rule_changes: [], termination: "keep_blocked" } },
    );
    await act(async () => root.unmount());
  });

  it("does not mark a policy explanation as pending work", async () => {
    const { container, root } = await renderCard(fileRequest({ waits_for_decision: false }));
    expect(container.querySelector("[data-chat-bubble-pending]")).toBeNull();
    expect(optionFor(container, "always")).toBeNull();
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    const review = [...container.querySelectorAll("button")].find(button => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    readContextPermissions.mockResolvedValueOnce({ revision: 4, effective_scopes: [] });
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("offers no later rule for a refused request that could only be allowed once", async () => {
    const { container, root } = await renderCard(fileRequest({ waits_for_decision: false, allow_task: false, allow_always: false }));
    expect([...container.querySelectorAll("button")].map((button) => button.textContent)).not.toContain(t("chat.interactionCards.reviewRefusal"));
    expect(container.textContent).not.toContain(t("chat.interactionCards.reviewFutureOnly"));
    await act(async () => root.unmount());
  });

  it("reviews a recorded denial in place and shows a stale revision", async () => {
    const parent = blockedRequest();
    const event = buildEvent({ messageKind: "response", messageId: "response-1", replyToMessageId: parent.messageId, interactionRequest: null,
      interactionResponse: { intent: "approval", decision: "deny", comment: "", rule_changes: [] },
      interactionLifecycle: { state: "answered", delivery_id: "delivery", provider_message_id: "response-1", error: null },
    });
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<InteractionReplyCard context={interactionContext} duplicateResponseIds={[]} event={event} parent={parent} footer={null} />));
    const review = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    reviewRecordedBlock.mockRejectedValueOnce(new Error("Permission rule revision is stale"));
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(container.textContent).toContain("Permission rule revision is stale");
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({
      channel_id: parent.channel,
      request_message_id: parent.messageId,
      change: expect.objectContaining({ rule_id: "rule-1", expected_revision: 4, level: "read_write", lifetime: "continuing" }),
    }), expect.anything(), expect.anything());
    await act(async () => root.unmount());
  });

  function deniedReply(parent: ReturnType<typeof buildEvent>, termination: "cancel" | "keep_blocked" = "cancel") {
    return buildEvent({
      messageKind: "response",
      messageId: "response-1",
      replyToMessageId: parent.messageId,
      interactionRequest: null,
      interactionResponse: { intent: "approval", decision: "deny", comment: "", rule_changes: [], termination },
      interactionLifecycle: { state: "answered", delivery_id: "delivery", provider_message_id: "response-1", error: null },
    });
  }

  async function renderReply(parent: ReturnType<typeof buildEvent>, termination: "cancel" | "keep_blocked" = "cancel") {
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<InteractionReplyCard context={interactionContext} duplicateResponseIds={[]} event={deniedReply(parent, termination)} parent={parent} footer={null} />));
    return { container, root };
  }

  it("keeps a historical review answerable after its shown rule changes", async () => {
    const { container, root } = await renderReply(blockedRequest(), "keep_blocked");
    const review = [...container.querySelectorAll("button")].find(button => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    readContextPermissions.mockResolvedValue({ revision: 9, effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 9 }, permissions: { rules: [{ id: "rule-1", object: mailbox, level: "read", lifetime: "task", goal_epoch: 0 }] } }] });
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).not.toHaveBeenCalled();
    expect(container.querySelector(".failure-note")).toBeNull();
    expect(container.querySelector("[role=status]")).not.toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenCalledTimes(1);
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({ change: expect.objectContaining({ expected_revision: 9, level: "read_write", lifetime: "continuing" }) }), expect.anything(), expect.anything());
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("reconsiders a denied missing grant without reopening the stopped attempt", async () => {
    const parent = fileRequest({ permissions: [{ boundaries: [], reason: "Connect the mailbox", requirements: [{ object: mailbox, level: "read" }] }] });
    const { container, root } = await renderReply(parent, "cancel");
    expect(container.textContent).toContain(mailbox.account_identity);
    const review = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    readContextPermissions.mockResolvedValueOnce({ revision: 3, effective_scopes: [] });
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=approve]")?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({
      channel_id: parent.channel,
      request_message_id: parent.messageId,
      grant: expect.objectContaining({ object: mailbox, level: "read", lifetime: "task", expected_revision: 3 }),
    }), expect.anything(), expect.anything());
    expect(reviewRecordedBlock.mock.lastCall?.[1]).not.toHaveProperty("change");
    expect(submitChannelInteractionResponse).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("keeps every blocker visible and uses the refreshed revision for the next choice", async () => {
    const channel = { kind: "channel" as const, instance_id: "instance", context_id: "job-1", channel_id: "channel:group:planning" };
    const parent = fileRequest({
      permissions: [{ boundaries: [], reason: "Use the mailbox and the channel", requirements: [
        { object: mailbox, level: "read" },
        { object: channel, level: "read" },
      ] }],
      blocks: [
        { rule_id: "rule-mail", writer_context_id: "job-1", writer_revision: 2, object: mailbox, level: "none", lifetime: "continuing", broader: false, requesting_context_id: "job-1" },
        { rule_id: "rule-channel", writer_context_id: "job-1", writer_revision: 2, object: channel, level: "none", lifetime: "continuing", broader: true, requesting_context_id: "job-1" },
      ],
    });
    const { container, root } = await renderReply(parent, "keep_blocked");
    const review = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    expect(container.querySelectorAll("[data-review=always]")).toHaveLength(2);
    readContextPermissions.mockResolvedValue({
      revision: 6,
      effective_scopes: [{ origin: { context_id: "job-1", revision: 6 }, permissions: { rules: [
        { id: "rule-mail", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null },
        { id: "rule-channel", object: channel, level: "none", lifetime: "continuing", goal_epoch: null },
      ] } }],
    });
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(container.querySelectorAll("[data-review=always]")).toHaveLength(1);
    expect(container.textContent).toContain(channel.channel_id);
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({
      change: expect.objectContaining({ rule_id: "rule-mail", expected_revision: 6 }),
    }), expect.anything(), expect.anything());
    const acknowledgement = container.querySelector<HTMLInputElement>(".approval-acknowledge input");
    await act(async () => acknowledgement?.click());
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({
      change: expect.objectContaining({ rule_id: "rule-channel", expected_revision: 6, acknowledged_broader: true }),
    }), expect.anything(), expect.anything());
    await act(async () => root.unmount());
  });

  it("keeps a separate decision for same-id rules owned by different workspaces", async () => {
    const first = { rule_id: "same-rule", writer_context_id: "ancestor-a", writer_revision: 4, object: mailbox, level: "none" as const, lifetime: "continuing" as const, broader: true, requesting_context_id: "job-1" };
    const second = { ...first, writer_context_id: "ancestor-b", writer_revision: 7 };
    const parent = fileRequest({ permissions: [{ boundaries: [], reason: "Use the named account", requirements: [{ object: mailbox, level: "read_write" }] }], blocks: [first, second] });
    const { container, root } = await renderReply(parent, "keep_blocked");
    const review = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    expect(container.textContent).toContain("ancestor-a");
    expect(container.textContent).toContain("ancestor-b");
    readContextPermissions.mockResolvedValue({ revision: 0, effective_scopes: [
      { origin: { context_id: "ancestor-a", revision: 4 }, permissions: { rules: [{ id: "same-rule", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null }] } },
      { origin: { context_id: "ancestor-b", revision: 7 }, permissions: { rules: [{ id: "same-rule", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null }] } },
    ] });
    const acknowledgements = container.querySelectorAll<HTMLInputElement>(".approval-acknowledge input");
    await act(async () => acknowledgements[0]?.click());
    const choices = container.querySelectorAll<HTMLButtonElement>("[data-review=always]");
    expect(choices[0]?.disabled).toBe(false);
    expect(choices[1]?.disabled).toBe(true);
    await act(async () => choices[0]?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({ change: expect.objectContaining({ writer_context_id: "ancestor-a", rule_id: "same-rule", expected_revision: 4 }) }), expect.anything(), expect.anything());
    expect(container.querySelectorAll("[data-review=always]")).toHaveLength(1);
    await act(async () => container.querySelector<HTMLInputElement>(".approval-acknowledge input")?.click());
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({ change: expect.objectContaining({ writer_context_id: "ancestor-b", rule_id: "same-rule", expected_revision: 7 }) }), expect.anything(), expect.anything());
    await act(async () => root.unmount());
  });

  it("refuses a stale rule whose object no longer matches the card", async () => {
    const parent = blockedRequest();
    const { container, root } = await renderReply(parent, "keep_blocked");
    const review = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefusal"));
    await act(async () => review?.click());
    readContextPermissions.mockResolvedValueOnce({
      revision: 4,
      effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 8 }, permissions: { rules: [
        { id: "rule-1", object: { ...mailbox, profile_name: "other-profile" } },
      ] } }],
    });
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).not.toHaveBeenCalled();
    expect(container.querySelector<HTMLButtonElement>("[data-review=always]")?.hasAttribute("disabled")).toBe(true);
    readContextPermissions.mockResolvedValue({
      revision: 9,
      effective_scopes: [{ origin: { context_id: "ancestor-1", revision: 9 }, permissions: { rules: [
        { id: "rule-1", object: mailbox, level: "none", lifetime: "continuing", goal_epoch: null },
      ] } }],
    });
    const refresh = [...container.querySelectorAll("button")].find((button) => button.textContent === t("chat.interactionCards.reviewRefresh"));
    await act(async () => refresh?.click());
    expect(container.querySelector<HTMLButtonElement>("[data-review=always]")?.hasAttribute("disabled")).toBe(false);
    await act(async () => container.querySelector<HTMLButtonElement>("[data-review=always]")?.click());
    expect(reviewRecordedBlock).toHaveBeenLastCalledWith("job-1", expect.objectContaining({
      change: expect.objectContaining({ rule_id: "rule-1", expected_revision: 9, level: "read_write" }),
    }), expect.anything(), expect.anything());
    await act(async () => root.unmount());
  });

  it("keeps an optional message collapsed until requested", async () => {
    const { container, root } = await renderCard(fileRequest());

    expect(notePanel(container)?.open).toBe(false);
    await act(async () => toggleNote(container));
    expect(container.querySelector("textarea")).not.toBeNull();

    await act(async () => root.unmount());
  });


});

describe("an unanswerable request", () => {
  // The owning task ended before anyone replied. The submit path would refuse
  // the response, so the card must not offer to send one.
  it("shows why it closed and offers no way to answer", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const event = buildEvent({
      interactionRequest: { goal_epoch: 0,
        intent: "approval",
        title: "Read the reports directory",
        permissions: [{boundaries:[],requirements:[{object:{kind:"context",instance_id:"instance",context_id:"shared-work"},level:"read_write"}],reason:"needs the manifest"}],
        allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
        comment_placeholder: "",
        approve_label: "Allow for this task",
        always_label: "Allow continuing",
        deny_label: "Decline",
      },
      interactionLifecycle: {
        state: "unanswerable",
        delivery_id: "",
        provider_message_id: "",
        error: null,
      },
    });

    await act(async () => {
      root.render(
        <InteractionCard
          context={interactionContext}
          event={event}
          footer={<small>time</small>}
        />,
      );
    });

    expect(container.querySelector(".agent-form-options")).toBeNull();
    expect(container.querySelector(".agent-ask-actions")).toBeNull();
    expect(container.querySelector("textarea")).toBeNull();
    // The conversation still shows that the agent asked.
    expect(container.textContent).toContain("Read the reports directory");
    expect(container.textContent).toContain("The code that asked is no longer running");

    await act(async () => root.unmount());
  });
});

describe("the declining answer of a confirmation is always No", () => {
  afterEach(() => setLocale(Locale.EN));
  it.each([
    [null, "否"],
    [undefined, "否"],
    ["Cancel", "否"],
    ["Keep researching", "否"],
    ["", "否"],
  ])("shows No whatever label %j the request carries, on pending and settled cards", async (cancelLabel, expected) => {
    setLocale(Locale.ZH_CN);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const request = buildEvent({ interactionRequest: {
      intent: "confirmation", title: "Release review", body: "Publish the report?",
      cancel_label: cancelLabel, allow_comment: false, comment_placeholder: "",
    } });
    await act(async () => root.render(<InteractionCard context={interactionContext} event={request} footer={null} />));
    expect(container.querySelectorAll(".agent-ask-actions button")[1]?.textContent).toBe(expected);
    await act(async () => root.render(<InteractionReplyCard duplicateResponseIds={["response"]} event={buildEvent({
      interactionRequest: null, interactionResponse: { intent: "confirmation", confirmed: false, comment: "" },
      id: "response", messageId: "response", messageKind: "response", replyToMessageId: request.messageId,
    })} parent={request} footer={null} />));
    expect(container.querySelector(".agent-form-reply-item dd")?.textContent).toBe(expected);
    await act(async () => root.unmount());
  });
});

it("submits the localized default approval action without changing its canonical decision", async () => {
  setLocale(Locale.ZH_CN);
  const { t } = await import("@/infra/i18n/t");
  const container = document.createElement("div");
  const root = createRoot(container);
  const event = buildEvent({ interactionRequest: { goal_epoch: 0, intent: "approval", title: null, permissions: [{boundaries:[],requirements:[{object:{namespace:"host",owner_context_id:null,kind:"filesystem",instance_id:"instance",path:"/tmp/reports",extent:"directory"},level:"read"}],reason:"Read report"}], allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true, allow_comment: true, comment_placeholder: "", approve_label: "Allow for this task", always_label: "Allow continuing", deny_label: "Decline" } });
  await act(async () => root.render(<InteractionCard context={interactionContext} event={event} footer={null} />));
  const action = container.querySelector<HTMLButtonElement>(".agent-ask-actions button");
  expect(action?.textContent).toBe(t("chat.interactionCards.allowOnce"));
  await act(async () => action?.click());
  expect(submitChannelInteractionResponse).toHaveBeenCalledWith(expect.anything(), "job-1", expect.anything(), expect.objectContaining({ response: expect.objectContaining({ decision: "approve" }) }));
  await act(async () => root.unmount());
  setLocale(Locale.EN);
});

it.each(["confirmation", "choose_one"])("projects resolved system labels through the locale authority: %s", async title => {
  setLocale(Locale.ZH_CN);
  const { interactionTitle } = await import("@/infra/i18n/systemLabels");
  const { t } = await import("@/infra/i18n/t");
  const container = document.createElement("div"), root = createRoot(container);
  const event = buildEvent({ interactionRequest: { intent: "confirmation", title, body: "Recorded body", cancel_label: "Cancel", allow_comment: false, comment_placeholder: "" }, interactionLifecycle: { state: "answered", delivery_id: "delivery", provider_message_id: "response" } });
  try {
    await act(async () => root.render(<InteractionCard context={interactionContext} event={event} footer={null} />));
    const expected = t(title === "confirmation" ? "chat.interactionCards.confirmationRequestBadge" : "chat.interactionCards.chooseOneRequestBadge");
    expect(container.querySelector("details > summary")?.textContent).toBe(expected);
    expect(interactionTitle("User report / custom title")).toBe("User report / custom title");
  } finally { await act(async () => root.unmount()); setLocale(Locale.EN); }
});

describe("transient exact-request response drafts", () => {
  it("retains a selection across navigation and isolates another Message and API", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); const root = createRoot(container);
    const owner = { ...interactionContext, api: { ...interactionContext.api } };
    const event = buildEvent();
    const show = async (message = event, context = owner) => { await act(async () => root.render(<InteractionCard context={context} event={message} footer={null} />)); };
    await show();
    await act(async () => container.querySelector<HTMLInputElement>('input[type="radio"]')?.click());
    await act(async () => root.render(<p>Another work page</p>));
    await show();
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(true);
    await show({ ...event, messageId: "another-message" });
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(false);
    await show({ ...event, channel: "another-channel" });
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(false);
    await show({ ...event, interactionOwner: { context_id: "another-owner", inference_id: "run-1" } }, { ...owner, contextId: "another-owner" });
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(false);
    await show(event, { ...owner, api: { ...owner.api } });
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(false);
    await show();
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(true);
    await act(async () => root.unmount());
  });

  it("clears a retained selection when the canonical request resolves", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); const root = createRoot(container);
    const context = { ...interactionContext, api: { ...interactionContext.api } };
    const event = buildEvent();
    const show = async (message: ChannelChatEventViewModel) => { await act(async () => root.render(<InteractionCard context={context} event={message} footer={null} />)); };
    await show(event);
    await act(async () => container.querySelector<HTMLInputElement>('input[type="radio"]')?.click());
    if (event.interactionLifecycle === null) throw new Error("Missing canonical lifecycle");
    await show({ ...event, interactionLifecycle: { ...event.interactionLifecycle, state: "answered" } });
    await act(async () => root.render(null));
    await show(event);
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]')?.checked).toBe(false);
    await act(async () => root.unmount());
  });
});

it.each([false, true])("retains ordinary collected values but releases secret values on navigation (secret=%s)", async secret => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const context = { ...interactionContext, api: { ...interactionContext.api } };
  const request = secret
    ? { intent: "collect_secret" as const, title: "Credential", body: "Provide credential", submit_label: "", proposed_scope: "context" as const, fields: [{ key: "value", label: "Value", description: "", required: true }] }
    : { intent: "collect_input" as const, title: "Details", body: "Provide details", submit_label: "", fields: [{ key: "value", label: "Value", description: "", required: true, default: "", multiline: false }] };
  const event = buildEvent({ interactionRequest: request });
  const container = document.createElement("div"); const root = createRoot(container);
  const show = async () => { await act(async () => root.render(<InteractionCard context={context} event={event} footer={null} />)); };
  await show();
  const input = container.querySelector("input");
  if (input === null) throw new Error("Missing collection field");
  await act(async () => setNativeInputValue(input, "Unsubmitted value"));
  await act(async () => root.render(null));
  await show();
  expect(container.querySelector("input")?.value).toBe(secret ? "" : "Unsubmitted value");
  await act(async () => root.unmount());
});

it("retains an optional confirmation comment when the card is revisited", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const context = { ...interactionContext, api: { ...interactionContext.api } };
  const event = buildEvent({ interactionRequest: { intent: "confirmation", title: "Review", body: "Publish?", allow_comment: true, comment_placeholder: "Review notes", cancel_label: "Keep working" } });
  const container = document.createElement("div"); const root = createRoot(container);
  const show = async () => { await act(async () => root.render(<InteractionCard context={context} event={event} footer={null} />)); };
  await show();
  expect(notePanel(container)?.open).toBe(false);
  await act(async () => toggleNote(container));
  const textarea = container.querySelector("textarea");
  if (textarea === null) throw new Error("Missing optional comment");
  await act(async () => setNativeTextareaValue(textarea, "Preserve source links"));
  await act(async () => root.render(null));
  await show();
  expect(container.querySelector("textarea")?.value).toBe("Preserve source links");
  await act(async () => root.unmount());
});

it.each(["title", "body", "distinct"] as const)("keeps choice questions named while consolidating exact duplicate %s copy", async placement => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const base = buildEvent();
  if (base.interactionRequest?.intent !== "choose_one") throw new Error("Expected a choice request");
  const request = base.interactionRequest;
  const question = placement === "title" ? request.title : placement === "body" ? request.body : request.question;
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<InteractionCard context={interactionContext} event={{ ...base, interactionRequest: { ...request, question } }} footer={null} />));
    expect(container.querySelector('[role="radiogroup"]')?.getAttribute("aria-label")).toBe(question);
    expect(container.querySelector(".agent-choice-question")?.textContent ?? null).toBe(placement === "distinct" ? question : null);
    expect(container.querySelectorAll('input[type="radio"]')).toHaveLength(request.options.length);
    expect(notePanel(container)?.open).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

describe.each([[Locale.EN, "Yes", "No"], [Locale.ZH_CN, "是", "否"]] as const)("confirmation answers in %s", (locale, yes, no) => {
  afterEach(() => setLocale(Locale.EN));
  it.each([[null, no], ["Keep them", no]])("offers Yes and No whatever declining label %j the request carries, each submitting its own confirmed value", async (cancelLabel, declining) => {
    setLocale(locale);
    for (const [index, confirmed] of [true, false].entries()) {
      submitChannelInteractionResponse.mockClear();
      const container = document.createElement("div"), root = createRoot(container);
      const request = { intent: "confirmation" as const, title: "Clean up", body: "Remove the drafts?", allow_comment: false, comment_placeholder: "", cancel_label: cancelLabel };
      try {
        await act(async () => root.render(<InteractionCard context={interactionContext} event={buildEvent({ interactionRequest: request })} footer={null} />));
        const buttons = container.querySelectorAll<HTMLButtonElement>(".agent-ask-actions > button");
        expect([...buttons].map(button => button.textContent)).toEqual([yes, declining]);
        expect(buttons[1]?.className).toContain("btn--secondary");
        await act(async () => buttons[index]?.click());
        expect(submitChannelInteractionResponse).toHaveBeenCalledWith(expect.anything(), "job-1", "channel:group:planning", { reply_to_message_id: "request-msg-1", response: { intent: "confirmation", confirmed, comment: "" } });
      } finally { await act(async () => root.unmount()); }
    }
  });
});

it("renders a short Markdown request and submits its optional note", async () => {
  submitChannelInteractionResponse.mockClear();
  const request = { intent: "confirmation" as const, title: "Procurement proposal", body: "Compare **three** suppliers.", allow_comment: true, comment_placeholder: "", cancel_label: "Cancel" };
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<InteractionCard context={interactionContext} event={buildEvent({ interactionRequest: request })} footer={null} />));
    expect(container.querySelector(".agent-ask-request-prose strong")?.textContent).toBe("three");
    expect(notePanel(container)?.open).toBe(false);
    await act(async () => toggleNote(container));
    const textarea = container.querySelector("textarea");
    if (textarea === null) throw new Error("Missing optional note");
    await act(async () => setNativeTextareaValue(textarea, "  Keep the source evidence  "));
    await act(async () => toggleNote(container));
    expect(notePanel(container)?.open).toBe(false);
    await act(async () => toggleNote(container));
    expect(container.querySelector("textarea")?.value).toBe("  Keep the source evidence  ");
    await act(async () => container.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
    expect(submitChannelInteractionResponse).toHaveBeenCalledWith(
      { url: expect.any(Function) },
      "job-1",
      "channel:group:planning",
      {
        reply_to_message_id: "request-msg-1",
        response: { intent: "confirmation", confirmed: true, comment: "Keep the source evidence" },
      },
    );
  } finally { await act(async () => root.unmount()); }
});

describe("collection request actions", () => {
  it.each(["collect_input", "collect_secret"] as const)("offers the response actions for %s", async intent => {
    const request = intent === "collect_input"
      ? { intent, title: "Details", body: "Provide details", submit_label: "Send details", fields: [{ key: "value", label: "Value", description: "", required: true, default: "", multiline: false }] }
      : { intent, title: "Credential", body: "Provide credential", submit_label: "Send credential", proposed_scope: "context" as const, fields: [{ key: "value", label: "Value", description: "", required: true }] };
    const container = document.createElement("div"), root = createRoot(container);
    try {
      await act(async () => root.render(<InteractionCard context={interactionContext} event={buildEvent({ interactionRequest: request })} footer={null} />));
      const [submit, decline] = container.querySelectorAll<HTMLButtonElement>(".agent-ask-actions > button");
      expect(submit?.textContent).toBe(request.submit_label);
      expect(submit?.disabled).toBe(true);
      expect(decline?.disabled).toBe(false);
    } finally { await act(async () => root.unmount()); }
  });

  it("declines a prefilled input request without sending its values, and submits them only on submit", async () => {
    const request = {
      intent: "collect_input" as const,
      title: "Release details",
      body: "Confirm the release details",
      submit_label: "",
      fields: [
        { key: "version", label: "Version", description: "", required: true, default: "2.4.0", multiline: false },
        { key: "channel", label: "Channel", description: "", required: false, default: "stable", multiline: false },
      ],
    };
    for (const action of ["decline", "submit"] as const) {
      submitChannelInteractionResponse.mockClear();
      const container = document.createElement("div"), root = createRoot(container);
      try {
        await act(async () => root.render(<InteractionCard context={interactionContext} event={buildEvent({ interactionRequest: request })} footer={null} />));
        const [submit, decline] = container.querySelectorAll<HTMLButtonElement>(".agent-ask-actions > button");
        expect(submit?.textContent).toBe(t("chat.interactionCards.submit"));
        expect(decline?.textContent).toBe(t("chat.interactionCards.declineForm"));
        expect(submit?.className).toContain("btn--primary");
        expect(decline?.className).toContain("btn--secondary");
        await act(async () => (action === "decline" ? decline : submit)?.click());
        expect(submitChannelInteractionResponse).toHaveBeenCalledTimes(1);
        expect(submitChannelInteractionResponse).toHaveBeenCalledWith(expect.anything(), "job-1", "channel:group:planning", {
          reply_to_message_id: "request-msg-1",
          response: action === "decline"
            ? { intent: "collect_input", answers: [], rejected: true, comment: "" }
            : { intent: "collect_input", answers: [{ field_key: "version", value: "2.4.0" }, { field_key: "channel", value: "stable" }], rejected: false, comment: "" },
        });
      } finally { await act(async () => root.unmount()); }
    }
  });
});
