import { useCallback, useEffect, useRef, useState } from "react";

const COPIED_RESET_MS = 1200;

/**
 * The single copy-to-clipboard implementation. Callers render their own
 * affordance and read `copied` for the transient confirmation; the timer is
 * cleared on unmount so a copy shortly before navigation cannot set state on a
 * gone component.
 */
export function useCopyToClipboard(resetDelayMs: number = COPIED_RESET_MS): {
  copied: boolean;
  failed: boolean;
  copy: (value: string) => void;
} {
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  const mounted = useRef(true);
  const resetTimer = useRef<number | null>(null);

  useEffect(
    () => {
      mounted.current = true;
      return () => {
        mounted.current = false;
        if (resetTimer.current !== null) {
          window.clearTimeout(resetTimer.current);
        }
      };
    },
    [],
  );

  const copy = useCallback(
    (value: string) => {
      if (value === "") {
        return;
      }
      setCopied(false);
      setFailed(false);
      if (!navigator.clipboard) {
        setFailed(true);
        return;
      }
      void navigator.clipboard.writeText(value).then(() => {
        if (!mounted.current) return;
        setCopied(true);
        if (resetTimer.current !== null) {
          window.clearTimeout(resetTimer.current);
        }
        resetTimer.current = window.setTimeout(() => setCopied(false), resetDelayMs);
      }, () => { if (mounted.current) setFailed(true); });
    },
    [resetDelayMs],
  );

  return { copied, failed, copy };
}
