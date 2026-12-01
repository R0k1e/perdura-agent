type TabOrientation = "horizontal" | "vertical";

export function nextTabIndex(
  key: string,
  currentIndex: number,
  itemCount: number,
  orientation: TabOrientation,
): number | null {
  if (itemCount <= 0) {
    return null;
  }
  if (key === "Home") {
    return 0;
  }
  if (key === "End") {
    return itemCount - 1;
  }

  const previousKey = orientation === "horizontal" ? "ArrowLeft" : "ArrowUp";
  const nextKey = orientation === "horizontal" ? "ArrowRight" : "ArrowDown";

  if (key === previousKey) {
    return currentIndex === 0 ? itemCount - 1 : currentIndex - 1;
  }
  if (key === nextKey) {
    return currentIndex === itemCount - 1 ? 0 : currentIndex + 1;
  }

  return null;
}
