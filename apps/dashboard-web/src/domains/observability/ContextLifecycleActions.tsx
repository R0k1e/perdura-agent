import { Row, Text } from "@/primitives/StyleUtilities";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { Power } from "@phosphor-icons/react";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useContextDirectoryQuery } from "@/domains/personal/contextQueries";
import { useWorkspaceLifecycleMutation } from "@/domains/personal/useWorkspaceLifecycleMutation";
import { dashboardWorkspacesLifecycle } from "@/generated/ui/client";
import type { ContextObservabilityViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { formatByteSize } from "@/primitives/byteSize";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { ErrorPanel, Panel, PanelBody } from "./SystemViewPrimitives";

type Pending = "archive" | "restore" | "delete" | null;

/**
 * Archive, restore and delete for a workspace. Nested agents are not
 * user-operable on this surface.
 */
export function ContextLifecycleActions({
  api,
  connectionId,
  context,
  contextId,
}: {
  api: ApiClient;
  connectionId: string;
  context: ContextObservabilityViewOutput | undefined;
  contextId: string;
}) {
  const { openCenter } = useWorkspaceNavigation();
  const [pending, setPending] = useState<Pending>(null);
  const directory = useContextDirectoryQuery(api, connectionId);
  const workspace = directory.data?.items.some((item) => item.context_id === contextId) === true;
  const lifecycle = useQuery({
    queryKey: queryKeys.contextLifecycle(connectionId, contextId),
    queryFn: ({ signal }) =>
      dashboardWorkspacesLifecycle(contextId, undefined, { signal }, api.fetch),
    enabled: workspace,
  });
  const mutation = useWorkspaceLifecycleMutation(api, connectionId);
  const subtreeBytes = context?.subtree_state_bytes.bytes ?? null;
  const count = String(context?.subtree_context_count ?? 1);
  if (directory.isPending || !workspace) return null;
  return (
    <Panel icon={<Power size={16} />} title={t("observability.contextDetail.lifecycleTitle")}>
      <PanelBody query={lifecycle}>
        {(reading) => (
          <Row align="center" gap="tight" className="observability-lifecycle">
            <Text as="p" role="supporting" className="observability-note">
              {t("observability.contextDetail.lifecycleValue", { lifecycle: t(`observability.contextDetail.lifecycle.${reading.lifecycle}`) })}
            </Text>
            {reading.lifecycle === "open" ? (
              <Button disabled={mutation.isPending} onClick={() => setPending("archive")}>
                {t("observability.contextDetail.archiveButton")}
              </Button>
            ) : null}
            {reading.lifecycle === "closed" ? (
              <>
                <Button disabled={mutation.isPending} onClick={() => setPending("restore")}>
                  {t("observability.contextDetail.restoreButton")}
                </Button>
                <Button
                  disabled={mutation.isPending}
                  onClick={() => setPending("delete")}
                  variant="danger"
                >
                  {t("observability.contextDetail.deleteButton")}
                </Button>
              </>
            ) : null}
            {mutation.error ? <ErrorPanel failure={mutation.error} /> : null}
            <ConfirmDialog
              confirmLabel={t("observability.contextDetail.archiveConfirm")}
              detail={t("observability.contextDetail.archiveDetail")}
              onCancel={() => setPending(null)}
              onConfirm={() => {
                setPending(null);
                mutation.mutate({ action: "archive", workspaceId: contextId, revision: reading.revision });
              }}
              open={pending === "archive"}
              title={t("observability.contextDetail.archiveTitle")}
              working={mutation.isPending}
            />
            <ConfirmDialog
              confirmLabel={t("observability.contextDetail.restoreConfirm")}
              detail={t("observability.contextDetail.restoreDetail")}
              onCancel={() => setPending(null)}
              onConfirm={() => {
                setPending(null);
                mutation.mutate({ action: "restore", workspaceId: contextId, revision: reading.revision });
              }}
              open={pending === "restore"}
              title={t("observability.contextDetail.restoreTitle")}
              working={mutation.isPending}
            />
            <ConfirmDialog
              confirmLabel={t("observability.contextDetail.deleteConfirm")}
              detail={
                subtreeBytes === null
                  ? t("observability.contextDetail.deleteDetailUnmeasured", { count })
                  : t("observability.contextDetail.deleteDetail", {
                      count,
                      size: formatByteSize(subtreeBytes),
                    })
              }
              onCancel={() => setPending(null)}
              onConfirm={() => {
                setPending(null);
                mutation.mutate({ action: "delete", workspaceId: contextId }, {
                  onSuccess: () => openCenter("home", "replace"),
                });
              }}
              open={pending === "delete"}
              title={t("observability.contextDetail.deleteTitle")}
              working={mutation.isPending}
            />
          </Row>
        )}
      </PanelBody>
    </Panel>
  );
}
