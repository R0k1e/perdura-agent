import { describe, expect, it } from "vitest";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import {
  ChannelMessageView,
  type ChannelMessageViewOutput,
} from "@/generated/ui/schemas";
import {
  formatChannelChatTime,
  parseChannelDataText,
  parseSerializedChannelMessage,
  pendingInteractionMessageIds,
  toChannelChatEvent,
  type ChannelChatEventViewModel,
} from "./channelChatViewModel";

function textMessage({
  channel = "channel-1",
  createdAt = 1_717_000_000,
  endpointId = "task:planner",
  endpointKind = "task",
  isUser = false,
  isOperator = false,
  messageId = "message-1",
  name = "communication.message_posted",
  senderName = "Planner",
  contextId = null,
  runInboxDeliveries = [],
  text = "Ready",
  transportLabel = null,
}: {
  channel?: string;
  createdAt?: number;
  endpointId?: string;
  endpointKind?: string;
  isUser?: boolean;
  isOperator?: boolean;
  messageId?: string;
  name?: string;
  senderName?: string;
  contextId?: string | null;
  runInboxDeliveries?: Array<{
    phase: "pending" | "reserved" | "consumed";
    code_run_id: string | null;
    context_id: string;
    inference_id: string;
    inference_failed: boolean;
  }>;
  text?: string;
  transportLabel?: string | null;
} = {}): ChannelMessageViewOutput {
  return ChannelMessageView.parse({
    channel,
    message_id: messageId,
    meta: {
      name,
      origin: null,
      sender_endpoint_id: endpointId,
      sender_name: senderName,
      sender_is_user: isUser,
      sender_identity: {
        endpoint_id: endpointId,
        endpoint_kind: endpointKind,
        display_name: senderName,
        transport_label: transportLabel,
        avatar_label: senderName.slice(0, 2).toUpperCase(),
        is_user: isUser,
        is_operator: isOperator,
        context_id: contextId,
      },
    },
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: runInboxDeliveries,
    created_at: createdAt,
  });
}

function interactionRequestMessage(): ChannelMessageViewOutput {
  return ChannelMessageView.parse({
    channel: "channel:group:planning",
    message_id: "request-1",
    meta: {
      name: "communication.interaction_requested",
      origin: null,
      sender_endpoint_id: "task:planner",
      sender_name: "Planner",
      sender_is_user: false,
      sender_identity: {
        endpoint_id: "task:planner",
        endpoint_kind: "task",
        display_name: "Planner",
        transport_label: null,
        avatar_label: "PL",
        is_user: false,
      },
    },
    data: {
      kind: "interaction_request",
      context_id: "owner",
      inference_id: "request-run",
      lifecycle: {
        state: "awaiting_response",
        delivery_id: "delivery-1",
        provider_message_id: "provider-message-1",
        error: null,
      },
      request: {
        intent: "choose_one",
        title: "Liability cap clarification needed",
        body: "Choose the contract position to continue.",
        question: "Which cap should we use?",
        options: [
          { value: "vendor_1x_fees", label: "Accept the vendor cap" },
          { value: "uncapped_indemnity", label: "Hold out" },
        ],
      },
    },
    attachments: [],
    inference_inbox_deliveries: [],
    created_at: 1_717_000_210,
  });
}

function interactionResponseMessage(): ChannelMessageViewOutput {
  return ChannelMessageView.parse({
    channel: "channel:group:planning",
    message_id: "response-1",
    meta: {
      name: "communication.interaction_responded",
      origin: null,
      sender_endpoint_id: "im:dashboard:default:task-1",
      sender_name: "You",
      sender_is_user: true,
      sender_identity: {
        endpoint_id: "im:dashboard:default:task-1",
        endpoint_kind: "im",
        display_name: "You",
        transport_label: "Dashboard",
        avatar_label: "Y",
        is_user: true,
      },
      reply_parent: {
        message_id: "request-1",
        sender_identity: { endpoint_id: "task:planner", endpoint_kind: "context", display_name: "Planner", avatar_label: "PL", is_user: false },
        preview: "Liability cap clarification needed",
      },
    },
    data: {
      kind: "interaction_response",
      response: {
        intent: "collect_input",
        answers: [{ field_key: "region", value: "eu-west" }],
        rejected: false,
        comment: "Use the EU region",
      },
    },
    attachments: [],
    inference_inbox_deliveries: [],
    created_at: 1_717_000_220,
  });
}

function toEvent(message: ChannelMessageViewOutput): ChannelChatEventViewModel {
  return toChannelChatEvent(message, {
    apiRootUrl: "http://localhost:8000",
    target: { connectionId: "connection-1", contextId: "owner", inferenceId: null },
  });
}

describe("channelChatViewModel", () => {
  it.each([[Locale.EN, "You"], [Locale.ZH_CN, "你"]] as const)("localizes the operator in %s rows and quotes without renaming external users", (locale, label) => {
    const previousLocale = getLocale();
    setLocale(locale);
    try {
      const operator = textMessage({ endpointKind: "im", senderName: "Operator", isUser: true, isOperator: true, transportLabel: "Dashboard" });
      const response = { ...operator, meta: { ...operator.meta, reply_parent: { message_id: "older", preview: "Earlier question", sender_identity: operator.meta.sender_identity } } };
      const event = toEvent(response);
      expect(event.senderName).toBe(label);
      expect(event.replyParent?.sender_display_name).toBe(label);
      expect(event.senderSourceLabel).toBeNull();
      expect(toEvent(textMessage({ endpointKind: "im", senderName: "Operator", isUser: true, transportLabel: "Feishu" })).senderName).toBe("Operator");
      expect(toEvent(textMessage({ endpointKind: "imported", senderName: "Alice Chen", isUser: true })).senderName).toBe("Alice Chen");
      expect(operator.meta.sender_identity.display_name).toBe("Operator");
    } finally { setLocale(previousLocale); }
  });

  it("uses persisted codeRun provenance and the authoritative codeRun work-item join", () => {
    const base = textMessage();
    const message = {
      ...base,
      meta: {
        ...base.meta,
        origin: { kind: "code_run" as const, context_id: "source", inference_id: "run-7", code_run_id: "code-run-7" },
      },
    };
    const event = toChannelChatEvent(message, {
      apiRootUrl: "http://localhost:8000",
      target: { connectionId: "connection-1", contextId: "owner", inferenceId: null },
      workItemIdsByCodeRunId: new Map([[JSON.stringify(["source", "run-7", "code-run-7"]), ["work-1", "work-2"]]]),
    });

    expect(event.originatingCodeRun).toEqual({ kind: "code_run" as const, context_id: "source", inference_id: "run-7", code_run_id: "code-run-7" });
    expect(event.workItemIds).toEqual(["work-1", "work-2"]);
  });

  it("keeps per-Inference deliveries separate from originating CodeRun", () => {
    const base = textMessage({
      endpointId: "im:dashboard:default:task-1",
      endpointKind: "im",
      isUser: true,
      runInboxDeliveries: [
        { phase: "pending", code_run_id: null, context_id: "owner", inference_id: "run-1", inference_failed: false },
        { phase: "reserved", code_run_id: "code-run-8", context_id: "owner", inference_id: "run-2", inference_failed: true },
      ],
    });
    const message = {
      ...base,
      meta: {
        ...base.meta,
        origin: { kind: "code_run" as const, context_id: "source", inference_id: "run-source", code_run_id: "code-run-authored" },
      },
    };

    const event = toEvent(message);

    expect(event.originatingCodeRun).toEqual({ kind: "code_run" as const, context_id: "source", inference_id: "run-source", code_run_id: "code-run-authored" });
    expect(event.runInboxDeliveries).toEqual([
      { phase: "pending", contextId: "owner", inferenceId: "run-1", runFailed: false },
      { phase: "reserved", contextId: "owner", inferenceId: "run-2", runFailed: true },
    ]);
  });

  it("builds attachment URLs from canonical Context and Resource identities", () => {
    const message = textMessage();
    const parsed = parseSerializedChannelMessage(
      JSON.stringify({
        ...message,
        attachments: [{
          resource_id: "resource-report",
          name: "report.pdf",
          media_type: "application/pdf",
        }],
      }),
    );

    expect(parsed).not.toBeNull();
    expect(toEvent(parsed!).attachments).toEqual([
      {
        id: "resource-report",
        kind: "file",
        meta: "application/pdf",
        name: "report.pdf",
        url: "http://localhost:8000/ui-api/v1/contexts/owner/resources/resource-report",
      },
    ]);
  });

  it("derives image presentation from authoritative attachment media type", () => {
    const parsed = ChannelMessageView.parse({
      ...textMessage(),
      attachments: [{
        resource_id: "resource-qr",
        name: "qr.svg",
        media_type: "image/svg+xml",
      }],
    });

    expect(toEvent(parsed).attachments).toEqual([
      expect.objectContaining({
        id: "resource-qr",
        kind: "image",
        meta: "image/svg+xml",
        name: "qr.svg",
      }),
    ]);
  });

  it("uses typed sender identity and preserves its transport label", () => {
    const event = toEvent(
      textMessage({
        endpointId: "im:feishu:main:chat-7",
        endpointKind: "im",
        isUser: true,
        senderName: "Alice Chen",
        transportLabel: "Feishu",
      }),
    );

    expect(event.kind).toBe("user");
    expect(event.senderKey).toBe("im:feishu:main:chat-7");
    expect(event.senderName).toBe("Alice Chen");
    expect(event.senderSourceLabel).toBe("Feishu");
  });

  it("carries the sender's Context so a body link and the avatar can resolve against it", () => {
    const fromTask = toEvent(
      textMessage({ endpointId: "task:planner", endpointKind: "task", contextId: "planner" }),
    );
    const fromKernel = toEvent(
      textMessage({ endpointId: "system:kernel", endpointKind: "system", senderName: "Perdura" }),
    );

    expect(fromTask.senderContextId).toBe("planner");
    expect(fromKernel.senderContextId).toBeNull();
  });

  it("projects a typed interaction request without request-id fallback", () => {
    const event = toEvent(interactionRequestMessage());

    expect(event.interactionRequest?.intent).toBe("choose_one");
    expect(event.interactionLifecycle?.state).toBe("awaiting_response");
    expect(event.body).toBe("Choose the contract position to continue.");
    expect(event.channel).toBe("channel:group:planning");
    expect(event.messageId).toBe("request-1");
  });

  it("projects a typed interaction response and resolves its request by reply_to", () => {
    const request = toEvent(interactionRequestMessage());
    const response = toEvent(interactionResponseMessage());

    expect(response.replyToMessageId).toBe("request-1");
    expect(response.interactionResponse).toEqual({
      intent: "collect_input",
      answers: [{ field_key: "region", value: "eu-west" }],
      rejected: false,
      comment: "Use the EU region",
    });
    expect(pendingInteractionMessageIds([request])).toEqual(["request-1"]);
    expect(pendingInteractionMessageIds([request, response])).toEqual([]);
  });

  it("rejects messages that do not satisfy the generated wire schema", () => {
    const canonical = textMessage();
    expect(
      parseSerializedChannelMessage(
        JSON.stringify({ ...canonical, meta: { name: "message" } }),
      ),
    ).toBeNull();
    expect(
      parseSerializedChannelMessage(
        JSON.stringify({
          channel: "channel-1",
          message_id: "legacy-payload",
          payload: JSON.stringify({ text: "legacy" }),
          sent_at: 1,
        }),
      ),
    ).toBeNull();
  });

  it("extracts text only through the discriminated data union", () => {
    expect(parseChannelDataText({ kind: "text", text: "hello" })).toBe("hello");
  });
});

// `formatChannelChatTime` used to call `new Date(value)` with no guard at
// all — a `0`-shaped upstream value rendered "Invalid Date" straight into
// the transcript. It now shares the same guarded, year-aware authority every
// other timestamp on the Dashboard renders through.
describe("formatChannelChatTime", () => {
  it("never lets an unrecorded millisecond instant reach the transcript as Invalid Date", () => {
    expect(formatChannelChatTime(0)).not.toContain("Invalid");
    expect(formatChannelChatTime(-1)).not.toContain("Invalid");
  });

  it("shows a year once the message crosses a year boundary", () => {
    const lastYearMillis = Date.UTC(new Date().getUTCFullYear() - 1, 0, 5, 9, 0, 0);
    expect(formatChannelChatTime(lastYearMillis)).toMatch(/\d{4}/);
  });

  it("shows no year for a message sent this year", () => {
    const thisYearMillis = Date.UTC(new Date().getUTCFullYear(), 0, 5, 9, 0, 0);
    expect(formatChannelChatTime(thisYearMillis)).not.toMatch(/\d{4}/);
  });
});

it.each(["answered", "unanswerable", "delivery_failed"] as const)("excludes canonical %s requests from pending attention without requiring loaded replies", (state) => {
  const request = toChannelChatEvent(interactionRequestMessage(), { apiRootUrl: "http://localhost", target: { connectionId: "local", contextId: "owner", inferenceId: null } });
  const historical = { ...request, interactionLifecycle: { state, delivery_id: "delivery-1", provider_message_id: "", error: null } };
  expect(pendingInteractionMessageIds([historical])).toEqual([]);
});
