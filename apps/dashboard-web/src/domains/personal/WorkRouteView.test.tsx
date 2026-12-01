// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { WorkRouteView } from "./WorkRouteView";
import { ContextDetailLayer } from "./ContextDetailLayer";

const target = { connectionId: "native", contextId: "research", runId: "run" };
const focus = { kind: "step", stepId: "recorded-step" } as const;
const navigate = vi.hoisted(() => vi.fn());
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: object) => unknown) => select({ selectedContextTarget: target, selectedContextPage: "records", contextFocus: focus }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openContext: navigate, focusContext: vi.fn(), goBack: vi.fn(), hasReturnableFocus: () => false, commitWorkspaceSnapshot: vi.fn(), snapshotFromWorkspace: vi.fn() }) }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: null }) }));
vi.mock("./WorkContextLayoutRoute", () => ({ WorkContextLayoutRoute: ({ children }: { children: ReactNode }) => <main className="personal-product-content">{children}</main> }));
vi.mock("./WorkCollectionRoutes", () => ({ WorkDirectoryRoute: () => null, WorkResultsRoute: () => null, WorkSubmissionRoute: () => null, WorkExecutionRoute: ({ target: owner }: { target: typeof target }) => <article data-run-page={JSON.stringify(owner)}>Run page</article> }));
vi.mock("@/domains/workbench/StepDetailDialog", () => ({ StepDetailDialog: ({ target: owner, stepId }: { target: typeof target; stepId: string }) => <aside data-step-dialog={stepId} data-owner={JSON.stringify(owner)}>Step</aside> }));

it("opens a deep-linked Step as a dialog over its Run's page", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<><WorkRouteView /><ContextDetailLayer target={target} page="records" focus={focus} onNavigate={navigate} /></>));
  await vi.waitFor(() => expect(container.querySelector("[data-step-dialog]")?.getAttribute("data-step-dialog")).toBe("recorded-step"), untilObserved);
  expect(JSON.parse(container.querySelector("[data-step-dialog]")?.getAttribute("data-owner") ?? "null")).toEqual(target);
  expect(JSON.parse(container.querySelector(".product-page [data-run-page]")?.getAttribute("data-run-page") ?? "null")).toEqual(target);
  await act(async () => root.unmount());
});
