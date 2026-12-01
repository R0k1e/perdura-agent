import type { PropsWithChildren, ReactNode } from "react";
import { createContext, useCallback, useContext, useMemo, useRef, useState } from "react";
import { FailureNote } from "@/infra/platform/failurePresentation";

// App-level transient notices (toasts). Used where a result must surface after the
// originating component is gone — e.g. settings auto-save firing on unmount.
// A notice carries a node rather than a string because a failed action reports
// through the failure note, whose request id must stay selectable in the tray.
type NoticeTone = "error" | "info";
export type Notice = { id: number; tone: NoticeTone; message: ReactNode };

type NoticeStoreValue = {
  notices: Notice[];
  pushNotice: (message: ReactNode, tone?: NoticeTone) => void;
  /** Reports a failed action in the tray: what was attempted, then the failure. */
  pushFailureNotice: (context: string, failure: unknown) => void;
  dismissNotice: (id: number) => void;
};

const NoticeStoreContext = createContext<NoticeStoreValue | null>(null);

export function NoticeStoreProvider({ children }: PropsWithChildren) {
  const [notices, setNotices] = useState<Notice[]>([]);
  const nextId = useRef(0);

  const dismissNotice = useCallback((id: number) => {
    setNotices((current) => current.filter((notice) => notice.id !== id));
  }, []);

  const pushNotice = useCallback(
    (message: ReactNode, tone: NoticeTone = "error") => {
      const id = nextId.current;
      nextId.current += 1;
      setNotices((current) => [{ id, tone, message }, ...current]);
      window.setTimeout(() => dismissNotice(id), 6000);
    },
    [dismissNotice],
  );

  const pushFailureNotice = useCallback(
    (context: string, failure: unknown) => {
      pushNotice(<FailureNote context={context} failure={failure} />, "error");
    },
    [pushNotice],
  );

  const value = useMemo<NoticeStoreValue>(
    () => ({ notices, pushNotice, pushFailureNotice, dismissNotice }),
    [notices, pushNotice, pushFailureNotice, dismissNotice],
  );

  return <NoticeStoreContext.Provider value={value}>{children}</NoticeStoreContext.Provider>;
}

export function useNoticeStore(): NoticeStoreValue {
  const value = useContext(NoticeStoreContext);
  if (value === null) {
    throw new Error("NoticeStore is not available outside its provider.");
  }
  return value;
}
