// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ProviderDescriptor } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { ModelConnectForm } from "./ModelConnectForm";
import { providerDisplayName } from "./subscriptionImport";

// The API protocols have no default address of their own, as the Host states them.
const apiProvider = (name: string): ProviderDescriptor => ({
  name,
  auth_mode: "api_key",
  supports_custom_base_url: true,
  default_api_base_url: null,
  auth_label: "API key",
  auth_copy: "This provider uses a direct endpoint plus API key.",
  requires_api_key: true,
  accepts_auth_file: false,
  account_usage_access_mode: "none",
});
const providers = ["openai", "responses", "anthropic"].map(apiProvider);

// The provider `Select` positions its popover through floating-ui, which needs
// ResizeObserver; jsdom has none.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

let unmount: (() => Promise<void>) | null = null;

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", TestResizeObserver);
});

afterEach(async () => {
  await unmount?.();
  unmount = null;
  setLocale(Locale.EN);
  vi.unstubAllGlobals();
});

async function flush() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

const subscriptionProvider = (name: string): ProviderDescriptor => ({
  ...apiProvider(name),
  auth_mode: "local_subscription",
  supports_custom_base_url: false,
  auth_label: name,
  requires_api_key: false,
  accepts_auth_file: true,
});

async function renderForm(offered: readonly ProviderDescriptor[] = providers): Promise<HTMLElement> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<ModelConnectForm connecting={false} failure={null} onConnect={() => undefined} providers={offered} />);
    await flush();
  });
  unmount = async () => {
    await act(async () => root.unmount());
    container.remove();
  };
  return container;
}

async function chooseProvider(container: HTMLElement, provider: string) {
  const field = container.querySelector<HTMLElement>(`[aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`);
  await act(async () => {
    field?.click();
    await flush();
  });
  const option = Array.from(document.querySelectorAll<HTMLElement>('[role="option"]')).find((item) => item.textContent === providerDisplayName(provider));
  expect(option).toBeDefined();
  await act(async () => {
    option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    await flush();
  });
}

const input = (container: HTMLElement, label: string) =>
  container.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`);

/** The address an API base example shows, read as a URL. */
function exampleUrl(container: HTMLElement): URL {
  const field = Array.from(container.querySelectorAll<HTMLInputElement>("form.model-connect-form input"))
    .find((item) => item.closest(".model-connect-field")?.textContent?.includes(t("modelRegistry.editor.apiBaseLabel")));
  const address = field?.placeholder.match(/https?:\/\/\S+/)?.[0];
  expect(address).toBeDefined();
  return new URL(address as string);
}

it("asks for the model by the provider's own name, the same for every provider", async () => {
  const container = await renderForm();
  const placeholders = new Set<string>();
  for (const provider of ["openai", "responses", "anthropic"]) {
    await chooseProvider(container, provider);
    placeholders.add(input(container, t("modelRegistry.connect.modelLabel"))?.placeholder ?? "");
  }

  // One placeholder for every provider: it describes the field, not a model of one provider.
  expect([...placeholders]).toEqual([t("modelRegistry.editor.modelNamePlaceholder")]);
});

it("shows an OpenAI-compatible API base with its version path and Anthropic's without one", async () => {
  const container = await renderForm();

  for (const provider of ["openai", "responses"]) {
    await chooseProvider(container, provider);
    expect(exampleUrl(container).pathname).toMatch(/\/v\d+$/);
    expect(container.querySelector(".model-connect-hint")?.textContent).toBe(t(`modelRegistry.connect.apiBaseHint.${provider as "openai" | "responses"}`));
  }
  await chooseProvider(container, "anthropic");
  expect(exampleUrl(container).pathname).toBe("/");
  expect(container.querySelector(".model-connect-hint")?.textContent).toBe(t("modelRegistry.connect.apiBaseHint.anthropic"));
});

async function type(field: HTMLInputElement | null, value: string) {
  if (field === null) throw new Error("Missing input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(field, value);
    field.dispatchEvent(new Event("input", { bubbles: true }));
    await flush();
  });
}

it("derives the model ID from the model name while the person has not written one", async () => {
  const container = await renderForm();
  const modelId = () => input(container, t("modelRegistry.editor.modelIdLabel"))?.value;

  // Nothing is invented before a model is named.
  expect(modelId()).toBe("");
  await type(input(container, t("modelRegistry.connect.modelLabel")), "anthropic/claude-sonnet-4.5");
  expect(modelId()).toBe("claude-sonnet-4-5");
  await type(input(container, t("modelRegistry.connect.modelLabel")), "openai/GPT-5.5 Turbo");
  expect(modelId()).toBe("gpt-5-5-turbo");
});

it("keeps a model ID the person typed when the model name changes afterwards", async () => {
  const container = await renderForm();
  const modelName = () => input(container, t("modelRegistry.connect.modelLabel"));
  const modelId = () => input(container, t("modelRegistry.editor.modelIdLabel"));

  await type(modelName(), "anthropic/claude-sonnet-4.5");
  await type(modelId(), "work-model");
  await type(modelName(), "anthropic/claude-opus-4.1");
  expect(modelId()?.value).toBe("work-model");
  await type(modelId(), "");
  await type(modelName(), "anthropic/claude-haiku-4.5");
  expect(modelId()?.value).toBe("");
});

it("tells the model sent to the provider apart from Perdura's model ID, in each language", async () => {
  const explanations = new Map<Locale, readonly string[]>();
  for (const locale of [Locale.EN, Locale.ZH_CN]) {
    setLocale(locale);
    const container = await renderForm();
    const helps = Array.from(container.querySelectorAll<HTMLElement>(".model-connect-field [data-tooltip]")).map((mark) => mark.dataset.tooltip ?? "");
    expect(helps).toEqual([t("modelRegistry.connect.modelHelp"), t("modelRegistry.editor.modelIdHelp")]);
    expect(new Set(helps).size).toBe(2);
    explanations.set(locale, helps);
    await unmount?.();
    unmount = null;
  }

  // Each language states its own explanations rather than falling back to another.
  const english = explanations.get(Locale.EN) ?? [];
  const chinese = explanations.get(Locale.ZH_CN) ?? [];
  expect(chinese.every((text, index) => text !== english[index])).toBe(true);
});

it("lists subscriptions under their own heading, after the API styles", async () => {
  const container = await renderForm([apiProvider("anthropic"), subscriptionProvider("claude-code"), apiProvider("openai"), subscriptionProvider("openai-codex"), apiProvider("responses")]);
  const field = container.querySelector<HTMLElement>(`[aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`);
  await act(async () => {
    field?.click();
    await flush();
  });

  const groups = Array.from(document.querySelectorAll<HTMLElement>('[role="group"]')).map((group) => ({
    heading: group.getAttribute("aria-label"),
    options: Array.from(group.querySelectorAll('[role="option"]')).map((option) => option.textContent),
  }));
  expect(groups).toEqual([
    { heading: t("modelRegistry.editor.providerGroupApiKey"), options: ["anthropic", "openai", "responses"].map(providerDisplayName) },
    { heading: t("modelRegistry.editor.providerGroupSubscription"), options: ["claude-code", "openai-codex"].map(providerDisplayName) },
  ]);
});
