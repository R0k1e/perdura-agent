// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardSetupConfigView, SetupCompletionView } from "@/generated/ui/schemas";
import type { DashboardProviderModelsView, ProviderOptionsCatalogView } from "@/generated/ui/schemas";
import { getLocale, Locale, LOCALE_STORAGE_KEY, setLocale } from "@/infra/i18n/locale";
import { LocaleProvider } from "@/infra/i18n/LocaleProvider";
import { t } from "@/infra/i18n/t";
import { providerDisplayName } from "@/domains/modelRegistry/subscriptionImport";
import { SetupDemoPage } from "./SetupDemoPage";

const setSetupOverlayOpenMock = vi.fn();
const openCenterMock = vi.fn();
const invalidateQueriesMock = vi.fn(async () => undefined);
const refetchProviderCatalogMock = vi.fn(async () => ({ data: { protocol_details: providerDetails }, error: null }));
let setupPhase: "complete" | "incomplete" | "not_started" = "complete";
let providerCatalogPending = false;
const providerDetails: ProviderOptionsCatalogView["protocol_details"] = [
  {
    name: "openai-codex",
    auth_mode: "local_subscription",
    default_api_base_url: "https://chatgpt.com/backend-api/codex",
    auth_label: "Codex subscription",
    auth_copy: "This provider is configured through a local subscription login.",
    requires_api_key: false,
    accepts_auth_file: true,
    account_usage_access_mode: "local_subscription",
    auth_file_path: "/tmp/codex-test-auth.json",
    login_status: "logged_in",
  },
  {
    name: "openai",
    auth_mode: "api_key",
    supports_custom_base_url: true,
    default_api_base_url: "https://api.openai.com/v1",
    auth_label: "API key",
    auth_copy: "This provider uses a direct endpoint plus API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "none",
  },
  {
    name: "openrouter",
    auth_mode: "api_key",
    supports_custom_base_url: true,
    default_api_base_url: "https://openrouter.ai/api/v1",
    auth_label: "API key",
    auth_copy: "This provider uses a direct endpoint plus API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "api_key",
  },
  {
    name: "anthropic",
    auth_mode: "api_key",
    default_api_base_url: "https://api.anthropic.com",
    auth_label: "API key",
    auth_copy: "This provider uses a direct endpoint plus API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "none",
  },
  {
    name: "google",
    auth_mode: "api_key",
    default_api_base_url: "https://generativelanguage.googleapis.com/v1beta",
    auth_label: "API key",
    auth_copy: "This provider uses a direct endpoint plus API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "none",
  },
  {
    name: "claude-code",
    auth_mode: "local_subscription",
    default_api_base_url: null,
    auth_label: "Claude Code subscription",
    auth_copy: "This provider is configured through a local subscription login.",
    requires_api_key: false,
    accepts_auth_file: true,
    account_usage_access_mode: "none",
    login_status: "logged_in",
  },
];
const readProviderModelsMock = vi.fn(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
  provider,
  models: [
    provider === "openai-codex"
      ? { model_name: "gpt-5.5", display_name: "GPT-5.5", supported_efforts: [] }
      : { model_name: "claude-sonnet-4-6", display_name: "Claude Sonnet 4.6", supported_efforts: [] },
  ],
  source: "dynamic" as const,
  error: null,
}));
let setupConfigPending = false;
const setupConfigData: DashboardSetupConfigView = {
  models: {
    default_model_id: "gpt-5.5",
    models: [
      {
        model_id: "gpt-5.5",
        model_name: "gpt-4.5",
        protocol: "openai-codex",
        api_base: "",
        api_key_ref: "CODEX_SUBSCRIPTION",
        stream: true,
        context_window: 128000,
        input_price_per_1m: 0,
        output_price_per_1m: 0,
        args: {},
        reasoning_effort: null,
      },
    ],
  },
};
const readSetupConfigMock = vi.fn(async (_api: unknown) => ({
  ...setupConfigData,
}));
const testSetupProviderMock = vi.fn(async (_api: unknown, payload: unknown) => ({
  ok: true,
  provider: "openrouter",
  model: typeof payload === "object" && payload !== null && "model" in payload ? String(payload.model) : "unknown",
  message: "Inference smoke test succeeded.",
  output: "hello",
}));
const completeSetupMock = vi.fn(async (_api: unknown): Promise<SetupCompletionView> => ({
  completed: true,
  phase: "complete" as const,
  message: "Setup complete.",
}));
type CompletionBody = Readonly<{ models?: WrittenConfig["models"] | null }>;
const completionRequestMock = vi.fn((_body: CompletionBody | null) => undefined);
const writeSetupConfigMock = vi.fn(
  async (
    _api: unknown,
    payload: {
      models: {
        default_model_id: string;
        models: Array<{
          model_id: string;
          model_name?: string;
          protocol: string;
          api_base?: string;
          api_key?: string | null;
          args?: Record<string, unknown>;
        }>;
      };
    },
  ) => ({
    models: {
      default_model_id: payload.models.default_model_id,
      models: payload.models.models.map((model) => ({
        model_id: model.model_id,
        model_name: model.model_name,
        protocol: model.protocol,
        api_base: model.api_base ?? "",
        api_key_ref: `PERDURA_MODEL_${model.model_id.replace(/[^A-Za-z0-9]+/g, "_").toUpperCase()}_API_KEY`,
        stream: true,
        context_window: 128000,
        input_price_per_1m: 0,
        output_price_per_1m: 0,
        args: model.args ?? {},
      })),
    },
  }),
);

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      rootUrl: () => "http://localhost",
      url: (path: string) => path,
      fetch: vi.fn(),
    },
    runtime: {
      mode: "desktop",
    },
  }),
}));

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({
    setSetupOverlayOpen: setSetupOverlayOpenMock,
  }),
}));

vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({ openCenter: openCenterMock }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    activeConnection: { id: "test-connection" },
  }),
}));

vi.mock("@/generated/ui/client", () => ({
  settingsOptionsCatalogEndpointUiApiV1SettingsOptionsGet: vi.fn(async () => ({
    protocol_details: providerDetails,
  })),
  readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet: (
    params: { provider: string },
  ) => readProviderModelsMock({}, params.provider),
  setupConfigUiApiV1SetupConfigGet: () => readSetupConfigMock({}),
  // The Host's completion. With models, as one connect sends them, it tests
  // their default once, saves them only if that passes, then completes; the
  // page asks nothing else of the Host to connect.
  setupCompleteUiApiV1SetupCompletePost: async (body: CompletionBody | null) => {
    completionRequestMock(body);
    const models = body?.models;
    if (models !== undefined && models !== null) {
      const tested = await testSetupProviderMock({}, { model_entry: models.models.find((model) => model.model_id === models.default_model_id) });
      if (!tested.ok) return { completed: false, phase: "not_started", message: tested.message, model_test: tested };
      await writeSetupConfigMock({}, { models });
    }
    return completeSetupMock({});
  },
}));

vi.mock("@tanstack/react-query", () => ({
  useQuery: ({ queryKey }: { queryKey: string[] }) => {
    if (queryKey[0] === "observability") return { data: { profile: "quick", status: "ok", items: [] }, isLoading: false };
    if (queryKey[0] === "settings") return { data: { read_only: false } };
    if (queryKey[0] === "setup") {
      if (queryKey[1] === "status") {
        return {
          data: {
            phase: setupPhase,
          },
        };
      }
      return {
        data: setupConfigPending ? undefined : setupConfigData,
      };
    }
    return {
      data: providerCatalogPending
        ? undefined
        : {
            protocol_details: providerDetails,
          },
      isPending: providerCatalogPending,
      refetch: refetchProviderCatalogMock,
    };
  },
  useMutation: ({
    mutationFn,
    onSuccess,
    onError,
  }: {
    mutationFn: (...args: never[]) => Promise<unknown>;
    onSuccess?: (...args: never[]) => void | Promise<void>;
    onError?: (error: Error) => void;
  }) => ({
    data: undefined,
    error: null,
    isPending: false,
    mutate: (...args: never[]) => {
      void mutationFn(...args)
        .then(async (value) => {
          await onSuccess?.(value as never);
        })
        .catch((error: Error) => {
          onError?.(error);
        });
    },
    mutateAsync: async (...args: never[]) => {
      try {
        const value = await mutationFn(...args);
        await onSuccess?.(value as never);
        return value;
      } catch (error) {
        onError?.(error as Error);
        throw error;
      }
    },
  }),
  useQueryClient: () => ({
    invalidateQueries: invalidateQueriesMock,
  }),
}));

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function setNativeInputValue(input: HTMLInputElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  );
  descriptor?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

async function flushAsyncWork() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

// The provider `Select` positions its popover through floating-ui, which needs
// ResizeObserver; jsdom has none.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

type WrittenConfig = {
  models: { default_model_id: string; models: Array<{ model_id: string; model_name?: string; protocol: string; api_key?: string | null; api_base?: string }> };
};

const codexLabel = () => t("modelRegistry.subscriptionImport.continueWith", { label: t("modelRegistry.subscriptionImport.codexLabel") });
const claudeLabel = () => t("modelRegistry.subscriptionImport.continueWith", { label: t("modelRegistry.subscriptionImport.claudeCodeLabel") });

function savedDefaultWithAuthFile(): NonNullable<DashboardSetupConfigView["models"]> {
  return {
    default_model_id: "primary",
    models: [
      {
        model_id: "primary",
        model_name: "gpt-6.1-sol",
        protocol: "openai-codex",
        api_base: "",
        api_key_ref: "",
        stream: true,
        context_window: 128000,
        input_price_per_1m: 0,
        output_price_per_1m: 0,
        args: { auth_file: "/saved/auth.json" },
        reasoning_effort: null,
      },
    ],
  };
}

describe("SetupDemoPage", () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  let mounted: Array<() => Promise<void>> = [];

  async function renderSetupPage(): Promise<HTMLElement> {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<LocaleProvider><SetupDemoPage /></LocaleProvider>);
      await flushAsyncWork();
    });
    mounted.push(async () => {
      await act(async () => root.unmount());
      container.remove();
    });
    return container;
  }

  const choiceButtons = (container: HTMLElement) =>
    Array.from(container.querySelectorAll<HTMLButtonElement>(".setup-first-run-choice .setup-first-run-button"));
  const choiceButton = (container: HTMLElement, label: string) =>
    choiceButtons(container).find((button) => button.textContent === label);
  const quietButton = (container: HTMLElement, key: "setup.firstRun.useApiKey" | "setup.firstRun.back") =>
    Array.from(container.querySelectorAll<HTMLButtonElement>(".setup-first-run-quiet")).find((button) => button.textContent === t(key));
  const alertsIn = (node: ParentNode | null | undefined) => Array.from(node?.querySelectorAll('[role="alert"]') ?? []).map((alert) => alert.textContent);
  async function click(button: HTMLElement | null | undefined) {
    expect(button).toBeTruthy();
    await act(async () => {
      button?.click();
      await flushAsyncWork();
    });
  }
  const pickPane = (container: HTMLElement) => container.querySelector<HTMLElement>(".setup-first-run-pick");
  const startButton = (container: HTMLElement) => pickPane(container)?.querySelector<HTMLButtonElement>(".setup-first-run-button") ?? null;
  // A subscription opens its model picker on the first model it lists; Start connects it.
  async function connectWith(container: HTMLElement, label: string) {
    await click(choiceButton(container, label));
    expect(startButton(container)?.disabled).toBe(false);
    await click(startButton(container));
  }
  function writtenConfig(call = 0): WrittenConfig {
    return writeSetupConfigMock.mock.calls[call]?.[1] as WrittenConfig;
  }
  function expectLanded() {
    expect(setSetupOverlayOpenMock).toHaveBeenCalledWith(false);
    expect(openCenterMock).toHaveBeenCalledWith("home");
  }
  function expectStayed() {
    expect(setSetupOverlayOpenMock).not.toHaveBeenCalled();
    expect(openCenterMock).not.toHaveBeenCalled();
  }
  async function openKeyForm(container: HTMLElement) {
    await click(quietButton(container, "setup.firstRun.useApiKey"));
    expect(container.querySelector("form.model-connect-form")).not.toBeNull();
  }
  const providerField = (container: HTMLElement) =>
    container.querySelector<HTMLElement>(`form.model-connect-form [aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`);
  async function chooseProvider(container: HTMLElement, name: string) {
    await click(providerField(container));
    const option = Array.from(document.querySelectorAll<HTMLElement>('[role="option"]')).find((item) => item.textContent === name);
    expect(option).toBeDefined();
    await act(async () => {
      option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      await flushAsyncWork();
    });
  }
  async function submitKeyForm(container: HTMLElement, model: string, key: string, apiBase?: string) {
    await chooseProvider(container, "OpenAI Chat Completions");
    const inputs = Array.from(container.querySelectorAll<HTMLInputElement>("form.model-connect-form input"));
    await act(async () => {
      setNativeInputValue(inputs[0] as HTMLInputElement, model);
      setNativeInputValue(inputs[1] as HTMLInputElement, key);
      if (apiBase !== undefined) setNativeInputValue(inputs[2] as HTMLInputElement, apiBase);
    });
    await click(container.querySelector<HTMLButtonElement>('form.model-connect-form button[type="submit"]'));
  }

  beforeEach(() => {
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    window.sessionStorage.clear();
    setLocale(Locale.EN);
    setSetupOverlayOpenMock.mockReset();
    openCenterMock.mockReset();
    invalidateQueriesMock.mockClear();
    refetchProviderCatalogMock.mockReset();
    refetchProviderCatalogMock.mockImplementation(async () => ({ data: { protocol_details: providerDetails }, error: null }));
    readSetupConfigMock.mockClear();
    testSetupProviderMock.mockClear();
    writeSetupConfigMock.mockClear();
    completionRequestMock.mockClear();
    completeSetupMock.mockReset();
    completeSetupMock.mockImplementation(async (_api: unknown): Promise<SetupCompletionView> => ({
      completed: true,
      phase: "complete",
      message: "Setup complete.",
    }));
    readProviderModelsMock.mockClear();
    testSetupProviderMock.mockImplementation(async (_api: unknown, payload: unknown) => ({
      ok: true,
      provider: "openrouter",
      model: typeof payload === "object" && payload !== null && "model" in payload ? String(payload.model) : "unknown",
      message: "Inference smoke test succeeded.",
      output: "hello",
    }));
    providerDetails.forEach((detail) => {
      if (detail.name === "openai-codex" || detail.name === "claude-code") {
        detail.login_status = "logged_in";
      }
    });
    providerCatalogPending = false;
    setupConfigPending = false;
    // A locked setup runs one completion attempt over a saved default on entry;
    // connect tests start from a completed phase so they count only their own.
    setupPhase = "complete";
    readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
      provider,
      models: [
        provider === "openai-codex"
          ? { model_name: "gpt-5.5", display_name: "GPT-5.5", supported_efforts: [] }
          : { model_name: "claude-sonnet-4-6", display_name: "Claude Sonnet 4.6", supported_efforts: [] },
      ],
      source: "dynamic" as const,
      error: null,
    }));
    setupConfigData.models = {
      default_model_id: "gpt-5.5",
      models: [
        {
          model_id: "gpt-5.5",
          model_name: "gpt-4.5",
          protocol: "openai-codex",
          api_base: "",
          api_key_ref: "CODEX_SUBSCRIPTION",
          stream: true,
          context_window: 128000,
          input_price_per_1m: 0,
          output_price_per_1m: 0,
          args: {},
          reasoning_effort: null,
        },
      ],
    };
  });

  afterEach(async () => {
    for (const unmount of mounted) await unmount();
    mounted = [];
  });

  it("is one surface: the wordmark, a large button per detected subscription with none primary, then a quiet API key link", async () => {
    const container = await renderSetupPage();

    expect(container.querySelectorAll(".setup-wordmark")).toHaveLength(1);
    expect(container.querySelector(".setup-wordmark img")).not.toBeNull();
    const buttons = choiceButtons(container);
    expect(buttons.map((button) => button.textContent)).toEqual([codexLabel(), claudeLabel()]);
    expect(buttons.filter((button) => button.classList.contains("btn--primary"))).toEqual([]);
    expect(new Set(buttons.map((button) => button.className)).size).toBe(1);
    const quiet = quietButton(container, "setup.firstRun.useApiKey");
    expect(quiet).toBeDefined();
    // The quiet link follows the choices, and no model field, picker or list is on the surface.
    expect(quiet?.compareDocumentPosition(buttons[1] as Node) ?? 0).toBe(Node.DOCUMENT_POSITION_PRECEDING);
    expect(container.querySelectorAll("input, select, textarea, [aria-haspopup], details, [aria-expanded]")).toHaveLength(0);
    expect(container.querySelector("form")).toBeNull();
  });

  it("offers the language above the wordmark, re-renders Setup in the chosen one and keeps it after Setup completes", async () => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    try {
      const container = await renderSetupPage();
      const switchGroup = container.querySelector<HTMLElement>('[role="group"]');
      const options = Array.from(switchGroup?.querySelectorAll<HTMLButtonElement>("button") ?? []);
      const pressed = () => options.filter((option) => option.getAttribute("aria-pressed") === "true").map((option) => option.lang);
      const lead = () => container.querySelector(".setup-first-run-lead")?.textContent;
      expect(options.map((option) => option.lang)).toEqual([Locale.EN, Locale.ZH_CN]);
      expect(pressed()).toEqual([Locale.EN]);
      expect(switchGroup?.compareDocumentPosition(container.querySelector(".setup-wordmark") as Node)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      const englishLead = lead();
      const englishCodex = codexLabel();

      await click(options.find((option) => option.lang === Locale.ZH_CN));

      expect(pressed()).toEqual([Locale.ZH_CN]);
      expect(document.documentElement.lang).toBe(Locale.ZH_CN);
      expect(lead()).toBe(t("app.headline"));
      expect(lead()).not.toBe(englishLead);
      expect(choiceButton(container, codexLabel())).toBeDefined();
      expect(codexLabel()).not.toBe(englishCodex);

      await connectWith(container, codexLabel());

      expectLanded();
      expect(getLocale()).toBe(Locale.ZH_CN);
      expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe(Locale.ZH_CN);
    } finally {
      setLocale(Locale.EN);
      window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    }
  });

  it("connects a clicked subscription: tests it, saves it as the default, completes and opens Home with no further form", async () => {
    const container = await renderSetupPage();

    await connectWith(container, codexLabel());

    // One request to the Host, which tests the model once.
    expect(completionRequestMock).toHaveBeenCalledTimes(1);
    expect(testSetupProviderMock).toHaveBeenCalledTimes(1);
    const sentTest = testSetupProviderMock.mock.calls[0]?.[1] as { model_entry: { protocol: string; model_name?: string } };
    expect(sentTest.model_entry).toEqual(expect.objectContaining({ protocol: "openai-codex", model_name: "gpt-5.5" }));
    expect(writeSetupConfigMock).toHaveBeenCalledTimes(1);
    expect(testSetupProviderMock.mock.invocationCallOrder[0]).toBeLessThan(writeSetupConfigMock.mock.invocationCallOrder[0] as number);
    expect(writeSetupConfigMock.mock.invocationCallOrder[0]).toBeLessThan(completeSetupMock.mock.invocationCallOrder[0] as number);
    const saved = writtenConfig();
    const imported = saved.models.models.find((model) => model.protocol === "openai-codex" && model.model_name === "gpt-5.5");
    expect(imported).toBeDefined();
    expect(saved.models.default_model_id).toBe(imported?.model_id);
    expect(completeSetupMock).toHaveBeenCalledTimes(1);
    expectLanded();
    expect(container.querySelector("form")).toBeNull();
    expect(alertsIn(container)).toEqual([]);
  });

  it("opens a subscription's picker on the first model it lists, so Start connects that model at once", async () => {
    readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
      provider,
      models: [
        { model_name: "claude-opus-5-5", display_name: "Claude Opus 5.5", supported_efforts: [] },
        { model_name: "claude-haiku-5-5", display_name: "Claude Haiku 5.5", supported_efforts: [] },
      ],
      source: "dynamic" as const,
      error: null,
    }));
    const container = await renderSetupPage();

    await click(choiceButton(container, claudeLabel()));

    expect(pickPane(container)?.querySelector<HTMLInputElement>("input[role=combobox]")?.value).toBe("claude-opus-5-5");
    expect(startButton(container)?.disabled).toBe(false);
    await click(startButton(container));
    const sentTest = testSetupProviderMock.mock.calls[0]?.[1] as { model_entry: { protocol: string; model_name?: string } };
    expect(sentTest.model_entry).toEqual(expect.objectContaining({ protocol: "claude-code", model_name: "claude-opus-5-5" }));
    expectLanded();
  });

  it("preserves the saved models when it makes the clicked one the default", async () => {
    setLocale(Locale.ZH_CN);
    const container = await renderSetupPage();

    await connectWith(container, claudeLabel());

    const saved = writtenConfig();
    expect(saved.models.models.map((model) => model.model_id)).toEqual(
      expect.arrayContaining((setupConfigData.models?.models ?? []).map((model) => model.model_id)),
    );
    expect(saved.models.models).toHaveLength((setupConfigData.models?.models?.length ?? 0) + 1);
    const imported = saved.models.models.find((model) => model.protocol === "claude-code");
    expect(saved.models.default_model_id).toBe(imported?.model_id);
    expect(saved.models.default_model_id).not.toBe(setupConfigData.models?.default_model_id);
  });

  it("appends a suffix when the detected model id already exists", async () => {
    setupConfigData.models = {
      ...(setupConfigData.models as NonNullable<DashboardSetupConfigView["models"]>),
      models: (setupConfigData.models?.models ?? []).map((model) => ({ ...model, model_name: "gpt-4.5" })),
    };
    const container = await renderSetupPage();

    await connectWith(container, codexLabel());

    const saved = writtenConfig();
    const ids = saved.models.models.map((model) => model.model_id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(saved.models.default_model_id).not.toBe("gpt-5.5");
    expect(saved.models.models.find((model) => model.model_id === saved.models.default_model_id)?.model_name).toBe("gpt-5.5");
  });

  it("stays on the screen and names a failed test inside the clicked button's choice, writing nothing", async () => {
    testSetupProviderMock.mockResolvedValueOnce({ ok: false, provider: "openai-codex", model: "m", message: "provider text", output: "", error_code: "authentication_failed" } as never);
    const container = await renderSetupPage();

    await connectWith(container, claudeLabel());

    expect(alertsIn(pickPane(container))).toEqual([t("modelRegistry.providerTest.failure.authentication_failed")]);
    expect(writeSetupConfigMock).not.toHaveBeenCalled();
    expect(completeSetupMock).not.toHaveBeenCalled();
    expectStayed();
    expect(startButton(container)?.disabled).toBe(false);
  });

  it("reports a rejected save inside the clicked choice and does not complete", async () => {
    writeSetupConfigMock.mockRejectedValueOnce(new Error("save failed"));
    const container = await renderSetupPage();

    await connectWith(container, claudeLabel());

    expect(alertsIn(pickPane(container))).toHaveLength(1);
    expect(completeSetupMock).not.toHaveBeenCalled();
    expectStayed();
  });

  it("keeps the screen when the server refuses completion, then retries over the saved entry instead of adding another", async () => {
    completeSetupMock.mockResolvedValueOnce({ completed: false, phase: "not_started", message: "Saved default model did not respond." });
    const container = await renderSetupPage();

    await connectWith(container, claudeLabel());

    expect(alertsIn(pickPane(container))).toEqual([t("modelRegistry.providerTest.failed")]);
    expectStayed();
    const first = writtenConfig(0);

    // The write landed: the next read of the saved configuration holds the entry.
    setupConfigData.models = {
      default_model_id: first.models.default_model_id,
      models: first.models.models.map((model) => ({
        model_id: model.model_id, model_name: model.model_name, protocol: model.protocol, api_base: "", api_key_ref: "",
        stream: true, context_window: 128000, input_price_per_1m: 0, output_price_per_1m: 0, args: {}, reasoning_effort: null,
      })),
    };
    await click(startButton(container));

    expect(writeSetupConfigMock).toHaveBeenCalledTimes(2);
    expect(writtenConfig(1).models.models.map((model) => model.model_id)).toEqual(first.models.models.map((model) => model.model_id));
    expect(writtenConfig(1).models.default_model_id).toBe(first.models.default_model_id);
    expectLanded();
    expect(alertsIn(container)).toEqual([]);
  });

  it("opens the API key screen with a back that returns to the subscriptions", async () => {
    const container = await renderSetupPage();

    await openKeyForm(container);
    expect(choiceButtons(container)).toHaveLength(0);
    expect(quietButton(container, "setup.firstRun.back")).toBeDefined();
    expect(quietButton(container, "setup.firstRun.useApiKey")).toBeUndefined();

    await click(quietButton(container, "setup.firstRun.back"));
    expect(container.querySelector("form")).toBeNull();
    expect(choiceButtons(container)).toHaveLength(2);
  });

  it("asks for provider, model, key and an optional API base on the key screen, and validates before testing", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);

    // The address is asked for only once a provider that takes one is chosen.
    expect(container.querySelectorAll("form.model-connect-form input")).toHaveLength(3);
    expect(container.querySelector('form.model-connect-form input[type="password"]')).not.toBeNull();
    expect(container.querySelectorAll("details, [role='switch']")).toHaveLength(0);
    // No provider is chosen for the person; the field opens on its placeholder.
    expect(providerField(container)?.textContent).toContain(t("modelRegistry.editor.selectProviderPlaceholder"));

    await click(container.querySelector<HTMLButtonElement>('form.model-connect-form button[type="submit"]'));
    expect(alertsIn(container)).toEqual([t("modelRegistry.connect.incomplete")]);
    expect(testSetupProviderMock).not.toHaveBeenCalled();
    expect(writeSetupConfigMock).not.toHaveBeenCalled();
  });

  it("offers the API base only for a protocol that accepts a custom base URL", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);
    const inputCount = () => container.querySelectorAll("form.model-connect-form input").length;

    await chooseProvider(container, providerDisplayName("anthropic"));
    expect(inputCount()).toBe(3);
    await chooseProvider(container, "OpenAI Chat Completions");
    expect(inputCount()).toBe(4);
    await chooseProvider(container, providerDisplayName("anthropic"));
    expect(inputCount()).toBe(3);
  });

  it("resumes a chosen subscription's model step after a reload, and the picker after backing out", async () => {
    const first = await renderSetupPage();
    await click(choiceButton(first, claudeLabel()));
    expect(pickPane(first)).not.toBeNull();
    await mounted.pop()?.();

    const reloaded = await renderSetupPage();
    expect(pickPane(reloaded)?.textContent).toContain(t("modelRegistry.subscriptionImport.claudeCodeLabel"));
    await click(Array.from(reloaded.querySelectorAll<HTMLButtonElement>(".setup-first-run-quiet")).find((button) => button.textContent === t("modelRegistry.subscriptionImport.chooseAnother")));
    await mounted.pop()?.();

    const picker = await renderSetupPage();
    expect(pickPane(picker)).toBeNull();
    expect(choiceButtons(picker)).toHaveLength(2);
  });

  it("resumes the API key screen after a reload", async () => {
    const first = await renderSetupPage();
    await openKeyForm(first);
    await mounted.pop()?.();

    const reloaded = await renderSetupPage();
    expect(reloaded.querySelector("form.model-connect-form")).not.toBeNull();
  });

  it("refuses a filled model and key until a provider is chosen", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);

    const inputs = Array.from(container.querySelectorAll<HTMLInputElement>("form.model-connect-form input"));
    await act(async () => {
      setNativeInputValue(inputs[0] as HTMLInputElement, "gpt-5.6");
      setNativeInputValue(inputs[1] as HTMLInputElement, "sk-test-key");
    });
    await click(container.querySelector<HTMLButtonElement>('form.model-connect-form button[type="submit"]'));
    expect(alertsIn(container)).toEqual([t("modelRegistry.connect.incomplete")]);
    expect(testSetupProviderMock).not.toHaveBeenCalled();
  });

  it("tests the key, then saves it as the default and completes", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "gpt-5.6", "sk-test-key");

    // One request to the Host, which tests the key once.
    expect(completionRequestMock).toHaveBeenCalledTimes(1);
    expect(testSetupProviderMock).toHaveBeenCalledTimes(1);
    expect(testSetupProviderMock.mock.invocationCallOrder[0]).toBeLessThan(writeSetupConfigMock.mock.invocationCallOrder[0] as number);
    const saved = writtenConfig();
    const added = saved.models.models.find((model) => model.model_name === "gpt-5.6");
    expect(added).toEqual(expect.objectContaining({ protocol: "openai", api_key: "sk-test-key" })); // pragma: allowlist secret
    // The model ID was prefilled from the model name and is what the entry is saved under.
    expect(added?.model_id).toBe("gpt-5-6");
    expect(saved.models.default_model_id).toBe(added?.model_id);
    expect(saved.models.models.some((model) => model.model_id === setupConfigData.models?.default_model_id)).toBe(true);
    expectLanded();
  });

  it("saves the entry under a model ID the person typed instead of the generated one", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);
    await chooseProvider(container, "OpenAI Chat Completions");
    const field = (label: string) => container.querySelector<HTMLInputElement>(`form.model-connect-form input[aria-label="${label}"]`);
    await act(async () => {
      const inputs = Array.from(container.querySelectorAll<HTMLInputElement>("form.model-connect-form input"));
      setNativeInputValue(inputs[0] as HTMLInputElement, "gpt-5.6");
      setNativeInputValue(inputs[1] as HTMLInputElement, "sk-test-key");
    });
    expect(field(t("modelRegistry.editor.modelIdLabel"))?.value).toBe("gpt-5-6");
    await act(async () => setNativeInputValue(field(t("modelRegistry.editor.modelIdLabel")) as HTMLInputElement, "work-model"));
    await click(container.querySelector<HTMLButtonElement>('form.model-connect-form button[type="submit"]'));

    expect(writtenConfig().models.models.find((model) => model.model_name === "gpt-5.6")?.model_id).toBe("work-model");
  });

  it("tests and saves an entered API base, and falls back to the provider default when it is empty", async () => {
    const container = await renderSetupPage();
    await openKeyForm(container);
    await submitKeyForm(container, "some/model", "sk-test-key", "https://compatible.example/v1");

    const request = testSetupProviderMock.mock.calls[0]?.[1] as { model_entry: { api_base?: string } };
    expect(request.model_entry.api_base).toBe("https://compatible.example/v1");
    const added = writtenConfig().models.models.find((model) => model.model_name === "some/model");
    expect(added?.api_base).toBe("https://compatible.example/v1");
    expectLanded();

    testSetupProviderMock.mockClear();
    writeSetupConfigMock.mockClear();
    const second = await renderSetupPage();
    await openKeyForm(second);
    await submitKeyForm(second, "plain-model", "sk-test-key");
    const defaultRequest = testSetupProviderMock.mock.calls[0]?.[1] as { model_entry: { api_base?: string } };
    expect(defaultRequest.model_entry.api_base).toBe("https://api.openai.com/v1");
    expect(writtenConfig().models.models.find((model) => model.model_name === "plain-model")?.api_base).toBe("https://api.openai.com/v1");
  });

  it("saves nothing and stays on the form when the key test fails", async () => {
    testSetupProviderMock.mockResolvedValueOnce({ ok: false, provider: "openai", model: "m", message: "no", output: "", error_code: "authentication_failed" } as never);
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "gpt-5.6", "sk-bad-key");

    expect(alertsIn(container.querySelector("form.model-connect-form"))).toEqual([t("modelRegistry.providerTest.failure.authentication_failed")]);
    expect(writeSetupConfigMock).not.toHaveBeenCalled();
    expect(completeSetupMock).not.toHaveBeenCalled();
    expectStayed();
  });

  it("offers what the provider answered, collapsed, under a rejected key", async () => {
    testSetupProviderMock.mockResolvedValueOnce({
      ok: false, provider: "openai", model: "m", message: "x", output: "", error_code: "invalid_configuration",
      model_failure: { code: "invalid_configuration", category: "configuration", status: 404, upstream: "(HTTP 404) no such model", request_url: "https://provider.example/v1/responses" },
    } as never);
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "gpt-5.6", "sk-bad-key");

    const details = container.querySelector("form.model-connect-form .failure-note__details");
    expect(details).not.toBeNull();
    expect(details?.textContent).toContain("404");
    expect(details?.textContent).toContain("no such model");
    expect(details?.textContent).toContain("https://provider.example/v1/responses");
    expect(details?.textContent).not.toContain("sk-bad-key");
  });

  it.each([[Locale.EN], [Locale.ZH_CN]])("states an unreachable endpoint with its next step and no HTTP status (%s)", async (locale) => {
    setLocale(locale);
    testSetupProviderMock.mockResolvedValueOnce({
      ok: false, provider: "openai", model: "m", message: "no", output: "", error_code: "transport_failed",
      model_failure: { code: "transport_failed", category: "transport", cause_type: "ConnectionRefusedError", request_url: "http://127.0.0.1:9/v1/chat/completions" },
    } as never);
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "stub/Stub-Model.v1", "sk-local-key");

    const form = container.querySelector("form.model-connect-form");
    expect(alertsIn(form)).toEqual([t("modelRegistry.providerTest.failure.transport_failed")]);
    expect(form?.querySelector(".model-connect-next-step")?.textContent).toBe(t("modelRegistry.providerTest.action.transport_failed"));
    expect(form?.querySelector(".failure-note__details")?.textContent).toContain("ConnectionRefusedError");
    expect(writeSetupConfigMock).not.toHaveBeenCalled();
    expectStayed();
  });

  // Three Latin-letter words in a row: an English sentence, not a product name
  // or a code. The Chinese page shows none in what it says about a refused test.
  const englishSentence = /[A-Za-z]+(?:[\s,'’]+[A-Za-z]+){2,}/;
  const refusalText = (form: Element | null) =>
    [...alertsIn(form), form?.querySelector(".model-connect-next-step")?.textContent ?? ""].join(" ");

  it.each([
    ["a rejected key", {
      ok: false, protocol: "openai", model: "stub-org/Stub-Model.v1", output: null,
      message: "Inference smoke test failed: code=authentication_failed reason=Incorrect API key provided location=OpenAIChatProvider.complete",
      error_code: "authentication_failed", credential_mode: "api_key",
      model_failure: { code: "authentication_failed", category: "authentication", status: 401, upstream: "(HTTP 401) Incorrect API key provided", request_url: "http://127.0.0.1:9/v1/chat/completions" },
    }, "modelRegistry.providerTest.failure.authentication_failed", "modelRegistry.providerTest.action.authentication_failed"],
    ["a key the provider needs", {
      ok: false, protocol: "openai", model: "stub-org/Stub-Model.v1", output: null,
      message: "API key is required for this provider.", refusal: "api_key_required", credential_mode: "api_key",
    }, "modelRegistry.providerTest.refusal.api_key_required", null],
    ["a subscription login", {
      ok: false, protocol: "claude-code", model: "claude-model", output: null,
      message: "Inference smoke test failed: code=authentication_failed reason=login expired",
      error_code: "authentication_failed", credential_mode: "local_subscription",
    }, "modelRegistry.providerTest.failure.authentication_failed", "modelRegistry.providerTest.subscriptionAction.authentication_failed"],
  ] as const)("words a refused model test for %s in Chinese, with no English sentence", async (_name, refused, line, action) => {
    setLocale(Locale.ZH_CN);
    testSetupProviderMock.mockResolvedValueOnce(refused as never);
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "stub-org/Stub-Model.v1", "sk-local-key");

    const form = container.querySelector("form.model-connect-form");
    expect(alertsIn(form)).toEqual([t(line)]);
    expect(form?.querySelector(".model-connect-next-step")?.textContent ?? null).toBe(action === null ? null : t(action));
    const said = refusalText(form);
    expect(said.trim()).not.toBe("");
    expect(said).not.toMatch(englishSentence);
    expect(said).not.toContain(refused.message);
    expectStayed();
  });

  it("shows no detail when the provider gave no answer", async () => {
    testSetupProviderMock.mockResolvedValueOnce({ ok: false, provider: "openai", model: "m", message: "no", output: "", error_code: "authentication_failed" } as never);
    const container = await renderSetupPage();
    await openKeyForm(container);

    await submitKeyForm(container, "gpt-5.6", "sk-bad-key");

    expect(container.querySelector("form.model-connect-form .failure-note__details")).toBeNull();
  });

  describe("when no subscription is detected", () => {
    beforeEach(() => {
      setupConfigData.models = null;
      readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
        provider, models: [], source: "unavailable" as const, error: "Claude Code subscription login is not authorized for model discovery.", error_code: "authentication_failed" as const,
      }));
    });
    const recheckNotes = (container: HTMLElement) => Array.from(container.querySelectorAll(".setup-first-run-recheck .status-note"));
    const recheckButton = (container: HTMLElement) =>
      Array.from(container.querySelectorAll<HTMLButtonElement>(".setup-first-run-recheck button")).find((button) => button.textContent === t("modelRegistry.subscriptionImport.recheckSubscriptions"));

    it("makes the form the screen, with no back and a recheck", async () => {
      const container = await renderSetupPage();

      expect(container.querySelector("form.model-connect-form")).not.toBeNull();
      expect(choiceButtons(container)).toHaveLength(0);
      expect(quietButton(container, "setup.firstRun.back")).toBeUndefined();
      expect(recheckButton(container)?.disabled).toBe(false);
    });

    it("keeps an expired login out of the way until the person asks to check", async () => {
      const container = await renderSetupPage();

      expect(recheckNotes(container)).toHaveLength(0);
      expect(container.querySelector("form.model-connect-form")?.textContent).not.toContain("not authorized");
      expect(recheckButton(container)).toBeDefined();
    });

    it.each([[Locale.EN], [Locale.ZH_CN]])("states a rejected login in the page language without the backend sentence (%s)", async (locale) => {
      setLocale(locale);
      const container = await renderSetupPage();
      await click(recheckButton(container));

      expect(recheckNotes(container).length).toBeGreaterThan(0);
      const text = recheckNotes(container)[0]?.textContent ?? "";
      expect(text).toContain(t("modelRegistry.subscriptionImport.unavailableReason.authentication_failed"));
      expect(text).not.toContain("not authorized for model discovery");
    });

    it("stays silent for a login that is not configured", async () => {
      readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
        provider, models: [], source: "unavailable" as const, error: "not configured", error_code: "invalid_configuration" as const,
      }));
      const container = await renderSetupPage();

      expect(container.querySelector("form.model-connect-form")).not.toBeNull();
      expect(recheckNotes(container)).toHaveLength(0);
    });

    it("reports an unreachable provider as a connectivity problem", async () => {
      readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
        provider, models: [], source: "unavailable" as const, error: "connection refused", error_code: "transport_failed" as const,
      }));
      const container = await renderSetupPage();
      await click(recheckButton(container));

      expect(recheckNotes(container)[0]?.textContent).toContain(t("modelRegistry.subscriptionImport.unavailableReason.network"));
      expect(recheckNotes(container)[0]?.textContent).not.toContain(t("modelRegistry.subscriptionImport.unavailableReason.authentication_failed"));
    });

    it("keeps a descriptor refresh failure visible and retryable, then offers the subscription once found", async () => {
      readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
        provider, models: [{ model_name: "gpt-5.5", display_name: "GPT-5.5", supported_efforts: [] }], source: "dynamic" as const, error: null,
      }));
      refetchProviderCatalogMock.mockRejectedValueOnce(new Error("Catalog refresh unavailable")).mockRejectedValueOnce(new Error("Catalog refresh unavailable"));
      const container = await renderSetupPage();

      expect(container.querySelector(".setup-first-run-recheck .failure-note")).toBeNull();
      await click(recheckButton(container));
      expect(container.querySelector(".setup-first-run-recheck .failure-note")).not.toBeNull();
      expect(recheckButton(container)?.disabled).toBe(false);
      expect(choiceButtons(container)).toHaveLength(0);

      await click(recheckButton(container));

      expect(refetchProviderCatalogMock).toHaveBeenCalledTimes(3);
      expect(choiceButtons(container).map((button) => button.textContent)).toEqual([codexLabel(), claudeLabel()]);
    });

    it("discovers a subscription after an external login is refreshed", async () => {
      providerDetails.forEach((detail) => { if (!detail.requires_api_key) detail.login_status = "logged_out"; });
      const container = await renderSetupPage();
      expect(choiceButtons(container)).toHaveLength(0);
      readProviderModelsMock.mockImplementation(async (_api: unknown, provider: string): Promise<DashboardProviderModelsView> => ({
        provider, models: [{ model_name: "gpt-5.5", display_name: "GPT-5.5", supported_efforts: [] }], source: "dynamic" as const, error: null,
      }));

      await click(recheckButton(container));

      expect(refetchProviderCatalogMock).toHaveBeenCalledTimes(2);
      expect(choiceButtons(container)).toHaveLength(2);
    });
  });

  it("shows a searching state, not the form or choices, while the provider catalog is loading", () => {
    providerCatalogPending = true;

    const markup = renderToStaticMarkup(<LocaleProvider><SetupDemoPage /></LocaleProvider>);

    expect(markup).toContain('role="status"');
    expect(markup).toContain("setup-wordmark");
    expect(markup.includes("<form") || markup.includes("setup-first-run-choice")).toBe(false);
  });

  it("keeps an available subscription offered while a peer is still being checked", async () => {
    const normalDiscovery = readProviderModelsMock.getMockImplementation();
    readProviderModelsMock.mockImplementation((_api, provider) => provider === "claude-code"
      ? new Promise(() => undefined)
      : normalDiscovery?.(_api, provider) ?? Promise.reject(new Error("Discovery fixture missing")));

    const container = await renderSetupPage();

    expect(choiceButtons(container).map((button) => button.textContent)).toEqual([codexLabel()]);
  });

  it("offers the available subscription when a peer fails discovery", async () => {
    readProviderModelsMock.mockImplementation(async (_api, provider) => ({
      provider,
      models: provider === "openai-codex" ? [{ model_name: "gpt-5.5", display_name: "GPT-5.5", supported_efforts: [] }] : [],
      source: provider === "openai-codex" ? "dynamic" : "unavailable",
      error: provider === "claude-code" ? "Claude discovery unavailable" : null,
      error_code: provider === "claude-code" ? "transport_failed" : null,
    }));

    const container = await renderSetupPage();

    expect(choiceButtons(container).map((button) => button.textContent)).toEqual([codexLabel()]);
  });

  it("waits for the configuration before offering subscriptions in mandatory setup", async () => {
    setupPhase = "not_started";
    setupConfigData.models = null;
    setupConfigPending = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const render = () => act(async () => {
      root.render(<LocaleProvider><SetupDemoPage /></LocaleProvider>);
      await flushAsyncWork();
    });
    try {
      await render();
      expect(container.querySelector("[role=status] .loading-indicator__ring")).not.toBeNull();
      expect(choiceButtons(container)).toHaveLength(0);
      expect(container.querySelector("form")).toBeNull();

      setupConfigPending = false;
      await render();
      expect(choiceButtons(container).length).toBeGreaterThan(0);
      expect(container.querySelector(".loading-indicator")).toBeNull();
    } finally {
      await act(async () => root.unmount());
    }
  });

  describe("a default model saved outside the page", () => {
    it("keeps setup choices hidden while the saved model is being verified", async () => {
      setupPhase = "not_started";
      setupConfigData.models = savedDefaultWithAuthFile();
      let finish!: (result: SetupCompletionView) => void;
      const reply = new Promise<SetupCompletionView>((resolve) => { finish = resolve; });
      completeSetupMock.mockReturnValueOnce(reply);

      const container = await renderSetupPage();
      expect(container.querySelector("[role=status] .loading-indicator__ring")).not.toBeNull();
      expect(choiceButtons(container)).toHaveLength(0);
      expect(container.querySelector("form")).toBeNull();

      await act(async () => finish({ completed: true, phase: "complete", message: "" }));
      expectLanded();
      expect(choiceButtons(container)).toHaveLength(0);
    });

    it("completes setup over it once on entry without writing", async () => {
      setupPhase = "not_started";
      setupConfigData.models = savedDefaultWithAuthFile();

      await renderSetupPage();

      expect(completeSetupMock).toHaveBeenCalledTimes(1);
      expect(writeSetupConfigMock).not.toHaveBeenCalled();
      expectLanded();
    });

    it("shows the reason once when the saved default fails, without retrying", async () => {
      setupPhase = "not_started";
      setupConfigData.models = savedDefaultWithAuthFile();
      completeSetupMock.mockResolvedValueOnce({
        completed: false, phase: "not_started", message: "The saved default model could not complete an inference check.",
        model_test: { ok: false, protocol: "claude-code", model: "m", message: "The saved default model could not complete an inference check.", error_code: "timeout" },
      });

      const container = await renderSetupPage();
      await act(async () => { await flushAsyncWork(); });

      expect(completeSetupMock).toHaveBeenCalledTimes(1);
      expectStayed();
      expect(alertsIn(container)).toEqual([`${t("modelRegistry.providerTest.failure.timeout")} ${t("modelRegistry.providerTest.action.timeout")}`]);
    });

    it.each([
      ["no saved default model", "not_started", null],
      ["a completed setup", "complete", savedDefaultWithAuthFile()],
    ] as const)("starts no check on entry with %s", async (_name, phase, models) => {
      setupPhase = phase;
      setupConfigData.models = models;

      await renderSetupPage();

      expect(completeSetupMock).not.toHaveBeenCalled();
    });
  });

  it("guards leaving the page only while setup is locked", async () => {
    setupConfigData.models = null;
    const leave = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };

    setupPhase = "not_started";
    await renderSetupPage();
    expect(leave()).toBe(true);

    await Promise.all(mounted.splice(0).map((unmount) => unmount()));
    setupPhase = "complete";
    await renderSetupPage();
    expect(leave()).toBe(false);
  });
});
