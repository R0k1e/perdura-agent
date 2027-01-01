import { Cluster, Grid, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { useState, type MouseEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { buildWorkspaceSearch } from "@/app/workspaceUrlState";
import { ContextUnavailableCause } from "@/domains/personal/ContextUnavailableCause";
import {
  dashboardListTaskPermissions,
  dashboardRevokeTaskPermission,
} from "@/generated/ui/client";
import type {
  AlwaysAllowEntryOutput,
  DashboardContextTaskPermissionsOutput,
  DashboardTaskPermissionItemOutput,
  DashboardTaskPermissionsViewOutput,
  DashboardTaskPermissionUnavailableContextOutput,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { Button } from "@/primitives/Button";
import { SettingsGroup } from "@/primitives/settingsDisplay";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";

function homeRelative(path: string): string {
  const match = /^\/(?:Users|home)\/[^/]+(\/.*)?$/.exec(path);
  return match === null ? path : `~${match[1] ?? ""}`;
}

function entryKey(contextId: string, entry: AlwaysAllowEntryOutput): string {
  return JSON.stringify([contextId, entry.kind, entry.target, entry.extent, entry.command ?? null]);
}

/** Describe what one entry covers using the same wording the approval card used. */
function coverageText(entry: AlwaysAllowEntryOutput): string {
  if (entry.extent === "containing") {
    if (entry.kind === "network") {
      return t("chat.interactionCards.sandbox.scopeHost", { host: entry.target });
    }
    if (entry.kind === "shell-external") {
      return t("chat.interactionCards.sandbox.scopeCommand", {
        command: entry.target.replace(/ \*$/, ""),
      });
    }
    return t("chat.interactionCards.sandbox.scopeFolder", {
      path: `${homeRelative(entry.target)}/`,
    });
  }
  if (entry.kind === "write-outside" || entry.kind === "read-protected") {
    return homeRelative(entry.target);
  }
  return entry.target;
}

function agentHref(connectionId: string, group: DashboardContextTaskPermissionsOutput): string {
  return buildWorkspaceSearch({
    center: "work",
    contextTarget: { connectionId, contextId: group.context_id, inferenceId: null },
    contextPage: group.layer === "personal" ? "conversation" : "progress",
    contextFocus: null,
    searchQuery: "",
    settingsSection: null,
    pluginTarget: null,
  });
}

function UnreadableContextRow({
  connectionId,
  item,
}: {
  connectionId: string;
  item: DashboardTaskPermissionUnavailableContextOutput;
}) {
  const workspace = item.title ?? item.context_id;
  if (item.cause != null && item.unavailable_context_id != null) {
    return (
      <ContextUnavailableCause
        connectionId={connectionId}
        contextId={item.context_id}
        observedTitle={item.title ?? null}
        owner={{
          contextId: item.unavailable_context_id,
          cause: item.cause,
          failure: item.failure ?? null,
          plugins: item.plugins ?? [],
        }}
      />
    );
  }
  return (
    <p className="context-unavailable-cause">
      {t(
        item.opening
          ? "settings.permissions.taskPermissionsOpening"
          : "settings.permissions.taskPermissionsUnreadableContext",
        { workspace },
      )}
    </p>
  );
}

function TaskPermissionRow({
  contextId,
  item,
  readOnly,
  revoking,
  onRevoke,
}: {
  contextId: string;
  item: DashboardTaskPermissionItemOutput;
  readOnly: boolean;
  revoking: boolean;
  onRevoke: (contextId: string, entry: AlwaysAllowEntryOutput) => void;
}) {
  const { entry } = item;
  const covered = coverageText(entry);
  const directory = entry.command?.cwd ? homeRelative(entry.command.cwd) : null;
  const isCodeCoverage = entry.extent === "exact";
  return (
    <li className="task-permission-entry" data-task-permission-kind={entry.kind}>
      <div className="task-permission-entry-copy">
        <Row align="baseline" gap="normal" wrap="wrap" className="task-permission-entry-main">
          <span className="task-permission-kind">
            {t(`settings.permissions.escalationKind.${entry.kind}`)}
          </span>
          {isCodeCoverage ? (
            <code className="task-permission-target" title={entry.target}>{covered}</code>
          ) : (
            <span className="task-permission-scope" title={entry.target}>{covered}</span>
          )}
        </Row>
        {(directory !== null || entry.command?.elevated || item.granted_at != null) ? (
          <Row as="div" gap="normal" wrap="wrap" className="task-permission-entry-meta">
            {directory !== null ? (
              <span>{t("chat.interactionCards.sandbox.directory", { path: directory })}</span>
            ) : null}
            {entry.command?.elevated ? (
              <span>{t("chat.interactionCards.sandbox.runsAsRoot")}</span>
            ) : null}
            {item.granted_at != null ? (
              <span>
                {t("settings.permissions.taskPermissionsGrantedAt", {
                  time: formatAbsoluteInstant(item.granted_at),
                })}
              </span>
            ) : null}
          </Row>
        ) : null}
      </div>
      <Button
        aria-busy={revoking}
        className="task-permission-revoke"
        disabled={readOnly || revoking}
        onClick={() => onRevoke(contextId, entry)}
        variant="ghost"
      >
        {t("settings.permissions.revoke")}
      </Button>
    </li>
  );
}

export function TaskPermissionsView({
  connectionId,
  data,
  error,
  loading,
  readOnly,
  revokingKey,
  revokeError,
  onOpenContext,
  onRetry,
  onRevoke,
}: {
  connectionId: string;
  data: DashboardTaskPermissionsViewOutput | undefined;
  error: unknown;
  loading: boolean;
  readOnly: boolean;
  revokingKey: string | null;
  revokeError: unknown;
  onOpenContext: (group: DashboardContextTaskPermissionsOutput) => void;
  onRetry: () => void;
  onRevoke: (contextId: string, entry: AlwaysAllowEntryOutput) => void;
}) {
  const contexts = data?.contexts ?? [];
  const unavailable = data?.unavailable ?? [];

  function handleLinkClick(
    event: MouseEvent<HTMLAnchorElement>,
    group: DashboardContextTaskPermissionsOutput,
  ) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
      return;
    }
    event.preventDefault();
    onOpenContext(group);
  }

  return (
    <SettingsGroup
      help={t("settings.permissions.taskPermissionsHelp")}
      title={t("settings.permissions.taskPermissions")}
    >
      {revokeError ? <FailureNote failure={revokeError} /> : null}
      {loading && data === undefined ? (
        <p className="status-note" role="status">
          {t("settings.permissions.taskPermissionsLoading")}
        </p>
      ) : error && data === undefined ? (
        <Stack gap="tight">
          <FailureNote failure={error} />
          <div>
            <Button onClick={onRetry} size="sm" variant="secondary">
              {t("settings.permissions.taskPermissionsRetry")}
            </Button>
          </div>
        </Stack>
      ) : contexts.length === 0 && unavailable.length === 0 ? (
        <p className="status-note">{t("settings.permissions.taskPermissionsEmpty")}</p>
      ) : (
        <Stack gap="normal" className="task-permission-groups">
          {contexts.length === 0 ? (
            <p className="status-note">{t("settings.permissions.taskPermissionsEmpty")}</p>
          ) : (
            contexts.map((group) => (
              <section
                aria-label={group.display_name}
                className="task-permission-group"
                data-task-permission-context={group.context_id}
                key={group.context_id}
              >
                <Cluster align="baseline" gap="tight" className="task-permission-group-head">
                  <a
                    className="task-permission-agent-link"
                    href={agentHref(connectionId, group)}
                    onClick={(event) => handleLinkClick(event, group)}
                  >
                    {group.display_name}
                  </a>
                  <Text as="span" role="tag" className="task-permission-role">
                    {t(`settings.permissions.taskPermissionsRole.${group.layer}`)}
                  </Text>
                </Cluster>
                <Grid as="ul" columns="implicit" className="permission-allow-list task-permission-list">
                  {group.entries.map((item) => {
                    const key = entryKey(group.context_id, item.entry);
                    return (
                      <TaskPermissionRow
                        contextId={group.context_id}
                        item={item}
                        key={key}
                        onRevoke={onRevoke}
                        readOnly={readOnly}
                        revoking={revokingKey === key}
                      />
                    );
                  })}
                </Grid>
              </section>
            ))
          )}
          {unavailable.length > 0 ? (
            <Stack gap="tight" className="task-permission-unavailable" role="status">
              <p className="status-note">
                {t("settings.permissions.taskPermissionsUnavailable", {
                  count: unavailable.length,
                })}
              </p>
              {unavailable.map((item) => (
                <UnreadableContextRow
                  connectionId={connectionId}
                  item={item}
                  key={item.context_id}
                />
              ))}
            </Stack>
          ) : null}
        </Stack>
      )}
    </SettingsGroup>
  );
}

export function TaskPermissions({
  api,
  connectionId,
  readOnly,
}: {
  api: ApiClient;
  connectionId: string;
  readOnly: boolean;
}) {
  const queryClient = useQueryClient();
  const { openContext } = useWorkspaceNavigation();
  const [revokingKey, setRevokingKey] = useState<string | null>(null);
  const queryKey = queryKeys.taskPermissions(connectionId);
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => dashboardListTaskPermissions({ signal }, api.fetch),
    refetchOnWindowFocus: false,
    retry: false,
  });
  const revoke = useMutation({
    mutationFn: async ({
      contextId,
      entry,
    }: {
      contextId: string;
      entry: AlwaysAllowEntryOutput;
    }) => {
      const intent = createMutationIntent({ contextId, entry });
      return dashboardRevokeTaskPermission(
        contextId,
        { entry },
        mutationRequestOptions(intent),
        api.fetch,
      );
    },
    onMutate: ({ contextId, entry }) => {
      setRevokingKey(entryKey(contextId, entry));
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey });
    },
    onSettled: () => {
      setRevokingKey(null);
    },
  });

  return (
    <TaskPermissionsView
      connectionId={connectionId}
      data={query.data}
      error={query.error}
      loading={query.isPending || (query.isFetching && query.data === undefined)}
      onOpenContext={(group) => {
        openContext(
          { connectionId, contextId: group.context_id, inferenceId: null },
          group.layer === "personal" ? "conversation" : "progress",
        );
      }}
      onRetry={() => {
        void query.refetch();
      }}
      onRevoke={(contextId, entry) => {
        if (readOnly || revoke.isPending) return;
        revoke.mutate({ contextId, entry });
      }}
      readOnly={readOnly}
      revokeError={revoke.error}
      revokingKey={revokingKey}
    />
  );
}
