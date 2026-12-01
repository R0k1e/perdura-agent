import { Row, Stack } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { X } from "@phosphor-icons/react";
import { type Notice, useNoticeStore } from "@/app/noticeStore";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";

/** `children` are standing notices shown above the transient ones. */
export function NoticeOverlay({ children }: { children?: ReactNode }) {
  const { notices, dismissNotice } = useNoticeStore();
  return (
    <NoticeTray>
      {children}
      {notices.map((notice) => (
        <NoticeCard key={notice.id} notice={notice} onDismiss={() => dismissNotice(notice.id)} />
      ))}
    </NoticeTray>
  );
}

function NoticeTray({ children }: { children: ReactNode }) {
  return (
    <Stack gap="normal" aria-live="polite" className="perdura-notice-tray" role="status">
      {children}
    </Stack>
  );
}

function NoticeCard({
  notice,
  onDismiss,
}: {
  notice: Notice;
  onDismiss: () => void;
}) {
  return (
    <div className={`perdura-notice is-${notice.tone}`}>
      <div className="perdura-notice__bubble">
        <Row align="start" gap="normal" className="perdura-notice__body">
          <span className="perdura-notice-message">{notice.message}</span>
          <Button
            aria-label={t("shell.noticeOverlay.dismissNotice")}
            className="perdura-notice-dismiss"
            onClick={onDismiss}
            variant="row"
          >
            <X size={13} weight="bold" />
          </Button>
        </Row>
      </div>
    </div>
  );
}
