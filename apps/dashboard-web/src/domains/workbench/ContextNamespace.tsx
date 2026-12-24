import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import type { DashboardCodeRunRefOutput, DashboardNamespaceViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { formatByteSize } from "@/primitives/byteSize";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RecordedOutput } from "@/primitives/RecordedOutput";
import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { ProductSection } from "@/shell/ProductPage";
import { useContextNamespace } from "./codeRunQueries";

type OpenCodeRun = (ref: DashboardCodeRunRefOutput) => void;

function WrittenBy({ writer, title, onOpen }: { writer: DashboardCodeRunRefOutput | null | undefined; title: string | null | undefined; onOpen: OpenCodeRun }) {
  if (writer == null) return null;
  return <Button variant="link" size="sm" onClick={() => onOpen(writer)}>{t("workbench.namespace.writtenBy", { title: title ?? t("workbench.codeRun.heading") })}</Button>;
}

function NamespaceEntry({ name, type, meta, children }: { name: string; type: string; meta?: string; children: React.ReactNode }) {
  return <DisclosurePanel className="namespace-entry" summary={<Row as="span" align="baseline" gap="normal" className="namespace-entry-head">
    <code>{name}</code><Text role="metadata" truncate>{type}</Text>{meta === undefined ? null : <Text role="metadata">{meta}</Text>}
  </Row>}><Grid columns="single" gap="tight" className="namespace-entry-body">{children}</Grid></DisclosurePanel>;
}

function NamespaceContent({ namespace, onOpen }: { namespace: DashboardNamespaceViewOutput; onOpen: OpenCodeRun }) {
  const { variables, functions, handles } = namespace;
  if (variables.length + functions.length + handles.length === 0) return <Text as="p" role="supporting">{t("workbench.namespace.empty")}</Text>;
  return <Grid columns="single" gap="normal" className="namespace">
    {variables.length === 0 ? null : <section><h3>{t("workbench.namespace.variables")}<small>{formatByteSize(namespace.total_bytes)}</small></h3>{variables.map((item) => <NamespaceEntry key={item.name} name={item.name} type={item.type_label} meta={formatByteSize(item.estimated_bytes)}>
      <RecordedOutput text={item.excerpt} /><WrittenBy writer={item.written_by} title={item.written_by_title} onOpen={onOpen} />
    </NamespaceEntry>)}</section>}
    {functions.length === 0 ? null : <section><h3>{t("workbench.namespace.functions")}</h3>{functions.map((item) => <NamespaceEntry key={item.name} name={item.name} type={item.signature}>
      {item.documentation === "" ? null : <Text as="p" role="supporting">{item.documentation}</Text>}<WrittenBy writer={item.written_by} title={item.written_by_title} onOpen={onOpen} />
    </NamespaceEntry>)}</section>}
    {handles.length === 0 ? null : <section><h3>{t("workbench.namespace.handles")}</h3>{handles.map((item) => <NamespaceEntry key={item.name} name={item.name} type={item.type_label} meta={item.lifecycle}>
      <RecordedOutput text={item.states} />
    </NamespaceEntry>)}</section>}
  </Grid>;
}

/** The variables, functions and Handles the Context's code holds now, as its last CodeRun left them. */
export function ContextNamespace({ target, onNavigate }: { target: ContextTarget; onNavigate: (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useContextNamespace(api, target);
  const open: OpenCodeRun = (ref) => onNavigate({ connectionId: target.connectionId, contextId: ref.context_id, inferenceId: ref.inference_id }, "records", { kind: "code_run", codeRunId: ref.code_run_id });
  return <ProductSection title={t("workbench.namespace.heading")}><ContextQueryView connectionId={target.connectionId} query={query}>{(namespace) => <NamespaceContent namespace={namespace} onOpen={open} />}</ContextQueryView></ProductSection>;
}
