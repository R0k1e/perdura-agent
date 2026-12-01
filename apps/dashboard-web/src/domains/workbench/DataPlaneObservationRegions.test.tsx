// @vitest-environment jsdom

import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { FunctionRegion, VariableRegion } from "./DataPlaneObservationRegions";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

async function render(node: ReactNode) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(node);
  });
  return {
    container,
    unmount: async () => act(async () => root.unmount()),
  };
}

describe("FunctionRegion", () => {
  afterEach(() => document.body.replaceChildren());

  it("renders a section empty note, not a bare blank, in the standalone panel when there are no Functions", async () => {
    const { container, unmount } = await render(
      <FunctionRegion
        dataPlaneSectionIndex={null}
        functions={[]}
        onOpenStep={() => {}}
        selected={false}
        stepIndexOf={() => undefined}
      />,
    );

    expect(container.querySelector(".data-plane-region")).toBeNull();
    expect(container.querySelector(".section-empty-note")).not.toBeNull();
    expect(container.textContent).toContain("This Run has no Function yet.");

    await unmount();
  });

  it("keeps the combined Step Detail observation section's empty region instead of the standalone empty note", async () => {
    const { container, unmount } = await render(
      <FunctionRegion
        dataPlaneSectionIndex={0}
        functions={[]}
        onOpenStep={() => {}}
        selected={false}
        stepIndexOf={() => undefined}
      />,
    );

    expect(container.querySelector(".data-plane-region")).not.toBeNull();
    expect(container.querySelector(".section-empty-note")).toBeNull();

    await unmount();
  });
});

describe("VariableRegion", () => {
  afterEach(() => document.body.replaceChildren());

  it("renders a section empty note, not a bare blank, in the standalone panel when there are no Variables", async () => {
    const { container, unmount } = await render(
      <VariableRegion
        dataPlaneSectionIndex={null}
        hasVariables={false}
        memory={null}
        onOpenVariable={() => {}}
        selected={false}
        selectedPath={null}
        visibleVariables={[]}
      />,
    );

    expect(container.querySelector(".data-plane-region")).toBeNull();
    expect(container.querySelector(".section-empty-note")).not.toBeNull();
    expect(container.textContent).toContain("This Run has no Variable yet.");

    await unmount();
  });

  it("keeps the combined Step Detail observation section's empty region instead of the standalone empty note", async () => {
    const { container, unmount } = await render(
      <VariableRegion
        dataPlaneSectionIndex={0}
        hasVariables={false}
        memory={null}
        onOpenVariable={() => {}}
        selected={false}
        selectedPath={null}
        visibleVariables={[]}
      />,
    );

    expect(container.querySelector(".data-plane-region")).not.toBeNull();
    expect(container.querySelector(".section-empty-note")).toBeNull();

    await unmount();
  });
});
