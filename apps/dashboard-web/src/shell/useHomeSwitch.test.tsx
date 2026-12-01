// @vitest-environment jsdom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { useHomeSwitch } from "./useHomeSwitch";

const documentWithTransitions = document as unknown as { startViewTransition?: (update: () => void) => { finished: Promise<void> } };

afterEach(() => { delete documentWithTransitions.startViewTransition; vi.unstubAllGlobals(); vi.restoreAllMocks(); });

function reduceMotion(reduce: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: reduce && query.includes("reduce") }));
}

async function renderSwitch() {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const onSwitch = vi.fn();
  let set: (next: { firstUse: boolean; appeared: boolean }) => void = () => undefined;
  function Host() {
    const [facts, setFacts] = useState({ firstUse: true, appeared: false });
    set = setFacts;
    return <p data-shown={useHomeSwitch(facts.firstUse, facts.appeared, onSwitch)} />;
  }
  const container = document.createElement("div"), root = createRoot(container);
  await act(async () => root.render(<Host />));
  return { onSwitch, shown: () => container.querySelector("p")?.getAttribute("data-shown"), change: async (next: { firstUse: boolean; appeared: boolean }) => { await act(async () => set(next)); }, done: async () => { await act(async () => root.unmount()); } };
}

it("switches inside one view transition when a workspace appears", async () => {
  reduceMotion(false);
  const start = vi.fn((update: () => void) => { update(); return { finished: Promise.resolve() }; });
  documentWithTransitions.startViewTransition = start;
  const view = await renderSwitch();
  await view.change({ firstUse: false, appeared: true });
  expect(start).toHaveBeenCalledOnce();
  expect(view.onSwitch).toHaveBeenCalledOnce();
  expect(view.shown()).toBe("false");
  await view.done();
});

it("switches instantly under reduced motion", async () => {
  reduceMotion(true);
  const start = vi.fn();
  documentWithTransitions.startViewTransition = start;
  const view = await renderSwitch();
  await view.change({ firstUse: false, appeared: true });
  expect(start).not.toHaveBeenCalled();
  expect(view.onSwitch).toHaveBeenCalledOnce();
  expect(view.shown()).toBe("false");
  await view.done();
});

it("falls back to a plain fade without the View Transition API", async () => {
  reduceMotion(false);
  const animate = vi.fn();
  const content = document.createElement("div");
  content.className = "personal-product-content";
  content.animate = animate;
  document.body.append(content);
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => { callback(0); return 0; });
  const view = await renderSwitch();
  await view.change({ firstUse: false, appeared: true });
  expect(view.shown()).toBe("false");
  expect(animate.mock.calls[0]?.[0]).toEqual([{ opacity: 0 }, { opacity: 1 }]);
  content.remove();
  await view.done();
});

it("does not animate leaving Home or a refetch that changes nothing", async () => {
  reduceMotion(false);
  const start = vi.fn((update: () => void) => { update(); return { finished: Promise.resolve() }; });
  documentWithTransitions.startViewTransition = start;
  const view = await renderSwitch();
  await view.change({ firstUse: true, appeared: false });
  await view.change({ firstUse: false, appeared: false });
  expect(view.shown()).toBe("false");
  await view.change({ firstUse: true, appeared: false });
  await view.change({ firstUse: false, appeared: true });
  expect(start).toHaveBeenCalledTimes(1);
  expect(view.onSwitch).toHaveBeenCalledTimes(1);
  await view.done();
});
