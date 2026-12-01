import type { ReactNode } from "react";
import { AppDialog, type AppDialogHeightTier } from "./AppDialog";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";

export function ConfirmDialog({
  confirmLabel,
  children,
  detail,
  onCancel,
  onConfirm,
  open,
  title,
  working = false,
  heightTier = "confirm",
  review,
}: {
  confirmLabel: string;
  children?: ReactNode;
  detail: string;
  onCancel: () => void;
  onConfirm: () => void;
  open: boolean;
  title: string;
  working?: boolean;
  heightTier?: AppDialogHeightTier;
  review?: ReactNode;
}) {
  return (
    <AppDialog
      actions={(
        <>
          <Button onClick={onCancel}>{t("primitives.confirmDialog.cancelButton")}</Button>
          <Button
            disabled={working}
            onClick={onConfirm}
            variant="danger"
          >
            {working ? t("primitives.confirmDialog.workingButton") : confirmLabel}
          </Button>
        </>
      )}
      heightTier={heightTier}
      onClose={onCancel}
      open={open}
      showHeaderClose={false}
      title={title}
    >
      {review}
      <p>{detail}</p>
      {children}
    </AppDialog>
  );
}
