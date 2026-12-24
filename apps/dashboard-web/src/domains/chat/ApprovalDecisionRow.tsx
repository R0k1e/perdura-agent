import { Cluster, Grid, Inline, Text } from "@/primitives/StyleUtilities";
import { useId, useState, type ReactNode } from "react";
import { CaretRight, Check, X } from "@phosphor-icons/react";
import type { ApprovalRequestOutput, ApprovalResponseOutput, AuthorizationBlockOutput, PermissionRequirementOutput } from "@/generated/ui/schemas";
import { dashboardInteractionsReviewBlock, readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet } from "@/generated/ui/client";
import { PermissionSubject } from "@/domains/workbench/PermissionSubject";
import { isPluginRequest } from "@/infra/i18n/pluginRequest";
import { PluginRequestSummary } from "./PluginRequestSummary";
import { workspaceFolder } from "./SandboxApprovalCard";
import { approvalReason, interactionTitle, permissionsObject } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { blockKey, durationSentence, ownerName, refreshedBlock, sameBlockAuthority, replacementLevel, uncoveredRequirements, workspaceName, type ApprovalChoice } from "./approvalAuthorization";
import type { InteractionContext } from "./InteractionCards";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { ChatBubble } from "./ChatBubble";
import { senderAvatar } from "./senderAvatar";
import { whenTruncated } from "@/primitives/tooltip";

function Fact({ term, value }: { term: string; value: string }) {
  return <div><dt>{term}</dt><dd>{value}</dd></div>;
}

/** Only the canonical uncovered objects and required levels, without editable target substitution. */
export function ApprovalScopeBlock({ cardContextId, permission }: { cardContextId?: string; permission: ApprovalRequestOutput["permissions"][number] }) {
  return <Grid columns="implicit" gap="tight" className="approval-scope">{permission.requirements.map((requirement, index) => <div key={index}>
    <PermissionSubject subject={requirement} />
    {cardContextId === undefined ? null : <dl>
      <Fact term={t("chat.interactionCards.owner")} value={ownerName(requirement.object, cardContextId)} />
      <Fact term={t("chat.interactionCards.askedBy")} value={workspaceName(cardContextId, cardContextId)} />
    </dl>}
  </div>)}</Grid>;
}

export function BlockingRule({ block, cardContextId }: { block: AuthorizationBlockOutput; cardContextId: string }) {
  return <Grid columns="implicit" gap="tight" className="approval-scope">
    <PermissionSubject subject={{ object: block.object, level: block.level }} />
    <dl>
      <Fact term={t("chat.interactionCards.recordedBy")} value={workspaceName(block.writer_context_id, cardContextId)} />
      <Fact term={t("chat.interactionCards.askedBy")} value={workspaceName(block.requesting_context_id, cardContextId)} />
      <Fact term={t(block.level === "none" ? "chat.interactionCards.refusalDuration" : "chat.interactionCards.approvalDecision.lifetime")} value={t(block.lifetime === "continuing" ? "personal.permissionLifetimes.continuing" : "personal.permissionLifetimes.task")} />
      {block.broader ? <Fact term={t("chat.interactionCards.reach")} value={t("chat.interactionCards.broaderReach")} /> : null}
    </dl>
  </Grid>;
}

export function BroaderAcknowledgement({ checked, id, onChange }: { checked: boolean; id: string; onChange: (checked: boolean) => void }) {
  return <Cluster as="label" wrap="nowrap" align="start" gap="tight" className="approval-acknowledge" htmlFor={id}>
    <CheckboxControl checked={checked} id={id} onChange={(event) => onChange(event.currentTarget.checked)} />
    <span>{t("chat.interactionCards.acknowledgeBroader")}</span>
  </Cluster>;
}


function decisionLabel(response: ApprovalResponseOutput | null, byPolicy: boolean): string {
  if (response === null) return t("chat.interactionCards.approvalDecision.settled");
  if (byPolicy) return t(response.decision === "deny" ? "chat.interactionCards.approvalDecision.deniedByPolicy" : "chat.interactionCards.approvalDecision.allowedByPolicy");
  if (response.decision === "deny") return t("chat.interactionCards.approvalDecision.denied");
  if (response.decision === "always") return t("chat.interactionCards.approvalDecision.alwaysAllowed");
  return t(response.decision === "for_task" ? "chat.interactionCards.approvalDecision.allowedForTask" : "chat.interactionCards.approvalDecision.allowedOnce");
}

function reviewChange(request: ApprovalRequestOutput, block: AuthorizationBlockOutput, decision: Exclude<ApprovalChoice, "deny">, acknowledgedBroader: boolean, revision: number | undefined) {
  return {
    acknowledged_broader: block.broader && acknowledgedBroader,
    expected_revision: revision ?? block.writer_revision,
    level: replacementLevel(request, block),
    lifetime: decision === "always" ? "continuing" as const : "task" as const,
    rule_id: block.rule_id,
    writer_context_id: block.writer_context_id,
  };
}

/** A recorded denial can change what it showed. The stopped work stays stopped. */
export function RefusalReview({ request, review, termination }: { request: ApprovalRequestOutput; review: RefusalReviewTarget; termination: ApprovalResponseOutput["termination"] }) {
  const [open, setOpen] = useState(false);
  const [acknowledged, setAcknowledged] = useState<Readonly<Record<string, boolean>>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [savedKeys, setSavedKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [revisions, setRevisions] = useState<Readonly<Record<string, number>>>({});
  const [conflicts, setConflicts] = useState<ReadonlySet<string>>(() => new Set());
  const [liveBlocks, setLiveBlocks] = useState<Readonly<Record<string, AuthorizationBlockOutput>>>({});
  const [reviewChanged, setReviewChanged] = useState<ReadonlySet<string>>(() => new Set());
  const acknowledgementId = useId();
  // A request that can only be allowed once keeps no rule, so a refusal of it leaves nothing to change.
  const grants = request.allow_task || request.allow_always ? uncoveredRequirements(request) : [];
  const reviewable = request.blocks.length > 0 || grants.length > 0;

  async function refreshFacts(): Promise<number | null> {
    try {
      const view = await readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet(review.context.contextId, undefined, review.context.api.fetch);
      const nextRevisions: Record<string, number> = {};
      const nextConflicts = new Set<string>();
      const nextBlocks: Record<string, AuthorizationBlockOutput> = {};
      for (const block of request.blocks) {
        const refreshed = refreshedBlock(view.effective_scopes, block);
        if (refreshed === null || refreshed.conflict) {
          nextConflicts.add(blockKey(block));
          continue;
        }
        nextRevisions[blockKey(block)] = refreshed.revision;
        nextBlocks[blockKey(block)] = refreshed.block;
      }
      setRevisions(nextRevisions);
      setLiveBlocks(nextBlocks);
      setConflicts(nextConflicts);
      return view.revision;
    } catch {
      return null;
    }
  }

  function remember(key: string) {
    setSavedKeys((current) => new Set(current).add(key));
  }

  async function currentBlockRevision(block: AuthorizationBlockOutput): Promise<number | null> {
    const view = await readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet(review.context.contextId, undefined, review.context.api.fetch);
    const refreshed = refreshedBlock(view.effective_scopes, block);
    if (refreshed === null || refreshed.conflict) {
      setConflicts((current) => new Set(current).add(blockKey(block)));
      return null;
    }
    setRevisions((current) => ({ ...current, [blockKey(block)]: refreshed.revision }));
    setLiveBlocks((current) => ({ ...current, [blockKey(block)]: refreshed.block }));
    setConflicts((current) => {
      const next = new Set(current);
      next.delete(blockKey(block));
      return next;
    });
    if (!sameBlockAuthority(block, refreshed.block)) {
      setAcknowledged((current) => ({ ...current, [blockKey(block)]: false }));
      setReviewChanged((current) => new Set(current).add(blockKey(block)));
      return null;
    }
    setReviewChanged((current) => {
      const next = new Set(current);
      next.delete(blockKey(block));
      return next;
    });
    return refreshed.revision;
  }

  async function recheck(block: AuthorizationBlockOutput) {
    if (busy || savedKeys.has(blockKey(block))) return;
    setBusy(true);
    setError(null);
    try {
      await currentBlockRevision(block);
    } catch (reviewError) {
      setError(reviewError);
    } finally {
      setBusy(false);
    }
  }

  async function submitBlock(block: AuthorizationBlockOutput, decision: Exclude<ApprovalChoice, "deny">) {
    if (busy || savedKeys.has(blockKey(block)) || conflicts.has(blockKey(block)) || (block.broader && !acknowledged[blockKey(block)])) return;
    setBusy(true);
    setError(null);
    try {
      const revision = await currentBlockRevision(block);
      if (revision === null) return;
      const intent = createMutationIntent({ contextId: review.context.contextId, messageId: review.requestMessageId, ruleId: blockKey(block), decision });
      await dashboardInteractionsReviewBlock(review.context.contextId, {
        channel_id: review.channelId,
        request_message_id: review.requestMessageId,
        change: reviewChange(request, block, decision, acknowledged[blockKey(block)] === true, revision),
      }, mutationRequestOptions(intent), review.context.api.fetch);
      remember(blockKey(block));
    } catch (reviewError) {
      setError(reviewError);
    } finally {
      setBusy(false);
    }
    await refreshFacts();
  }

  async function submitGrant(requirement: PermissionRequirementOutput, key: string, decision: Exclude<ApprovalChoice, "deny">) {
    if (busy || savedKeys.has(key) || requirement.level === "none") return;
    setBusy(true);
    setError(null);
    try {
      const view = await readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet(review.context.contextId, undefined, review.context.api.fetch);
      const intent = createMutationIntent({ contextId: review.context.contextId, messageId: review.requestMessageId, ruleId: key, decision });
      await dashboardInteractionsReviewBlock(review.context.contextId, {
        channel_id: review.channelId,
        request_message_id: review.requestMessageId,
        grant: {
          object: requirement.object,
          level: requirement.level,
          lifetime: decision === "always" ? "continuing" : "task",
          expected_revision: view.revision,
        },
      }, mutationRequestOptions(intent), review.context.api.fetch);
      remember(key);
    } catch (reviewError) {
      setError(reviewError);
    } finally {
      setBusy(false);
    }
  }

  if (!reviewable) return null;
  return <Grid columns="single" gap="tight" className="approval-review">
    <Text as="p" role="label" tone="loud" className="approval-status">{t(!request.waits_for_decision ? "chat.interactionCards.attemptStopped" : termination === "cancel" ? "chat.interactionCards.cancelledAttempt" : "chat.interactionCards.reviewDoesNotResume")}</Text>
    <Text as="p" role="label" tone="loud" className="approval-status">{t("chat.interactionCards.reviewFutureOnly")}</Text>
    <FailureNote failure={error} />
    {busy ? <p role="status">{t("chat.interactionCards.sendingDecision")}</p> : null}
    {open && request.blocks.length > 0 ? <Text as="p" role="label" tone="loud" className="approval-status">{t("chat.interactionCards.durationRuleReview")}</Text> : null}
    {open || !request.waits_for_decision ? <>
      {request.blocks.map((frozen) => {
        const block = liveBlocks[blockKey(frozen)] ?? frozen;
        const saved = savedKeys.has(blockKey(block));
        const conflict = conflicts.has(blockKey(block));
        const needsAcknowledgement = block.broader && !acknowledged[blockKey(block)];
        return <div key={blockKey(block)}>
          <BlockingRule block={{ ...block, writer_revision: revisions[blockKey(block)] ?? block.writer_revision }} cardContextId={review.context.contextId} />
          {reviewChanged.has(blockKey(block)) && !conflict ? <p className="perdura-text-loud perdura-text-label approval-status" role="status">{t("chat.interactionCards.reviewUpdated")}</p> : null}
          {conflict ? <>
            <p className="perdura-text-loud perdura-text-label approval-status" role="alert">{t("chat.interactionCards.reviewConflict")}</p>
            <Cluster gap="tight" className="approval-actions">
              <Button data-review="refresh" disabled={busy} onClick={() => { void recheck(block); }} size="sm" variant="secondary">{t("chat.interactionCards.reviewRefresh")}</Button>
            </Cluster>
          </> : null}
          {saved ? <p role="status">{t("chat.interactionCards.reviewSaved")}</p> : <Cluster gap="tight" className="approval-actions">
            {request.allow_always ? <Button data-review="always" disabled={busy || conflict || needsAcknowledgement} onClick={() => { void submitBlock(block, "always"); }} size="sm" variant="primary">{t("chat.interactionCards.changeRule")}</Button> : null}
          </Cluster>}
          {block.broader && !saved ? <BroaderAcknowledgement checked={acknowledged[blockKey(block)] === true} id={`${acknowledgementId}-${encodeURIComponent(blockKey(block))}`} onChange={(checked) => setAcknowledged((current) => ({ ...current, [blockKey(block)]: checked }))} /> : null}
        </div>;
      })}
      {open && grants.length > 0 ? <Text as="p" role="label" tone="loud" className="approval-status">{durationSentence({ ...request, blocks: [] })}</Text> : null}
      {grants.map((requirement, index) => {
        const key = `grant:${index}`;
        const saved = savedKeys.has(key);
        return <div key={key}>
          <PermissionSubject subject={requirement} />
          <dl>
            <Fact term={t("chat.interactionCards.owner")} value={ownerName(requirement.object, review.context.contextId)} />
            <Fact term={t("chat.interactionCards.askedBy")} value={workspaceName(review.context.contextId, review.context.contextId)} />
          </dl>
          {saved ? <p role="status">{t("chat.interactionCards.futureGrantSaved")}</p> : open ? <Cluster gap="tight" className="approval-actions">
            <Button data-review="approve" disabled={busy} onClick={() => { void submitGrant(requirement, key, "approve"); }} size="sm" variant="primary">{t("chat.interactionCards.allowOnce")}</Button>
            {request.allow_always ? <Button data-review="always" disabled={busy} onClick={() => { void submitGrant(requirement, key, "always"); }} size="sm" variant="secondary">{t("chat.interactionCards.alwaysAllow")}</Button> : null}
          </Cluster> : null}
        </div>;
      })}
    </> : null}
    <Button aria-expanded={open} disabled={busy} onClick={() => setOpen(!open)} size="sm" variant="secondary">{t("chat.interactionCards.reviewRefusal")}</Button>
  </Grid>;
}

export type RefusalReviewTarget = Readonly<{
  channelId: string;
  context: InteractionContext;
  requestMessageId: string;
}>;

/** A recorded answer retains its original object requirements and lifetime, never a reconstructed current grant. */
export function ApprovalDecisionRow({ event, footer, request, requestEvent, response, review = null }: {
  event: ChannelChatEventViewModel;
  footer: ReactNode;
  request: ApprovalRequestOutput | null;
  requestEvent: ChannelChatEventViewModel | null;
  response: ApprovalResponseOutput | null;
  review?: RefusalReviewTarget | null;
}) {
  const [open, setOpen] = useState(false);
  const detailId = useId();
  const byPolicy = event.interactionDecision?.answeredByPolicy ?? false;
  const denied = response?.decision === "deny";
  const chosenScope = response?.scope?.target ?? null;
  const folder = request === null ? null : workspaceFolder(request);
  const object = chosenScope ?? (folder !== null ? folder.replace(/\/+$/, "").split("/").at(-1) ?? folder : request === null ? interactionTitle(event.replyParent?.preview ?? "") : permissionsObject(request.permissions));
  const sender = requestEvent ?? null;
  return <ChatBubble bubbleClassName="chat-bubble--decision" footer={footer} kind="agent" senderIdentity={sender?.senderName != null && sender.senderAvatarLabel != null ? { avatarLabel: senderAvatar(sender), name: sender.senderName, isOperator: sender.senderIsOperator, sourceLabel: sender.senderSourceLabel } : undefined}>
    <Button variant="row" className="perdura-text-metadata approval-decision" aria-expanded={open} aria-controls={detailId} aria-label={`${decisionLabel(response, byPolicy)} ${object} · ${t("chat.interactionCards.approvalDecision.expand")}`} onClick={() => setOpen(!open)}>
      {response === null ? null : <Inline as="span" className={`approval-decision-mark ${denied ? "is-denied" : "is-allowed"}`}>{denied ? <X aria-hidden="true" size={14} weight="bold" /> : <Check aria-hidden="true" size={14} weight="bold" />}</Inline>}
      <b>{decisionLabel(response, byPolicy)}</b>
      {object === "" ? null : <span className="approval-decision-object" {...whenTruncated()}>{object}</span>}
      <time>{event.sentAtLabel}</time>
      <CaretRight aria-hidden="true" className="approval-decision-chevron" size={12} weight="bold" />
    </Button>
    {open ? <Grid as="dl" columns="implicit" gap="tight" className="perdura-text-metadata approval-decision-detail" id={detailId}>
      {request?.permissions.map((permission, index) => isPluginRequest([permission]) ? <div className="approval-decision-authority" key={`plugin:${index}`}><dd><PluginRequestSummary permission={permission} /></dd></div> : null)}
      {request?.permissions.filter(permission => !isPluginRequest([permission])).map((permission, index) => <div key={`reason:${index}`}><dt>{t("chat.interactionCards.approvalDecision.reason")}</dt><dd>{approvalReason(permission)}</dd></div>)}
      {request?.permissions.filter(permission => !isPluginRequest([permission])).map((permission, index) => <div className="approval-decision-authority" key={`scope:${index}`}><dt>{t("chat.interactionCards.approvalDecision.scope")}</dt><dd><ApprovalScopeBlock cardContextId={review?.context.contextId} permission={permission} /></dd></div>)}
      {chosenScope ? <div><dt>{t("chat.interactionCards.approvalDecision.scope")}</dt><dd><code className="access-path">{chosenScope}</code></dd></div> : null}
      {request?.blocks.map((block) => {
        const change = response?.rule_changes.find(item => item.writer_context_id === block.writer_context_id && item.rule_id === block.rule_id);
        return change === undefined ? null : <div className="approval-decision-authority" key={blockKey(block)}><dt>{t("chat.interactionCards.reviewedRule")}</dt><dd><BlockingRule block={{ ...block, level: change.level, lifetime: change.lifetime, writer_revision: change.expected_revision }} cardContextId={review?.context.contextId ?? requestEvent?.interactionOwner?.context_id ?? block.requesting_context_id} /></dd></div>;
      })}
      {response === null || denied || byPolicy ? null : <div><dt>{t("chat.interactionCards.approvalDecision.lifetime")}</dt><dd>{t(response.decision === "always" ? "personal.permissionLifetimes.continuing" : response.decision === "approve" && (request?.always_allow.length ?? 0) > 0 ? "chat.interactionCards.approvalDecision.once" : "personal.permissionLifetimes.task")}</dd></div>}
      {denied ? <div><dt>{t("chat.interactionCards.approvalDecision.scope")}</dt><dd>{t(response?.termination === "cancel" ? "chat.interactionCards.cancelledAttempt" : "chat.interactionCards.approvalDecision.declineEffect")}</dd></div> : null}
      {response?.comment ? <div><dt>{t("chat.interactionCards.approvalDecision.note")}</dt><dd>{response.comment}</dd></div> : null}
    </Grid> : null}
    {denied && request !== null && review !== null ? <RefusalReview request={request} review={review} termination={response?.termination} /> : null}
  </ChatBubble>;
}
