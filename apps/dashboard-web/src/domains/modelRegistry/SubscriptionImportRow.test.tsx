// @vitest-environment jsdom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import type { DashboardProviderModelsView, ProviderDescriptor } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { createApiClient } from "@/infra/platform/apiClient";
import {
  detectedSubscriptions,
  LocalSubscriptionList,
  SubscriptionChoices,
  SubscriptionRecheck,
} from "./SubscriptionImportRow";
import { useSubscriptionProbes, type SubscriptionProbes } from "./subscriptionImport";

const providerModelsMock = vi.hoisted(() => vi.fn());
vi.mock("@/generated/ui/client", () => ({
  readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet: providerModelsMock,
}));

const provider = (name: string, login_status: ProviderDescriptor["login_status"]): ProviderDescriptor => ({
  name, login_status, auth_mode: "local_subscription", requires_api_key: false,
  accepts_auth_file: true, auth_label: `${name} subscription`, auth_copy: "Use the local subscription login.",
  default_api_base_url: null, account_usage_access_mode: "local_subscription", auth_file_path: null,
});
const probe = (status: "available" | "checking" | "unavailable", extra: Partial<SubscriptionProbes[string]> = {}): SubscriptionProbes[string] => ({
  status, models: status === "available" ? ["model"] : [], message: null, errorCode: null, failure: null, ...extra,
});

afterEach(() => { document.body.innerHTML = ""; setLocale(Locale.EN); providerModelsMock.mockReset(); });

async function mount(node: React.ReactNode) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => root.render(node));
  return { container, rerender: (next: React.ReactNode) => act(async () => root.render(next)), unmount: () => act(async () => root.unmount()) };
}

it("detects only subscriptions whose probe found a usable login, in catalog order", () => {
  const details = [provider("claude-code", "logged_in"), provider("openai-codex", "logged_in")];
  expect(detectedSubscriptions(details, {
    "openai-codex": probe("available"),
    "claude-code": probe("unavailable"),
  }).map((detail) => detail.name)).toEqual(["openai-codex"]);
  expect(detectedSubscriptions(details, {
    "openai-codex": probe("available"),
    "claude-code": probe("available"),
  }).map((detail) => detail.name)).toEqual(["claude-code", "openai-codex"]);
});

it("offers one large button per detected subscription, none of them primary, with localized product names", async () => {
  setLocale(Locale.ZH_CN);
  const onImport = vi.fn();
  const { container, unmount } = await mount(<SubscriptionChoices
    failure={null} importingProvider={null} onImport={onImport}
    providerDetails={[provider("claude-code", "logged_out"), provider("openai-codex", "logged_in"), provider("other", "logged_in")]}
    probes={{ "openai-codex": probe("available"), other: probe("available"), "claude-code": probe("unavailable") }}
  />);
  const buttons = [...container.querySelectorAll<HTMLButtonElement>(".setup-first-run-choice .setup-first-run-button")];
  expect(buttons.map((button) => button.textContent)).toEqual([
    t("modelRegistry.subscriptionImport.continueWith", { label: t("modelRegistry.subscriptionImport.codexLabel") }),
    t("modelRegistry.subscriptionImport.continueWith", { label: "other subscription" }),
  ]);
  // Detection order is not a recommendation, so no choice stands out.
  expect(buttons.filter((button) => button.classList.contains("btn--primary"))).toEqual([]);
  expect(new Set(buttons.map((button) => button.className)).size).toBe(1);
  await act(async () => buttons[1]?.click());
  // Choosing a subscription opens its picker on the first model it lists; only Start connects.
  expect(onImport).not.toHaveBeenCalled();
  const pick = container.querySelector(".setup-first-run-pick");
  expect(pick?.querySelector("strong")?.textContent).toBe("other subscription");
  expect(pick?.querySelector<HTMLInputElement>("input[role=combobox]")?.value).toBe("model");
  expect(pick?.querySelector<HTMLButtonElement>(".setup-first-run-button")?.disabled).toBe(false);
  await unmount();
});

it("puts a failure inside the open picker and locks it while that subscription connects", async () => {
  const details = [provider("claude-code", "logged_in"), provider("openai-codex", "logged_in")];
  const probes = { "openai-codex": probe("available"), "claude-code": probe("available") };
  const view = (importingProvider: string | null) => <SubscriptionChoices
    failure={{ provider: "openai-codex", line: "line-a", action: null, details: null }} importingProvider={importingProvider}
    onImport={vi.fn()} providerDetails={details} probes={probes}
  />;
  const { container, rerender, unmount } = await mount(view(null));
  expect(container.querySelectorAll('[role="alert"]')).toHaveLength(0);
  await act(async () => container.querySelectorAll<HTMLButtonElement>(".setup-first-run-choice .setup-first-run-button")[1]?.click());
  const pick = container.querySelector(".setup-first-run-pick");
  expect(pick?.querySelector('[role="alert"]')?.textContent).toBe("line-a");
  await rerender(view("openai-codex"));
  expect([...container.querySelectorAll("button")].every((button) => button.disabled)).toBe(true);
  expect(container.querySelector('.setup-first-run-pick [role="status"]')).not.toBeNull();
  await unmount();
});

it("lists locally available subscriptions with connect only for an available probe", async () => {
  const onImport = vi.fn();
  const { container, unmount } = await mount(<LocalSubscriptionList
    catalogPending={false} refreshing={false} refreshFailure={null} importingProvider={null}
    onImport={onImport} onRecheck={vi.fn()}
    providerDetails={[provider("claude-code", "logged_in"), provider("openai-codex", "logged_in")]}
    probes={{ "openai-codex": probe("available"), "claude-code": probe("checking") }}
  />);
  const rows = [...container.querySelectorAll(".settings-model-local-row")];
  expect(rows.map((row) => row.querySelector("strong")?.textContent)).toEqual([
    t("modelRegistry.subscriptionImport.claudeCodeLabel"), t("modelRegistry.subscriptionImport.codexLabel"),
  ]);
  expect(rows[0]?.querySelector("button")).toBeNull();
  expect(rows[0]?.querySelector('[role="status"]')).not.toBeNull();
  const connect = rows[1]?.querySelector("button");
  expect(connect?.textContent).toBe(t("modelRegistry.connect.connect"));
  await act(async () => connect?.click());
  expect(onImport).toHaveBeenCalledWith("openai-codex");
  await unmount();
});

it("hides connected providers and a stale failure for a model holding its own auth file", async () => {
  const { container, unmount } = await mount(<LocalSubscriptionList
    catalogPending={false} refreshing={false} refreshFailure={null} importingProvider={null}
    onImport={vi.fn()} onRecheck={vi.fn()}
    connectedProviders={new Set(["openai-codex"])}
    providersWithOwnAuthFile={new Set(["claude-code"])}
    providerDetails={[provider("claude-code", "logged_in"), provider("openai-codex", "logged_in"), provider("third", "logged_in")]}
    probes={{
      "openai-codex": probe("available"),
      "claude-code": probe("unavailable", { message: "no login", errorCode: "authentication_failed" }),
      third: probe("unavailable", { message: "nope", errorCode: "invalid_configuration" }),
    }}
  />);
  expect(container.querySelectorAll(".settings-model-local-row")).toHaveLength(0);
  expect(container.querySelector(".settings-model-local > .status-note")).not.toBeNull();
  await unmount();
});

it("disables recheck while the catalog is pending and shows a searching state", async () => {
  const onRecheck = vi.fn();
  const { container, unmount } = await mount(<LocalSubscriptionList
    catalogPending refreshing={false} refreshFailure={null} importingProvider={null}
    onImport={vi.fn()} onRecheck={onRecheck} providerDetails={[]} probes={{}}
  />);
  expect(container.querySelector<HTMLButtonElement>(".settings-model-list-heading button")?.disabled).toBe(true);
  expect(container.querySelector('[role="status"]')).not.toBeNull();
  await unmount();
});

it("names a rejected login on recheck but stays silent for a login that is not configured", async () => {
  const rejected = t("modelRegistry.subscriptionImport.unavailableReason.authentication_failed");
  const view = (asked: boolean) => <SubscriptionRecheck asked={asked}
    refreshFailure={null} refreshing={false} onRecheck={vi.fn()}
    providerDetails={[provider("claude-code", "logged_in"), provider("openai-codex", "logged_in")]}
    probes={{
      "claude-code": probe("unavailable", { message: "Credential unavailable", errorCode: "authentication_failed" }),
      "openai-codex": probe("unavailable", { message: "Credential unavailable", errorCode: "invalid_configuration" }),
    }}
  />;
  const { container, rerender, unmount } = await mount(view(false));
  expect(container.querySelectorAll(".setup-first-run-recheck .status-note")).toHaveLength(0);
  await rerender(view(true));
  const notes = [...container.querySelectorAll(".setup-first-run-recheck .status-note")];
  expect(notes).toHaveLength(1);
  expect(notes[0]?.textContent).toContain(rejected);
  expect(notes[0]?.textContent).not.toContain("Credential unavailable");
  await unmount();
});

it("rechecks on demand and disables the control while refreshing", async () => {
  const onRecheck = vi.fn();
  const view = (refreshing: boolean) => <SubscriptionRecheck asked
    refreshFailure={new Error("Catalog refresh unavailable")} refreshing={refreshing} onRecheck={onRecheck}
    providerDetails={[]} probes={{}}
  />;
  const { container, unmount } = await mount(view(false));
  expect(container.querySelector(".failure-note")).not.toBeNull();
  const button = [...container.querySelectorAll("button")].find((candidate) => candidate.textContent === t("modelRegistry.subscriptionImport.recheckSubscriptions"));
  expect(button).toBeDefined();
  await act(async () => button?.click());
  expect(onRecheck).toHaveBeenCalledTimes(1);
  await unmount();
  const refreshing = await mount(view(true));
  expect([...refreshing.container.querySelectorAll("button")].at(-1)?.disabled).toBe(true);
  await refreshing.unmount();
});

function ProbeSurface({ apiRoot }: { apiRoot: string }) {
  const [asked, setAsked] = useState(false);
  const details = [provider("openai-codex", "unknown")];
  const { probes, recheck, refreshing, refreshFailure } = useSubscriptionProbes(
    createApiClient(apiRoot), details, async () => undefined,
  );
  return <>
    <SubscriptionChoices failure={null} importingProvider={null} onImport={vi.fn()} probes={probes} providerDetails={details} />
    <SubscriptionRecheck asked={asked} onRecheck={() => { setAsked(true); recheck(); }} probes={probes} providerDetails={details} refreshFailure={refreshFailure} refreshing={refreshing} />
  </>;
}

const discovered = (model: string): DashboardProviderModelsView => ({
  provider: "openai-codex", models: [{ model_name: model, display_name: model, supported_efforts: [] }],
  source: "dynamic", error: null, error_code: null,
});

it("checks an unknown subscription on entry and allows an explicit recheck", async () => {
  providerModelsMock.mockResolvedValue(discovered("model-a"));
  const { container, unmount } = await mount(<ProbeSurface apiRoot="https://one.example" />);
  expect(providerModelsMock).toHaveBeenCalledTimes(1);
  expect(container.querySelectorAll(".setup-first-run-choice")).toHaveLength(1);
  const recheck = [...container.querySelectorAll(".setup-first-run-recheck button")].at(-1);
  await act(async () => (recheck as HTMLButtonElement | undefined)?.click());
  expect(providerModelsMock).toHaveBeenCalledTimes(2);
  expect(providerModelsMock).toHaveBeenCalledWith({ provider: "openai-codex" }, undefined, expect.anything());
  expect(container.querySelectorAll(".setup-first-run-choice")).toHaveLength(1);
  await unmount();
});

it("discards a checked subscription result when its connection was replaced", async () => {
  let settle: ((value: DashboardProviderModelsView) => void) | undefined;
  providerModelsMock.mockReturnValueOnce(new Promise<DashboardProviderModelsView>((resolve) => { settle = resolve; }));
  providerModelsMock.mockResolvedValueOnce({ ...discovered("unused"), models: [], error: "Second Host has no usable model" });
  const { container, rerender, unmount } = await mount(<ProbeSurface apiRoot="https://one.example" />);
  expect(providerModelsMock).toHaveBeenCalledTimes(1);
  await rerender(<ProbeSurface apiRoot="https://two.example" />);
  await act(async () => settle?.(discovered("model-a")));
  expect(providerModelsMock).toHaveBeenCalledTimes(2);
  expect(container.querySelectorAll(".setup-first-run-choice")).toHaveLength(0);
  expect(container.textContent).not.toContain("Second Host has no usable model");
  await unmount();
});

it("allows retry after automatic discovery fails", async () => {
  providerModelsMock.mockRejectedValueOnce(new Error("Provider unavailable"));
  providerModelsMock.mockResolvedValueOnce(discovered("model-a"));
  const { container, unmount } = await mount(<ProbeSurface apiRoot="https://one.example" />);
  expect(container.querySelector(".failure-note")).toBeNull();
  await act(async () => ([...container.querySelectorAll(".setup-first-run-recheck button")].at(-1) as HTMLButtonElement).click());
  expect(providerModelsMock).toHaveBeenCalledTimes(2);
  expect(container.querySelector(".setup-first-run-choice .setup-first-run-button")).not.toBeNull();
  await unmount();
});

it.each(["invalid_configuration", "authentication_failed"] as const)("keeps %s distinguishable in the rendered subscription state", async (errorCode) => {
  providerModelsMock.mockResolvedValue({ ...discovered("unused"), models: [], error: "Credential unavailable", error_code: errorCode });
  const { container, unmount } = await mount(<ProbeSurface apiRoot="https://auth.example" />);
  expect(container.querySelector(".setup-first-run-choice")).toBeNull();
  await act(async () => container.querySelector<HTMLButtonElement>(".setup-first-run-recheck button")?.click());
  const notes = container.querySelectorAll(".setup-first-run-recheck .status-note");
  expect(notes).toHaveLength(errorCode === "invalid_configuration" ? 0 : 1);
  if (errorCode === "authentication_failed") {
    expect(notes[0]?.textContent).toContain(t("modelRegistry.subscriptionImport.unavailableReason.authentication_failed"));
  }
  await unmount();
});
