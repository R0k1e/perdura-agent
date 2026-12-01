// @vitest-environment jsdom
import { Virtualizer } from "@tanstack/react-virtual";
import { afterEach, describe, expect, it, vi } from "vitest";
import { observeViewportOffset } from "./observeViewportOffset";

describe("Viewport offset observation", () => {
  afterEach(() => vi.useRealTimers());

  it("stops pending scroll-settle notifications when the viewport disconnects", () => {
    vi.useFakeTimers();
    const viewport = document.createElement("div");
    const report = vi.fn();
    const instance = new Virtualizer<HTMLDivElement, Element>({
      count: 0,
      estimateSize: () => 24,
      getScrollElement: () => viewport,
      observeElementRect: () => undefined,
      observeElementOffset: observeViewportOffset,
      scrollToFn: () => {},
      onChange: report,
      useScrollendEvent: false,
    });
    const disconnect = instance._didMount();
    instance._willUpdate();
    viewport.scrollTop = 120;
    viewport.dispatchEvent(new Event("scroll"));
    expect(report).toHaveBeenCalled();
    disconnect();
    report.mockClear();
    vi.runAllTimers();
    expect(report).not.toHaveBeenCalled();
  });

  it("continues reporting scroll settlement while the viewport is connected", () => {
    vi.useFakeTimers();
    const viewport = document.createElement("div");
    const report = vi.fn();
    const instance = new Virtualizer<HTMLDivElement, Element>({
      count: 0,
      estimateSize: () => 24,
      getScrollElement: () => viewport,
      observeElementRect: () => undefined,
      observeElementOffset: observeViewportOffset,
      scrollToFn: () => {},
      onChange: report,
      useScrollendEvent: false,
    });
    const disconnect = instance._didMount();
    instance._willUpdate();
    viewport.scrollTop = 80;
    viewport.dispatchEvent(new Event("scroll"));
    expect(instance.isScrolling).toBe(true);
    report.mockClear();
    vi.runAllTimers();
    expect(instance.isScrolling).toBe(false);
    expect(instance.scrollOffset).toBe(80);
    expect(report).toHaveBeenCalled();
    disconnect();
  });
});
