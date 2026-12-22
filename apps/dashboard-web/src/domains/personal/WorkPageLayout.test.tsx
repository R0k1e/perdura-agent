// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { WorkLocation } from "./WorkLocation";
import { t } from "@/infra/i18n/t";
import { PageHead } from "@/shell/PageHead";
import { LocationPath, WorkPageLayout, WorkPinButton } from "./WorkPageLayout";

const labels = { progress: "Progress", applications: "Applications", files: "Files", triggers: "Triggers", settings: "Settings" };

it("keeps the workspace sections next to Overview", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  const navigate = vi.fn();
  await act(async () => root.render(<WorkPageLayout destination="progress" navigationLabel="Work pages" labels={labels} onNavigate={navigate}><p>Selected work</p></WorkPageLayout>));
  const tabs = Array.from(container.querySelectorAll<HTMLButtonElement>(".personal-work-navigation button"));
  expect(tabs.map((button) => button.textContent)).toEqual(["Progress", "Applications", "Triggers", "Files", "Settings"]);
  expect(tabs.filter((button) => button.getAttribute("aria-current") === "page").map((button) => button.textContent)).toEqual(["Progress"]);
  await act(async () => tabs.find(tab => tab.textContent === "Settings")?.click());
  expect(navigate).toHaveBeenCalledWith("settings");
  await act(async () => root.unmount());
});

it("keeps page navigation and breadcrumb actions available beside the page head", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container); const openDirectory = vi.fn(); const toggle = vi.fn();
  await act(async () => root.render(<><header><LocationPath crumbs={[{ label: "Work", onOpen: openDirectory }]} /><WorkPinButton pinned={false} label="Pin" onToggle={toggle} /></header><WorkPageLayout destination="progress" labels={labels} navigationLabel="Work pages" onNavigate={vi.fn()} head={<PageHead title="Research" status={{ tone: "neutral", word: "Idle" }} />}><h2>Plan</h2></WorkPageLayout></>));
  await act(async () => container.querySelector<HTMLButtonElement>('[aria-pressed="false"]')?.click());
  expect(toggle).toHaveBeenCalledOnce();
  expect(Array.from(container.querySelectorAll("h1")).map((node) => node.textContent)).toEqual(["Work"]);
  const page = container.querySelector(".product-page-canvas");
  expect(page?.querySelector('nav[aria-label="Work pages"]')).not.toBeNull();
  expect(page?.querySelectorAll('[aria-current="page"]')).toHaveLength(1);
  await act(async () => container.querySelector<HTMLButtonElement>(".personal-location-crumb")?.click());
  expect(openDirectory).toHaveBeenCalledOnce();
  await act(async () => root.unmount()); container.remove();
});


vi.mock("@/app/useConnectionApi", async () => { const { createApiClient } = await import("@/infra/platform/apiClient"); return { useConnectionApi: () => ({ api: createApiClient("https://location.example") }) }; });

it("keeps unavailable breadcrumb names human while preserving exact navigation owners", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => Response.json({ code: "unavailable", message: "Owner unavailable", detail: { context_id: "opaque-owner" }, request_id: "read-location" }, { status: 503 }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  const target = { connectionId: "remote", contextId: "opaque-owner", inferenceId: "opaque-run" };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkLocation target={target} focus={{ kind: "code_run", codeRunId: "opaque-code-run" }} label="Work" onOpenDirectory={vi.fn()} onNavigate={navigate} /></QueryClientProvider>));
    const crumbs = [...container.querySelectorAll<HTMLButtonElement>(".personal-location-crumb")];
    expect(crumbs.map(crumb => crumb.textContent)).toEqual(["Work", t("personal.unknownWorkSource")]);
    await act(async () => crumbs[1]?.click());
    expect(navigate).toHaveBeenLastCalledWith({ ...target, inferenceId: null }, "records");
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("marks only the tabs that hold something the person has not opened", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  const marked = (marks: Parameters<typeof WorkPageLayout>[0]["marks"]) => <WorkPageLayout destination="progress" navigationLabel="Work pages" labels={labels} marks={marks} onNavigate={vi.fn()}><p>Selected work</p></WorkPageLayout>;
  const markedTabs = () => Array.from(container.querySelectorAll<HTMLButtonElement>(".personal-work-navigation button")).filter((button) => button.querySelector(".unread-dot") !== null).map((button) => button.textContent);
  await act(async () => root.render(marked({ applications: true })));
  expect(markedTabs()).toEqual(["Applications"]);
  await act(async () => root.render(marked({ applications: false })));
  expect(markedTabs()).toEqual([]);
  await act(async () => root.unmount());
});
