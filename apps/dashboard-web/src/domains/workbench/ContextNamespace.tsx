import type { ContextFocus, ContextPage, ContextTarget, NamespaceBinding } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import type {
  DashboardCodeRunRefOutput,
  DashboardNamespaceHandleViewOutput,
  DashboardNamespaceVariableViewOutput,
  DashboardNamespaceViewOutput,
} from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import { formatByteSize } from "@/primitives/byteSize";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RecordedOutput } from "@/primitives/RecordedOutput";
import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { ProductSection } from "@/shell/ProductPage";
import { ApiError } from "@/infra/platform/apiError";
import { useContextNamespace } from "./codeRunQueries";
import { HandleStateChips } from "./HandleStateChips";

type OpenCodeRun = (ref: DashboardCodeRunRefOutput) => void;

const SCALAR_VARIABLE_TYPES = new Set([
  "bool",
  "bytes",
  "float",
  "int",
  "NoneType",
  "Path",
  "PosixPath",
  "str",
]);

const HANDLE_LIFECYCLE_KEYS: Readonly<Record<string, TranslationKey>> = {
  durable_control: "workbench.namespace.handleLifecycleKind.durable_control",
  logical_view: "workbench.namespace.handleLifecycleKind.logical_view",
  resource: "workbench.namespace.handleLifecycleKind.resource",
};

const HANDLE_SUBJECT_KEYS = [
  "goal",
  "title",
  "name",
  "url",
  "command",
  "source",
  "path",
  "work_item_id",
  "subscription_id",
  "operation_id",
  "context_id",
  "channel_id",
  "message_id",
] as const;

function formatFactValue(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}

function handleSubject(handle: DashboardNamespaceHandleViewOutput): string | null {
  const details = handle.details ?? {};
  const identity = handle.identity ?? {};
  for (const key of HANDLE_SUBJECT_KEYS) {
    const fromDetails = details[key];
    if (fromDetails !== undefined && fromDetails !== null && fromDetails !== "") {
      return `${key}=${formatFactValue(fromDetails)}`;
    }
    const fromIdentity = identity[key];
    if (fromIdentity !== undefined && fromIdentity !== null && fromIdentity !== "") {
      return `${key}=${formatFactValue(fromIdentity)}`;
    }
  }
  const firstIdentity = Object.entries(identity)[0];
  if (firstIdentity !== undefined) {
    return `${firstIdentity[0]}=${formatFactValue(firstIdentity[1])}`;
  }
  return null;
}

function variableSharePercent(bytes: number, totalBytes: number): number | null {
  if (totalBytes <= 0) return null;
  return Math.round((bytes / totalBytes) * 1000) / 10;
}

function unsavedReason(variable: DashboardNamespaceVariableViewOutput): string | null {
  if (variable.saved) return null;
  if (
    variable.unsaved_kind === "buffer_over_object_limit" &&
    variable.unsaved_buffer_bytes != null &&
    variable.unsaved_limit_bytes != null
  ) {
    return t("workbench.namespace.variableUnsavedBuffer", {
      buffer: formatByteSize(variable.unsaved_buffer_bytes),
      limit: formatByteSize(variable.unsaved_limit_bytes),
    });
  }
  if (variable.unsaved_kind === "unserializable" && variable.unsaved_detail) {
    return t("workbench.namespace.variableUnsavedUnserializable", {
      detail: variable.unsaved_detail,
    });
  }
  return t("workbench.namespace.variableUnsavedGeneric");
}

function variableInlinePreview(variable: DashboardNamespaceVariableViewOutput) {
  if (!SCALAR_VARIABLE_TYPES.has(variable.type_label) || variable.excerpt.length > 120) {
    return null;
  }
  return (
    <Text as="code" role="metadata" className="namespace-variable-preview">
      {variable.excerpt}
    </Text>
  );
}

function WrittenBy({
  writer,
  title,
  onOpen,
}: {
  writer: DashboardCodeRunRefOutput | null | undefined;
  title: string | null | undefined;
  onOpen: OpenCodeRun;
}) {
  if (writer == null) return null;
  return (
    <Button variant="link" size="sm" onClick={() => onOpen(writer)}>
      {t("workbench.namespace.writtenBy", { title: title ?? t("workbench.codeRun.heading") })}
    </Button>
  );
}

function VariableRow({
  variable,
  totalBytes,
  oversizedThreshold,
  expanded = false,
  onOpen,
}: {
  variable: DashboardNamespaceVariableViewOutput;
  totalBytes: number;
  oversizedThreshold: number;
  expanded?: boolean;
  onOpen: OpenCodeRun;
}) {
  const share = variableSharePercent(variable.estimated_bytes, totalBytes);
  const unsaved = unsavedReason(variable);
  return (
    <DisclosurePanel
      className="namespace-entry"
      defaultOpen={expanded}
      summary={
        <Grid columns="single" gap="tight" className="namespace-entry-summary">
          <Cluster align="baseline" gap="normal" className="namespace-entry-head">
            <code title={variable.name}>{variable.name}</code>
            <Text role="metadata" truncate>
              {variable.type_label}
            </Text>
            <Inline align="center" gap="tight" className="namespace-entry-badges">
              <Text role="metadata" className="namespace-entry-size">
                {formatByteSize(variable.estimated_bytes)}
                {share === null ? "" : ` (${t("workbench.namespace.variableShare", { percent: share })})`}
              </Text>
              <small className={`badge ${variable.saved ? "is-neutral" : "is-wait"}`}>
                {t(variable.saved ? "workbench.namespace.variableSaved" : "workbench.namespace.variableNotSaved")}
              </small>
              {variable.oversized ? (
                <small className="badge is-danger">{t("workbench.namespace.variableOversized")}</small>
              ) : null}
            </Inline>
          </Cluster>
          {variableInlinePreview(variable)}
        </Grid>
      }
    >
      <Grid columns="single" gap="tight" className="namespace-entry-body">
        <RecordedOutput text={variable.excerpt} />
        {unsaved === null ? null : (
          <Text as="p" role="supporting" className="namespace-entry-warning">
            {unsaved}
          </Text>
        )}
        {variable.oversized ? (
          <Text as="p" role="supporting" className="namespace-entry-warning">
            {t("workbench.namespace.variableOversizedDetail", {
              threshold: formatByteSize(oversizedThreshold),
            })}
          </Text>
        ) : null}
        {variable.created_by == null ? null : <Text role="metadata">{t("workbench.namespace.createdBy", { id: variable.created_by })}</Text>}
        {variable.writes == null ? null : <Text role="metadata">{variable.writes === 1 ? t("workbench.namespace.oneWrite") : t("workbench.namespace.writes", { count: variable.writes })}</Text>}
        <WrittenBy writer={variable.written_by} title={variable.written_by_title} onOpen={onOpen} />
      </Grid>
    </DisclosurePanel>
  );
}

function HandleRow({ handle, expanded = false }: { handle: DashboardNamespaceHandleViewOutput; expanded?: boolean }) {
  const subject = handleSubject(handle);
  const sinceText =
    handle.since == null
      ? t("workbench.namespace.handleSinceUnknown")
      : t("workbench.namespace.handleSince", { time: formatAbsoluteInstant(handle.since) });
  const identityEntries = Object.entries(handle.identity ?? {});
  const detailEntries = Object.entries(handle.details ?? {});
  const lifecycleKey = HANDLE_LIFECYCLE_KEYS[handle.lifecycle];
  return (
    <DisclosurePanel
      className="namespace-entry"
      defaultOpen={expanded}
      summary={
        <Grid columns="single" gap="tight" className="namespace-entry-summary">
          <Cluster align="baseline" gap="normal" className="namespace-entry-head">
            <code title={handle.name}>{handle.name}</code>
            <Text role="metadata" truncate>
              {handle.type_label}
            </Text>
            <HandleStateChips
              state={{
                reference: handle.reference,
                session: handle.session,
                result: handle.result,
                operationOutcome: handle.operation_outcome,
              }}
            />
            <Text role="metadata" className="namespace-handle-since">
              {sinceText}
            </Text>
          </Cluster>
          {subject === null ? null : (
            <Text as="span" role="metadata" truncate className="namespace-handle-subject">
              {subject}
            </Text>
          )}
        </Grid>
      }
    >
      <Grid columns="single" gap="tight" className="namespace-entry-body">
        <Grid as="dl" columns="implicit" gap="tight" className="namespace-handle-facts">
          <div>
            <dt>{t("workbench.namespace.handleLifecycle")}</dt>
            <dd>{lifecycleKey ? t(lifecycleKey) : handle.lifecycle}</dd>
          </div>
          {identityEntries.map(([key, value]) => (
            <div key={`id:${key}`}>
              <dt>{key}</dt>
              <dd>
                <code>{formatFactValue(value)}</code>
              </dd>
            </div>
          ))}
          {detailEntries.map(([key, value]) => (
            <div key={`detail:${key}`}>
              <dt>{key}</dt>
              <dd>{formatFactValue(value)}</dd>
            </div>
          ))}
        </Grid>
      </Grid>
    </DisclosurePanel>
  );
}

function NamespaceEntry({
  name,
  type,
  children,
}: {
  name: string;
  type: string;
  children: React.ReactNode;
}) {
  return (
    <DisclosurePanel
      className="namespace-entry"
      summary={
        <Row as="span" align="baseline" gap="normal" className="namespace-entry-head">
          <code>{name}</code>
          <Text role="metadata" truncate>
            {type}
          </Text>
        </Row>
      }
    >
      <Grid columns="single" gap="tight" className="namespace-entry-body">
        {children}
      </Grid>
    </DisclosurePanel>
  );
}

export function NamespaceContent({
  namespace,
  binding,
  onOpen,
}: {
  namespace: DashboardNamespaceViewOutput;
  binding?: NamespaceBinding;
  onOpen: OpenCodeRun;
}) {
  const { variables, functions, handles, removed } = namespace;
  if (binding !== undefined) {
    const matches = (item: { name: string }) => item.name === binding.publicPath;
    if (binding.kind === "variable") {
      const variable = variables.find(matches);
      if (variable !== undefined) return <VariableRow expanded variable={variable} totalBytes={namespace.total_bytes} oversizedThreshold={namespace.oversized_resident_bytes} onOpen={onOpen} />;
    } else {
      const handle = handles.find(matches);
      if (handle !== undefined) return <HandleRow expanded handle={handle} />;
    }
    return <Text role="supporting">{t("workbench.namespace.gone")}</Text>;
  }
  if (variables.length + functions.length + handles.length + removed.length === 0) {
    return (
      <Text as="p" role="supporting">
        {t("workbench.namespace.empty")}
      </Text>
    );
  }
  const orderedHandles = [...handles].sort((left, right) => Number(right.open) - Number(left.open));
  const openHandleCount = handles.filter((item) => item.open).length;
  return (
    <Grid columns="single" gap="normal" className="namespace">
      <section>
        <h3>
          <span>{t("workbench.namespace.variables")}</span>
          <small>
            {t("workbench.namespace.variablesCount", { count: variables.length })} ·{" "}
            {t("workbench.namespace.totalMemory", { size: formatByteSize(namespace.total_bytes) })}
          </small>
        </h3>
        {variables.length === 0 ? (
          <Text as="p" role="supporting">
            {t("workbench.namespace.variablesEmpty")}
          </Text>
        ) : (
          variables.map((item) => (
            <VariableRow
              key={item.name}
              onOpen={onOpen}
              oversizedThreshold={namespace.oversized_resident_bytes}
              totalBytes={namespace.total_bytes}
              variable={item}
            />
          ))
        )}
      </section>

      {removed.length === 0 ? null : <section>
        <h3>{t("workbench.namespace.removed")}</h3>
        {removed.map(item => <Grid key={item.name} columns="single" gap="tight" className="namespace-entry">
          <code title={item.name} className="namespace-variable-preview">{item.name}</code>
          {item.created_by === null ? null : <Text role="metadata">{t("workbench.namespace.createdBy", { id: item.created_by })}</Text>}
          <Text role="metadata">{item.writes === 1 ? t("workbench.namespace.oneWrite") : t("workbench.namespace.writes", { count: item.writes })}</Text>
          <Text role="metadata">{t("workbench.namespace.removedBy", { id: item.removed_by })}</Text>
        </Grid>)}
      </section>}
      <section>
        <h3>
          <span>{t("workbench.namespace.handles")}</span>
          <small>
            {t("workbench.namespace.handlesCount", {
              open: openHandleCount,
              total: handles.length,
            })}
          </small>
        </h3>
        {orderedHandles.length === 0 ? (
          <Text as="p" role="supporting">
            {t("workbench.namespace.handlesEmpty")}
          </Text>
        ) : (
          orderedHandles.map((item) => <HandleRow handle={item} key={item.name} />)
        )}
      </section>

      {functions.length === 0 ? null : (
        <section>
          <h3>{t("workbench.namespace.functions")}</h3>
          {functions.map((item) => (
            <NamespaceEntry key={item.name} name={item.name} type={item.signature}>
              {item.documentation === "" ? null : (
                <Text as="p" role="supporting">
                  {item.documentation}
                </Text>
              )}
              <WrittenBy writer={item.written_by} title={item.written_by_title} onOpen={onOpen} />
            </NamespaceEntry>
          ))}
        </section>
      )}
    </Grid>
  );
}

export function ContextNamespacePanel({
  api,
  target,
  onNavigate,
  embedded = false,
  quietEmpty = false,
  codeRunId,
  binding,
}: {
  api: ApiClient | null;
  target: ContextTarget;
  onNavigate: (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
  embedded?: boolean;
  quietEmpty?: boolean;
  codeRunId?: string;
  binding?: NamespaceBinding;
}) {
  const query = useContextNamespace(api, target, codeRunId);
  const open: OpenCodeRun = (ref) =>
    onNavigate(
      { connectionId: target.connectionId, contextId: ref.context_id, inferenceId: ref.inference_id },
      "records",
      { kind: "code_run", codeRunId: ref.code_run_id },
    );

  if (query.error instanceof ApiError && query.error.status === 404 && codeRunId !== undefined) return <Text role="supporting">{t("workbench.namespace.gone")}</Text>;
  if (quietEmpty) {
    if (query.status !== "success") return null;
    const { variables, functions, handles } = query.data;
    if (variables.length + functions.length + handles.length === 0) return null;
  }

  const content = (
    <ContextQueryView connectionId={target.connectionId} query={query}>
      {(namespace) => <NamespaceContent namespace={namespace} binding={binding} onOpen={open} />}
    </ContextQueryView>
  );
  if (embedded) return content;
  return <ProductSection title={t(codeRunId === undefined ? "workbench.namespace.heading" : "workbench.namespace.atSettlement")}>{content}</ProductSection>;
}

/** The variables, functions and Handles the Context's code holds now, as its last CodeRun left them. */
export function ContextNamespace({
  target,
  onNavigate,
  quietEmpty = false,
  codeRunId,
}: {
  target: ContextTarget;
  onNavigate: (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
  quietEmpty?: boolean;
  codeRunId?: string;
}) {
  const { api } = useConnectionApi(target.connectionId);
  return <ContextNamespacePanel api={api} codeRunId={codeRunId} target={target} onNavigate={onNavigate} quietEmpty={quietEmpty} />;
}
