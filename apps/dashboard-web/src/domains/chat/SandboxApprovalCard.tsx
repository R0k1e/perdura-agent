import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { useId, useState, type ReactNode } from "react";
import type { AlwaysAllowEntryOutput, ApprovalRequestOutput } from "@/generated/ui/schemas";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { Select, type SelectOption } from "@/primitives/Select";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { PluginRequestSummary } from "./PluginRequestSummary";
import { isPluginRequest } from "@/infra/i18n/pluginRequest";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

type ApprovalRequestView = ApprovalRequestOutput;
type CommandActionView = Extract<NonNullable<ApprovalRequestView["permissions"][number]["action"]>, { kind: "command" }>;
type CommandScriptView = NonNullable<CommandActionView["script"]>;

/** The lines of a script the card shows before the person expands it. */
export const SCRIPT_PREVIEW_LINES = 20;

/** One card of a checklist: its event and its canonical request. */
export type SandboxApprovalItem = Readonly<{ event: ChannelChatEventViewModel; request: ApprovalRequestView }>;

/** What the person chose for one card of the group. */
export type SandboxApprovalAnswer = Readonly<{
  event: ChannelChatEventViewModel;
  decision: "approve" | "for_task" | "always" | "deny";
  scope: AlwaysAllowEntryOutput | null;
  comment: string;
}>;

type Choice = "approve" | "for_task" | "always";

/** The folder a workspace.open request asks to open a workspace in, or null for any other request. */
export function workspaceFolder(request: Pick<ApprovalRequestView, "permissions">): string | null {
  const requirements = request.permissions.flatMap(permission => permission.requirements);
  const [first] = requirements;
  if (first === undefined || !requirements.every(requirement => requirement.object.kind === "runtime_resource" && requirement.object.resource_kind === "workspace_folder")) return null;
  return first.object.kind === "runtime_resource" ? first.object.resource_identity : null;
}

/** A sandbox leaving or a workspace folder a person decides with four choices, alone or as a checklist. */
export function isSandboxApproval(request: ApprovalRequestView): boolean {
  return (request.always_allow.length > 0 || workspaceFolder(request) !== null) && request.blocks.length === 0 && request.waits_for_decision;
}

function sameEntry(left: AlwaysAllowEntryOutput, right: AlwaysAllowEntryOutput): boolean {
  return JSON.stringify([left.kind, left.target, left.extent, left.command ?? null]) === JSON.stringify([right.kind, right.target, right.extent, right.command ?? null]);
}

function homeRelative(path: string): string {
  const match = /^\/(?:Users|home)\/[^/]+(\/.*)?$/.exec(path);
  return match === null ? path : `~${match[1] ?? ""}`;
}

/** A long path keeps its last folders and its name, which tell items apart. */
function shortPath(path: string): string {
  const relative = homeRelative(path);
  const parts = relative.split("/");
  return parts.length > 5 ? `…/${parts.slice(-4).join("/")}` : relative;
}

/** The label of a wider grant, in the words of what it covers. */
function scopeLabel(scope: AlwaysAllowEntryOutput): string {
  if (scope.kind === "network") return t("chat.interactionCards.sandbox.scopeHost", { host: scope.target });
  if (scope.kind === "shell-external") return t("chat.interactionCards.sandbox.scopeCommand", { command: scope.target.replace(/ \*$/, "") });
  return t("chat.interactionCards.sandbox.scopeFolder", { path: `${shortPath(scope.target)}/` });
}

function commonScopes(requests: readonly ApprovalRequestView[]): AlwaysAllowEntryOutput[] {
  const [first, ...rest] = requests;
  if (first === undefined) return [];
  return first.scope_options.filter(option => rest.every(request => request.scope_options.some(other => sameEntry(other, option))));
}

/** The exact object of one request: its command, its URL, or its path. */
function ObjectBox({ request }: { request: ApprovalRequestView }) {
  const folder = workspaceFolder(request);
  if (folder !== null) return <code className="approval-object"><FolderText path={folder} /></code>;
  return <>{request.permissions.map((permission, index) => {
    if (isPluginRequest([permission])) return <PluginRequestSummary key={index} permission={permission} />;
    const action = permission.action;
    if (action?.kind === "command") {
      return <Grid columns="single" gap="tight" key={index}>
        <code className="approval-object"><b>{request.always_allow[0]?.target ?? action.argv.join(" ")}</b></code>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts">
          <span>{t("chat.interactionCards.sandbox.directory", { path: homeRelative(action.cwd) })}</span>
          <span className={action.runs_as === "root" ? "approval-fact--root" : undefined}>{t(action.runs_as === "root" ? "chat.interactionCards.sandbox.runsAsRoot" : "chat.interactionCards.sandbox.runsAsPerson")}</span>
          {!request.allow_task && !request.allow_always ? <span>{t("chat.interactionCards.sandbox.eachTime")}</span> : null}
        </Row>
        {action.script == null ? null : <ScriptBox script={action.script} />}
        {action.stdin_secret == null ? null : <Row as="p" gap="normal" wrap="wrap" className="approval-facts"><span>{t("chat.interactionCards.sandbox.stdinSecret", { name: action.stdin_secret })}</span></Row>}
        {action.runs_any_code ? <Text as="p" role="metadata" className="approval-runs-code">{t("chat.interactionCards.sandbox.runsAnyCode")}</Text> : null}
        {request.allow_task && (action.script != null || action.stdin_secret != null || action.runs_any_code) ? <Row as="p" gap="normal" wrap="wrap" className="approval-facts"><span>{t("chat.interactionCards.sandbox.taskCoversScript")}</span></Row> : null}
      </Grid>;
    }
    if (action?.kind === "web_request") {
      return <Grid columns="single" gap="tight" key={index}>
        <code className="approval-object">{action.method} <b>{action.url}</b></code>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts"><span>{t("chat.interactionCards.sandbox.networkOff")}</span></Row>
      </Grid>;
    }
    if (action?.kind === "page") {
      return <Grid columns="single" gap="tight" key={index}>
        <code className="approval-object"><b>{action.url}</b></code>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts">
          {permission.boundaries.includes("network") ? <span>{t("chat.interactionCards.sandbox.networkOff")}</span> : null}
          <span>{t("chat.interactionCards.sandbox.onceCoversPage", { host: action.host })}</span>
        </Row>
      </Grid>;
    }
    if (action?.kind === "subscription" && action.source === "scheduled_command") {
      return <Grid columns="single" gap="tight" key={index}>
        {request.always_allow.map(item => <code className="approval-object" key={item.target}><ItemText item={item} /></code>)}
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts approval-scheduled-command">
          <span>{t("chat.interactionCards.sandbox.scheduledCommand", { name: action.subscription ?? action.target, command: action.target })}</span>
        </Row>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts"><span>{t("chat.interactionCards.sandbox.onceCoversScheduledCommand")}</span></Row>
      </Grid>;
    }
    if (action?.kind === "subscription") {
      return <Grid columns="single" gap="tight" key={index}>
        <code className="approval-object"><b>{homeRelative(action.target)}</b></code>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts"><span>{t("chat.interactionCards.sandbox.onceCoversWatch")}</span></Row>
      </Grid>;
    }
    if (action?.kind === "file") {
      return <Grid columns="single" gap="tight" key={index}>
        <code className="approval-object"><b>{homeRelative(action.path)}</b></code>
        <Row as="p" gap="normal" wrap="wrap" className="approval-facts">
          {[...new Set(permission.requirements.map(requirement => requirement.level))].map(level => <span key={level}>{t(level === "read_write" ? "chat.interactionCards.sandbox.access.read_write" : "chat.interactionCards.sandbox.access.read")}</span>)}
          <span>{t("chat.interactionCards.sandbox.onceCoversFile")}</span>
        </Row>
      </Grid>;
    }
    const items = request.always_allow;
    return <Grid columns="single" gap="tight" key={index}>
      {items.map(item => <code className="approval-object" key={item.target}><ItemText item={item} /></code>)}
      <Row as="p" gap="normal" wrap="wrap" className="approval-facts">
        {[...new Set(permission.requirements.filter(requirement => requirement.object.kind === "filesystem").map(requirement => requirement.level))].map(level => <span key={level}>{t(level === "read_write" ? "chat.interactionCards.sandbox.access.read_write" : "chat.interactionCards.sandbox.access.read")}</span>)}
        {permission.boundaries.includes("network") ? <span>{t("chat.interactionCards.sandbox.networkOff")}</span> : null}
      </Row>
    </Grid>;
  })}</>;
}

/** A command's script: its first lines, its line count, and the rest on request. */
function ScriptBox({ script }: { script: CommandScriptView }) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const lines = script.text.split("\n");
  if (lines.at(-1) === "") lines.pop();
  const long = lines.length > SCRIPT_PREVIEW_LINES;
  const shown = expanded || !long ? lines : lines.slice(0, SCRIPT_PREVIEW_LINES);
  const hidden = script.line_count - shown.length;
  return <Grid columns="single" gap="tight" className="approval-script">
    <Text as="p" role="metadata">{t(script.source === "stdin" ? "chat.interactionCards.sandbox.scriptStdin" : "chat.interactionCards.sandbox.scriptArgument", { count: script.line_count })}</Text>
    <pre className="approval-object approval-script-text" id={id} tabIndex={0}>{shown.join("\n")}</pre>
    {hidden > 0 ? <Text as="p" role="metadata" className="approval-script-more">{t("chat.interactionCards.sandbox.scriptHidden", { count: hidden })}</Text> : null}
    {long ? <Button aria-controls={id} aria-expanded={expanded} onClick={() => setExpanded(!expanded)} size="sm" variant="link">
      {expanded ? t("chat.interactionCards.collapseBody") : t("chat.interactionCards.sandbox.scriptShowAll", { count: script.line_count })}
    </Button> : null}
  </Grid>;
}

function FolderText({ path }: { path: string }) {
  const relative = homeRelative(path.replace(/\/+$/, ""));
  const slash = relative.lastIndexOf("/");
  return <>{relative.slice(0, slash + 1)}<b>{relative.slice(slash + 1)}</b></>;
}

function ItemText({ item }: { item: AlwaysAllowEntryOutput }) {
  if (item.kind === "write-outside" || item.kind === "read-protected") {
    const slash = item.target.lastIndexOf("/");
    return <>{homeRelative(item.target.slice(0, slash + 1))}<b>{item.target.slice(slash + 1)}</b></>;
  }
  return <b>{item.target}</b>;
}

function itemSummary(request: ApprovalRequestView): string {
  const action = request.permissions.find(permission => permission.action != null)?.action;
  if (action?.kind === "web_request") return `${action.method} ${action.url}`;
  if (action?.kind === "subscription" && action.source === "file") return shortPath(action.target);
  const folder = workspaceFolder(request);
  if (folder !== null) return shortPath(folder);
  return request.always_allow.map(item => item.kind === "write-outside" || item.kind === "read-protected" ? shortPath(item.target) : item.target).join(", ");
}

export function SandboxApprovalCard({ items, busy, submitted, error, onAnswer }: {
  items: readonly SandboxApprovalItem[];
  busy: boolean;
  submitted: boolean;
  error: unknown;
  onAnswer: (answers: readonly SandboxApprovalAnswer[]) => void;
}): ReactNode {
  // Approvals already present at first view start ticked; any approval that
  // joins an open card later arrives unticked so nothing appearing under the
  // pointer can be allowed by accident.
  const [ticked, setTicked] = useState<ReadonlySet<string>>(() => new Set(items.map(item => item.event.messageId)));
  const [scopeKey, setScopeKey] = useState("item");
  const [denying, setDenying] = useState(false);
  const [message, setMessage] = useState("");
  // The choice whose answer is in flight; only it shows the pending state.
  const [sent, setSent] = useState<SandboxApprovalAnswer["decision"] | null>(null);
  const pending = busy ? sent : null;
  const messageId = useId();
  const checklist = items.length > 1;
  const chosen = items.filter(item => ticked.has(item.event.messageId));
  const requests = chosen.map(item => item.request);
  const onceOnly = items.some(item => !item.request.allow_task && !item.request.allow_always);
  // A program that runs any code is allowed once or for this task, never stored.
  const neverStored = items.some(item => !item.request.allow_always);
  const scopes = commonScopes(requests);
  const scope = scopeKey === "item" ? null : scopes[Number(scopeKey)] ?? null;
  const disabled = busy || submitted;
  const scopeOptions: SelectOption<string>[] = [
    { value: "item", label: t(checklist ? "chat.interactionCards.sandbox.scopeEach" : "chat.interactionCards.sandbox.scopeItem") },
    ...scopes.map((option, index) => ({ value: String(index), label: scopeLabel(option) })),
  ];

  function answer(decision: Choice) {
    if (chosen.length === 0) return;
    setSent(decision);
    onAnswer(items.map(item => ticked.has(item.event.messageId)
      ? { event: item.event, decision, scope: decision === "approve" ? null : scope, comment: "" }
      : { event: item.event, decision: "deny", scope: null, comment: "" }));
  }

  function deny() {
    setSent("deny");
    onAnswer(items.map(item => ({ event: item.event, decision: "deny", scope: null, comment: message.trim() })));
  }

  function picker(choice: Choice): ReactNode {
    if (scopes.length === 0) return null;
    return <span className="approval-scope-pick" key={choice}><Select
      ariaLabel={t("chat.interactionCards.sandbox.scopeLabel")}
      disabled={disabled}
      emptyOptionsMessage={t("chat.interactionCards.sandbox.scopeItem")}
      onChange={setScopeKey}
      options={scopeOptions}
      placeholder={t("chat.interactionCards.sandbox.scopeItem")}
      value={scopeKey}
    /></span>;
  }

  return <Grid columns="single" gap="normal" className="approval-sandbox">
    {checklist ? null : <Why request={items[0]!.request} />}
    {checklist
      ? <Grid as="ul" columns="single" gap="0" className="approval-checklist" aria-label={t("chat.interactionCards.sandbox.items")}>
        {items.map(item => {
          const on = ticked.has(item.event.messageId);
          return <Row as="li" align="center" gap="normal" className={on ? "approval-check" : "approval-check is-off"} key={item.event.messageId}>
            <CheckboxControl aria-label={itemSummary(item.request)} checked={on} disabled={disabled} onChange={(event) => {
              const next = new Set(ticked);
              if (event.currentTarget.checked) next.add(item.event.messageId); else next.delete(item.event.messageId);
              setTicked(next);
              setScopeKey("item");
            }} />
            <span className="approval-check-text" title={item.request.always_allow.map(entry => entry.target).join("\n")}>{itemSummary(item.request)}</span>
          </Row>;
        })}
      </Grid>
      : <ObjectBox request={items[0]!.request} />}
    <FailureNote failure={error} />
    {busy ? <p role="status">{t("chat.interactionCards.sendingDecision")}</p> : null}
    {denying ? <Grid columns="single" gap="tight" className="approval-deny-form">
      <label htmlFor={messageId}><Text role="metadata">{t("chat.interactionCards.sandbox.denyMessage")}</Text></label>
      <textarea id={messageId} className="field field--area agent-ask-comment-input" disabled={disabled} onChange={(event) => setMessage(event.currentTarget.value)} rows={2} value={message} />
      <Row align="center" gap="tight">
        <Button aria-busy={pending === "deny"} className="approval-deny" data-decision="deny" disabled={disabled} onClick={deny} size="sm" variant="secondary">{t("chat.interactionCards.sandbox.denySend")}</Button>
        <Button disabled={disabled} onClick={() => setDenying(false)} size="sm" variant="ghost">{t("chat.interactionCards.sandbox.back")}</Button>
      </Row>
    </Grid> : <Grid columns="single" gap="tight" className="approval-choices">
      <Button aria-busy={pending === "approve"} className="approval-choice" data-decision="approve" disabled={disabled || chosen.length === 0} onClick={() => answer("approve")} variant={pending === null || pending === "approve" ? "primary" : "secondary"}>
        {checklist ? t("chat.interactionCards.sandbox.allowTicked", { count: chosen.length }) : t("chat.interactionCards.sandbox.allowOnce")}
      </Button>
      {onceOnly ? null : <>
        <Row align="center" gap="tight" className="approval-choice-row">
          <Button aria-busy={pending === "for_task"} className="approval-choice" data-decision="for_task" disabled={disabled || chosen.length === 0} onClick={() => answer("for_task")} variant={pending === "for_task" ? "primary" : "secondary"}>{t("chat.interactionCards.sandbox.allowTask")}</Button>
          {picker("for_task")}
        </Row>
        {neverStored ? null : <Row align="center" gap="tight" className="approval-choice-row">
          <Button aria-busy={pending === "always"} className="approval-choice" data-decision="always" disabled={disabled || chosen.length === 0} onClick={() => answer("always")} variant={pending === "always" ? "primary" : "secondary"}>{t("chat.interactionCards.sandbox.allowAlways")}</Button>
          {picker("always")}
        </Row>}
      </>}
      <Button className="approval-choice approval-deny" data-decision="deny" disabled={disabled} onClick={() => setDenying(true)} variant="ghost">
        {t(checklist ? "chat.interactionCards.sandbox.denyAll" : "chat.interactionCards.sandbox.deny")}
      </Button>
    </Grid>}
  </Grid>;
}

function Why({ request }: { request: ApprovalRequestView }) {
  const action = request.permissions.find(permission => permission.action?.kind === "command")?.action;
  if (action?.kind !== "command") return null;
  return <Text as="p" role="prose" className="approval-why">{action.justification}</Text>;
}
