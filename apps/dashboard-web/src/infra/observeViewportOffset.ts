import { observeElementOffset, type Virtualizer } from "@tanstack/react-virtual";

export function observeViewportOffset(
  instance: Virtualizer<HTMLDivElement, Element>,
  report: (offset: number, isScrolling: boolean) => void,
): (() => void) | undefined {
  // Listener cleanup can leave the library's scroll-settle callback pending.
  let subscribed = true;
  const disconnect = observeElementOffset(instance, (offset, isScrolling) => {
    if (subscribed) report(offset, isScrolling);
  });
  return () => {
    subscribed = false;
    disconnect?.();
  };
}
