// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";
import { useWorkspaceShellStore, WorkspaceShellStoreProvider } from "./workspaceShellStore";

function Controls() {
  const state = useWorkspaceShellStore();
  return <><output data-setup={String(state.setupOverlayOpen)} data-update={String(state.updateDialogOpen)} /><button onClick={() => state.setSetupOverlayOpen(!state.setupOverlayOpen)}>Setup</button><button onClick={() => state.setUpdateDialogOpen(!state.updateDialogOpen)}>Update</button></>;
}
describe("workspace overlay state", () => {
  it("starts closed, isolates setup and update state, and resets on a new shell lifetime", () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const render = (key: string) => act(() => root.render(<WorkspaceShellStoreProvider key={key}><Controls /></WorkspaceShellStoreProvider>));
    render("first");
    const output = () => container.querySelector("output");
    expect(output()?.dataset).toMatchObject({ setup: "false", update: "false" });
    act(() => container.querySelectorAll("button")[0].click());
    expect(output()?.dataset).toMatchObject({ setup: "true", update: "false" });
    act(() => container.querySelectorAll("button")[1].click());
    expect(output()?.dataset).toMatchObject({ setup: "true", update: "true" });
    render("second");
    expect(output()?.dataset).toMatchObject({ setup: "false", update: "false" });
    act(() => root.unmount());
  });
});
