import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { approvalTitle, interactionTitle, sandboxApprovalTitle } from "@/infra/i18n/systemLabels";
import { isPluginRequest } from "@/infra/i18n/pluginRequest";
import { ArrowBendUpLeft } from "@phosphor-icons/react";
import { useContext, useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { queryIsAnsweredBy } from "@/infra/query/keys";
import type { ApiClient } from "@/infra/platform/apiClient";
import { dashboardInteractionsRespond, dashboardInteractionsRespondSecret, readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet } from "@/generated/ui/client";
import { DashboardInteractionReply, type ApprovalResponseOutput, type AuthorizationBlockOutput } from "@/generated/ui/schemas";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { LayoutBadge } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RadioControl } from "@/primitives/RadioControl";
import { ApprovalDecisionRow, ApprovalScopeBlock, BlockingRule, BroaderAcknowledgement, RefusalReview, type RefusalReviewTarget } from "./ApprovalDecisionRow";
import { PluginRequestSummary } from "./PluginRequestSummary";
import { isSandboxApproval, SandboxApprovalCard, workspaceFolder, type SandboxApprovalAnswer } from "./SandboxApprovalCard";
import { blockKey, broaderAcknowledgementRequired, refreshedBlock, sameBlockAuthority, durationSentence, ruleChangesFor, type ApprovalChoice } from "./approvalAuthorization";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import type {
  ChannelChatEventViewModel,
  InteractionRequestView,
  InteractionResponseView,
} from "./channelChatViewModel";
import { ChatBubble } from "./ChatBubble";
import { useRetainFlowRowWhile } from "./flowRowRetention";
import { InteractionActions, interactionCommentToSend } from "./InteractionActions";
import { clearInteractionResponseDraft, emptyInteractionResponseDraft, interactionResponseIdentity, responseDraftKey, useInteractionResponseDraft } from "./interactionResponseDrafts";
import { senderAvatar } from "./senderAvatar";

export type InteractionContext = Readonly<{ contextId: string; api: ApiClient }>;

function submitInteractionResponse(
  api: ApiClient,
  contextId: string,
  event: ChannelChatEventViewModel,
  response: InteractionResponseView,
): Promise<{ status: string }> {
  const payload = DashboardInteractionReply.parse({
    channel_id: event.channel,
    reply_to_message_id: event.messageId,
    response,
  });
  const intent = createMutationIntent({ contextId, messageId: event.messageId });
  return dashboardInteractionsRespond(contextId, payload, mutationRequestOptions(intent), api.fetch);
}

function useInteractionSubmit(api: ApiClient, draftKey: string, contextId: string) {
  const queryClient = useContext(QueryClientContext);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [submitted, setSubmitted] = useState(false);

  async function run(action: () => Promise<unknown>, preflight?: () => Promise<boolean>): Promise<void> {
    if (busy || submitted) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (preflight !== undefined && !await preflight()) return;
      await action();
      clearInteractionResponseDraft(api, draftKey);
      setSubmitted(true);
    } catch (submitError) {
      setError(submitError);
    } finally {
      // Accepted or refused, the request's own Context now states what became of
      // it; every view of it reads that instead of waiting for the next change.
      void queryClient?.invalidateQueries({ predicate: (query) => queryIsAnsweredBy(query.queryKey, contextId) });
      setBusy(false);
    }
  }

  return { api, busy, error, submitted, run };
}

function requestTitle(request: InteractionRequestView): string {
  if (request.intent !== "approval") return interactionTitle(request.title);
  if (workspaceFolder(request) !== null) return t("chat.interactionCards.sandbox.title.workspace-folder");
  if (request.always_allow.length > 0 && !isPluginRequest(request.permissions)) return sandboxApprovalTitle(request.always_allow, request.permissions.map(permission => permission.action));
  return approvalTitle(request.title, request.permissions);
}

function InteractionResponseForm({
  children,
  onSubmit,
}: {
  children: ReactNode;
  onSubmit: () => void;
}) {
  function handleKeyDown(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.target instanceof Element && event.target.closest("button, summary") !== null) {
      return;
    }
    event.preventDefault();
    event.currentTarget.requestSubmit();
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    onSubmit();
  }

  return (
    <form onKeyDown={handleKeyDown} onSubmit={handleSubmit}>
      {children}
    </form>
  );
}

function CardShell({
  badge,
  event,
  heading,
  pending,
  secret = false,
  summary,
  children,
  footer,
}: {
  badge: string | null;
  event: ChannelChatEventViewModel;
  heading?: string;
  pending: boolean;
  secret?: boolean;
  summary?: string;
  children: React.ReactNode;
  footer: ReactNode;
}) {
  const senderAvatarLabel = senderAvatar(event);
  const request = event.interactionRequest;
  return (
    <ChatBubble
      bubbleClassName={`chat-bubble--interaction${secret ? " chat-bubble--secret" : ""}`}
      footer={footer}
      kind={event.kind}
      pending={pending}
      rowClassName={secret ? "chat-bubble-row--secret" : undefined}
      senderIdentity={
        event.senderName !== null && senderAvatarLabel !== null
          ? {
              avatarLabel: senderAvatarLabel,
              name: event.senderName,
              isOperator: event.senderIsOperator,
              sourceLabel: event.senderSourceLabel,
            }
          : undefined
      }
    >
      <Grid columns="single" className="chat-bubble-interaction">
        {badge === null ? null : <Row align="center" gap="normal" className="agent-ask-kind-row">
          <LayoutBadge tone="solid">{event.interactionRequest !== null && event.interactionLifecycle?.state === "answered" ? t("chat.interactionCards.resolved") : badge}</LayoutBadge>
        </Row>}
        {pending ? <>
          {request === null ? null : <RequestHeading request={request} title={heading} />}
          {children}
        </> : (
          <DisclosurePanel summary={summary ?? (request === null ? t("chat.interactionCards.originalRequest") : requestTitle(request))}>
            <div className="agent-ask-record-evidence">
              {request !== null && request.intent !== "approval" && request.body ? <RequestBody text={request.body} /> : null}
              {children}
            </div>
          </DisclosurePanel>
        )}
      </Grid>
    </ChatBubble>
  );
}

export function InteractionCard({
  inline = false,
  event,
  context,
  footer,
  checklist = [],
}: {
  inline?: boolean;
  event: ChannelChatEventViewModel;
  context: InteractionContext;
  footer: ReactNode;
  // Later unanswered approvals of the same Run that join this card.
  checklist?: readonly ChannelChatEventViewModel[];
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  useEffect(() => {
    if (event.interactionLifecycle?.state !== "awaiting_response") clearInteractionResponseDraft(context.api, draftKey);
  }, [context.api, draftKey, event.interactionLifecycle?.state]);
  return <ExactInteractionCard key={interactionResponseIdentity(context.api, draftKey)} inline={inline} event={event} context={context} footer={footer} checklist={checklist} />;
}

type DeliveryError = NonNullable<NonNullable<ChannelChatEventViewModel["interactionLifecycle"]>["error"]>;

/** A send nobody confirmed may have arrived, so it is never called failed. */
function unconfirmedDelivery({ category, detail }: DeliveryError): string {
  return t("chat.interactionCards.deliveryUnconfirmedDetail", { category, detail });
}

/** What an approval, which can still be answered here, says of its own send. */
function approvalDeliveryNote(error: DeliveryError | null | undefined): string {
  return error?.possibly_delivered ? unconfirmedDelivery(error) : error?.detail ?? t("chat.interactionCards.deliveryFailedBadge");
}

function ExactInteractionCard({ inline, event, context, footer, checklist }: { inline: boolean; event: ChannelChatEventViewModel; context: InteractionContext; footer: ReactNode; checklist: readonly ChannelChatEventViewModel[] }) {
  const request = event.interactionRequest;
  if (event.interactionOwner === null || event.interactionOwner.context_id !== context.contextId) throw new Error("An interaction response requires the canonical Channel owner's request");
  if (request === null) {
    throw new Error(
      `InteractionCards.InteractionCard: request event has no canonical request; message_id=${event.messageId}`,
    );
  }
  const lifecycle = event.interactionLifecycle;
  if (lifecycle === null) {
    throw new Error(
      `InteractionCards.InteractionCard: request event has no canonical lifecycle; message_id=${event.messageId}`,
    );
  }
  if (lifecycle.state === "delivery_failed" && request.intent !== "approval") {
    return (
      <CardShell
        badge={t(lifecycle.error?.possibly_delivered ? "chat.interactionCards.deliveryUnconfirmedBadge" : "chat.interactionCards.deliveryFailedBadge")}
        event={event}
        footer={footer}
        pending={false}
      >
        <Grid columns="single" className="agent-ask-status">
          <FailureNote
            failure={lifecycle.error?.possibly_delivered ? unconfirmedDelivery(lifecycle.error) : t("chat.interactionCards.deliveryFailedDetail", {
              category: lifecycle.error?.category ?? "unknown",
              detail: lifecycle.error?.detail ?? "No provider detail",
            })}
          />
        </Grid>
      </CardShell>
    );
  }
  // Answered is the projection's word, not a local recount of reply messages.
  const resolved = lifecycle.state === "answered";
  // The owning task ended before anyone replied, so the submit path would refuse
  // a response. The request stays in the conversation; only the controls go.
  if (lifecycle.state === "unanswerable") {
    return (
      <CardShell
        badge={t("chat.interactionCards.unanswerableBadge")}
        event={event}
        footer={footer}
        pending={false}
      >
        <Grid columns="single" className="agent-ask-status">
          <Text role="metadata" className="agent-ask-meta">
            {t("chat.interactionCards.unanswerableDetail")}
          </Text>
        </Grid>
      </CardShell>
    );
  }
  if (request.intent === "approval" && !request.waits_for_decision) {
    return <CardShell badge={null} event={event} footer={footer} pending={false}>
      <RefusalReview request={request} review={{ context, channelId: event.channel, requestMessageId: event.messageId }} termination={undefined} />
    </CardShell>;
  }
  if (request.intent === "approval") {
    return resolved
      ? <ApprovalDecisionRow event={event} footer={footer} request={request} requestEvent={event} response={null} />
      : isSandboxApproval(request)
        ? <SandboxRequestCard checklist={checklist} context={context} event={event} footer={footer} request={request} />
        : <ApprovalRequestCard context={context} event={event} footer={footer} request={request} />;
  }
  if (request.intent === "confirmation") {
    return <ConfirmationRequestCard context={context} event={event} footer={footer} request={request} resolved={resolved} />;
  }
  if (request.intent === "collect_input" || request.intent === "collect_secret") {
    return <CollectionRequestCard context={context} event={event} footer={footer} request={request} resolved={resolved} />;
  }
  return <ChoiceRequestCard inline={inline} context={context} event={event} footer={footer} request={request} resolved={resolved} />;
}

function RequestHeading({ request, title }: { request: InteractionRequestView; title?: string }) {
  return (
    <Grid columns="single" gap="tight" className="perdura-text-loud perdura-text-prose agent-ask-heading">
      <Row align="start" gap="normal" className="agent-ask-title"><strong>{title ?? requestTitle(request)}</strong></Row>
      {request.intent !== "approval" && request.body ? <RequestBody text={request.body} /> : null}
    </Grid>
  );
}

function RequestBody({ text }: { text: string }) {
  const id = useId();
  const viewport = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);

  useEffect(() => {
    const clip = viewport.current;
    const content = clip?.firstElementChild;
    if (expanded || !clip || !content) return;
    const measure = () => setOverflows(content.getBoundingClientRect().height > clip.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(content);
    observer.observe(clip);
    return () => observer.disconnect();
  }, [expanded, text]);

  return (
    <div>
      <div
        className={expanded ? undefined : "agent-ask-body-clamp"}
        id={id}
        onFocusCapture={() => { if (overflows) setExpanded(true); }}
        ref={viewport}
      >
        <MarkdownBlock className="agent-ask-request-prose" text={text} authoring="message" />
      </div>
      {overflows ? (
        <Button aria-controls={id} aria-expanded={expanded} onClick={() => setExpanded(!expanded)} size="sm" variant="link">
          {t(expanded ? "chat.interactionCards.collapseBody" : "chat.interactionCards.expandBody")}
        </Button>
      ) : null}
    </div>
  );
}

function ConfirmationRequestCard({
  context,
  event,
  footer,
  request,
  resolved,
}: {
  context: InteractionContext;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: Extract<InteractionRequestView, { intent: "confirmation" }>;
  resolved: boolean;
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  const { api, busy, error, submitted, run } = useInteractionSubmit(context.api, draftKey, context.contextId);
  const [draft, setDraft] = useInteractionResponseDraft(context.api, draftKey, emptyInteractionResponseDraft(), true);
  const { comment } = draft;
  const setComment = (comment: string) => setDraft(current => ({ ...current, comment }));
  const allowComment = request.allow_comment;
  useRetainFlowRowWhile(!resolved && !submitted && comment !== "");

  function submitConfirmation(confirmed: boolean) {
    void run(() => submitInteractionResponse(api, context.contextId, event, {
      intent: "confirmation",
      confirmed,
      comment: interactionCommentToSend(allowComment, comment),
    }));
  }

  return (
    <CardShell badge={null} event={event} footer={footer} pending={!resolved}>
      <Grid columns="single" className="agent-ask-status">
        {resolved ? (
          <Text role="metadata" className="agent-ask-meta">{t("chat.interactionCards.resolved")}</Text>
        ) : (
          <InteractionResponseForm onSubmit={() => submitConfirmation(true)}>
            <FailureNote failure={error} />
            {submitted ? <p role="status">{t("chat.interactionCards.responseSent")}</p> : null}
            <InteractionActions note={allowComment ? { onChange: setComment, placeholder: request.comment_placeholder, value: comment } : undefined}>
              <Button disabled={busy || submitted} onClick={() => submitConfirmation(true)} size="sm" variant="primary">
                {t("chat.interactionCards.yesLabel")}
              </Button>
              <Button disabled={busy || submitted} onClick={() => submitConfirmation(false)} size="sm" variant="secondary">
                {t("chat.interactionCards.noLabel")}
              </Button>
            </InteractionActions>
          </InteractionResponseForm>
        )}
      </Grid>
    </CardShell>
  );
}

/** The answer a card recorded, as the decision line states it. */
function recordedResponse(decision: SandboxApprovalAnswer["decision"], comment: string, scope: SandboxApprovalAnswer["scope"]): ApprovalResponseOutput {
  return { intent: "approval", decision, comment, rule_changes: [], termination: decision === "deny" ? "deny" : null, scope };
}

/** One sandbox leaving, or the checklist of every one its Run is waiting on. */
function SandboxRequestCard({
  checklist,
  context,
  event,
  footer,
  request,
}: {
  checklist: readonly ChannelChatEventViewModel[];
  context: InteractionContext;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: Extract<InteractionRequestView, { intent: "approval" }>;
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  const { api, busy, error, submitted, run } = useInteractionSubmit(context.api, draftKey, context.contextId);
  const items = [{ event, request }, ...checklist.flatMap(member => member.interactionRequest?.intent === "approval" ? [{ event: member, request: member.interactionRequest }] : [])];
  const heading = items.length > 1
    ? sandboxApprovalTitle(items.flatMap(item => item.request.always_allow), items.flatMap(item => item.request.permissions.map(permission => permission.action)))
    : undefined;
  const [recorded, setRecorded] = useState<readonly SandboxApprovalAnswer[] | null>(null);

  function answer(answers: readonly SandboxApprovalAnswer[]) {
    void run(async () => {
      for (const item of answers) {
        await submitInteractionResponse(api, context.contextId, item.event, {
          intent: "approval",
          decision: item.decision,
          comment: item.comment,
          rule_changes: [],
          ...(item.decision === "deny" ? { termination: "deny" as const } : item.scope === null ? {} : { scope: item.scope }),
        });
      }
      setRecorded(answers);
    });
  }

  if (submitted && recorded !== null) {
    return <>{recorded.map(item => {
      const request = items.find(entry => entry.event.messageId === item.event.messageId)?.request ?? null;
      return <ApprovalDecisionRow event={item.event} footer={item.event.messageId === event.messageId ? footer : null} key={item.event.messageId} request={request} requestEvent={item.event} response={recordedResponse(item.decision, item.comment, item.scope)} />;
    })}</>;
  }

  return (
    <CardShell badge={null} event={event} footer={footer} heading={heading} pending>
      <Grid columns="single" className="agent-ask-status">
        {event.interactionLifecycle?.state === "delivery_failed" ? <FailureNote failure={approvalDeliveryNote(event.interactionLifecycle.error)} /> : null}
        <SandboxApprovalCard busy={busy} error={error} items={items} onAnswer={answer} submitted={submitted} />
      </Grid>
    </CardShell>
  );
}

function ApprovalRequestCard({
  context,
  event,
  footer,
  request,
}: {
  context: InteractionContext;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: Extract<InteractionRequestView, { intent: "approval" }>;
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  const { api, busy, error, submitted, run } = useInteractionSubmit(context.api, draftKey, context.contextId);
  const [draft, setDraft] = useInteractionResponseDraft(context.api, draftKey, emptyInteractionResponseDraft(), true);
  const { comment } = draft;
  const setComment = (comment: string) => setDraft(current => ({ ...current, comment }));
  const allowComment = request.allow_comment;
  const title = requestTitle(request);
  const [acknowledgedBroader, setAcknowledgedBroader] = useState(false);
  const [recorded, setRecorded] = useState<ApprovalResponseOutput | null>(null);
  const [reviewedBlocks, setReviewedBlocks] = useState<readonly AuthorizationBlockOutput[]>(request.blocks);
  const [reviewChanged, setReviewChanged] = useState(false);
  const [conflicts, setConflicts] = useState<ReadonlySet<string>>(() => new Set());
  const [checking, setChecking] = useState(false);
  const [reviewError, setReviewError] = useState<unknown>(undefined);
  const displayError = reviewError === undefined ? error : reviewError;
  const actionBusy = busy || checking;
  const acknowledgementId = useId();
  const needsAcknowledgement = broaderAcknowledgementRequired(request);
  const grantBlocked = (needsAcknowledgement && !acknowledgedBroader) || conflicts.size > 0;
  useRetainFlowRowWhile(!submitted && comment !== "");

  async function inspectRules() {
    const view = await readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet(context.contextId, undefined, context.api.fetch);
    const nextConflicts = new Set<string>();
    let changed = false;
    const blocks = request.blocks.map((frozen) => {
      const shown = reviewedBlocks.find(block => blockKey(block) === blockKey(frozen)) ?? frozen;
      const current = refreshedBlock(view.effective_scopes, frozen);
      if (current === null || current.conflict) {
        nextConflicts.add(blockKey(frozen));
        return shown;
      }
      if (!sameBlockAuthority(current.block, shown)) changed = true;
      return current.block;
    });
    setReviewedBlocks(blocks);
    setConflicts(nextConflicts);
    setReviewChanged(changed);
    if (changed) setAcknowledgedBroader(false);
    return { blocks, changed, conflict: nextConflicts.size > 0 };
  }

  function recheckRules() {
    if (actionBusy) return;
    setChecking(true);
    setReviewError(null);
    void inspectRules().catch(setReviewError).finally(() => setChecking(false));
  }

  function submitApproval(decision: ApprovalChoice = "approve") {
    if (checking) return;
    if (decision === "approve" && request.blocks.length > 0) return;
    if ((decision === "approve" || decision === "always") && grantBlocked) return;
    setReviewError(undefined);
    setDraft(current => ({ ...current, choice: decision }));
    let blocks = reviewedBlocks;
    void run(async () => {
      const response = {
        intent: "approval" as const,
        decision,
        comment: interactionCommentToSend(allowComment, comment),
        rule_changes: decision === "deny" ? [] : ruleChangesFor({ ...request, blocks: [...blocks] }, decision, acknowledgedBroader),
        ...(decision === "deny"
          ? { termination: request.blocks.length > 0 ? "keep_blocked" as const : "deny" as const }
          : {}),
      };
      await submitInteractionResponse(api, context.contextId, event, response);
      setRecorded({ scope: null, termination: null, ...response });
    }, async () => {
      if (decision === "deny" || request.blocks.length === 0) return true;
      const current = await inspectRules();
      if (current.conflict || current.changed) return false;
      blocks = current.blocks;
      return true;
    });
  }

  if (submitted && recorded !== null) return <ApprovalDecisionRow event={event} footer={footer} request={request} requestEvent={event} response={recorded} />;

  const denyLabel = request.blocks.length > 0
    ? t("chat.interactionCards.keepBlocked")
    : request.deny_label === "Deny"
      ? t("chat.interactionCards.deny")
      : request.deny_label === "Decline"
        ? t("chat.interactionCards.decline")
        : request.deny_label;

  return (
    <CardShell badge={null} event={event} footer={footer} pending={request.waits_for_decision}>
      <Grid columns="single" className="agent-ask-status">
        {event.interactionLifecycle?.state === "delivery_failed" ? <FailureNote failure={approvalDeliveryNote(event.interactionLifecycle.error)} /> : null}
        {request.blocks.length > 0 ? <p className="perdura-text-loud perdura-text-label approval-status" role={reviewChanged ? "status" : undefined}>{t(!reviewChanged && reviewedBlocks.some(block => block.level === "none") ? "chat.interactionCards.blockedGrant" : "chat.interactionCards.reviewUpdated")}</p> : null}
        {request.waits_for_decision ? null : <Text as="p" role="label" tone="loud" className="approval-status">{t("chat.interactionCards.attemptStopped")}</Text>}
        {request.permissions.map((permission, index) => (
          <Grid columns="single" gap="normal" className="agent-ask-permission" key={index}>
            {isPluginRequest([permission]) ? <PluginRequestSummary permission={permission} /> : <>
              {permission.boundaries.length > 0 || permission.reason.trim() === title.trim() ? null : <Text as="p" role="prose" tone="loud" className="agent-ask-reason">{permission.reason}</Text>}
              <ApprovalScopeBlock cardContextId={context.contextId} permission={permission} />
            </>}
          </Grid>
        ))}
        <Text as="p" role="label" tone="loud" className="approval-status">{durationSentence(request)}</Text>
        {reviewedBlocks.map((block) => <BlockingRule block={block} cardContextId={context.contextId} key={blockKey(block)} />)}
        {conflicts.size > 0 ? <><p className="perdura-text-loud perdura-text-label approval-status" role="status">{t("chat.interactionCards.reviewConflict")}</p><Button data-review="refresh" disabled={actionBusy} onClick={recheckRules} size="sm" variant="secondary">{t("chat.interactionCards.reviewRefresh")}</Button></> : null}
        <InteractionResponseForm onSubmit={() => submitApproval(request.blocks.length > 0 ? "always" : "approve")}>
          {allowComment ? <DisclosurePanel defaultOpen={comment !== ""} summary={t("chat.interactionCards.addNote")}><Grid as="label" columns="implicit" gap="tight" className="field-block">
            <textarea
              aria-label={t("chat.interactionCards.messageToAgent")}
              className="field field--area agent-ask-comment-input"
              onChange={(changeEvent) => setComment(changeEvent.currentTarget.value)}
              placeholder={request.comment_placeholder || t("chat.interactionCards.commentPlaceholderDefault")}
              rows={2}
              value={comment}
            />
          </Grid></DisclosurePanel> : null}
          {needsAcknowledgement ? <BroaderAcknowledgement checked={acknowledgedBroader} id={acknowledgementId} onChange={setAcknowledgedBroader} /> : null}
          <FailureNote failure={displayError} />
          {actionBusy ? <p role="status">{t("chat.interactionCards.sendingDecision")}</p> : null}
          <Row align="center" gap="tight" className="agent-ask-actions approval-actions">
            {request.blocks.length === 0 ? <Button data-decision="approve" disabled={actionBusy || submitted || grantBlocked} onClick={() => submitApproval("approve")} size="sm" variant="primary">
              {request.approve_label === "Allow once" || request.approve_label === "Allow for this task" ? t("chat.interactionCards.allowOnce") : request.approve_label}
            </Button> : null}
            {request.allow_always ? <Button data-decision="always" disabled={actionBusy || submitted || grantBlocked} onClick={() => submitApproval("always")} size="sm" variant={request.blocks.length > 0 ? "primary" : "secondary"}>{request.blocks.length > 0 ? t("chat.interactionCards.changeRuleAndContinue") : request.always_label === "Always allow" || request.always_label === "Allow continuing" ? t("chat.interactionCards.alwaysAllow") : request.always_label}</Button> : null}
            <Button className="approval-deny" data-decision="deny" disabled={actionBusy || submitted} onClick={() => submitApproval("deny")} size="sm" variant="ghost">
              {denyLabel}
            </Button>
          </Row>
        </InteractionResponseForm>
      </Grid>
    </CardShell>
  );
}

function CollectionRequestCard({
  context,
  event,
  footer,
  request,
  resolved,
}: {
  context: InteractionContext;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: Extract<InteractionRequestView, { intent: "collect_input" | "collect_secret" }>;
  resolved: boolean;
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  const { api, busy, error, submitted, run } = useInteractionSubmit(context.api, draftKey, context.contextId);
  const [initialValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      request.fields.map((field) => [
        field.key,
        "default" in field ? field.default : "",
      ]),
    ),
  );
  const [draft, setDraft] = useInteractionResponseDraft(context.api, draftKey, { ...emptyInteractionResponseDraft(), values: initialValues }, request.intent !== "collect_secret");
  const { comment, values } = draft;
  useRetainFlowRowWhile(
    !resolved &&
      !submitted &&
      (comment !== "" || request.fields.some((field) => (values[field.key] ?? "") !== (initialValues[field.key] ?? ""))),
  );
  const requiredMissing = request.fields.some(
    (field) => field.required && (values[field.key] ?? "").trim() === "",
  );
  function updateField(fieldKey: string, nextValue: string) {
    setDraft(current => ({ ...current, values: { ...current.values, [fieldKey]: nextValue } }));
  }

  function submit(rejected: boolean) {
    if (!rejected && requiredMissing) {
      return;
    }
    if (request.intent === "collect_secret") {
      const intent = createMutationIntent({ contextId: context.contextId, messageId: event.messageId });
      void run(() => dashboardInteractionsRespondSecret(
        context.contextId,
        {
          channel_id: event.channel,
          reply_to_message_id: event.messageId,
          answers: rejected ? [] : request.fields.map((field) => ({ field_key: field.key, value: values[field.key] ?? "" })),
          scope: rejected ? null : "context",
          rejected,
          comment: "",
        },
        mutationRequestOptions(intent),
        api.fetch,
      ));
      return;
    }
    // A decline answers nothing: prefilled defaults are suggestions the person
    // did not accept, so only a submit carries the field values.
    void run(() => submitInteractionResponse(api, context.contextId, event, {
      intent: "collect_input",
      answers: rejected ? [] : request.fields.map((field) => ({ field_key: field.key, value: values[field.key] ?? "" })),
      rejected,
      comment: comment.trim(),
    }));
  }
  const prefilled = request.intent === "collect_input" && request.fields.some((field) => "default" in field && field.default !== "");

  return (
    <CardShell
      badge={request.intent === "collect_secret"
        ? t("chat.interactionCards.secretRequestBadge")
        : t("chat.interactionCards.inputRequestBadge")}
      event={event}
      footer={footer}
      pending={!resolved}
      secret={request.intent === "collect_secret"}
    >
      <Grid columns="single" className="agent-ask-status">
        {resolved ? (
          <Text role="metadata" className="agent-ask-meta">{t("chat.interactionCards.resolved")}</Text>
        ) : (
          <InteractionResponseForm onSubmit={() => submit(false)}>
            {request.intent === "collect_secret" ? <Text as="p" role="metadata" className="agent-ask-meta">{t("personal.contextScope")}</Text> : null}
            {request.fields.map((field) => (
              <Grid as="label" columns="implicit" gap="tight" className="field-block" key={field.key}>
                <span>{field.label}</span>
                {field.description ? <small>{field.description}</small> : null}
                {request.intent === "collect_input" && "multiline" in field && field.multiline ? (
                  <textarea
                    className="field field--area"
                    onChange={(changeEvent) => {
                      updateField(field.key, changeEvent.currentTarget.value);
                    }}
                    rows={3}
                    value={values[field.key] ?? ""}
                  />
                ) : (
                  <input
                    className="field"
                    onChange={(changeEvent) => {
                      updateField(field.key, changeEvent.currentTarget.value);
                    }}
                    type={request.intent === "collect_secret" ? "password" : "text"}
                    value={values[field.key] ?? ""}
                  />
                )}
              </Grid>
            ))}
            {prefilled ? <Text as="p" role="metadata" className="agent-ask-meta">{t("chat.interactionCards.prefilledHint")}</Text> : null}
            <FailureNote failure={error} />
            {submitted ? <p role="status">{t("chat.interactionCards.responseSent")}</p> : null}
            <InteractionActions note={request.intent === "collect_input" ? {
              onChange: (comment) => setDraft(current => ({ ...current, comment })),
              value: comment,
            } : undefined}>
              <Button disabled={busy || submitted || requiredMissing} onClick={() => submit(false)} size="sm" variant="primary">
                {request.submit_label === "" ? t("chat.interactionCards.submit") : request.submit_label}
              </Button>
              <Button disabled={busy || submitted} onClick={() => submit(true)} size="sm" variant="secondary">
                {t("chat.interactionCards.declineForm")}
              </Button>
            </InteractionActions>
          </InteractionResponseForm>
        )}
      </Grid>
    </CardShell>
  );
}

function ChoiceRequestCard({
  inline = false,
  context,
  event,
  footer,
  request,
  resolved,
}: {
  inline?: boolean;
  context: InteractionContext;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: Extract<InteractionRequestView, { intent: "choose_one" | "choose_many" }>;
  resolved: boolean;
}) {
  const draftKey = responseDraftKey(context.contextId, event.channel, event.messageId);
  const { api, busy, error, submitted, run } = useInteractionSubmit(context.api, draftKey, context.contextId);
  const [draft, setDraft] = useInteractionResponseDraft(context.api, draftKey, emptyInteractionResponseDraft(), true);
  const { selectedValues, customText } = draft;
  const setCustomText = (customText: string) => setDraft(current => ({ ...current, customText }));
  useRetainFlowRowWhile(
    !resolved && !submitted && (selectedValues.length > 0 || customText !== ""),
  );

  function select(value: string) {
    setDraft(current => ({ ...current, selectedValues: request.intent === "choose_one" ? [value] : current.selectedValues.includes(value) ? current.selectedValues.filter(item => item !== value) : [...current.selectedValues, value] }));
  }

  const typedText = customText.trim();
  const answered = selectedValues.length > 0 || typedText !== "";

  function submit() {
    if (!answered) {
      return;
    }
    const response: InteractionResponseView = request.intent === "choose_one"
      ? { intent: "choose_one", selected_value: selectedValues[0] ?? null, custom_text: typedText }
      : { intent: "choose_many", selected_values: selectedValues, custom_text: typedText };
    void run(() => submitInteractionResponse(api, context.contextId, event, response));
  }

  return (
    <CardShell
      badge={request.intent === "choose_one"
        ? t("chat.interactionCards.chooseOneRequestBadge")
        : t("chat.interactionCards.chooseManyRequestBadge")}
      event={event}
      footer={footer}
      pending={!resolved}
    >
      <Grid columns="single" className="agent-ask-status">
        {resolved ? <Text role="metadata" className="agent-ask-meta">{t("chat.interactionCards.resolved")}</Text> : (
          <InteractionResponseForm onSubmit={submit}>
            {request.question.trim() === interactionTitle(request.title).trim() || request.question.trim() === (request.body ?? "").trim() ? null : <Text as="div" role="prose" tone="secondary" className="agent-choice-question">{request.question}</Text>}
            <Row align="center" gap="normal" role={request.intent === "choose_one" ? "radiogroup" : "group"} aria-label={request.question} className={inline ? "personal-inline-metadata-actions" : "agent-form-options"}>
              {request.options.map((option) => {
                const selected = selectedValues.includes(option.value);
                return (
                  <Row as="label" align="center" gap="normal" className={inline ? "personal-inline-metadata" : `agent-form-option${selected ? " is-selected" : ""}`} key={option.value}>
                    {request.intent === "choose_many" ? (
                      <CheckboxControl checked={selected} onChange={() => select(option.value)} wrapperClassName="agent-form-option-control" />
                    ) : (
                      <RadioControl checked={selected} onChange={() => select(option.value)} wrapperClassName="agent-form-option-control" />
                    )}
                    <Grid as="span" columns="single" gap="tight" className="agent-form-option-copy">
                      <span className="agent-form-option-label">{option.label}</span>
                      {option.description ? <Text role="prose" tone="tertiary" className="agent-form-option-consequence">{option.description}</Text> : null}
                      {option.preview ? <Text role="prose" tone="tertiary" className="agent-form-option-preview">{option.preview}</Text> : null}
                    </Grid>
                  </Row>
                );
              })}
            </Row>
            <FailureNote failure={error} />
            {submitted ? <p role="status">{t("chat.interactionCards.responseSent")}</p> : null}
            <InteractionActions note={{ label: t("chat.interactionCards.customInputLabelDefault"), onChange: setCustomText, value: customText }}>
              <Button disabled={busy || submitted || !answered} onClick={submit} size="sm" variant="primary">
                {t("chat.interactionCards.submit")}
              </Button>
            </InteractionActions>
          </InteractionResponseForm>
        )}
      </Grid>
    </CardShell>
  );
}

export function InteractionReplyCard({
  context = null,
  duplicateResponseIds,
  event,
  footer,
  onOpenReplyThread,
  parent,
}: {
  context?: InteractionContext | null;
  duplicateResponseIds: string[];
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  onOpenReplyThread?: (messageId: string) => void;
  parent: ChannelChatEventViewModel | null;
}) {
  const response = event.interactionResponse;
  if (response === null) {
    throw new Error(
      `InteractionCards.InteractionReplyCard: response event has no canonical response; message_id=${event.messageId}`,
    );
  }
  if (duplicateResponseIds.length > 1) {
    return <InvalidResponseCard event={event} detail={t("chat.interactionCards.duplicateResponse", { ids: duplicateResponseIds.join(", ") })} footer={footer} />;
  }
  const requestMessageId = parent?.messageId ?? event.replyParent?.message_id;
  const requestFooter = requestMessageId === undefined || onOpenReplyThread === undefined
    ? footer
    : (
      <>
        {footer}
        <Button
          aria-label={t("chat.channelThread.replyHistory")}
          className="chat-bubble-nav"
          onClick={() => onOpenReplyThread(requestMessageId)}
          variant="row"
        >
          <ArrowBendUpLeft size={13} weight="bold" />
        </Button>
      </>
    );
  if (parent === null) {
    if (response.intent === "approval" && event.replyParent !== null) {
      return <ApprovalDecisionRow event={event} footer={requestFooter} request={null} requestEvent={null} response={response} />;
    }
    return <InvalidResponseCard event={event} detail={t("chat.interactionCards.orphanResponse", { id: event.replyToMessageId ?? "missing" })} footer={footer} />;
  }
  if (parent.interactionRequest === null) {
    return <InvalidResponseCard event={event} detail={t("chat.interactionCards.orphanResponse", { id: event.replyToMessageId ?? "missing" })} footer={footer} />;
  }
  const request = parent.interactionRequest;
  if (request.intent !== response.intent) {
    return <InvalidResponseCard event={event} detail={t("chat.interactionCards.intentMismatch", { request: request.intent, response: response.intent })} footer={footer} />;
  }
  if (request.intent === "approval" && response.intent === "approval") {
    const review: RefusalReviewTarget | null = context === null || parent.messageId === "" ? null : { channelId: parent.channel, context, requestMessageId: parent.messageId };
    return <ApprovalDecisionRow event={event} footer={requestFooter} request={request} requestEvent={parent} response={response} review={response.decision === "deny" ? review : null} />;
  }
  if (request.intent === "choose_one" && response.intent === "choose_one") {
    const selectedValue = response.selected_value ?? null;
    if (selectedValue !== null && !request.options.some((option) => option.value === selectedValue)) {
      return <InvalidResponseCard event={event} detail={t("chat.interactionCards.unknownChoice", { value: selectedValue })} footer={footer} />;
    }
  }
  if (request.intent === "choose_many" && response.intent === "choose_many") {
    const knownValues = new Set(request.options.map((option) => option.value));
    const unknown = response.selected_values.find((value) => !knownValues.has(value));
    if (unknown !== undefined) {
      return <InvalidResponseCard event={event} detail={t("chat.interactionCards.unknownChoice", { value: unknown })} footer={footer} />;
    }
  }
  return (
    <CardShell badge={resultBadge(response)} event={event} footer={requestFooter} pending={false} secret={response.intent === "collect_secret"} summary={requestTitle(request)}>
      <InteractionResult request={request} response={response} />
    </CardShell>
  );
}

function InvalidResponseCard({
  detail,
  event,
  footer,
}: {
  detail: string;
  event: ChannelChatEventViewModel;
  footer: ReactNode;
}) {
  return (
    <CardShell badge={t("chat.interactionCards.invalidResponseBadge")} event={event} footer={footer} pending={false}>
      <Grid columns="single" gap="tight" className="perdura-text-secondary perdura-text-prose agent-ask-body">
        <strong>{t("chat.interactionCards.invalidResponseTitle")}</strong>
        <div>{detail}</div>
      </Grid>
    </CardShell>
  );
}

function resultBadge(response: InteractionResponseView): string {
  if (response.intent === "confirmation") {
    return response.confirmed ? t("chat.interactionCards.yesBadge") : t("chat.interactionCards.noBadge");
  }
  if ((response.intent === "collect_input" || response.intent === "collect_secret") && response.rejected) {
    return t("chat.interactionCards.formRejectedBadge");
  }
  return t("chat.interactionCards.formAnsweredBadge");
}

function ResultRow({ label, value }: { label: string; value: string }) {
  return (
    <Grid columns="implicit" gap="tight" className="agent-form-reply-item">
      <dt>{label}</dt>
      <dd>{value}</dd>
    </Grid>
  );
}

function InteractionResult({
  request,
  response,
}: {
  request: InteractionRequestView;
  response: InteractionResponseView;
}) {
  if (request.intent === "confirmation" && response.intent === "confirmation") {
    return (
      <Grid as="dl" columns="implicit" gap="tight" className="agent-form-reply-list">
        <ResultRow label={t("chat.interactionCards.decisionLabel")} value={response.confirmed ? t("chat.interactionCards.yesLabel") : t("chat.interactionCards.noLabel")} />
        {response.comment ? <ResultRow label={t("chat.interactionCards.commentLabel")} value={response.comment} /> : null}
      </Grid>
    );
  }
  if (request.intent === "collect_input" && response.intent === "collect_input") {
    const answers = new Map(response.answers.map((answer) => [answer.field_key, answer.value]));
    return (
      <Grid as="dl" columns="implicit" gap="tight" className="agent-form-reply-list">
        {request.fields.map((field) => <ResultRow key={field.key} label={field.label} value={response.rejected ? t("chat.interactionCards.rejectedValue") : answers.get(field.key) || t("chat.interactionCards.noAnswerProvided")} />)}
        {response.comment ? <ResultRow label={t("chat.interactionCards.commentLabel")} value={response.comment} /> : null}
      </Grid>
    );
  }
  if (request.intent === "collect_secret" && response.intent === "collect_secret") {
    const submitted = new Set(response.answers.map((answer) => answer.field_key));
    return (
      <Grid as="dl" columns="implicit" gap="tight" className="agent-form-reply-list">
        {request.fields.map((field) => (
          <ResultRow
            key={field.key}
            label={field.label}
            value={response.rejected
              ? t("chat.interactionCards.rejectedValue")
              : submitted.has(field.key)
                ? t("chat.interactionCards.secretStoredValue")
                : t("chat.interactionCards.noAnswerProvided")}
          />
        ))}
        {response.comment ? <ResultRow label={t("chat.interactionCards.commentLabel")} value={response.comment} /> : null}
      </Grid>
    );
  }
  if (request.intent === "choose_one" && response.intent === "choose_one") {
    const selectedValue = response.selected_value ?? null;
    const option = request.options.find((item) => item.value === selectedValue);
    return (
      <Grid as="dl" columns="implicit" gap="tight" className="agent-form-reply-list">
        {selectedValue !== null ? (
          <ResultRow label={request.question} value={option?.label ?? t("chat.interactionCards.unknownChoice", { value: selectedValue })} />
        ) : null}
        {response.custom_text ? <ResultRow label={t("chat.interactionCards.customInputLabelDefault")} value={response.custom_text} /> : null}
      </Grid>
    );
  }
  if (request.intent === "choose_many" && response.intent === "choose_many") {
    const selectedValues = response.selected_values ?? [];
    const labels = selectedValues.map((value) => request.options.find((item) => item.value === value)?.label ?? t("chat.interactionCards.unknownChoice", { value }));
    return (
      <Grid as="dl" columns="implicit" gap="tight" className="agent-form-reply-list">
        {labels.length > 0 ? <ResultRow label={request.question} value={labels.join(", ")} /> : null}
        {response.custom_text ? <ResultRow label={t("chat.interactionCards.customInputLabelDefault")} value={response.custom_text} /> : null}
      </Grid>
    );
  }
  throw new Error(
    `InteractionCards.InteractionResult: unreachable intent pairing; request=${request.intent} response=${response.intent}`,
  );
}
