// @vitest-environment jsdom
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { ApiError } from "@/infra/platform/apiError";
import { queryKeys } from "@/infra/query/keys";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { AvailabilityNotice, RetryableFailure } from "./ContextQueryView";

async function mount(surface: ReactNode) {
  const previousActEnvironment = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.contextDetail("remote", "personal"), { title: "Personal" });
  client.setQueryData(queryKeys.contextDetail("remote", "finance"), { title: "Finance app" });
  await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider>{surface}</WorkspaceShellStoreProvider></QueryClientProvider>));
  return {
    text: () => container.textContent ?? "",
    async click(label: string) {
      const button = [...container.querySelectorAll("button")].find(item => item.textContent === label);
      if (button === undefined) throw new Error(`Missing button: ${label}`);
      await act(async () => button.click());
    },
    async close() { await act(async () => root.unmount()); client.clear(); container.remove(); globalThis.IS_REACT_ACT_ENVIRONMENT = previousActEnvironment; },
  };
}

const unavailable = (detail: Record<string, unknown>) => new ApiError(503, { kind: "problem", problem: { code: "unavailable", message: "Context owner is temporarily unavailable.", request_id: "owner-refusal", detail } });

it("names the workspace whose plugin package is missing and opens that plugin", async () => {
  const failure = unavailable({ context_id: "personal", cause: "definition_pin_unavailable", plugins: ["weixin"] });
  const view = await mount(<RetryableFailure connectionId="remote" failure={failure} onRetry={() => undefined} />);
  try {
    expect(view.text()).toContain("Personal cannot open: its plugin packages are missing (weixin).");
    await view.click("Open Plugins");
    expect(useWorkspaceStore.getState()).toMatchObject({ activeCenterKind: "settings", selectedSettingsSection: "plugins", selectedPluginTarget: "weixin" });
  } finally { await view.close(); }
});

it("names the parent a workspace is waiting on and opens the parent", async () => {
  const view = await mount(<AvailabilityNotice connectionId="remote" sources={[{ context_id: "finance", title: "Finance app", unavailable_reason: "Context current state is unavailable", unavailable_context_id: "personal", unavailable_cause: "parent_unavailable", unavailable_plugins: [] }]} />);
  try {
    expect(view.text()).toContain("Finance app cannot open because Personal is unavailable.");
    await view.click("Open Personal");
    expect(useWorkspaceStore.getState().selectedContextTarget).toEqual({ connectionId: "remote", contextId: "personal", inferenceId: null });
  } finally { await view.close(); }
});

it("says that a workspace is still being created and asks for no restart", async () => {
  const view = await mount(<AvailabilityNotice connectionId="remote" sources={[{ context_id: "finance", title: "Finance app", unavailable_reason: null, unavailable_context_id: "finance", unavailable_cause: "being_created", unavailable_plugins: [] }]} />);
  try {
    expect(view.text()).toContain("Finance app is still being created.");
    expect(view.text()).not.toContain(t("personal.unavailableCause.restart"));
  } finally { await view.close(); }
});

const triedAgain = ["store_not_opened", "open_files_exhausted", "memory_exhausted", "disk_full"] as const;

it.each([Locale.EN, Locale.ZH_CN].flatMap(locale => triedAgain.map(failure => [locale, failure] as const)))("states in %s why a workspace is tried again (%s) and asks for no restart", async (locale, kind) => {
  setLocale(locale);
  const failure = unavailable({ context_id: "finance", cause: "owner_failed", failure: kind, plugins: [] });
  const view = await mount(<RetryableFailure connectionId="remote" failure={failure} onRetry={() => undefined} />);
  try {
    expect(view.text()).toContain(t(`personal.unavailableCause.ownerFailed.${kind}`, { workspace: "Finance app" }));
    expect(view.text()).toContain(t("personal.unavailableCause.triedAgain"));
    expect(view.text()).not.toContain(t("personal.unavailableCause.restart"));
  } finally { await view.close(); setLocale(Locale.EN); }
});

const ownerFailures = ["records_invalid", "store_failed", "other"] as const;

it.each([Locale.EN, Locale.ZH_CN].flatMap(locale => ownerFailures.map(failure => [locale, failure] as const)))("states in %s what failed for an owner failure (%s) and the restart that opens it", async (locale, kind) => {
  setLocale(locale);
  const failure = unavailable({ context_id: "finance", cause: "owner_failed", failure: kind, plugins: [] });
  const view = await mount(<RetryableFailure connectionId="remote" failure={failure} onRetry={() => undefined} />);
  try {
    expect(view.text()).toContain(t(`personal.unavailableCause.ownerFailed.${kind}`, { workspace: "Finance app" }));
    expect(view.text()).toContain(t("personal.unavailableCause.restart"));
    expect(view.text()).not.toContain("Context owner is temporarily unavailable.");
    expect(view.text()).not.toContain(t("failure.httpStatus", { status: 503 }));
    expect(view.text()).toContain("owner-refusal");
    expect([...document.querySelectorAll("button")].map(button => button.textContent).filter(label => label === t("personal.retry") || label?.startsWith(t("personal.unavailableCause.openPlugins")))).toEqual([]);
  } finally { await view.close(); setLocale(Locale.EN); }
});
