// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { StepTranscriptReader } from "./StepTranscriptReader";
const record = vi.hoisted(() => vi.fn());
vi.mock("./observabilityQueries", () => ({ useObservabilityConnectionId: () => "remote" }));
vi.mock("@/domains/workbench/ContextStepDetail", () => ({ ContextStepDetail: (props: object) => { record(props); return <section data-canonical-step />; } }));
describe("diagnostic Step evidence host", () => {
  it("delegates the exact owner and opaque StepId to the sole rich recorded Step renderer", () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); const root = createRoot(container);
    act(() => root.render(<WorkspaceShellStoreProvider><StepTranscriptReader contextId="owner" runId="run" stepId="opaque-step" stepIdx={99} /></WorkspaceShellStoreProvider>));
    expect(record).toHaveBeenLastCalledWith(expect.objectContaining({ target: { connectionId: "remote", contextId: "owner", runId: "run" }, stepId: "opaque-step", onNavigate: expect.any(Function) }));
    expect(container.querySelectorAll("[data-canonical-step]")).toHaveLength(1);
    act(() => root.unmount());
  });
  it("states no selection without issuing a Step read from its displayed sequence number", () => {
    record.mockClear(); globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); const root = createRoot(container);
    act(() => root.render(<WorkspaceShellStoreProvider><StepTranscriptReader contextId="owner" runId="run" stepId={null} stepIdx={99} /></WorkspaceShellStoreProvider>));
    expect(record).not.toHaveBeenCalled();
    expect(container.querySelector(".surface-empty-state")).not.toBeNull();
    act(() => root.unmount());
  });
});
