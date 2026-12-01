import { useContext, useEffect, type RefObject } from "react";
import { ModalFocusBoundaryContext } from "./useModalFocusBoundary";

/** Embedded documents can request their own modal's existing UI controls only. */
export function useModalFrameEvents(frameRef: RefObject<HTMLIFrameElement | null>, origin: string, onUnsupportedLink?: () => void) {
  const boundary = useContext(ModalFocusBoundaryContext);
  useEffect(() => {
    const receive = (event: MessageEvent<unknown>) => {
      const frame = frameRef.current;
      if (frame === null || event.source !== frame.contentWindow || event.origin !== origin) return;
      const data = event.data;
      if (typeof data !== "object" || data === null || !("type" in data) || data.type !== "perdura.preview.event" || !("action" in data)) return;
      if (data.action === "escape") boundary?.dismissFrom(frame);
      else if (data.action === "unsupported-link") onUnsupportedLink?.();
    };
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [boundary, frameRef, origin, onUnsupportedLink]);
}
