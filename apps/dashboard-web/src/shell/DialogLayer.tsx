import { useWorkspaceShellStore, type WorkspaceBackupReceipt } from "@/app/workspaceShellStore";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { Button } from "@/primitives/Button";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { t } from "@/infra/i18n/t";

export function DialogLayer() {
  const { backupReceipts, acknowledgeBackupReceipt } = useWorkspaceShellStore();
  const receipt = backupReceipts[0];
  return <>
    <div id="dialog-layer-root" />
    {receipt === undefined ? null : <BackupReceiptDialog
      key={JSON.stringify([receipt.owner.connectionId, receipt.owner.contextId, receipt.location])}
      receipt={receipt}
      onAcknowledge={() => acknowledgeBackupReceipt(receipt)}
    />}
  </>;
}

function BackupReceiptDialog({ receipt, onAcknowledge }: { receipt: WorkspaceBackupReceipt; onAcknowledge: () => void }) {
  const clipboard = useCopyToClipboard();
  // Backdrop clicks and Escape cannot acknowledge the retained recovery location.
  return <AppDialog
    open
    title={t("personal.damagedWorkspaceDeleted")}
    heightTier="document"
    showHeaderClose={false}
    onClose={() => undefined}
    actions={<Button onClick={onAcknowledge}>{t("personal.backupLocationDone")}</Button>}
  >
    <p><strong>{receipt.title ?? t("personal.workspaceNameUnavailable")}</strong></p>
    {receipt.connectionLabel === null ? null : <p>{t("personal.damagedWorkspaceConnection", { connection: receipt.connectionLabel })}</p>}
    <p>{t("personal.damagedWorkspaceBackupRetained")}</p>
    <code className="field field--readonly">{receipt.location}</code>
    <Button onClick={() => clipboard.copy(receipt.location)}>
      {t(clipboard.copied ? "personal.backupLocationCopied" : "personal.copyBackupLocation")}
    </Button>
    {clipboard.failed ? <p role="status">{t("personal.backupLocationCopyFailed")}</p> : null}
  </AppDialog>;
}
