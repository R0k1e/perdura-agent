// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ObservabilityBreadcrumb } from "./ObservabilityBreadcrumb";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

describe("ObservabilityBreadcrumb", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("renders only Instance, current, at the root tier", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () =>
      root.render(
        <ObservabilityBreadcrumb
          contextId={null}
          contextLabel={null}
          onSelectBackend={vi.fn()}
          onSelectContext={vi.fn()}
          inferenceId={null}
          runLabel={null}
        />,
      ),
    );

    expect(container.textContent).toBe("Instance");
    const current = container.querySelector('[aria-current="page"]');
    expect(current?.textContent).toBe("Instance");

    await act(async () => root.unmount());
  });

  it("shows the context as the current segment at the context tier and lets Instance navigate up", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const onSelectBackend = vi.fn();

    await act(async () =>
      root.render(
        <ObservabilityBreadcrumb
          contextId="context-1"
          contextLabel="Nightly ingest sweep"
          onSelectBackend={onSelectBackend}
          onSelectContext={vi.fn()}
          inferenceId={null}
          runLabel={null}
        />,
      ),
    );

    expect(container.textContent).toContain("Instance");
    expect(container.textContent).toContain("Nightly ingest sweep");
    expect(container.querySelector('[aria-current="page"]')?.textContent).toBe(
      "Nightly ingest sweep",
    );

    const buttons = Array.from(container.querySelectorAll("button"));
    const backendButton = buttons.find((button) => button.textContent === "Instance");
    await act(async () => backendButton?.click());
    expect(onSelectBackend).toHaveBeenCalledTimes(1);

    await act(async () => root.unmount());
  });

  it("shows the run as the current segment at the run tier and lets the context segment navigate up", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const onSelectContext = vi.fn();

    await act(async () =>
      root.render(
        <ObservabilityBreadcrumb
          contextId="context-1"
          contextLabel="Nightly ingest sweep"
          onSelectBackend={vi.fn()}
          onSelectContext={onSelectContext}
          inferenceId="run-1"
          runLabel="scan-inbox"
        />,
      ),
    );

    expect(container.querySelector('[aria-current="page"]')?.textContent).toBe("scan-inbox");

    const buttons = Array.from(container.querySelectorAll("button"));
    const contextButton = buttons.find((button) => button.textContent === "Nightly ingest sweep");
    await act(async () => contextButton?.click());
    expect(onSelectContext).toHaveBeenCalledTimes(1);

    // The run segment is the trail's end, not a navigation target.
    const runSegment = Array.from(container.querySelectorAll("span")).find(
      (span) => span.textContent === "scan-inbox",
    );
    expect(runSegment?.closest("button")).toBeNull();

    await act(async () => root.unmount());
  });
});
