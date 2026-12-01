// @vitest-environment jsdom
import { act, useRef, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { AppDialog } from "./AppDialog";
import { useModalFrameEvents } from "./useModalFrameEvents";

function Frame({ origin, unsupported }: { origin: string; unsupported: () => void }) {
  const frame = useRef<HTMLIFrameElement>(null);
  useModalFrameEvents(frame, origin, unsupported);
  return <iframe ref={frame} title="Owned document" />;
}

it("accepts UI events only from the exact frame origin and lets only the top modal decide dismissal", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const close = vi.fn(); const unsupported = vi.fn(); const nestedClose = vi.fn();
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const render = (nested?: ReactNode) => <><AppDialog open title="Preview" onClose={close} heightTier="document"><Frame origin="null" unsupported={unsupported} /></AppDialog>{nested}</>;
  try {
    await act(async () => root.render(render()));
    const frame = container.querySelector("iframe");
    if (frame?.contentWindow == null) throw new Error("The preview must own a frame window");
    const send = async (source: Window, origin: string, action: string) => act(async () => window.dispatchEvent(new MessageEvent("message", { source, origin, data: { type: "perdura.preview.event", action } })));
    await send(window, "null", "escape");
    await send(frame.contentWindow, "https://another.example", "escape");
    expect(close).not.toHaveBeenCalled();
    await send(frame.contentWindow, "null", "unsupported-link");
    expect(unsupported).toHaveBeenCalledOnce();
    expect(close).not.toHaveBeenCalled();
    await act(async () => root.render(render(<AppDialog open title="Working confirmation" onClose={nestedClose} heightTier="confirm">Keep this decision open</AppDialog>)));
    await send(frame.contentWindow, "null", "escape");
    expect(close).not.toHaveBeenCalled();
    expect(nestedClose).not.toHaveBeenCalled();
    await act(async () => root.render(render()));
    await send(frame.contentWindow, "null", "escape");
    expect(close).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); container.remove(); }
});
