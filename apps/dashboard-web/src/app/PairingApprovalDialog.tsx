import { useWorkspaceStore } from "./workspaceStore";
import { usePendingPairings } from "./usePendingPairings";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { Button } from "@/primitives/Button";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";

/**
 * The app shell owns confirmation regardless of the current route. The one
 * exception is the Connection settings surface, which answers the same requests
 * in place, so a person already looking at them meets no dialog on top.
 */
export function PairingApprovalDialog() {
  const { pending, deciding, failure, decide } = usePendingPairings();
  const onConnectionSurface = useWorkspaceStore((state) => state.selectedSettingsSection === "connection");
  const request = pending[0];
  if (request === undefined || onConnectionSurface) return null;
  return <AppDialog open title={t("settings.backendSection.access.pendingTitle")} heightTier="form" showHeaderClose={false} onClose={() => decide(request.pairing_id, false)} actions={<>
    <Button disabled={deciding} onClick={() => decide(request.pairing_id, false)}>{t("settings.backendSection.access.denyDevice")}</Button>
    <Button disabled={deciding} onClick={() => decide(request.pairing_id, true)} variant="primary">{t("settings.backendSection.access.allowDevice")}</Button>
  </>}>
    {/* The person compares this code with the one the phone shows; nothing asks them to type it. */}
    <p>{t("settings.backendSection.access.pairingQuestion")}</p>
    <code className="pairing-code">{request.display_code}</code>
    <strong>{request.label}</strong>
    <p>{t("settings.backendSection.access.pendingSource", { address: request.source_address })}</p>
    <p className="pairing-device-detail">{request.user_agent}</p>
    <p className="pairing-device-detail">{t("settings.backendSection.access.requestedAt")} <time dateTime={request.created_at}>{new Date(request.created_at).toLocaleString()}</time></p>
    <FailureNote failure={failure} />
  </AppDialog>;
}
