import { Locale, setLocale } from "@/infra/i18n/locale";
import { afterEach, describe, expect, it } from "vitest";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { messageCopyText } from "./messageCopyText";

function event(
  overrides: Partial<ChannelChatEventViewModel>,
): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    channel: "channel-1",
    id: "event-1",
    interactionLifecycle: null,
    interactionRequest: null,
    interactionResponse: null,
    kind: "agent",
    messageId: "message-1",
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "A",
    senderKey: "task-1",
    senderKind: "task",
    senderName: "Agent",
    senderSourceLabel: null,
    sentAt: 1,
    sentAtLabel: "time",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    tagLabel: null,
    workItemIds: [],
    ...overrides,
  };
}

describe("messageCopyText", () => {
  it("projects a choice request in visible semantic order", () => {
    const text = messageCopyText(
      event({
        interactionRequest: {
          body: "Choose the deployment path.",
          intent: "choose_one",
          options: [
            { description: "", label: "Stable", preview: "", value: "stable" },
            { description: "", label: "Canary", preview: "", value: "canary" },
          ],
          question: "Which channel?",
          title: "Select release channel",
        },
      }),
    );

    expect(text).toBe(
      "Select release channel\nChoose the deployment path.\nWhich channel?\nStable\nCanary",
    );
  });

  it("projects a choice answered by typed text alone as the title and the text", () => {
    const request = event({
      messageId: "choice-request",
      interactionRequest: {
        body: "Choose the deployment path.",
        intent: "choose_one",
        options: [
          { description: "", label: "Stable", preview: "", value: "stable" },
          { description: "", label: "Canary", preview: "", value: "canary" },
        ],
        question: "Which channel?",
        title: "Select release channel",
      },
    });
    const typed = "the nightly channel";
    const text = messageCopyText(
      event({
        interactionResponse: { intent: "choose_one", selected_value: null, custom_text: typed },
        messageId: "choice-response",
        messageKind: "response",
        replyToMessageId: "choice-request",
      }),
      request,
    );

    expect(text?.split("\n")).toEqual(["Select release channel", typed]);
  });

  it("never projects secret request or response content", () => {
    const request = event({
      interactionRequest: {
        body: "Enter the deployment token.",
        fields: [
          {
            description: "",
            key: "token",
            label: "Token",
            required: true,
          },
        ],
        intent: "collect_secret",
        proposed_scope: "context",
        submit_label: "",
        title: "Deployment secret",
      },
    });
    const response = event({
      interactionResponse: {
        answers: [
          {
            field_key: "token",
            secret_name: "deployment-token", // pragma: allowlist secret
            secret_revision: "revision-1", // pragma: allowlist secret
          },
        ],
        comment: "",
        intent: "collect_secret",
        rejected: false,
      },
      replyToMessageId: request.messageId,
    });

    expect(messageCopyText(request)).toBeNull();
    expect(messageCopyText(response, request)).toBeNull();
  });
});

describe("confirmation answer copy", () => {
  afterEach(() => setLocale(Locale.EN));
  it.each([
    [null, "Release review\n否"],
    [undefined, "Release review\n否"],
    ["Cancel", "Release review\n否"],
    ["Keep researching", "Release review\n否"],
    ["", "Release review\n否"],
  ])("copies No whatever label %j the request carries", (cancelLabel, expected) => {
    setLocale(Locale.ZH_CN);
    const parent = event({ interactionRequest: {
      intent: "confirmation", title: "Release review", body: "Publish the report?",
      cancel_label: cancelLabel, allow_comment: false, comment_placeholder: "",
    } });
    expect(messageCopyText(event({ interactionResponse: { intent: "confirmation", confirmed: false, comment: "" }, replyToMessageId: parent.messageId }), parent)).toBe(expected);
  });
});
