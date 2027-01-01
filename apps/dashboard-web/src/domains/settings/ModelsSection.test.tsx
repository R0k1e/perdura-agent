// @vitest-environment jsdom

import { untilObserved } from "@/__tests__/observedUpdate";
import {
  INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY,
  getInstanceStatusAlertThreshold,
  setInstanceStatusAlertThreshold,
} from "@/shell/instanceStatusThreshold";

import { createApiClient } from "@/infra/platform/apiClient";
import { act, useState, type ComponentProps } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LocalizedSettingsDocument as DashboardScopedSettingsDocumentView,
  LocalizedSettingsField as DashboardScopedSettingsFieldView,
} from "./settingsPresentation";
import type { ScopedSettingsPatch } from "@/generated/ui/schemas";
import type { DashboardRuntimeAccountUsageView } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { ModelsSection, selectedIndexIn } from "./ModelsSection";

type ModelRegistryEditorMockProps = Parameters<typeof import("@/domains/modelRegistry/ModelRegistryEditor").ModelRegistryEditor>[0];

const realEditor = vi.hoisted(() => ({ enabled: false }));
const modelRegistryEditorProps = vi.hoisted((): ModelRegistryEditorMockProps[] => []);

const providerModelsMock = vi.hoisted(() => vi.fn());
const providerTestMock = vi.hoisted(() => vi.fn());

vi.mock("@/generated/ui/client", async () => {
  const actual = await vi.importActual<typeof import("@/generated/ui/client")>(
    "@/generated/ui/client",
  );
  return {
    ...actual,
    readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet: providerModelsMock,
    setupProviderTestUiApiV1SetupProviderTestPost: providerTestMock,
  };
});

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { fetch: vi.fn() },
  }),
}));

const pushFailureNotice = vi.hoisted(() => vi.fn());
vi.mock("@/app/noticeStore", () => ({
  useNoticeStore: () => ({
    pushNotice: vi.fn(),
    pushFailureNotice,
  }),
}));

// The editor is mocked to expose exactly the slots ModelsSection fills; the
// editor's own fields are covered by ModelRegistryEditor.test.tsx.
vi.mock("@/domains/modelRegistry/ModelRegistryEditor", async () => {
  const actual = await vi.importActual<
    typeof import("@/domains/modelRegistry/ModelRegistryEditor")
  >("@/domains/modelRegistry/ModelRegistryEditor");
  return {
    ...actual,
    ModelRegistryEditor: (props: ModelRegistryEditorMockProps) => {
      if (realEditor.enabled) return <actual.ModelRegistryEditor {...props} />;
      modelRegistryEditorProps.push(props);
      return (
        <div className="mock-editor">
          <button className="mock-add" onClick={() => props.onAdd()} type="button">add</button>
          <div className="mock-list-footer">{props.listFooter}</div>
          <div className="mock-detail">
            {props.adding ? props.addPane : (
              <>
                <header className="mock-detail-head">{props.detailToolbar}</header>
                {props.detailContent}
              </>
            )}
          </div>
        </div>
      );
    },
  };
});

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function buildField(
  overrides: Partial<DashboardScopedSettingsFieldView>,
): DashboardScopedSettingsFieldView {
  return {
    key: "profile.user_timezone",
    title: "Timezone",
    description: "Preferred timezone.",
    section: "profile",
    editable: true,
    control_kind: "timezone",
    secret: false,
    effective_value: null,
    local_value: null,
    inherited_from: "instance",
    supported_scopes: ["instance", "context"],
    metadata: null,
    ...overrides,
  };
}

const codexDescriptor = {
  name: "openai-codex",
  auth_mode: "local_subscription",
  default_api_base_url: "https://chatgpt.com/backend-api/codex",
  auth_label: "Codex subscription",
  auth_copy: "Configured through local subscription login.",
  requires_api_key: false,
  accepts_auth_file: true,
  account_usage_access_mode: "local_subscription",
  auth_file_path: null,
  login_status: "logged_in",
};
const claudeDescriptor = {
  ...codexDescriptor,
  name: "claude-code",
  default_api_base_url: null,
  auth_label: "Claude Code subscription",
};

function buildModelsDocument(): DashboardScopedSettingsDocumentView {
  return {
    scope: "instance",
    context_id: null,
    inference_id: null,
    revision: null,
    read_only: false,
    lineage: [],
    surfaces: [{
      id: "models",
      title: "Models",
      groups: [
        { id: "default-model", title: "Default model", kind: "default-model", field_keys: ["models.default_model_id"] },
        { id: "model-registry", title: "Model registry", kind: "model-registry", field_keys: ["models.models"] },
      ],
    }],
    fields: [
      buildField({
        key: "models.default_model_id",
        title: "Default model",
        description: "Choose the default model.",
        section: "models",
        control_kind: "text",
        effective_value: "codex",
        local_value: "codex",
      }),
      buildField({
        key: "models.models",
        title: "Registered models",
        description: "Shared registry.",
        section: "models",
        control_kind: "models",
        effective_value: [],
        local_value: [],
        metadata: { protocol_details: [codexDescriptor] },
      }),
    ],
  };
}

type Entry = { model_id: string; model_name?: string; protocol?: string; [key: string]: unknown };
function entry(model_id: string, extra: Partial<Entry> = {}): Entry {
  return {
    model_id, model_name: model_id, protocol: "openai-codex", api_base: "https://chatgpt.com/backend-api/codex",
    api_key_ref: "", stream: true, context_window: 128000, input_price_per_1m: 0, output_price_per_1m: 0, args: {},
    ...extra,
  };
}

/** A models document holding `models`, with `defaultId` as the Instance default. */
function documentWith(models: readonly Entry[], defaultId: string, descriptors: readonly unknown[] = [codexDescriptor]): DashboardScopedSettingsDocumentView {
  const settings = buildModelsDocument();
  for (const field of settings.fields) {
    if (field.key === "models.default_model_id") {
      field.effective_value = defaultId;
      field.local_value = defaultId;
    }
    if (field.key === "models.models") {
      field.effective_value = models.map((model) => ({ ...model, api_key_ref: model.api_key_ref ?? "" }));
      field.local_value = models.map((model) => ({ ...model, api_key_ref: model.api_key_ref ?? "" }));
      field.metadata = { protocol_details: descriptors };
    }
  }
  return settings;
}

function buildAccountUsage(
  overrides: Partial<DashboardRuntimeAccountUsageView>,
): DashboardRuntimeAccountUsageView {
  return {
    model_name: null,
    provider: null,
    supported: false,
    access_mode: "none",
    access_ready: false,
    title: "Account usage",
    plan: null,
    lines: [],
    windows: [],
    error: null,
    ...overrides,
  };
}

// The Select primitive positions its popover through floating-ui, which observes
// element size; jsdom implements neither that nor scrollIntoView.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

type SectionProps = ComponentProps<typeof ModelsSection>;

function sectionFor(settings: DashboardScopedSettingsDocumentView, overrides: Partial<SectionProps> = {}) {
  return (
    <ModelsSection
      accountUsage={null}
      api={createApiClient("https://models.example")}
      groups={settings.surfaces[0]?.groups ?? []}
      onRefreshScopedSettings={async () => undefined}
      onSaveScopedSettings={async () => undefined}
      readOnly={false}
      scopedSettingsDocument={settings}
      scopedSettingsTarget={{ scope: "instance" }}
      showBackendBlocks={false}
      {...overrides}
    />
  );
}

async function mount(settings: DashboardScopedSettingsDocumentView, overrides: Partial<SectionProps> = {}) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => root.render(sectionFor(settings, overrides)));
  return {
    container,
    rerender: (next: DashboardScopedSettingsDocumentView, more: Partial<SectionProps> = overrides) => act(async () => root.render(sectionFor(next, more))),
    unmount: async () => { await act(async () => root.unmount()); container.remove(); },
  };
}

const latestProps = () => modelRegistryEditorProps.at(-1);
const selectedId = () => {
  const props = latestProps();
  return props?.models[props.selectedModelIndex]?.model_id;
};
const modelIds = () => latestProps()?.models.map((model) => model.model_id);
const buttonNamed = (scope: ParentNode, label: string) => [...scope.querySelectorAll("button")].find((button) => button.textContent === label);
const setInput = (input: HTMLInputElement | null | undefined, value: string) => {
  if (input === null || input === undefined) throw new Error("Missing input");
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
};
const savedModels = (save: { mock: { calls: unknown[][] } }, call = 0) =>
  ((save.mock.calls[call]?.[0] as ScopedSettingsPatch).models?.models ?? []) as Array<{ model_id: string; [key: string]: unknown }>;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  globalThis.ResizeObserver = TestResizeObserver;
  Element.prototype.scrollIntoView = vi.fn();
  modelRegistryEditorProps.length = 0;
  providerModelsMock.mockReset();
  providerTestMock.mockReset();
  providerTestMock.mockResolvedValue({ ok: true, protocol: "openai-codex", model: "m", message: "Inference smoke test succeeded.", output: "hello", request_url: "https://gateway.example/v1/responses" });
});

afterEach(() => {
  realEditor.enabled = false;
  setLocale(Locale.EN);
  document.body.innerHTML = "";
});

describe("selectedIndexIn", () => {
  const models = [{ model_id: "a" }, { model_id: "b" }, { model_id: "c" }];
  it("follows the selected identity wherever it sits", () => {
    expect(selectedIndexIn(models, "c", "a")).toBe(2);
    expect(selectedIndexIn([...models].reverse(), "c", "a")).toBe(0);
  });
  it("falls back to the default's position, then to the first, when the identity is gone", () => {
    expect(selectedIndexIn(models, "gone", "b")).toBe(1);
    expect(selectedIndexIn(models, null, "b")).toBe(1);
    expect(selectedIndexIn(models, "gone", "also-gone")).toBe(0);
  });
});

describe("ModelsSection registry edits", () => {
  it("saves a default model rename after batched real identity edits", async () => {
    realEditor.enabled = true;
    const settings = documentWith([entry("codex")], "codex");
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={queryClient}>{sectionFor(settings, { onSaveScopedSettings: save })}</QueryClientProvider>));
      const identity = container.querySelector<HTMLInputElement>(`input[aria-label="${t("modelRegistry.editor.modelIdLabel")}"]`);
      await act(async () => {
        identity?.focus();
        setInput(identity, "primary-draft");
        setInput(identity, "primary");
      });
      await act(async () => identity?.blur());
      expect(save).toHaveBeenCalledWith(expect.objectContaining({ models: expect.objectContaining({ default_model_id: "primary", models: [expect.objectContaining({ model_id: "primary" })] }) }));
    } finally { await act(async () => root.unmount()); container.remove(); queryClient.clear(); }
  });

  it("keeps every field of the real editor editable through the section", async () => {
    realEditor.enabled = true;
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={queryClient}>{sectionFor(documentWith([entry("codex")], "codex"), { onSaveScopedSettings: save })}</QueryClientProvider>));
      const chip = container.querySelector<HTMLButtonElement>(".settings-model-advanced .settings-model-capability");
      await act(async () => chip?.click());
      expect(savedModels(save)[0]).toEqual(expect.objectContaining({ model_id: "codex", supports_image_input: true }));
    } finally { await act(async () => root.unmount()); container.remove(); queryClient.clear(); }
  });

  it("preserves an identity edit while imported settings save and refresh complete", async () => {
    realEditor.enabled = true;
    providerModelsMock.mockResolvedValue({ models: [{ model_name: "codex" }], error: null, error_code: null });
    const settings = documentWith([], "");
    let acknowledge!: () => void;
    const pending = new Promise<void>(resolve => { acknowledge = resolve; });
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined).mockImplementationOnce(() => pending);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    const render = async (view: DashboardScopedSettingsDocumentView) => act(async () => root.render(<QueryClientProvider client={queryClient}>{sectionFor(view, { onSaveScopedSettings: save })}</QueryClientProvider>));
    try {
      await render(settings);
      await act(async () => { await vi.waitFor(() => expect(container.querySelector(".settings-model-local-row button")).not.toBeNull(), untilObserved); });
      await act(async () => container.querySelector<HTMLButtonElement>(".settings-model-local-row button")?.click());
      expect(save).toHaveBeenCalledOnce();
      const identity = container.querySelector<HTMLInputElement>(`input[aria-label="${t("modelRegistry.editor.modelIdLabel")}"]`);
      await act(async () => { identity?.focus(); setInput(identity, "primary"); });
      await render(documentWith(savedModels(save) as Entry[], "codex"));
      await act(async () => acknowledge());
      expect(identity?.value).toBe("primary");
      await act(async () => identity?.blur());
      expect(save).toHaveBeenLastCalledWith(expect.objectContaining({ models: expect.objectContaining({ default_model_id: "primary", models: [expect.objectContaining({ model_id: "primary" })] }) }));
    } finally { acknowledge(); await act(async () => root.unmount()); container.remove(); queryClient.clear(); }
  });

  it("adopts a newer canonical model read after an older held save settles", async () => {
    let acknowledge!: () => void;
    const pending = new Promise<void>((resolve) => { acknowledge = resolve; });
    const onSave = vi.fn(() => pending);
    const doc = () => documentWith([entry("codex"), entry("next")], "codex");
    const view = await mount(doc(), { onSaveScopedSettings: onSave });
    try {
      await act(async () => latestProps()?.onSelect(1));
      await act(async () => buttonNamed(view.container, t("settings.modelsSection.setDefault"))?.click());
      expect(onSave).toHaveBeenCalledOnce();
      expect(latestProps()?.defaultModelId).toBe("next");
      await view.rerender(doc());
      expect(latestProps()?.defaultModelId).toBe("next");
      await act(async () => acknowledge());
      expect(latestProps()?.defaultModelId).toBe("codex");
    } finally { acknowledge(); await view.unmount(); }
  });

  it("stays on the model being edited when a save refreshes the registry", async () => {
    const doc = (contextWindow: number) => documentWith(["edited", "main"].map((id) => entry(id, { context_window: contextWindow })), "main");
    const view = await mount(doc(1000));
    try {
      expect(selectedId()).toBe("main");
      await act(async () => latestProps()?.onSelect(0));
      expect(selectedId()).toBe("edited");
      await view.rerender(doc(2000));
      expect(selectedId()).toBe("edited");
    } finally { await view.unmount(); }
  });

  it("sets a non-default model as the default from its detail head and saves the full registry", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const settings = documentWith([
      entry("gpt-5.5", { api_key_ref: "PERDURA_MODEL_GPT_5_5_API_KEY", supports_image_input: true, supports_pdf_input: false, reasoning_continuity: true }),
      entry("gpt-5.4", { api_key_ref: "PERDURA_MODEL_GPT_5_4_API_KEY", supports_pdf_input: true }),
    ], "gpt-5.5");
    const view = await mount(settings, { onSaveScopedSettings: save });
    try {
      // The default's own head offers no set-default; another model's does.
      expect(buttonNamed(view.container, t("settings.modelsSection.setDefault"))).toBeUndefined();
      await act(async () => latestProps()?.onSelect(1));
      await act(async () => buttonNamed(view.container, t("settings.modelsSection.setDefault"))?.click());

      expect(save).toHaveBeenCalledTimes(1);
      const patch = save.mock.calls[0]?.[0].models;
      expect(patch?.default_model_id).toBe("gpt-5.4");
      expect(patch?.models).toEqual([
        expect.objectContaining({ model_id: "gpt-5.5", api_key_ref: "PERDURA_MODEL_GPT_5_5_API_KEY", supports_image_input: true, supports_pdf_input: false, supports_audio_input: null, supports_video_input: null }),
        expect.objectContaining({ model_id: "gpt-5.4", api_key_ref: "PERDURA_MODEL_GPT_5_4_API_KEY", supports_image_input: null, supports_pdf_input: true }),
      ]);
      for (const saved of patch?.models ?? []) expect(saved).not.toHaveProperty("reasoning_continuity");
      expect(buttonNamed(view.container, t("settings.modelsSection.setDefault"))).toBeUndefined();
    } finally { await view.unmount(); }
  });

  it("keeps an incomplete registry local when the model registry commits", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([entry("codex", { model_name: "" })], "codex"), { onSaveScopedSettings: save });
    try {
      await act(async () => {
        latestProps()?.onChange(0, (model) => ({ ...model, context_window: 1 }));
        latestProps()?.onCommit?.();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(save).not.toHaveBeenCalled();
      expect(view.container.querySelector(".status-error")?.textContent).toBe(t("settings.modelsSection.validation.everyModelNeedsName"));
    } finally { await view.unmount(); }
  });
});

describe("ModelsSection detail head", () => {
  const twoModels = () => documentWith([entry("gpt-5.5"), entry("gpt-5.4")], "gpt-5.5");
  const menuItem = (label: string) => [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find((item) => item.textContent === label);
  async function openMenu(container: HTMLElement) {
    await act(async () => container.querySelector<HTMLButtonElement>(`button[aria-label="${t("settings.modelsSection.moreActions")}"]`)?.click());
  }

  it("names the selected model and its source, and tests it with an inline result", async () => {
    const view = await mount(twoModels());
    try {
      expect(view.container.querySelector(".settings-model-detail-title h3")?.textContent).toBe("gpt-5.5");
      expect(view.container.querySelector(".settings-model-detail-title small")?.textContent).toBe(t("modelRegistry.subscriptionImport.codexLabel"));
      await act(async () => buttonNamed(view.container, t("settings.modelsSection.testModel"))?.click());
      expect(providerTestMock).toHaveBeenCalledTimes(1);
      expect(providerTestMock.mock.calls[0]?.[0]).toEqual(expect.objectContaining({ model_entry: expect.objectContaining({ model_id: "gpt-5.5", protocol: "openai-codex" }) }));
      expect(view.container.querySelector(".mock-detail .settings-model-detail-notice.status-ok")?.textContent).toContain("https://gateway.example/v1/responses");
      expect(providerTestMock.mock.calls).toHaveLength(1);
    } finally { await view.unmount(); }
  });

  it("shows a refused test as an alert in the detail", async () => {
    providerTestMock.mockResolvedValue({ ok: false, protocol: "openai-codex", model: "m", message: "no", output: "", error_code: "authentication_failed" });
    const view = await mount(twoModels());
    try {
      await act(async () => buttonNamed(view.container, t("settings.modelsSection.testModel"))?.click());
      const outcome = view.container.querySelector(".mock-detail .settings-model-detail-notice.status-error");
      expect(outcome?.querySelector("strong")?.textContent).toBe(t("modelRegistry.providerTest.failure.authentication_failed"));
    } finally { await view.unmount(); }
  });

  it("duplicates from the overflow menu, selects the copy and saves", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(twoModels(), { onSaveScopedSettings: save });
    try {
      await openMenu(view.container);
      await act(async () => menuItem(t("settings.modelsSection.duplicateModel"))?.click());
      expect(modelIds()).toEqual(["gpt-5.5", "gpt-5.4", "gpt-5.5-copy"]);
      expect(selectedId()).toBe("gpt-5.5-copy");
      expect(savedModels(save).map((model) => model.model_id)).toEqual(["gpt-5.5", "gpt-5.4", "gpt-5.5-copy"]);
      expect(latestProps()?.defaultModelId).toBe("gpt-5.5");
    } finally { await view.unmount(); }
  });

  it("deletes a non-default model only after confirming", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(twoModels(), { onSaveScopedSettings: save });
    try {
      await act(async () => latestProps()?.onSelect(1));
      await openMenu(view.container);
      await act(async () => menuItem(t("settings.modelsSection.deleteModel"))?.click());
      expect(modelIds()).toEqual(["gpt-5.5", "gpt-5.4"]);
      expect(save).not.toHaveBeenCalled();
      const dialog = document.querySelector('[role="dialog"], [role="alertdialog"]');
      expect(dialog).not.toBeNull();
      await act(async () => buttonNamed(dialog as ParentNode, t("modelRegistry.editor.deleteSelectedConfirmButton"))?.click());
      expect(modelIds()).toEqual(["gpt-5.5"]);
      expect(savedModels(save).map((model) => model.model_id)).toEqual(["gpt-5.5"]);
    } finally { await view.unmount(); }
  });

  it("cannot delete the default model", async () => {
    const view = await mount(twoModels());
    try {
      await openMenu(view.container);
      expect(menuItem(t("settings.modelsSection.deleteModel"))?.disabled).toBe(true);
      expect(menuItem(t("settings.modelsSection.duplicateModel"))?.disabled).toBe(false);
    } finally { await view.unmount(); }
  });

  it("offers no actions when the registry is not editable", async () => {
    const view = await mount(twoModels(), { readOnly: true });
    try {
      expect(view.container.querySelector(".settings-model-detail-actions")).toBeNull();
      expect(view.container.querySelector(".settings-model-detail-title h3")).not.toBeNull();
    } finally { await view.unmount(); }
  });
});

describe("ModelsSection default model by scope", () => {
  it.each([false, true])("reports a refused default model save after navigation (%s)", async (refuse) => {
    const failure = new Error("refused");
    let finish!: () => void;
    const save = vi.fn(() => new Promise<void>((resolve, reject) => {
      finish = () => refuse ? reject(failure) : resolve();
    }));
    pushFailureNotice.mockClear();
    const settings = documentWith([entry("a"), entry("b")], "a");
    for (const field of settings.fields) {
      if (field.key === "models.models") field.supported_scopes = ["instance"];
      if (field.key === "models.default_model_id") { field.local_value = null; field.metadata = { available_model_ids: ["a", "b"] }; }
    }
    const view = await mount(settings, { scopedSettingsTarget: { scope: "context", contextId: "ctx", inferenceId: null }, onSaveScopedSettings: save });
    try {
      expect(view.container.querySelector(".mock-detail-head .settings-model-detail-actions")).toBeNull();
      const trigger = view.container.querySelector<HTMLButtonElement>('.model-registry-detail-toolbar [aria-haspopup="listbox"]');
      expect(trigger).not.toBeNull();
      await act(async () => trigger?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      const option = [...document.querySelectorAll('[role="option"]')].find((candidate) => candidate.textContent === "b");
      await act(async () => {
        option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
        option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      expect(save).toHaveBeenCalledWith({ models: { default_model_id: "b" } });
    } finally { await view.unmount(); }
    await act(async () => finish());
    if (refuse) expect(pushFailureNotice).toHaveBeenCalledWith(expect.any(String), failure);
    else expect(pushFailureNotice).not.toHaveBeenCalled();
  });

  it("states the effective default as text, not a picker, when read only", async () => {
    const view = await mount(documentWith([entry("a")], "a"), { readOnly: true });
    try {
      expect(view.container.querySelector(".model-registry-detail-toolbar")).toBeNull();
      expect(view.container.querySelector(".field--readonly")).not.toBeNull();
    } finally { await view.unmount(); }
  });

  it("has no picker for the Instance registry, which sets its default in the detail head", async () => {
    const view = await mount(documentWith([entry("a"), entry("b")], "a"));
    try {
      expect(view.container.querySelector(".model-registry-detail-toolbar")).toBeNull();
    } finally { await view.unmount(); }
  });
});

describe("ModelsSection add model", () => {
  const fill = async (container: HTMLElement, name: string) => {
    // The form preselects no provider, so the person names one first.
    const field = container.querySelector<HTMLElement>(`form.model-connect-form [aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`);
    expect(field?.textContent).toContain(t("modelRegistry.editor.selectProviderPlaceholder"));
    await act(async () => field?.click());
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((item) => item.textContent === t("modelRegistry.subscriptionImport.codexLabel"));
    await act(async () => {
      option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const inputs = container.querySelectorAll<HTMLInputElement>("form.model-connect-form input");
    await act(async () => setInput(inputs[0], name));
  };
  const submit = (container: HTMLElement) => act(async () => {
    container.querySelector<HTMLButtonElement>('form.model-connect-form button[type="submit"]')?.click();
    await Promise.resolve();
    await Promise.resolve();
  });

  it("opens the connect form in the right pane in place of the detail", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"));
    try {
      expect(view.container.querySelector("form.model-connect-form")).toBeNull();
      expect(latestProps()?.adding).toBe(false);
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      expect(latestProps()?.adding).toBe(true);
      expect(view.container.querySelector(".mock-detail form.model-connect-form")).not.toBeNull();
      expect(view.container.querySelector(".mock-detail-head")).toBeNull();
    } finally { await view.unmount(); }
  });

  it("opens straight on the form when the registry is empty and offers no cancel", async () => {
    const view = await mount(documentWith([], ""));
    try {
      expect(latestProps()?.adding).toBe(true);
      expect(view.container.querySelector("form.model-connect-form")).not.toBeNull();
      expect(view.container.querySelector(".model-connect-actions button:not([type='submit'])")).toBeNull();
    } finally { await view.unmount(); }
  });

  it("tests the model before saving it, then selects the new model", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([entry("codex")], "codex"), { onSaveScopedSettings: save });
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await fill(view.container, "gpt-5.6");
      await submit(view.container);

      expect(providerTestMock).toHaveBeenCalledTimes(1);
      expect(providerTestMock.mock.calls[0]?.[0]).toEqual(expect.objectContaining({ model_entry: expect.objectContaining({ model_name: "gpt-5.6", protocol: "openai-codex" }) }));
      expect(providerTestMock.mock.invocationCallOrder[0]).toBeLessThan(save.mock.invocationCallOrder[0] as number);
      expect(savedModels(save).map((model) => model.model_id)).toEqual(["codex", "gpt-5-6"]);
      expect(save.mock.calls[0]?.[0].models?.default_model_id).toBe("codex");
      expect(selectedId()).toBe("gpt-5-6");
      expect(latestProps()?.adding).toBe(false);
    } finally { await view.unmount(); }
  });

  it("gives a second entry for the same model name its own derived model ID", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([entry("codex")], "codex"), { onSaveScopedSettings: save });
    const modelIdField = () => view.container.querySelector<HTMLInputElement>(`form.model-connect-form input[aria-label="${t("modelRegistry.editor.modelIdLabel")}"]`);
    try {
      for (let round = 0; round < 2; round += 1) {
        await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
        await fill(view.container, "anthropic/claude-sonnet-4.5");
        await submit(view.container);
      }

      const ids = savedModels(save, save.mock.calls.length - 1).map((model) => model.model_id);
      expect(ids).toEqual(["codex", "claude-sonnet-4-5", "claude-sonnet-4-5-2"]);
      // Lowercase letters and digits in hyphen-joined inferences: an ID the Host stores
      // and names the model's key secret from.
      for (const id of ids) expect(id).toMatch(/^[a-z0-9]+(?:-[a-z0-9]+)*$/);
      expect(modelIds()).toEqual(ids);

      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await fill(view.container, "anthropic/claude-sonnet-4.5");
      expect(modelIdField()?.value).toBe("claude-sonnet-4-5-3");
    } finally { await view.unmount(); }
  });

  it("saves nothing and stays on the form when the test is refused", async () => {
    providerTestMock.mockResolvedValue({ ok: false, protocol: "openai-codex", model: "m", message: "no", output: "", error_code: "authentication_failed" });
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([entry("codex")], "codex"), { onSaveScopedSettings: save });
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await fill(view.container, "gpt-5.6");
      await submit(view.container);

      expect(save).not.toHaveBeenCalled();
      expect(modelIds()).toEqual(["codex"]);
      expect(latestProps()?.adding).toBe(true);
      expect(view.container.querySelector("form.model-connect-form [role='alert']")?.textContent).toBe(t("modelRegistry.providerTest.failure.authentication_failed"));
    } finally { await view.unmount(); }
  });

  it.each([Locale.EN, Locale.ZH_CN])("states an unreachable endpoint with its next step when adding a model (%s)", async (locale) => {
    setLocale(locale);
    providerTestMock.mockResolvedValue({
      ok: false, protocol: "openai", model: "m", message: "no", output: "", error_code: "transport_failed",
      model_failure: { code: "transport_failed", category: "transport", cause_type: "ConnectionRefusedError", request_url: "http://127.0.0.1:9/v1/chat/completions" },
    });
    const view = await mount(documentWith([entry("codex")], "codex"));
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await fill(view.container, "stub/Stub-Model.v1");
      await submit(view.container);

      const form = view.container.querySelector("form.model-connect-form");
      expect(form?.querySelector("[role='alert']")?.textContent).toBe(t("modelRegistry.providerTest.failure.transport_failed"));
      expect(form?.querySelector(".model-connect-next-step")?.textContent).toBe(t("modelRegistry.providerTest.action.transport_failed"));
    } finally { await view.unmount(); }
  });

  it("offers the provider answer in the model editor, with the request URL, and never the key", async () => {
    providerTestMock.mockResolvedValue({
      ok: false, protocol: "openai-codex", model: "m", message: "no", output: "", error_code: "invalid_configuration",
      model_failure: { code: "invalid_configuration", status: 404, upstream: "(HTTP 404) no such model", request_url: "https://provider.example/v1/responses" },
    });
    const view = await mount(documentWith([entry("codex")], "codex"));
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await fill(view.container, "gpt-5.6");
      await submit(view.container);

      const details = view.container.querySelector("form.model-connect-form .failure-note__details");
      expect(details?.textContent).toContain("404");
      expect(details?.textContent).toContain("no such model");
      expect(details?.textContent).toContain("https://provider.example/v1/responses");
    } finally { await view.unmount(); }
  });

  it("cancels back to the selected model without testing or saving", async () => {
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([entry("codex")], "codex"), { onSaveScopedSettings: save });
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await act(async () => buttonNamed(view.container, t("personal.cancelEdit"))?.click());
      expect(latestProps()?.adding).toBe(false);
      expect(providerTestMock).not.toHaveBeenCalled();
      expect(save).not.toHaveBeenCalled();
    } finally { await view.unmount(); }
  });

  it("keeps the registry when settings are fetched again while the form is open", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"));
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".mock-add")?.click());
      await view.rerender(documentWith([entry("codex")], "codex"));
      expect(latestProps()?.adding).toBe(true);
      expect(modelIds()).toEqual(["codex"]);
    } finally { await view.unmount(); }
  });
});

describe("ModelsSection account usage", () => {
  const usage = (overrides: Partial<DashboardRuntimeAccountUsageView> = {}) => buildAccountUsage({
    model_name: "codex", provider: "openai-codex", supported: true, access_mode: "local_subscription", access_ready: true,
    title: "Account limits", plan: "Pro",
    lines: [
      "📈 Account limits",
      "Provider: openai-codex (Pro)",
      "Session: 83% remaining (17% used) • resets in 3h 17m",
      "Weekly: 87% remaining (13% used) • resets in 6d 17h",
      "Credits balance: $12.50",
    ],
    windows: [
      { label: "Session", used_percent: 17, reset_at: null, detail: null },
      { label: "Weekly", used_percent: 13, reset_at: null, detail: null },
    ],
    ...overrides,
  });

  it.each([Locale.EN, Locale.ZH_CN])("shows the account, each window and its ledger through the %s catalog", async (locale) => {
    setLocale(locale);
    const view = await mount(documentWith([entry("codex")], "codex"), { accountUsage: usage(), showBackendBlocks: true });
    try {
      const strip = view.container.querySelector(".settings-usage-strip");
      expect(strip).not.toBeNull();
      expect(strip?.querySelector(".settings-usage-plan")?.textContent).toBe("Pro");
      expect(strip?.querySelector(".settings-usage-source")?.textContent).not.toBe("");
      expect([...(strip?.querySelectorAll(".settings-usage-percent") ?? [])].map((share) => share.textContent)).toEqual([
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.session"), percent: "83" }),
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.weekly"), percent: "87" }),
      ]);
      // Two rows per window in three shared columns, the threshold once and only as a sentence.
      expect(strip?.querySelectorAll(":scope > .capacity-meter")).toHaveLength(2);
      expect(strip?.querySelectorAll(".settings-usage-threshold")).toHaveLength(1);
      expect(strip?.querySelector("#settings-models-alert-threshold")).toBeNull();
      expect(strip?.querySelectorAll(".settings-usage-ledger code")).toHaveLength(1);
      expect(strip?.querySelector(".settings-usage-ledger code")?.textContent).toBe("$12.50");
      // The strip sits above the registry.
      const registry = view.container.querySelector('[id="settings-field-models.models"]');
      expect((strip?.compareDocumentPosition(registry as Node) ?? 0) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(view.container.querySelector(".settings-section-head")).toBeNull();
    } finally { await view.unmount(); }
  });

  it("keeps the alert threshold editable behind edit", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"), { accountUsage: usage(), showBackendBlocks: true });
    try {
      await act(async () => view.container.querySelector<HTMLButtonElement>(".settings-usage-threshold button")?.click());
      const threshold = view.container.querySelector<HTMLInputElement>("#settings-models-alert-threshold");
      expect(threshold?.type).toBe("number");
      await act(async () => setInput(threshold, "60"));
      expect(getInstanceStatusAlertThreshold()).toBe(60);
      expect(window.localStorage.getItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY)).toBe("60");
      expect(threshold?.value).toBe("60");
    } finally { await view.unmount(); }
  });

  it("keeps the alert threshold when the backend reports no usage", async () => {
    for (const accountUsage of [null, buildAccountUsage({ supported: false })]) {
      const view = await mount(documentWith([entry("codex")], "codex"), { accountUsage, showBackendBlocks: true });
      try {
        expect(view.container.querySelector(".settings-usage-strip.is-unsupported .settings-usage-threshold button")).not.toBeNull();
        expect(view.container.querySelectorAll(".settings-usage-percent")).toHaveLength(0);
      } finally { await view.unmount(); }
    }
  });

  it("is shown only with the backend blocks", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"), { accountUsage: usage(), showBackendBlocks: false });
    try {
      expect(view.container.querySelector(".settings-usage-strip")).toBeNull();
      expect(view.container.querySelector("#settings-models-alert-threshold")).toBeNull();
    } finally { await view.unmount(); }
  });

  it("says a rate limit once, in its own words, and keeps the last good windows with their age", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ error: "Account usage is rate limited by the provider.", error_code: "rate_limited", fetched_at: Date.now() / 1000 - 600 }),
      showBackendBlocks: true,
    });
    try {
      const text = view.container.querySelector(".settings-usage-strip")?.textContent ?? "";
      expect(text).toContain(t("settings.modelsSection.accountUsage.rateLimited"));
      expect(text).not.toContain("rate limited by the provider");
      expect(text).not.toContain(t("settings.modelsSection.accountUsage.noWindows"));
      expect(view.container.querySelectorAll(".settings-usage-percent").length).toBeGreaterThan(0);
    } finally { await view.unmount(); }
  });

  it("shows one message and no stacked empty-windows line when a coded failure leaves no windows", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ windows: [], lines: [], error: "Account usage is temporarily unavailable.", error_code: "unavailable" }),
      showBackendBlocks: true,
    });
    try {
      const text = view.container.querySelector(".settings-usage-strip")?.textContent ?? "";
      expect(text).toContain(t("settings.modelsSection.accountUsage.temporarilyUnavailable"));
      expect(text).not.toContain(t("settings.modelsSection.accountUsage.noWindows"));
      expect(text).not.toContain("temporarily unavailable.");
    } finally { await view.unmount(); }
  });

  it("shows a window with no used_percent as unavailable with no drawn share", async () => {
    const view = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ lines: ["Provider: openai-codex (Pro)", "Session: unavailable"], windows: [{ label: "Session", used_percent: null, reset_at: null, detail: null }] }),
      showBackendBlocks: true,
    });
    try {
      expect(view.container.querySelector(".settings-usage-percent")?.textContent).toBe(t("settings.modelsSection.accountUsage.windowShare", { label: t("settings.modelsSection.accountUsage.session"), percent: "--" }));
      expect(view.container.querySelector(".capacity-meter-fill")?.className).toContain("is-neutral");
      expect(view.container.querySelector<HTMLElement>(".capacity-meter-fill")?.style.width).toBe("0%");
      expect(view.container.querySelector(".settings-usage-reset")?.textContent).toBe(t("settings.modelsSection.accountUsage.unavailable"));
    } finally { await view.unmount(); }
  });

  it("shows full remaining when nothing is used and none when the window is full", async () => {
    window.localStorage.removeItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY);
    const full = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ windows: [{ label: "Session", used_percent: 0, reset_at: null, detail: null }] }),
      showBackendBlocks: true,
    });
    try {
      expect(full.container.querySelector(".settings-usage-percent")?.textContent).toBe(
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.session"), percent: "100" }),
      );
      const fullFill = full.container.querySelector<HTMLElement>(".capacity-meter-fill");
      expect(fullFill?.style.width).toBe("100%");
      expect(fullFill?.className).toContain("is-ok");
      expect(fullFill?.className).not.toContain("is-warn");
    } finally { await full.unmount(); }

    const empty = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ windows: [{ label: "Session", used_percent: 100, reset_at: null, detail: null }] }),
      showBackendBlocks: true,
    });
    try {
      expect(empty.container.querySelector(".settings-usage-percent")?.textContent).toBe(
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.session"), percent: "0" }),
      );
      const emptyFill = empty.container.querySelector<HTMLElement>(".capacity-meter-fill");
      expect(emptyFill?.style.width).toBe("0%");
      expect(emptyFill?.className).toContain("is-warn");
    } finally { await empty.unmount(); }
  });

  it("uses the saved used-percent threshold for the remaining meter tone", async () => {
    setInstanceStatusAlertThreshold(60);
    const warned = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ windows: [{ label: "Session", used_percent: 65, reset_at: null, detail: null }] }),
      showBackendBlocks: true,
    });
    try {
      expect(warned.container.querySelector(".settings-usage-percent")?.textContent).toBe(
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.session"), percent: "35" }),
      );
      expect(warned.container.querySelector(".capacity-meter-fill")?.className).toContain("is-warn");
    } finally { await warned.unmount(); }

    const calm = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: usage({ windows: [{ label: "Session", used_percent: 50, reset_at: null, detail: null }] }),
      showBackendBlocks: true,
    });
    try {
      expect(calm.container.querySelector(".settings-usage-percent")?.textContent).toBe(
        t("settings.modelsSection.accountUsage.windowRemaining", { label: t("settings.modelsSection.accountUsage.session"), percent: "50" }),
      );
      expect(calm.container.querySelector(".capacity-meter-fill")?.className).toContain("is-ok");
      expect(calm.container.querySelector(".capacity-meter-fill")?.className).not.toContain("is-warn");
    } finally {
      await calm.unmount();
      window.localStorage.removeItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY);
    }
  });

  it("shows the access-not-ready message from the backend", async () => {
    const error = "Configure the default model API key before loading account usage.";
    const view = await mount(documentWith([entry("codex")], "codex"), {
      accountUsage: buildAccountUsage({ provider: "openrouter", supported: true, access_mode: "api_key", access_ready: false, error }),
      showBackendBlocks: true,
    });
    try {
      expect(view.container.querySelector(".settings-usage-wide")?.textContent).toBe(error);
      expect(view.container.querySelector(".settings-usage-source")?.textContent).toContain(t("settings.modelsSection.accountUsage.needsSetup"));
    } finally { await view.unmount(); }
  });
});

// Adding a model is the same act on either page, and a subscription already
// logged in on this host is the same offer.
describe("ModelsSection subscription import", () => {
  const rows = (container: HTMLElement) => [...container.querySelectorAll(".mock-list-footer .settings-model-local-row")];

  async function renderModels(settings = documentWith([], "")) {
    const refreshScopedSettings = vi.fn(async () => undefined);
    const view = await mount(settings, { onRefreshScopedSettings: refreshScopedSettings });
    expect(providerModelsMock).toHaveBeenCalledOnce();
    expect(refreshScopedSettings).toHaveBeenCalledOnce();
    return view;
  }

  it("refreshes scoped descriptors before discovering an externally restored login", async () => {
    providerModelsMock.mockResolvedValue({ models: [{ model_name: "gpt-5-codex" }], error: null, error_code: null });
    const refresh = vi.fn();
    function Surface() {
      const [settings, setSettings] = useState(() => documentWith([], "", [{ ...codexDescriptor, login_status: "logged_out" }]));
      return sectionFor(settings, { onRefreshScopedSettings: async () => { refresh(); setSettings(documentWith([], "")); }, groups: settings.surfaces[0]?.groups ?? [] });
    }
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => { root.render(<Surface />); });
    expect(providerModelsMock).toHaveBeenCalledOnce();
    expect(refresh).toHaveBeenCalledOnce();
    expect(rows(container)).toHaveLength(1);
    expect(rows(container)[0]?.querySelector("button")?.textContent).toBe(t("modelRegistry.connect.connect"));
    await act(async () => root.unmount());
  });

  it("offers a discovered local subscription and imports it as the first, default model", async () => {
    providerModelsMock.mockResolvedValue({ models: [{ model_name: "gpt-5-codex" }], error: null, error_code: null });
    const save = vi.fn(async (_patch: ScopedSettingsPatch): Promise<void> => undefined);
    const view = await mount(documentWith([], ""), { onSaveScopedSettings: save });
    try {
      expect(providerModelsMock).toHaveBeenCalledWith({ provider: "openai-codex" }, undefined, expect.anything());
      const connect = rows(view.container)[0]?.querySelector("button");
      expect(connect).not.toBeNull();
      await act(async () => connect?.click());

      expect(latestProps()?.models.map((model) => model.model_name)).toEqual(["gpt-5-codex"]);
      expect(save.mock.calls[0]?.[0].models?.default_model_id).toBe("gpt-5-codex");
      expect(selectedId()).toBe("gpt-5-codex");
    } finally { await view.unmount(); }
  });

  it("says a subscription is not importable rather than offering it", async () => {
    providerModelsMock.mockResolvedValue({ models: [], error: "No models are configured for this account.", error_code: null });
    const view = await renderModels();
    try {
      expect(rows(view.container)).toHaveLength(1);
      expect(rows(view.container)[0]?.querySelector("button")).toBeNull();
      expect(rows(view.container)[0]?.textContent).toContain(t("modelRegistry.subscriptionImport.unavailableReason.other"));
      expect(view.container.querySelector(`.mock-list-footer button[aria-label="${t("modelRegistry.subscriptionImport.recheck")}"]`)).not.toBeNull();
    } finally { await view.unmount(); }
  });

  it("does not offer a subscription whose provider already has a model", async () => {
    providerModelsMock.mockResolvedValue({ models: [{ model_name: "gpt-5-codex" }], error: null, error_code: null });
    const view = await mount(documentWith([entry("codex")], "codex"));
    try {
      expect(rows(view.container)).toHaveLength(0);
    } finally { await view.unmount(); }
  });

  describe("selection after a second import", () => {
    const descriptors = [codexDescriptor, claudeDescriptor];
    const base = () => documentWith([entry("codex")], "codex", descriptors);

    type Arrival = "after the save resolves" | "before the save resolves";
    it.each<Arrival>(["after the save resolves", "before the save resolves"])("stays on the imported model when the saved registry returns in a different order %s", async (arrival) => {
      providerModelsMock.mockImplementation(async ({ provider }: { provider: string }) => ({
        models: [{ model_name: provider === "claude-code" ? "claude-sonnet-4-6" : "gpt-5-codex" }], error: null, error_code: null,
      }));
      let release!: () => void;
      const gate = new Promise<void>((resolve) => { release = resolve; });
      let replace!: (settings: DashboardScopedSettingsDocumentView) => void;
      const save = vi.fn(async (patch: ScopedSettingsPatch): Promise<void> => {
        const saved = (patch.models?.models ?? []) as unknown as Entry[];
        // The server returns the registry with the newest model first.
        const reordered = [...saved].reverse();
        const next = documentWith(reordered, patch.models?.default_model_id ?? "", descriptors);
        if (arrival === "before the save resolves") {
          replace(next);
          await gate;
        } else {
          await gate;
          replace(next);
        }
      });
      function Parent() {
        const [settings, setSettings] = useState(base);
        replace = setSettings;
        return sectionFor(settings, { onSaveScopedSettings: save, groups: settings.surfaces[0]?.groups ?? [] });
      }
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createRoot(container);
      try {
        await act(async () => { root.render(<Parent />); });
        const claudeRow = rows(container).find((row) => row.querySelector("strong")?.textContent === t("modelRegistry.subscriptionImport.claudeCodeLabel"));
        expect(claudeRow?.querySelector("button")).not.toBeNull();
        await act(async () => claudeRow?.querySelector("button")?.click());
        expect(save).toHaveBeenCalledTimes(1);
        // The save is still pending here; with "before", its refreshed document has already arrived.
        const pendingProps = latestProps();
        expect(pendingProps?.models[pendingProps?.selectedModelIndex ?? -1]?.model_id).toBe("claude-sonnet-4-6");

        await act(async () => release());
        expect(save).toHaveBeenCalledTimes(1);
        // The refreshed document leads with the new model; the selection is still it.
        expect(modelIds()).toEqual(["claude-sonnet-4-6", "codex"]);
        const props = latestProps();
        expect(props?.models[props?.selectedModelIndex ?? -1]?.model_id).toBe("claude-sonnet-4-6");
        expect(props?.selectedModelIndex).toBe(0);
        expect(props?.defaultModelId).toBe("codex");
      } finally { release(); await act(async () => root.unmount()); container.remove(); }
    });
  });
});
