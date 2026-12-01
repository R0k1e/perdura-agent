import { Grid } from "@/primitives/StyleUtilities";
import { useEffect, useState } from "react";
import {
  beginMcpOauthUiApiV1McpOauthConnectIdBeginPost,
  mcpOauthStatusUiApiV1McpOauthConnectIdGet,
  refreshMcpOauthUiApiV1McpOauthConnectIdRefreshPost,
  stepUpMcpOauthUiApiV1McpOauthConnectIdStepUpPost,
} from "@/generated/ui/client";
import type {
  DashboardPluginMcpServerView,
  McpOAuthAuthorizationStartView,
  McpOAuthCallbackView,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import type { ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { Button } from "@/primitives/Button";
import { LeafCard } from "@/primitives/LeafCard";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { PluginDetailSection } from "./PluginDetailSection";

export function PluginMcpAuthorizationCard({
  routeApi,
  server,
}: {
  routeApi: ApiClient;
  server: DashboardPluginMcpServerView;
}) {
  const [status, setStatus] = useState<McpOAuthCallbackView | null>(null);
  const [authorization, setAuthorization] = useState<McpOAuthAuthorizationStartView | null>(null);
  const [clientId, setClientId] = useState("");
  const [metadataDocument, setMetadataDocument] = useState("");
  const [scopes, setScopes] = useState("");
  const [stepUpScopes, setStepUpScopes] = useState("");
  const [working, setWorking] = useState(false);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    let active = true;
    setStatus(null);
    setAuthorization(null);
    setError(null);
    void mcpOauthStatusUiApiV1McpOauthConnectIdGet(server.connect_id, undefined, routeApi.fetch)
      .then((nextStatus) => {
        if (active) {
          setStatus(nextStatus);
        }
      })
      .catch((nextError: unknown) => {
        if (active) {
          setError(nextError);
        }
      });
    return () => {
      active = false;
    };
  }, [routeApi, server.connect_id]);

  async function begin(): Promise<void> {
    const resolvedClientId = clientId.trim() || metadataDocument.trim();
    if (resolvedClientId.length === 0) {
      setError(new Error(t("plugins.detail.mcpClientIdRequired")));
      return;
    }
    setWorking(true);
    setError(null);
    try {
      const nextAuthorization = await beginMcpOauthUiApiV1McpOauthConnectIdBeginPost(
        server.connect_id,
        {
          client_id: resolvedClientId,
          client_id_metadata_document: metadataDocument.trim() || null,
          scopes: splitScopes(scopes),
        },
        mutationRequestOptions(createMutationIntent({ connectId: server.connect_id })),
        routeApi.fetch,
      );
      setAuthorization(nextAuthorization);
    } catch (nextError) {
      setError(nextError);
    } finally {
      setWorking(false);
    }
  }

  async function refresh(): Promise<void> {
    setWorking(true);
    setError(null);
    try {
      const nextStatus = await refreshMcpOauthUiApiV1McpOauthConnectIdRefreshPost(
        server.connect_id,
        mutationRequestOptions(createMutationIntent({ connectId: server.connect_id })),
        routeApi.fetch,
      );
      setStatus(nextStatus);
    } catch (nextError) {
      setError(nextError);
    } finally {
      setWorking(false);
    }
  }

  async function stepUp(): Promise<void> {
    setWorking(true);
    setError(null);
    try {
      const nextAuthorization = await stepUpMcpOauthUiApiV1McpOauthConnectIdStepUpPost(
        server.connect_id,
        { scopes: splitScopes(stepUpScopes) },
        mutationRequestOptions(createMutationIntent({ connectId: server.connect_id })),
        routeApi.fetch,
      );
      setAuthorization(nextAuthorization);
    } catch (nextError) {
      setError(nextError);
    } finally {
      setWorking(false);
    }
  }

  const remote = server.transport === "streamable-http" || server.transport === "sse";
  if (!remote) {
    return null;
  }

  return (
    <PluginDetailSection
      className="plugin-mcp-authorization"
      headingId={`plugin-mcp-authorization-${server.connect_id}`}
      title={t("plugins.detail.mcpAuthorization")}
    >
      <Grid columns="single" className="plugin-mcp-authorization-card">
        <Grid columns="implicit" gap="tight" className="plugin-mcp-authorization-server">
          <strong>{server.connect_id}</strong>
          <span>{t("plugins.detail.mcpServerEndpoint", {
            transport: server.transport,
            url: server.url ?? "",
          })}</span>
        </Grid>
        <p className="plugin-mcp-authorization-status">
          {status === null
            ? t("plugins.detail.configurationLoading")
            : status.status === "authorized"
              ? t("plugins.detail.mcpAuthorized")
              : status.status === "authorization_denied"
                ? t("plugins.detail.mcpAuthorizationDenied")
                : t("plugins.detail.mcpAuthorizationRequired")}
        </p>
        <FailureNote failure={error} />
        {status?.status !== "authorized" ? (
          <Grid columns="implicit" gap="tight" className="plugin-mcp-authorization-form">
            <label>
              <span>{t("plugins.detail.mcpClientId")}</span>
              <input
                onChange={(event) => setClientId(event.target.value)}
                placeholder={t("plugins.detail.mcpClientId")}
                value={clientId}
              />
            </label>
            <label>
              <span>{t("plugins.detail.mcpClientIdMetadata")}</span>
              <input
                onChange={(event) => setMetadataDocument(event.target.value)}
                placeholder={t("plugins.detail.mcpClientIdMetadataPlaceholder")}
                value={metadataDocument}
              />
            </label>
            <label>
              <span>{t("plugins.detail.mcpScopes")}</span>
              <input
                onChange={(event) => setScopes(event.target.value)}
                placeholder={t("plugins.detail.mcpScopesPlaceholder")}
                value={scopes}
              />
            </label>
            <Button disabled={working} onClick={() => void begin()} size="sm" variant="primary">
              {working ? t("plugins.detail.mcpAuthorizing") : t("plugins.detail.mcpAuthorize")}
            </Button>
          </Grid>
        ) : (
          <Grid columns="implicit" gap="tight" className="plugin-mcp-authorization-form">
            <Button disabled={working} onClick={() => void refresh()} size="sm" variant="secondary">
              {working ? t("plugins.detail.mcpRefreshing") : t("plugins.detail.mcpRefresh")}
            </Button>
            <label>
              <span>{t("plugins.detail.mcpScopeStepUp")}</span>
              <input
                onChange={(event) => setStepUpScopes(event.target.value)}
                placeholder={t("plugins.detail.mcpScopesPlaceholder")}
                value={stepUpScopes}
              />
            </label>
            <Button disabled={working} onClick={() => void stepUp()} size="sm" variant="ghost">
              {working
                ? t("plugins.detail.mcpScopeStepUpSending")
                : t("plugins.detail.mcpScopeStepUp")}
            </Button>
          </Grid>
        )}
        {authorization !== null ? (
          <LeafCard band className="plugin-mcp-authorization-link" role="status">
            <span>{t("plugins.detail.mcpAuthorizationStarted")}</span>
            <a href={authorization.authorization_url} rel="noreferrer" target="_blank">
              {t("plugins.detail.mcpOpenAuthorization")}
            </a>
          </LeafCard>
        ) : null}
      </Grid>
    </PluginDetailSection>
  );
}

function splitScopes(value: string): string[] {
  return value
    .split(/[\s,]+/u)
    .map((scope) => scope.trim())
    .filter((scope) => scope.length > 0);
}
