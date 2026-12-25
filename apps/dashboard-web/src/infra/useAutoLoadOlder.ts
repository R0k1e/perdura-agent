import { useEffect, useRef, type RefObject } from "react";

function isPageVisible(): boolean {
  return typeof document === "undefined" || document.visibilityState !== "hidden";
}

function isViewportUnfilled(root: HTMLDivElement | null): boolean {
  return root !== null && root.clientHeight > 0 && root.scrollHeight <= root.clientHeight;
}

export function useAutoLoadOlder({
  contentSize,
  hasMore,
  loading,
  onLoad,
  resetKey,
  rootRef,
}: {
  contentSize: number;
  hasMore: boolean;
  loading: boolean;
  onLoad: () => Promise<void> | void;
  resetKey: string;
  rootRef: RefObject<HTMLDivElement | null>;
}): RefObject<HTMLDivElement | null> {
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const loadRef = useRef(onLoad);
  const loadingRef = useRef(false);
  const lastResetKeyRef = useRef(resetKey);
  loadRef.current = onLoad;
  if (lastResetKeyRef.current !== resetKey) {
    lastResetKeyRef.current = resetKey;
    loadingRef.current = loading;
  } else if (loading) {
    loadingRef.current = true;
  }

  useEffect(() => {
    if (!loading) {
      loadingRef.current = false;
    }
  }, [loading, resetKey]);

  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!hasMore || loading || sentinel === null) {
      return undefined;
    }
    let cancelled = false;
    const root = rootRef.current;

    const triggerLoad = () => {
      if (cancelled || loadingRef.current || !isPageVisible()) {
        return;
      }
      loadingRef.current = true;
      void loadRef.current();
    };

    const maybeFillViewport = () => {
      if (isViewportUnfilled(root)) {
        triggerLoad();
      }
    };

    // When a sparse page does not fill the viewport, nothing can be scrolled yet;
    // keep reading older pages automatically until the view fills or history ends.
    maybeFillViewport();

    let observer: IntersectionObserver | undefined;
    if (typeof IntersectionObserver !== "undefined") {
      observer = new IntersectionObserver(
        (entries) => {
          if (entries.some((entry) => entry.isIntersecting)) {
            triggerLoad();
          }
        },
        { root, rootMargin: "240px 0px" },
      );
      observer.observe(sentinel);
    }

    let resizeObserver: ResizeObserver | undefined;
    if (root !== null && typeof ResizeObserver !== "undefined") {
      resizeObserver = new ResizeObserver(() => {
        maybeFillViewport();
      });
      resizeObserver.observe(root);
    }

    const handleVisibilityChange = () => {
      if (isPageVisible()) {
        maybeFillViewport();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }

    return () => {
      cancelled = true;
      observer?.disconnect();
      resizeObserver?.disconnect();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibilityChange);
      }
    };
  }, [contentSize, hasMore, loading, resetKey, rootRef]);

  return sentinelRef;
}
