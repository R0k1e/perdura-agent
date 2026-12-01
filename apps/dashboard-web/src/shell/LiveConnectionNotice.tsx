import { Row } from "@/primitives/StyleUtilities";
import { useCallback, useSyncExternalStore } from "react";
import type { RemoteProblemKindOutput } from "@/generated/ui/schemas";
import { useAppServices } from "@/app/providers";
import { useApiReconnecting } from "@/app/useApiReconnecting";
import { liveStreamState, reconnectLiveStreams, subscribeLiveStreamState } from "@/infra/eventSourceLifecycle";
import type { ApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";

function refusalKind(status: number | null): RemoteProblemKindOutput {
  if (status === 400 || status === 422) return "validation";
  if (status === 401) return "unauthenticated";
  if (status === 403) return "forbidden";
  if (status === 404) return "not_found";
  if (status === 409) return "conflict";
  if (status === 504) return "timeout";
  return "internal";
}

export function useLiveStreamState(api: ApiClient) {
  return useSyncExternalStore(
    useCallback((listener: () => void) => subscribeLiveStreamState(api, listener), [api]),
    () => liveStreamState(api),
    () => liveStreamState(api),
  );
}

/** Whether this page is still live, shown in every view while it is not. */
export function LiveConnectionNotice() {
  const { api } = useAppServices();
  const state = useLiveStreamState(api);
  const retryingRead = useApiReconnecting(api);
  if (state.phase === "stopped") {
    return <div className="perdura-notice is-error" data-live-connection="stopped">
      <div className="perdura-notice__bubble">
        <Row align="center" gap="normal" className="perdura-notice__body">
          <span className="perdura-notice-message">{t("shell.liveConnection.stopped", { reason: t(`failure.kind.${refusalKind(state.status)}`) })}</span>
          <Button onClick={() => reconnectLiveStreams(api)} size="sm" variant="primary">{t("shell.liveConnection.reconnect")}</Button>
        </Row>
      </div>
    </div>;
  }
  if (state.phase === "reconnecting" || retryingRead) {
    return <div className="perdura-notice is-info" data-live-connection="reconnecting">
      <div className="perdura-notice__bubble">
        <span className="perdura-notice-message">{t("shell.liveConnection.reconnecting")}</span>
      </div>
    </div>;
  }
  return null;
}
