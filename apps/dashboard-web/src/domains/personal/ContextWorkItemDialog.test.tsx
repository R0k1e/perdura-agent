// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ContextDetailLayer } from "./ContextDetailLayer";

const back = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ focusContext: vi.fn(), goBack: back, hasReturnableFocus: () => true }) }));
vi.mock("@/domains/workbench/ContextWorkItemDetail", () => ({ ContextWorkItemDetail: ({ workItemId }: { workItemId: string }) => <article data-work-item={workItemId} /> }));

it("opens the selected WorkItem over the retained page and returns on close", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<><main data-retained-page="work">Overview</main><ContextDetailLayer target={{ connectionId: "native", contextId: "owner", inferenceId: null }} page="progress" focus={{ kind: "work_item", workItemId: "review" }} onNavigate={vi.fn()} /></>));
    expect(container.querySelector("main")?.getAttribute("data-retained-page")).toBe("work");
    expect(container.querySelector('[role="dialog"] [data-work-item]')?.getAttribute("data-work-item")).toBe("review");
    await act(async () => container.querySelector<HTMLButtonElement>(".dialog-head button")?.click());
    expect(back).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); container.remove(); }
});
