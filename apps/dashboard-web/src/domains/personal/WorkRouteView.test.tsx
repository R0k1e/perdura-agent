// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { WorkRouteView } from "./WorkRouteView";
import { ContextDetailLayer } from "./ContextDetailLayer";

const target = { connectionId: "native", contextId: "research", inferenceId: "run" };
const focus = { kind: "code_run", codeRunId: "recorded-code-run" } as const;
const navigate = vi.hoisted(() => vi.fn());
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: object) => unknown) => select({ selectedContextTarget: target, selectedContextPage: "records", contextFocus: focus }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openContext: navigate, focusContext: vi.fn(), goBack: vi.fn(), hasReturnableFocus: () => false, commitWorkspaceSnapshot: vi.fn(), snapshotFromWorkspace: vi.fn() }) }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: null }) }));
vi.mock("./WorkContextLayoutRoute", () => ({ WorkContextLayoutRoute: ({ children }: { children: ReactNode }) => <main className="personal-product-content">{children}</main> }));
vi.mock("./WorkCollectionRoutes", () => ({ WorkDirectoryRoute: () => null, WorkResultsRoute: () => null, WorkSubmissionRoute: () => null, WorkExecutionRoute: ({ target: owner }: { target: typeof target }) => <article data-run-page={JSON.stringify(owner)}>Run page</article> }));
vi.mock("@/domains/workbench/CodeRunDetailDialog", () => ({ CodeRunDetailDialog: ({ target: owner, codeRunId }: { target: typeof target; codeRunId: string }) => <aside data-code-run-dialog={codeRunId} data-owner={JSON.stringify(owner)}>CodeRun</aside> }));

it("opens a deep-linked CodeRun as a dialog over its Run's page", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<><WorkRouteView /><ContextDetailLayer target={target} page="records" focus={focus} onNavigate={navigate} /></>));
  await vi.waitFor(() => expect(container.querySelector("[data-code-run-dialog]")?.getAttribute("data-code-run-dialog")).toBe("recorded-code-run"), untilObserved);
  expect(JSON.parse(container.querySelector("[data-code-run-dialog]")?.getAttribute("data-owner") ?? "null")).toEqual(target);
  expect(JSON.parse(container.querySelector(".product-page [data-run-page]")?.getAttribute("data-run-page") ?? "null")).toEqual(target);
  await act(async () => root.unmount());
});
