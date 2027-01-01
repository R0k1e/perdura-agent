// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { ChannelThread } from "./ChannelThread";
import { t } from "@/infra/i18n/t";
import { Locale, setLocale } from "@/infra/i18n/locale";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path },
  }),
}));

function eventBase(overrides: Partial<ChannelChatEventViewModel>): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    id: "msg-1",
    kind: "agent",
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    interactionRequest: null,
    interactionResponse: null,
    senderAvatarLabel: "P",
    senderKey: "task:planner",
    senderKind: "task",
    senderName: "Planner",
    senderSourceLabel: null,
    sentAt: 1,
    sentAtLabel: "Jun 23, 10:00",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    workItemIds: [],
    tagLabel: null,
    channel: "channel:group:planning",
    messageId: "msg-1",
    ...overrides,
    interactionLifecycle: overrides.interactionLifecycle ?? (
      overrides.interactionRequest
        ? {
            state: "awaiting_response",
            delivery_id: "",
            provider_message_id: "",
            error: null,
          }
        : null
    ),
  };
}

describe("ChannelThread", () => {
  it("renders single-agent identity and user source labels", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            body: "Planner replied.",
          }),
          eventBase({
            body: "Need status.",
            id: "user-1",
            kind: "user",
            senderAvatarLabel: "Y",
            senderKey: "im:ui:home-1",
            senderKind: "ui",
            senderName: "You",
            senderSourceLabel: "Dashboard",
          }),
          eventBase({
            body: "Need status from Feishu.",
            id: "user-2",
            kind: "user",
            senderAvatarLabel: "AC",
            senderKey: "im:feishu:main:chat-7",
            senderKind: "im",
            senderName: "Alice Chen",
            senderSourceLabel: "Feishu",
          }),
        ]}

      />,
    );

    expect(markup).toContain("Planner");
    expect(markup).toContain("Dashboard");
    expect(markup).toContain("Feishu");
    expect(markup).toContain("Alice Chen");
    expect(markup).not.toContain("border-left");
    expect(markup).not.toContain("perdura-leaf-card");
    expect(markup).not.toContain("im:feishu:main:chat-7</span>");
  });

  it("renders multiple agent senders with headers on every row", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            id: "agent-1",
            body: "Planner replied.",
            senderAvatarLabel: "PL",
            senderKey: "task:planner",
            senderName: "Planner",
          }),
          eventBase({
            id: "agent-2",
            body: "Researcher replied.",
            senderAvatarLabel: "RS",
            senderKey: "task:researcher",
            senderName: "Researcher",
          }),
        ]}
      />,
    );

    expect(markup.match(/chat-bubble-sender-name/g)?.length ?? 0).toBe(2);
    expect(markup).toContain("Planner");
    expect(markup).toContain("Researcher");
  });

  // A message author pressed Enter; CommonMark would fold that into a space, because a
  // document author breaking a line means only that a paragraph was wrapped.
  it("keeps a line the agent broke onto its own line", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext} events={[eventBase({ body: "First line\nSecond line" })]} />,
    );

    expect(markup).toMatch(/First line<br\s*\/?>\s*Second line/);
    expect(markup).toMatch(/class="[^"]*\bchat-message-copy\b/);
  });

  it("renders an agent body as a formatted document, leaving the stored text intact", () => {
    const event = eventBase({
      body: "## Result\n\n- first\n- second\n\nSee `pyproject.toml`.",
    });
    const markup = renderToStaticMarkup(<ChannelThread interactionContext={interactionContext} events={[event]} />);

    expect(markup).toContain("<h2>Result</h2>");
    expect(markup.match(/<li>/g)).toHaveLength(2);
    expect(markup).toContain("<code>pyproject.toml</code>");
    expect(markup).not.toContain("## Result");
    // Rendering is a display projection: the row shows structure, the Message keeps
    // the text every other consumer — copy, delivery, the next Agent — still reads.
    expect(event.body).toBe("## Result\n\n- first\n- second\n\nSee `pyproject.toml`.");
  });

  it("renders a user body literally, marker characters and all", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[eventBase({ kind: "user", body: "try the *_internal_* flag" })]}
      />,
    );

    expect(markup).toContain("try the *_internal_* flag");
    expect(markup).not.toContain("<em>");
  });

  // The same characters under two senders. Nothing reads the body to decide.
  it("decides rendering by sender kind rather than by what the body looks like", () => {
    const body = "# looks like a heading";
    const asAgent = renderToStaticMarkup(<ChannelThread interactionContext={interactionContext} events={[eventBase({ body })]} />);
    const asUser = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext} events={[eventBase({ kind: "user", body })]} />,
    );

    expect(asAgent).toContain("<h1>looks like a heading</h1>");
    expect(asUser).toContain("# looks like a heading");
    expect(asUser).not.toContain("<h1>");
  });

  // Angle brackets in a message are characters an Agent wrote, not markup it authored.
  // They must stay inert, and must not take the surrounding prose down with them.
  it("shows markup written into a body as text, executing and dropping nothing", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[eventBase({ body: "<script>alert(1)</script> and <b>bold</b> stay" })]}
      />,
    );

    expect(markup).not.toContain("<script>");
    expect(markup).not.toContain("<b>bold</b>");
    expect(markup).toContain("&lt;script&gt;");
    expect(markup).toContain("and");
    expect(markup).toContain("stay");
  });

  it("renders no body element for an empty body while keeping its attachments", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            body: "",
            attachments: [
              { id: "att-1", kind: "file", meta: "12 KB", name: "report.pdf", url: "https://backend.example/ui-api/v1/contexts/job-1/resources/att-1" },
            ],
          }),
        ]}
      />,
    );

    expect(markup).not.toContain("markdown-block");
    expect(markup).toContain("report.pdf");
  });

  it("shows attachments beside the text bubble, and no bubble when there is no text", async () => {
    const attachment = { id: "att-1", kind: "file" as const, meta: "application/pdf", name: "report.pdf", url: "https://backend.example/ui-api/v1/contexts/job-1/resources/att-1" };
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[
            eventBase({ id: "with-text", messageId: "with-text", body: "See the report.", attachments: [attachment] }),
            eventBase({ id: "files-only", messageId: "files-only", body: "", attachments: [{ ...attachment, id: "att-2" }] }),
          ]}
        />,
      );
    });
    const rows = [...container.querySelectorAll<HTMLElement>(".chat-bubble-row")];
    expect(rows).toHaveLength(2);
    const [withText, filesOnly] = rows;
    expect(withText.querySelector(".chat-attachment-list")?.closest(".chat-bubble")).toBeNull();
    expect(withText.querySelectorAll(".chat-bubble")).toHaveLength(1);
    expect(withText.querySelector(".chat-attachment-list + .chat-bubble")).not.toBeNull();
    expect(filesOnly.querySelector(".chat-attachment-file-open")).not.toBeNull();
    expect(filesOnly.querySelectorAll(".chat-bubble")).toHaveLength(0);
    await act(async () => root.unmount());
  });

  // The path is handed over as written against the workdir root — not rewritten to
  // carry the Task identifier, which is what the target names instead.
  it("follows a relative link into the sending task's own workdir", async () => {
    const onJumpToSenderFile = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[eventBase({ body: "see [report](report.md)", senderContextId: "context-42", originatingCodeRun: { context_id: "context-42", inference_id: "run-42", code_run_id: "code-run-42" } })]}
          onJumpToSenderFile={onJumpToSenderFile}
        />,
      );
    });

    await act(async () => {
      container.querySelector<HTMLAnchorElement>(".markdown-block a")?.click();
    });

    expect(onJumpToSenderFile).toHaveBeenCalledWith({ context_id: "context-42", inference_id: "run-42", code_run_id: "code-run-42" }, "report.md");
    expect(container.querySelectorAll("button")).not.toContainEqual(expect.objectContaining({ textContent: "report.md" }));
    await act(async () => root.unmount());
  });

  it("leaves links outside the workdir inert without a local file connection", async () => {
    const onJumpToSenderFile = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[eventBase({ body: "[x](../../etc/passwd)", senderContextId: "context-42", originatingCodeRun: { context_id: "context-42", inference_id: "run-42", code_run_id: "code-run-42" } })]}
          onJumpToSenderFile={onJumpToSenderFile}
        />,
      );
    });

    await act(async () => {
      container.querySelector<HTMLAnchorElement>(".markdown-block a")?.click();
    });

    expect(onJumpToSenderFile).not.toHaveBeenCalled();
    expect(container.querySelector(".markdown-block a")).toBeNull();
    await act(async () => root.unmount());
  });

  it("leaves a relative link inert when no sending task is known", async () => {
    const onJumpToSenderFile = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[eventBase({ body: "[x](report.md)", senderContextId: null })]}
          onJumpToSenderFile={onJumpToSenderFile}
        />,
      );
    });

    expect(container.querySelector(".markdown-block a")).toBeNull();
    expect(onJumpToSenderFile).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("keeps a link that names a scheme external", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({ body: "[docs](https://example.com/a)", senderContextId: "context-42", originatingCodeRun: { context_id: "context-42", inference_id: "run-42", code_run_id: "code-run-42" } }),
        ]}
        onJumpToSenderFile={vi.fn()}
      />,
    );

    expect(markup).toContain('href="https://example.com/a"');
    expect(markup).toContain('target="_blank"');
  });

  it("opens the sender Context from its avatar", async () => {
    const onJumpToSenderContext = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[eventBase({ body: "done", senderContextId: "context-42", originatingCodeRun: { context_id: "context-42", inference_id: "run-42", code_run_id: "code-run-42" } })]}
          onJumpToSenderContext={onJumpToSenderContext}
        />,
      );
    });

    const avatar = container.querySelector<HTMLButtonElement>("button.chat-bubble-avatar");
    expect(avatar?.getAttribute("aria-label")).toBe("Open Context · Planner");
    await act(async () => avatar?.click());

    expect(onJumpToSenderContext).toHaveBeenCalledWith("context-42");
    await act(async () => root.unmount());
  });

  it("leaves the avatar decorative when no sending task is known", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[eventBase({ body: "done", senderContextId: null })]}
        onJumpToSenderContext={vi.fn()}
      />,
    );

    expect(markup).toContain('aria-hidden="true"');
    expect(markup).not.toContain("button class=\"chat-bubble-avatar\"");
  });

  it("renders CodeRun and multiple work-item navigation as icon controls that expose no raw id", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "code-run-7" },
            workItemIds: ["work:default-greeting:JOBHASH", "work:scope-code:JOBHASH"],
          }),
        ]}
        onJumpToOriginatingCodeRun={vi.fn()}
        onJumpToWorkItem={vi.fn()}
      />,
    );

    // Footer navigation converges on one icon-button treatment; the old pill is gone.
    expect(markup).toContain("chat-bubble-nav");
    expect(markup).not.toContain("chat-bubble-code-run-link");
    // The label is delivered via tooltip, not painted inline.
    expect(markup).toContain("data-tooltip");
    // No raw CodeRun id, work item id, job hash, or "work:" prefix is ever visible.
    expect(markup).not.toContain("code-run-7");
    expect(markup).not.toContain("JOBHASH");
    expect(markup).not.toContain("work:default-greeting");
    // Work IDs are opaque navigation identities. The presentation must not derive
    // operation names from their internal segments.
    expect(markup).not.toContain("default-greeting");
    expect(markup).not.toContain("scope-code");
  });

  it("labels a lone work-item control without any identifier", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "code-run-9" },
            workItemIds: ["work:default-greeting:JOBHASH"],
          }),
        ]}
        onJumpToOriginatingCodeRun={vi.fn()}
        onJumpToWorkItem={vi.fn()}
      />,
    );

    expect(markup).toContain("chat-bubble-nav");
    expect(markup).not.toContain("code-run-9");
    expect(markup).not.toContain("JOBHASH");
    // A single work item needs no operation name in its label.
    expect(markup).not.toContain("default-greeting");
  });

  it("exposes separate reply-history and Reply actions without raw identifiers", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            body: "Root",
            replySummaryCount: 3,
          }),
          eventBase({
            body: "Child",
            id: "child-1",
            messageId: "child-1",
            replyToMessageId: "msg-1",
            replyParent: {
              message_id: "msg-1",
              preview: "Root",
              sender_display_name: "Planner",
            },
          }),
        ]}
        onOpenReplyThread={vi.fn()}
        onReplyMessage={vi.fn()}
      />,
    );

    expect(markup.match(/data-tooltip="3 replies"/g)?.length).toBe(1);
    expect(markup.match(/data-tooltip="Reply history"/g)?.length ?? 0).toBe(0);
    expect(markup.match(/data-tooltip="Reply"/g)?.length).toBe(2);
    expect(markup).not.toContain("message-42");
  });

  it("opens reply history from a reply quote without binding the composer", async () => {
    const onOpenReplyThread = vi.fn();
    const onReplyMessage = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[
            eventBase({
              body: "Child",
              id: "child-1",
              messageId: "child-1",
              replyToMessageId: "parent-1",
              replyParent: {
                message_id: "parent-1",
                preview: "Approval request",
                sender_display_name: "Dashboard",
              },
            }),
          ]}
          onOpenReplyThread={onOpenReplyThread}
          onReplyMessage={onReplyMessage}
        />,
      );
    });

    await act(async () => {
      container.querySelector<HTMLButtonElement>(".chat-reply-quote-open")?.click();
    });

    expect(onOpenReplyThread).toHaveBeenCalledWith("parent-1");
    expect(onReplyMessage).not.toHaveBeenCalled();
    expect(container.querySelector('[data-tooltip="Reply history"]')).toBeNull();
    await act(async () => root.unmount());
  });

  it("hands the selected parent event to the separate Reply action", async () => {
    const onReplyMessage = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[eventBase({ messageId: "parent-1", id: "parent-1", body: "Parent" })]}
          onReplyMessage={onReplyMessage}
        />,
      );
    });

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-tooltip="Reply"]')?.click();
    });

    // The event, not its id: whoever binds it states the sender and body of what
    // is being answered, and only this renderer has them.
    expect(onReplyMessage).toHaveBeenCalledWith(
      expect.objectContaining({ body: "Parent", messageId: "parent-1" }),
    );
    await act(async () => root.unmount());
  });

  it("renders pending and receiving affordances only for user deliveries", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            id: "user-delivery",
            kind: "user",
            runInboxDeliveries: [
              { phase: "pending", contextId: "job-1", inferenceId: "task-1", runFailed: false },
              { phase: "consumed", contextId: "job-1", inferenceId: "task-2", runFailed: false },
            ],
          }),
        ]}
        onOpenReceivingInference={vi.fn()}
      />,
    );

    expect(markup).toContain("chat-bubble-delivery is-pending");
    expect(markup).toContain(t("chat.channelThread.deliveryPending"));
    expect(markup).toContain(t("chat.channelThread.openReceivingInference"));
    expect(markup).not.toContain("task-2");
  });

  it("says of a message nobody answers that it was not answered", () => {
    const shown = (isUnanswered: boolean) => renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[eventBase({ id: "lost", kind: "user", isUnanswered })]}
      />,
    );

    expect(shown(true)).toContain(t("chat.channelThread.unanswered"));
    expect(shown(false)).not.toContain(t("chat.channelThread.unanswered"));
  });

  it("passes the exact receiving Inference to navigation", async () => {
    const onOpenReceivingInference = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelThread interactionContext={interactionContext}
          events={[
            eventBase({
              id: "user-received",
              kind: "user",
              runInboxDeliveries: [
                { phase: "reserved", contextId: "job-1", inferenceId: "task-2", runFailed: false },
              ],
            }),
          ]}
          onOpenReceivingInference={onOpenReceivingInference}
        />,
      );
    });

    await act(async () => {
      container
        .querySelector<HTMLButtonElement>(
          `[data-tooltip="${t("chat.channelThread.openReceivingInference")}"]`,
        )
        ?.click();
    });

    expect(onOpenReceivingInference).toHaveBeenCalledWith("job-1", "task-2");
    await act(async () => root.unmount());
  });

  it("renders a request card on a non-task-ui channel without a job or task id", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({ interactionOwner: { context_id: "job-1", inference_id: "run-1" },
            id: "req-1",
            messageKind: "request",
            tagLabel: "request",
            channel: "channel:group:planning",
            messageId: "req-msg-1",
            interactionRequest: {goal_epoch:0,
              intent: "approval",
              title: "Approval needed",
              permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"shell.exec"}],
              allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
              allow_comment: true,
              comment_placeholder: "",
              approve_label: "Approve",
              always_label: "Always",
              deny_label: "Deny",
            },
          }),
        ]}
      />,
    );

    expect(markup).toContain("chat-bubble--interaction");
    expect(markup).toContain("shell.exec");
    // Request content is a card, never raw JSON text.
  });

  it("gives interaction requests the shared provenance and copy footer", () => {
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            id: "choice-request",
            messageId: "choice-request",
            originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "code-run-9" },
            workItemIds: ["work:verify-contract:JOBHASH"],
            interactionRequest: {
              intent: "choose_one",
              title: "Select release channel",
              body: "Choose the deployment path.",
              question: "Which channel?",
              options: [
                { label: "Stable", value: "stable", description: "", preview: "" },
                { label: "Canary", value: "canary", description: "", preview: "" },
              ],
            },
          }),
        ]}
        onJumpToOriginatingCodeRun={vi.fn()}
        onJumpToWorkItem={vi.fn()}
      />,
    );

    expect(markup).toContain("chat-bubble--interaction");
    expect(markup).toContain("chat-bubble-copy");
    expect(markup.match(/chat-bubble-nav/g)?.length).toBe(2);
    expect(markup).not.toContain("code-run-9");
    expect(markup).not.toContain("JOBHASH");
  });

  it("renders a submitted form with request labels on the responder side", () => {
    const request = eventBase({
      id: "input-request",
      messageId: "input-request",
      interactionRequest: {
        intent: "collect_input",
        title: "Release details",
        body: "Record the release destination.",
        fields: [{ key: "region", label: "Deployment region", description: "", required: true, multiline: false, default: "" }],
        submit_label: "",
      },
    });
    const response = eventBase({
      id: "input-response",
      messageId: "input-response",
      kind: "user",
      replyToMessageId: "input-request",
      senderName: "You",
      senderAvatarLabel: "Y",
      interactionResponse: {
        intent: "collect_input",
        answers: [{ field_key: "region", value: "eu-west" }],
        rejected: false,
        comment: "Use the EU region",
      },
    });

    const markup = renderToStaticMarkup(<ChannelThread interactionContext={interactionContext} events={[request, response]} />);

    expect(markup).toContain("Release details");
    expect(markup).toContain("Deployment region");
    expect(markup).toContain("eu-west");
    expect(markup).toContain("Use the EU region");
    expect(markup).toContain("chat-bubble-row--user");
    expect(markup).not.toContain("interaction_response");
  });

  it("renders a projected approval reply when the request is outside the loaded page", () => {
    const title = "Run the read-only release check.";
    const markup = renderToStaticMarkup(
      <ChannelThread interactionContext={interactionContext}
        events={[
          eventBase({
            body: "",
            id: "approval-response",
            kind: "user",
            messageId: "approval-response",
            replyToMessageId: "approval-request",
            replyParent: {
              message_id: "approval-request",
              preview: title,
              sender_display_name: "Dashboard",
            },
            senderAvatarLabel: "D",
            senderKey: "ui:dashboard",
            senderName: "Dashboard",
            interactionResponse: {
              intent: "approval",
              decision: "approve",
              comment: "Approved for this run",
              rule_changes: [],
            },
          }),
        ]}
      />,
    );

    expect(markup).toContain("approval-decision");
    expect(markup).not.toContain("invalidResponseTitle");
  });

  it.each([true, false])("presents the approved request once and keeps navigation with parent loaded=%s", async (parentLoaded) => {
    const title = "Approve creating the independent release monitor";
    const request = eventBase({
      id: "approval-request",
      messageId: "approval-request",
      interactionRequest: {goal_epoch:0,
        intent: "approval",
        title,
        always_label: "",
        approve_label: "",
        deny_label: "",
        comment_placeholder: "",
        permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"Create the requested monitor"}],
        allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
      },
      interactionLifecycle: { state: "answered", delivery_id: "", provider_message_id: "", error: null },
    });
    const response = eventBase({
      id: "approval-response",
      messageId: "approval-response",
      kind: "user",
      replyToMessageId: request.messageId,
      replyParent: { message_id: request.messageId, preview: title, sender_display_name: "Planner" },
      interactionResponse: { intent: "approval", decision: "approve", comment: "Proceed with this call", rule_changes: [] },
    });
    const container = document.createElement("div");
    const root = createRoot(container);
    const onOpenReplyThread = vi.fn();
    try {
      await act(async () => root.render(<ChannelThread interactionContext={interactionContext} events={parentLoaded ? [request, response] : [response]} onOpenReplyThread={onOpenReplyThread} />));
      const card = container.querySelector('[data-chat-message-id="approval-response"]');
      expect(container.querySelectorAll(".approval-decision")).toHaveLength(1);
      expect(container.querySelector('[data-chat-message-id="approval-request"]')).toBeNull();
      await act(async () => card?.querySelector<HTMLButtonElement>(".approval-decision")?.click());
      expect(card?.textContent).toContain("Proceed with this call");
      const requestLink = card?.querySelector<HTMLButtonElement>(`button[aria-label="${t("chat.channelThread.replyHistory")}"]`);
      expect(requestLink).not.toBeNull();
      await act(async () => requestLink?.click());
      expect(onOpenReplyThread).toHaveBeenCalledWith(request.messageId);
    } finally {
      await act(async () => root.unmount());
    }
  });
});

it.each(["confirmation", "approval"])("localizes a system reply quote for %s", (intent) => {
  setLocale(Locale.ZH_CN);
  try {
    const markup = renderToStaticMarkup(<ChannelThread events={[eventBase({
      body: "4", replyParent: {message_id: "request", preview: intent, sender_display_name: "Operator"},
    })]} />);
    const template = document.createElement("template");
    template.innerHTML = markup;
    const preview = template.content.querySelector(".chat-reply-quote-preview")?.textContent;
    expect(preview).toBe(t(intent === "confirmation" ? "chat.interactionCards.confirmationRequestBadge" : "chat.interactionCards.approvalRequestBadge"));
  } finally {
    setLocale(Locale.EN);
  }
});
