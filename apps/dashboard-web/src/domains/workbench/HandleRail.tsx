import { Grid, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { LinkSimple } from "@phosphor-icons/react";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { DetailDefinitionRow } from "@/primitives/DetailDefinitionRow";
import { StatusDot } from "@/primitives/StatusDot";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { HandleStateChips } from "./HandleStateChips";
import { LedgerRow } from "@/primitives/Ledger";
import { formatTime } from "./format";
import { epochSecondsFromMillis } from "@/primitives/timeFormat";
import type { HandleViewModel } from "./recordedStepModels";
export type SnapshotRead = Readonly<{ error: unknown; loading: boolean; observedAt: number | null }>;
import { HandleObservationPreview } from "./DataPlaneEntry";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Term } from "@/primitives/Term";

export function HandleRail({
  handles,
  onOpenHandle,
  read,
  selectedPath,
}: {
  handles: readonly HandleViewModel[];
  onOpenHandle: (publicPath: string) => void;
  read: SnapshotRead;
  selectedPath: string | null;
}) {
  return (
    <div>
      <div className="task-canvas-handles-scroll">
        {handles.length === 0 && read.loading ? (
          <LoadingIndicator
            label={t("workbench.taskCanvas.loadingHandles")}
            layout="block"
          />
        ) : null}
        {handles.length === 0 && !read.loading && read.error === null ? (
          <SurfaceEmptyState
            body={t("workbench.taskCanvas.noHandlesBody")}
            icon={<LinkSimple aria-hidden="true" size={20} />}
            title={t("workbench.taskCanvas.noHandlesHeading")}
          />
        ) : null}
        {handles.length > 0 ? (
          <Stack gap="0" className="workbench-ledger-list">
            {handles.map((handle) => (
              <LedgerRow
                className=""
                key={handle.publicPath}
                marker={<StatusDot kind="resource" />}
                metadata={null}
                onClick={() => onOpenHandle(handle.publicPath)}
                primary={
                  <HandleObservationPreview
                    handleType={handle.handleType}
                    observedStepIdx={handle.observedStepIdx}
                    publicPath={handle.publicPath}
                    state={handle}
                  />
                }
                selected={selectedPath === handle.publicPath}
              />
            ))}
          </Stack>
        ) : null}
        <RetainedReadNote read={read} />
      </div>
    </div>
  );
}

/**
 * A snapshot region keeps what it last read and says when that was, so it never
 * claims a currency it cannot verify. A region that never read
 * successfully has nothing to date and states only the failure.
 */
export function RetainedReadNote({ read }: { read: SnapshotRead }) {
  if (read.error === null) {
    return null;
  }
  return (
    <Row gap="tight" className="task-canvas-retained-read" role="status">
      <FailureNote failure={read.error} />
      {read.observedAt === null ? null : (
        <Text role="metadata" className="task-canvas-retained-read-time">
          {t("workbench.taskCanvas.lastReadAtTemplate", {
            // `observedAt` is React Query's `dataUpdatedAt` — a millisecond
            // instant, unlike every other caller of `formatTime` here, which
            // hands it an already-seconds backend field. `formatTime` (via
            // `primitives/timeFormat.ts`) treats every numeric input as
            // epoch seconds with no magnitude guessing, so the conversion is
            // explicit at this one boundary.
            time: formatTime(epochSecondsFromMillis(read.observedAt)),
          })}
        </Text>
      )}
    </Row>
  );
}

/**
 * What one Handle is, from its own declaration, and what the Step recorded
 * about it. Nothing here is selected by comparing a Handle type spelling: a
 * bespoke body is admitted only for a declared `resourceType`, where no
 * protocol expresses the difference.
 */
export function HandleDetailInspector({ handle }: { handle: HandleViewModel }) {
  return (
    <Grid as="section" columns="single" className="task-canvas-card detail-card handle-detail">
      {/* "Handle" itself is introduced by the detail layer's own title bar
          (`InspectorDetailLayer.tsx`'s `DetailTitle`, which every focus kind
          renders through) — a second mention here, right below it, would be
          noise rather than a second reader. */}
      {handle.description === "" ? null : (
        <Text as="p" role="supporting" className="handle-description">{handle.description}</Text>
      )}
      <Grid columns="implicit" gap="0" className="detail-section-stack">
        <div className="detail-section-block">
          <Text role="metadata" weight="regular" className="step-block-label">
            {t("workbench.taskCanvas.handleObservedHeading")}
          </Text>
          <Grid columns="single" gap="normal">
            <DetailDefinitionRow
              label={t("workbench.taskCanvas.handleObservedAtField")}
              value={t("workbench.taskCanvas.observedAtStepTemplate", {
                stepIdx: handle.observedStepIdx,
              })}
            />
            {handle.identity.map((fact) => (
              <DetailDefinitionRow key={fact.key} label={fact.key} value={fact.value} />
            ))}
          </Grid>
          {/* The chips below are this Handle's own state — introduce the
              concept once, beside the values it names, rather than a second
              authored sentence (`primitives/Term.tsx`). */}
          <Text as="p" role="supporting" className="handle-state-caption">
            <Term term="state" />
          </Text>
          <HandleStateChips state={handle} />
          {handle.details.length === 0 ? null : (
            <Grid columns="single" gap="normal">
              {handle.details.map((fact) => (
                <Grid columns="implicit" gap="tight"
                  className="detail-definition-row"
                  data-resource-detail={fact.key}
                  key={fact.key}
                >
                  <span>{fact.key}</span>
                  <strong>{fact.value}</strong>
                </Grid>
              ))}
            </Grid>
          )}
        </div>
        <DisclosurePanel
          className="detail-section-block"
          summary={t("workbench.taskCanvas.handleMethodsHeading")}
          summaryClassName="step-block-label"
        >
          <HandleContractBlock handle={handle} />
          {handle.methods.length === 0 ? null : (
            <Grid as="ul" columns="implicit" gap="tight" className="perdura-text-metadata handle-method-list">
              {handle.methods.map((method) => (
                <Grid as="li" columns="implicit" gap="tight" className="handle-method" key={method.name}>
                  <code>{method.signature}</code>
                  <span>{method.description}</span>
                  {method.promptVisible ? null : (
                    <Text as="small" role="tag" weight="regular" className="workbench-ledger-state">
                      {t("workbench.taskCanvas.handleMethodNotInPrompt")}
                    </Text>
                  )}
                </Grid>
              ))}
            </Grid>
          )}
        </DisclosurePanel>
      </Grid>
    </Grid>
  );
}

/**
 * What this Handle is, in sentences. A protocol is a capability the Handle
 * declared, so it is stated as such; a Handle that declares none says that,
 * rather than leaving a heading over an empty area.
 */
function HandleContractBlock({ handle }: { handle: HandleViewModel }) {
  return (
    <div className="detail-section-block">
      <Text role="metadata" weight="regular" className="step-block-label">
        {t("workbench.taskCanvas.handleContractHeading")}
      </Text>
      <Grid columns="single" gap="normal">
        <DetailDefinitionRow
          label={t("workbench.taskCanvas.handleLifecycleField")}
          value={t(HANDLE_LIFECYCLE_KEYS[handle.lifecycleKind]
            ?? "workbench.taskCanvas.handleLifecycleUnknown")}
        />
      </Grid>
      {handle.protocols.length === 0 ? (
        <Text role="tag" weight="regular" className="workbench-ledger-state">
          {t("workbench.taskCanvas.handleNoProtocols")}
        </Text>
      ) : (
        <Grid as="ul" columns="implicit" gap="tight" className="perdura-text-metadata handle-protocol-list">
          {handle.protocols.map((protocol) => (
            <li key={protocol}>
              {t(HANDLE_PROTOCOL_KEYS[protocol]
                ?? "workbench.taskCanvas.handleProtocolUnknown")}
            </li>
          ))}
        </Grid>
      )}
    </div>
  );
}

// A protocol is a member of a declared enum, so it maps to one sentence rather
// than being branched on. A member with no sentence here is a contract change,
// and reads as one instead of rendering blank.
const HANDLE_PROTOCOL_KEYS: Readonly<Record<string, TranslationKey>> = {
  async_result: "workbench.taskCanvas.handleProtocolAsyncResult",
  cancellable: "workbench.taskCanvas.handleProtocolCancellable",
  historical: "workbench.taskCanvas.handleProtocolHistorical",
  interaction_endpoint: "workbench.taskCanvas.handleProtocolInteractionEndpoint",
  message_endpoint: "workbench.taskCanvas.handleProtocolMessageEndpoint",
  observable: "workbench.taskCanvas.handleProtocolObservable",
  reply_anchor: "workbench.taskCanvas.handleProtocolReplyAnchor",
  session: "workbench.taskCanvas.handleProtocolSession",
};

// Keyed by `HandleLifecycleKind` members, so `resource` here is a backend enum
// value — not this surface's name for a Handle.
const HANDLE_LIFECYCLE_KEYS: Readonly<Record<string, TranslationKey>> = {
  durable_control: "workbench.taskCanvas.handleLifecycleDurableControl",
  logical_view: "workbench.taskCanvas.handleLifecycleLogicalView",
  resource: "workbench.taskCanvas.handleLifecycleResource",
};
