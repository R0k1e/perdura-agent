import { useEffect, useRef, type RefObject } from "react";

export function useAutoLoadOlder({
  hasMore,
  loading,
  onLoad,
  rootRef,
}: {
  hasMore: boolean;
  loading: boolean;
  onLoad: () => Promise<void> | void;
  rootRef?: RefObject<HTMLDivElement | null>;
}): RefObject<HTMLDivElement | null> {
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const loadRef = useRef(onLoad);
  const loadingRef = useRef(false);
  loadRef.current = onLoad;
  if (loading) {
    loadingRef.current = true;
  }

  useEffect(() => {
    if (!loading) {
      loadingRef.current = false;
    }
  }, [loading]);

  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (
      !hasMore ||
      loading ||
      sentinel === null ||
      typeof IntersectionObserver === "undefined"
    ) {
      return undefined;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting) && !loadingRef.current) {
          loadingRef.current = true;
          void loadRef.current();
        }
      },
      { root: rootRef?.current ?? null, rootMargin: "240px 0px" },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, loading, rootRef]);

  return sentinelRef;
}
