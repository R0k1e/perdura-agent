import type { ContextTarget } from "@/app/contextTarget";
import { useNoticeStore } from "@/app/noticeStore";
import { isWorkPinned, useWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { t } from "@/infra/i18n/t";
import { WorkPinButton } from "./WorkPageLayout";

export function WorkPinControl({ target, onAction }: { target: ContextTarget; onAction?: () => void }) {
  const { pins, togglePin } = useWorkDirectoryPreferences();
  const { pushNotice } = useNoticeStore();
  const pinTarget = { connectionId: target.connectionId, contextId: target.contextId };
  const pinned = isWorkPinned(pins, pinTarget);
  return <WorkPinButton pinned={pinned} label={t(pinned ? "personal.unpin" : "personal.pin")} onToggle={() => {
    if (togglePin(pinTarget)) onAction?.();
    else pushNotice(t("personal.pinNotSaved"), "info");
  }} />;
}
