// @vitest-environment jsdom

import { createApiClient } from "@/infra/platform/apiClient";
import { act, useState, type ComponentProps } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ProviderDescriptor,
  DashboardModelPriceView,
  DashboardProviderModelsView,
} from "@/generated/ui/schemas";
import {
  ModelRegistryEditor,
  ModelRegistryToolbar,
} from "./ModelRegistryEditor";
import type { ModelRegistryDraft } from "./modelRegistryDraft";
import { modelDiscoveryNotice } from "@/infra/modelDiscoveryNotice";
import { t } from "@/infra/i18n/t";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// The provider / model-name combos portal their listboxes and place them through
// floating-ui, which observes element size; jsdom omits ResizeObserver, so it is
// stubbed and the menu is queried from the document rather than the container.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

let mockProviderModels: DashboardProviderModelsView | undefined;
let mockModelPrice: DashboardModelPriceView | undefined;

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({ api: { url: (path: string) => path } }),
}));

vi.mock("@tanstack/react-query", () => ({
  useQuery: (options: { queryKey: readonly unknown[] }) => ({
    data: options.queryKey.includes("model-price") ? mockModelPrice : mockProviderModels,
  }),
}));

const providerDetails: ProviderDescriptor[] = [
  {
    name: "openai",
    auth_mode: "api_key",
    default_api_base_url: "https://api.openai.com/v1",
    auth_label: "API key",
    auth_copy: "Use a direct HTTPS endpoint and API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "api_key",
  },
  {
    name: "claude-code",
    auth_mode: "local_subscription",
    default_api_base_url: null,
    auth_label: "Auth file",
    auth_copy: "Use a local auth file written by the provider CLI.",
    requires_api_key: false,
    accepts_auth_file: true,
    account_usage_access_mode: "none",
  },
];

function buildDraft(overrides: Partial<ModelRegistryDraft> = {}): ModelRegistryDraft {
  return {
    id: "model-1",
    model_id: "gpt-5.5",
    model_name: "gpt-4.5",
    protocol: "openai",
    api_base: "https://api.openai.com/v1",
    api_key: "",
    api_key_ref: "PERDURA_MODEL_GPT_5_5_API_KEY",
    auth_mode: null,
    auth_file: "",
    args: {},
    stream: true,
    context_window: 0,
    input_price_per_1m: 0,
    output_price_per_1m: 0,
    reasoning_effort: null,
    supports_image_input: null,
    supports_pdf_input: null,
    supports_audio_input: null,
    supports_video_input: null,
    ...overrides,
  };
}

type EditorProps = ComponentProps<typeof ModelRegistryEditor>;

function setInputValue(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function apply(onChange: ReturnType<typeof vi.fn>, call: number, model: ModelRegistryDraft = buildDraft()): ModelRegistryDraft {
  return (onChange.mock.calls[call]?.[1] as (model: ModelRegistryDraft) => ModelRegistryDraft)(model);
}

describe("ModelRegistryEditor", () => {
  let container: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;

  async function renderEditor(overrides: Partial<EditorProps> = {}) {
    await act(async () => {
      root.render(
        <ModelRegistryEditor
          api={createApiClient("https://models.example")}
          duplicateNames={new Set()}
          emptyDetail="Add a model."
          emptyTitle="No models."
          models={[buildDraft()]}
          onAdd={vi.fn()}
          onChange={vi.fn()}
          onSelect={vi.fn()}
          providerDetails={providerDetails}
          providerOptions={providerDetails.map((detail) => detail.name)}
          renderListMeta={() => "Stored key"}
          selectedModelIndex={0}
          {...overrides}
        />,
      );
    });
  }

  const advanced = () => container.querySelector<HTMLDetailsElement>("details.settings-model-advanced");
  const input = (label: string, scope: ParentNode = container) => scope.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`);
  const trigger = (label: string) => container.querySelector<HTMLButtonElement>(`[aria-haspopup="listbox"][aria-label="${label}"]`);
  const chip = (label: string) => container.querySelector<HTMLButtonElement>(`.settings-model-capability[aria-label^="${label}:"]`);

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    mockProviderModels = undefined;
    mockModelPrice = undefined;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    // Select portals its open popover to `#popover-layer-root` outside
    // `container`; a popover left open by one test would leak into the next.
    document.body.innerHTML = "";
  });

  describe("the list", () => {
    it("shows each model's label, default mark and status, and selects on click", async () => {
      const onSelect = vi.fn();
      await renderEditor({
        defaultModelId: "writing",
        models: [buildDraft({ id: "a", model_id: "writing" }), buildDraft({ id: "b", model_id: "other" })],
        modelStatus: (model) => (model.model_id === "other" ? "attention" : "ready"),
        onSelect,
      });

      const rows = [...container.querySelectorAll<HTMLButtonElement>(".settings-model-list-item")];
      expect(rows.map((row) => row.querySelector("strong")?.textContent)).toEqual(["writing", "other"]);
      expect(rows.map((row) => row.querySelector(".settings-model-default-badge")?.textContent ?? null)).toEqual([t("modelRegistry.editor.defaultBadge"), null]);
      expect(rows.map((row) => row.querySelector(".settings-model-status")?.className.includes("is-attention"))).toEqual([false, true]);
      expect(rows[0]?.getAttribute("aria-current")).toBe("true");
      expect(rows[1]?.getAttribute("aria-current")).toBeNull();
      await act(async () => rows[1]?.click());
      expect(onSelect).toHaveBeenCalledWith(1);
    });

    it("offers an add row only with an add pane, and shows the pane in place of the detail while adding", async () => {
      const onAdd = vi.fn();
      await renderEditor({ onAdd });
      expect(container.querySelector(".settings-model-add")).toBeNull();

      await renderEditor({ addPane: <p className="the-add-pane">pane</p>, listFooter: <p className="the-footer">footer</p>, onAdd });
      const add = container.querySelector<HTMLButtonElement>(".settings-model-list-heading .settings-model-add");
      expect(add).not.toBeNull();
      expect(container.querySelector(".settings-model-detail .the-add-pane")).toBeNull();
      expect(container.querySelector(".settings-model-detail .settings-model-fields")).not.toBeNull();
      expect(container.querySelector(".settings-model-list-rail > .the-footer")).not.toBeNull();
      await act(async () => add?.click());
      expect(onAdd).toHaveBeenCalledTimes(1);

      await renderEditor({ adding: true, addPane: <p className="the-add-pane">pane</p>, onAdd });
      expect(container.querySelector(".settings-model-detail .the-add-pane")).not.toBeNull();
      expect(container.querySelector(".settings-model-detail .settings-model-fields")).toBeNull();
      expect(container.querySelector(".settings-model-list-item.is-selected:not(.settings-model-add)")).toBeNull();
      expect(container.querySelector(".settings-model-add.is-selected")).not.toBeNull();
    });

    it("explains an empty registry and an empty selection", async () => {
      await renderEditor({ models: [] });
      expect(container.querySelector(".settings-model-list .settings-empty-note strong")?.textContent).toBe("No models.");
      expect(container.querySelector(".settings-model-detail .settings-empty-note strong")?.textContent).toBe(t("modelRegistry.editor.emptySelectionTitle"));
    });

    it("renders model rows through the shared leaf-card contract", async () => {
      await renderEditor();
      const row = container.querySelector(".settings-model-list-item");
      expect(row?.className).toContain("is-selected");
    });
  });

  describe("one level at a time", () => {
    // What the stylesheet does when the editor's area cannot fit both panes:
    // only the level the reader is on is displayed.
    const oneLevelLayout = `
      .settings-model-editor[data-detail-open="false"] > .rail-detail-pane--detail,
      .settings-model-editor[data-detail-open="true"] > .rail-detail-pane--rail { display: none; }`;
    const models = [buildDraft({ id: "a", model_id: "writing" }), buildDraft({ id: "b", model_id: "review" }), buildDraft({ id: "c", model_id: "fast" })];

    function Browsing({ adding: startAdding = false }: { adding?: boolean }) {
      const [selected, setSelected] = useState(0);
      const [adding, setAdding] = useState(startAdding);
      return (
        <ModelRegistryEditor
          adding={adding}
          addPane={<h3 tabIndex={-1}>Add a model</h3>}
          api={createApiClient("https://models.example")}
          detailToolbar={<h3 tabIndex={-1}>{models[selected]?.model_id}</h3>}
          duplicateNames={new Set()}
          emptyDetail=""
          emptyTitle="No models."
          models={models}
          onAdd={() => setAdding(true)}
          onChange={vi.fn()}
          onSelect={(index) => { setSelected(index); setAdding(false); }}
          providerDetails={providerDetails}
          providerOptions={providerDetails.map((detail) => detail.name)}
          renderListMeta={() => "Stored key"}
          selectedModelIndex={selected}
        />
      );
    }

    async function browse(layout: string | null, props: { adding?: boolean } = {}) {
      if (layout !== null) {
        const style = document.createElement("style");
        style.textContent = layout;
        document.head.appendChild(style);
      }
      await act(async () => root.render(<Browsing {...props} />));
    }

    const shown = (selector: string) => {
      const element = container.querySelector<HTMLElement>(selector);
      return element !== null && getComputedStyle(element).display !== "none";
    };
    const row = (modelId: string) => [...container.querySelectorAll<HTMLButtonElement>(".settings-model-list-item")].find((item) => item.querySelector("strong")?.textContent === modelId);
    const back = () => [...container.querySelectorAll<HTMLButtonElement>(".settings-model-detail button")].find((button) => button.textContent === t("settings.modelsSection.modelsHeading"));

    afterEach(() => {
      document.head.querySelectorAll("style").forEach((style) => style.remove());
    });

    it("marks every row as leading somewhere and starts on the list", async () => {
      await browse(oneLevelLayout);
      expect(container.querySelectorAll(".settings-model-list-item .settings-model-list-chevron")).toHaveLength(3);
      expect(shown(".settings-model-list-rail")).toBe(true);
      expect(shown(".settings-model-detail")).toBe(false);
    });

    it("opens the chosen model on its heading and returns to its row", async () => {
      await browse(oneLevelLayout);
      await act(async () => { row("review")?.focus(); row("review")?.click(); });

      expect(shown(".settings-model-list-rail")).toBe(false);
      expect(shown(".settings-model-detail")).toBe(true);
      expect(document.activeElement?.tagName).toBe("H3");
      expect(document.activeElement?.textContent).toBe("review");

      await act(async () => back()?.click());
      expect(shown(".settings-model-list-rail")).toBe(true);
      expect(shown(".settings-model-detail")).toBe(false);
      expect(document.activeElement).toBe(row("review"));
      expect(row("review")?.getAttribute("aria-current")).toBe("true");
    });

    it("opens the add form on its heading and returns to Add", async () => {
      await browse(oneLevelLayout);
      const add = container.querySelector<HTMLButtonElement>(".settings-model-add");
      await act(async () => { add?.focus(); add?.click(); });

      expect(shown(".settings-model-detail")).toBe(true);
      expect(document.activeElement?.textContent).toBe("Add a model");

      await act(async () => back()?.click());
      expect(shown(".settings-model-list-rail")).toBe(true);
      expect(document.activeElement).toBe(container.querySelector(".settings-model-add"));
    });

    it("keeps focus on the chosen row when list and detail are side by side", async () => {
      await browse(null);
      await act(async () => { row("fast")?.focus(); row("fast")?.click(); });

      expect(shown(".settings-model-list-rail")).toBe(true);
      expect(container.querySelector(".settings-model-detail h3")?.textContent).toBe("fast");
      expect(document.activeElement).toBe(row("fast"));
    });
  });

  describe("the detail", () => {
    it("leads with name, model ID, key, context window and reasoning effort, and holds every other field under a closed Advanced", async () => {
      await renderEditor();

      const panel = advanced();
      expect(panel).not.toBeNull();
      expect(panel?.open).toBe(false);
      const lead = container.querySelector(".settings-model-detail > .settings-model-fields");
      expect(input(t("modelRegistry.editor.modelNameAriaLabel"), lead as ParentNode)).not.toBeNull();
      expect(lead?.querySelector('input[type="password"]')).not.toBeNull();
      expect(lead?.querySelector('input[type="number"]')).not.toBeNull();
      expect(lead?.querySelector(`[aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.reasoningEffortLabel")}"]`)).not.toBeNull();
      // The model ID is in the lead; what only a few people change is not.
      expect(input(t("modelRegistry.editor.modelIdLabel"), lead as ParentNode)).not.toBeNull();
      expect(input(t("modelRegistry.editor.apiBaseLabel"), lead as ParentNode)).toBeNull();
      expect(lead?.querySelector(`[aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`)).toBeNull();
      expect(lead?.querySelector('[role="switch"]')).toBeNull();
      expect(lead?.querySelector(".settings-model-capability")).toBeNull();
      expect(lead?.textContent).toContain("PERDURA_MODEL_GPT_5_5_API_KEY");

      // Every other field is present inside Advanced.
      expect(panel?.querySelector(`[aria-haspopup="listbox"][aria-label="${t("modelRegistry.editor.providerLabel")}"]`)).not.toBeNull();
      expect(input(t("modelRegistry.editor.apiBaseLabel"), panel as ParentNode)).not.toBeNull();
      expect(panel?.querySelectorAll(".settings-model-capability")).toHaveLength(4);
      expect(panel?.querySelector(".settings-model-price-pair")).not.toBeNull();
      expect(panel?.querySelector('input[role="switch"]')).not.toBeNull();
      expect(panel?.querySelector(".settings-kv-row, .settings-list-editor")).not.toBeNull();
    });

    it("shows the auth file instead of the key and API base for a provider that accepts one", async () => {
      await renderEditor({ models: [buildDraft({ protocol: "claude-code" })] });

      const panel = advanced() as ParentNode;
      expect(input(t("modelRegistry.editor.authFileLabel"), panel)).not.toBeNull();
      expect(input(t("modelRegistry.editor.apiBaseLabel"))).toBeNull();
      expect(container.querySelector('input[type="password"]')).toBeNull();
      expect(container.querySelector(".settings-model-auth")).not.toBeNull();
    });

    it("marks a signed-in local login", async () => {
      await renderEditor({ authSignedIn: true, models: [buildDraft({ protocol: "claude-code" })] });
      expect(container.querySelector(".settings-model-auth .status-ok")).not.toBeNull();
    });

    it("uses the selected provider default API base as the empty-field placeholder", async () => {
      await renderEditor({ models: [buildDraft({ api_base: "" })] });

      const apiBaseInput = input(t("modelRegistry.editor.apiBaseLabel"));
      expect(apiBaseInput?.placeholder).toBe("https://api.openai.com/v1");
      expect(apiBaseInput?.closest(".settings-mini-field")?.querySelector("small.settings-hint")?.textContent).toContain("https://api.openai.com/v1");
    });

    it("shows provider model discovery notices above the fields", async () => {
      mockProviderModels = { provider: "openai", models: [], source: "unavailable", error: "Model discovery unavailable." };
      await renderEditor();

      const notice = container.querySelector(".settings-model-detail-notice");
      const fields = container.querySelector(".settings-model-fields");
      expect(notice?.textContent).toBe(modelDiscoveryNotice({ error: "Model discovery unavailable.", errorCode: null }));
      expect(Boolean(notice?.compareDocumentPosition(fields as Node) ?? 0 & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
      expect(input(t("modelRegistry.editor.modelNameAriaLabel"))?.parentElement?.contains(notice)).toBe(false);
    });

    it("renders the detail head and content slots in the detail", async () => {
      await renderEditor({ detailToolbar: <span className="the-head">head</span>, detailContent: <span className="the-content">content</span> });
      expect(container.querySelector(".settings-model-detail-head .the-head")).not.toBeNull();
      expect(container.querySelector(".settings-model-detail .the-content")).not.toBeNull();
    });
  });

  describe("every field stays editable", () => {
    it("commits text edits on blur for a plain field under Advanced", async () => {
      const onCommit = vi.fn();
      const onChange = vi.fn();
      await renderEditor({ onChange, onCommit });

      const modelId = input(t("modelRegistry.editor.modelIdLabel"));
      await act(async () => {
        modelId?.focus();
        if (modelId !== null) setInputValue(modelId, "gpt-5.4");
        modelId?.blur();
      });

      expect(apply(onChange, 0).model_id).toBe("gpt-5.4");
      expect(onCommit).toHaveBeenCalledTimes(1);
    });

    it("edits the API base, key and auth file", async () => {
      const onChange = vi.fn();
      await renderEditor({ onChange });
      await act(async () => setInputValue(input(t("modelRegistry.editor.apiBaseLabel")) as HTMLInputElement, "https://example.test/v1"));
      await act(async () => setInputValue(input(t("modelRegistry.editor.apiKeyLabel")) as HTMLInputElement, "sk-new"));
      expect(apply(onChange, 0).api_base).toBe("https://example.test/v1");
      expect(apply(onChange, 1).api_key).toBe("sk-new");

      const onAuth = vi.fn();
      await renderEditor({ models: [buildDraft({ protocol: "claude-code" })], onChange: onAuth });
      await act(async () => setInputValue(input(t("modelRegistry.editor.authFileLabel")) as HTMLInputElement, "/tmp/auth.json"));
      expect(apply(onAuth, 0).auth_file).toBe("/tmp/auth.json");
    });

    it("edits the context window as a number", async () => {
      const onChange = vi.fn();
      await renderEditor({ onChange });
      const numbers = [...container.querySelectorAll<HTMLInputElement>('input[type="number"]')];
      expect(numbers).toHaveLength(1);
      await act(async () => setInputValue(numbers[0] as HTMLInputElement, "128000"));
      expect(apply(onChange, 0).context_window).toBe(128000);
    });

    describe("prices", () => {
      const subscriptionModel = () => buildDraft({ protocol: "claude-code", model_name: "claude-sonnet-4-5" });
      const priced = (model: ModelRegistryDraft) => [model.input_price_per_1m, model.output_price_per_1m];

      it("shows an API model's table price read-only", async () => {
        mockModelPrice = { provider: "openai", model_name: "gpt-4.5", price: { input_per_1m: 2.5, output_per_1m: 10 } };
        await renderEditor();
        const pair = container.querySelector(".settings-model-price-pair");
        expect(pair?.querySelectorAll("input")).toHaveLength(0);
        expect([...(pair?.querySelectorAll("output") ?? [])].map((node) => node.textContent)).toEqual(["$2.5", "$10"]);
        expect(container.textContent).toContain(t("modelRegistry.editor.priceAutomatic"));
      });

      it("says the cost is unknown for an API model the table lacks", async () => {
        mockModelPrice = { provider: "openai", model_name: "gpt-4.5", price: null };
        await renderEditor();
        expect(container.querySelector(".settings-model-price-pair output")).toBeNull();
        expect(container.textContent).toContain(t("modelRegistry.editor.priceUnknown"));
      });

      it("prefills an unpriced subscription model with the table price, once, and keeps it editable", async () => {
        mockModelPrice = { provider: "claude-code", model_name: "claude-sonnet-4-5", price: { input_per_1m: 3, output_per_1m: 15 } };
        const onChange = vi.fn();
        await renderEditor({ models: [subscriptionModel()], onChange });
        expect(onChange).toHaveBeenCalledTimes(1);
        expect(priced(apply(onChange, 0, subscriptionModel()))).toEqual([3, 15]);
        const pair = container.querySelector(".settings-model-price-pair");
        expect(pair?.querySelectorAll("input[type='number']")).toHaveLength(2);
        expect(container.textContent).toContain(t("modelRegistry.editor.priceEstimated"));
      });

      it("keeps a price the person already stored", async () => {
        mockModelPrice = { provider: "claude-code", model_name: "claude-sonnet-4-5", price: { input_per_1m: 3, output_per_1m: 15 } };
        const onChange = vi.fn();
        const stored = { ...subscriptionModel(), input_price_per_1m: 1, output_price_per_1m: 2 };
        await renderEditor({ models: [stored], onChange });
        expect(onChange).not.toHaveBeenCalled();
        expect(priced(stored)).toEqual([1, 2]);
      });

      it("leaves a subscription model the table lacks empty and says no cost is estimated", async () => {
        mockModelPrice = { provider: "claude-code", model_name: "claude-sonnet-4-5", price: null };
        const onChange = vi.fn();
        await renderEditor({ models: [subscriptionModel()], onChange });
        expect(onChange).not.toHaveBeenCalled();
        expect(container.textContent).toContain(t("modelRegistry.editor.priceNotEstimated"));
      });

      it("stores an edited subscription price", async () => {
        const onChange = vi.fn();
        await renderEditor({ models: [subscriptionModel()], onChange });
        const [inputPrice, outputPrice] = [...container.querySelectorAll<HTMLInputElement>(".settings-model-price-pair input[type='number']")];
        await act(async () => setInputValue(inputPrice as HTMLInputElement, "1.5"));
        await act(async () => setInputValue(outputPrice as HTMLInputElement, "7"));
        expect(apply(onChange, 0, subscriptionModel()).input_price_per_1m).toBe(1.5);
        expect(apply(onChange, 1, subscriptionModel()).output_price_per_1m).toBe(7);
      });
    });

    describe("the auth file placeholder", () => {
      const subscriptionModel = () => buildDraft({ protocol: "claude-code" });
      const placeholder = () => input(t("modelRegistry.editor.authFileLabel"))?.placeholder;

      it("names the Keychain when the Host reads the login there", async () => {
        mockProviderModels = { provider: "claude-code", models: [], source: "dynamic", default_auth_source: "keychain", default_auth_path: "/home/u/.claude/.credentials.json" };
        await renderEditor({ models: [subscriptionModel()] });
        expect(placeholder()).toBe(t("modelRegistry.editor.authFilePlaceholderKeychain"));
      });

      it("shows the file the Host reads the login from", async () => {
        mockProviderModels = { provider: "claude-code", models: [], source: "dynamic", default_auth_source: "file", default_auth_path: "/home/u/.codex/auth.json" };
        await renderEditor({ models: [subscriptionModel()] });
        expect(placeholder()).toBe("/home/u/.codex/auth.json");
      });

      it("falls back to a generic hint when the Host reports no source", async () => {
        await renderEditor({ models: [subscriptionModel()] });
        expect(placeholder()).toBe(t("modelRegistry.editor.authFilePlaceholder"));
      });

      it("sits under Advanced", async () => {
        await renderEditor({ models: [subscriptionModel()] });
        expect(input(t("modelRegistry.editor.authFileLabel"), advanced() as ParentNode)).not.toBeNull();
      });
    });

    it("toggles streaming and commits", async () => {
      const onCommit = vi.fn();
      // A stateful parent, so the switch is observed through a real update.
      function Harness() {
        const [models, setModels] = useState([buildDraft()]);
        return <ModelRegistryEditor
          api={createApiClient("https://models.example")} duplicateNames={new Set()} emptyDetail="" emptyTitle=""
          models={models} onAdd={vi.fn()} onCommit={onCommit} onSelect={vi.fn()}
          onChange={(index, updater) => setModels((current) => current.map((model, at) => (at === index ? updater(model) : model)))}
          providerDetails={providerDetails} providerOptions={["openai"]} renderListMeta={() => ""} selectedModelIndex={0}
        />;
      }
      await act(async () => root.render(<Harness />));

      const stream = () => container.querySelector<HTMLInputElement>('input[role="switch"]');
      expect(stream()?.checked).toBe(true);
      await act(async () => stream()?.click());
      expect(stream()?.checked).toBe(false);
      await act(async () => stream()?.click());
      expect(stream()?.checked).toBe(true);
      expect(onCommit).toHaveBeenCalledTimes(2);
    });

    it("adds, edits and removes request parameters", async () => {
      const onChange = vi.fn();
      await renderEditor({ onChange, models: [buildDraft({ args: { temperature: "0.2" } })] });

      const rows = container.querySelectorAll(".settings-kv-row");
      expect(rows).toHaveLength(1);
      const [key, value] = [...(rows[0]?.querySelectorAll("input") ?? [])];
      await act(async () => setInputValue(value as HTMLInputElement, "0.9"));
      expect(apply(onChange, 0).args).toEqual({ temperature: "0.9" });
      await act(async () => setInputValue(key as HTMLInputElement, "top_p"));
      expect(apply(onChange, 1).args).toEqual({ top_p: "0.2" });
      await act(async () => rows[0]?.querySelector("button")?.click());
      expect(apply(onChange, 2).args).toEqual({});
      const add = [...container.querySelectorAll("button")].find((button) => button.textContent === t("modelRegistry.editor.addParameter"));
      await act(async () => add?.click());
      expect(apply(onChange, 3).args).toEqual({ temperature: "0.2", "": "" });
    });

    it("cycles an input type from unspecified to yes to no and back", async () => {
      const onChange = vi.fn();
      const onCommit = vi.fn();
      const label = t("modelRegistry.editor.supportsImageInputLabel");
      const cycle = [
        [null, "is-unspecified", true],
        [true, "is-yes", false],
        [false, "is-no", null],
      ] as const;
      for (const [index, [current, stateClass, next]] of cycle.entries()) {
        onChange.mockClear();
        await renderEditor({ models: [buildDraft({ supports_image_input: current })], onChange, onCommit });
        expect(chip(label)?.className).toContain(stateClass);
        await act(async () => chip(label)?.click());
        expect(apply(onChange, 0).supports_image_input).toBe(next);
        expect(onCommit).toHaveBeenCalledTimes(index + 1);
      }
      // The three states read differently to a person, not only by color.
      const states = new Set<string | null>();
      for (const current of [null, true, false] as const) {
        await renderEditor({ models: [buildDraft({ supports_image_input: current })] });
        states.add(chip(label)?.getAttribute("aria-label") ?? null);
      }
      expect(states.size).toBe(3);
    });

    it("leaves the other input types untouched when one changes", async () => {
      const onChange = vi.fn();
      await renderEditor({ onChange });
      await act(async () => chip(t("modelRegistry.editor.supportsPdfInputLabel"))?.click());
      expect(apply(onChange, 0)).toMatchObject({ supports_pdf_input: true, supports_image_input: null, supports_audio_input: null, supports_video_input: null });
    });

    it("commits the provider change immediately and routes it through onProviderChange", async () => {
      const onChange = vi.fn();
      const onCommit = vi.fn();
      const onProviderChange = vi.fn((model: ModelRegistryDraft, provider: string) => ({ ...model, protocol: provider, api_base: "" }));
      await renderEditor({ onChange, onCommit, onProviderChange });

      await act(async () => trigger(t("modelRegistry.editor.providerLabel"))?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      const option = [...document.querySelectorAll('[role="option"]')].find((candidate) => candidate.textContent === t("modelRegistry.subscriptionImport.claudeCodeLabel"));
      await act(async () => {
        option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
        option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });

      expect(apply(onChange, 0)).toMatchObject({ protocol: "claude-code", api_base: "" });
      expect(onProviderChange).toHaveBeenCalledWith(expect.objectContaining({ protocol: "openai" }), "claude-code", expect.objectContaining({ name: "claude-code" }));
      expect(onCommit).toHaveBeenCalledTimes(1);
    });
  });

  describe("model name", () => {
    const names = [
      { model_name: "claude-opus-4-8", display_name: "Claude Opus 4.8", supported_efforts: [] },
      { model_name: "claude-sonnet-4-8", display_name: "Claude Sonnet 4.8", supported_efforts: [] },
    ];
    const optionTexts = () => [...document.querySelectorAll('[role="listbox"] [role="option"]')].map((option) => option.textContent);
    const key = (target: Element | null | undefined, name: string) => target?.dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }));

    it("is free text and the provider is a closed-set select", async () => {
      mockProviderModels = { provider: "openai", models: [{ model_name: "gpt-4.5", display_name: "GPT-4.5", supported_efforts: [] }], source: "dynamic", error: null };
      await renderEditor();

      const nameInput = input(t("modelRegistry.editor.modelNameAriaLabel"));
      await act(async () => nameInput?.focus());
      expect(document.querySelector('[role="listbox"]')).not.toBeNull();
      expect(nameInput?.readOnly).toBe(false);
      expect(nameInput?.disabled).toBe(false);

      await act(async () => trigger(t("modelRegistry.editor.providerLabel"))?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      expect(document.querySelector('[role="listbox"]')).not.toBeNull();
    });

    it("opens to every candidate, with the current one highlighted, even when a name is already filled in", async () => {
      mockProviderModels = { provider: "claude-code", models: names, source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ model_name: "claude-sonnet-4-8", protocol: "claude-code" })] });

      expect(document.querySelector('[role="listbox"]')).toBeNull();
      await act(async () => input(t("modelRegistry.editor.modelNameAriaLabel"))?.focus());
      expect(optionTexts()).toEqual(["Claude Opus 4.8claude-opus-4-8", "Claude Sonnet 4.8claude-sonnet-4-8"]);
      expect(document.querySelector('[role="option"][aria-selected="true"]')?.getAttribute("data-value")).toBe("claude-sonnet-4-8");
    });

    it("opens from the chevron and narrows only once the person types", async () => {
      mockProviderModels = { provider: "claude-code", models: names, source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ model_name: "claude-sonnet-4-8", protocol: "claude-code" })] });

      await act(async () => (container.querySelector(`button[aria-label="${t("modelRegistry.editor.modelNameToggle")}"]`) as HTMLButtonElement).click());
      expect(optionTexts()).toHaveLength(2);

      await act(async () => setInputValue(input(t("modelRegistry.editor.modelNameAriaLabel")) as HTMLInputElement, "opus"));
      expect(optionTexts().filter((text) => text?.includes("claude-opus-4-8"))).toHaveLength(1);
      expect(optionTexts().some((text) => text?.includes("claude-sonnet-4-8"))).toBe(false);
    });

    it("offers a typed name that is not in the list as a custom entry and picks it with Enter", async () => {
      mockProviderModels = { provider: "claude-code", models: names, source: "dynamic", error: null };
      const onChange = vi.fn();
      const onCommit = vi.fn();
      await renderEditor({ models: [buildDraft({ protocol: "claude-code" })], onChange, onCommit });
      const nameInput = input(t("modelRegistry.editor.modelNameAriaLabel")) as HTMLInputElement;

      await act(async () => {
        nameInput.focus();
        setInputValue(nameInput, "my-private-model");
      });
      expect(optionTexts()).toEqual([t("modelRegistry.editor.modelNameUseCustom", { value: "my-private-model" })]);
      expect(apply(onChange, 0).model_name).toBe("my-private-model");

      await act(async () => key(nameInput, "Enter"));
      expect(onCommit).toHaveBeenCalledTimes(1);
      expect(document.querySelector('[role="listbox"]')).toBeNull();
    });

    it("moves through the list with the arrow keys and picks with Enter", async () => {
      mockProviderModels = { provider: "claude-code", models: names, source: "dynamic", error: null };
      const onChange = vi.fn();
      await renderEditor({ models: [buildDraft({ model_name: "", protocol: "claude-code" })], onChange });
      const nameInput = input(t("modelRegistry.editor.modelNameAriaLabel")) as HTMLInputElement;

      await act(async () => nameInput.focus());
      await act(async () => key(nameInput, "ArrowDown"));
      await act(async () => key(nameInput, "Enter"));

      expect(apply(onChange, 0, buildDraft({ model_name: "" })).model_name).toBe("claude-sonnet-4-8");
      expect(document.querySelector('[role="listbox"]')).toBeNull();
    });

    it("picks a candidate by click and closes the list", async () => {
      mockProviderModels = { provider: "claude-code", models: names, source: "dynamic", error: null };
      const onChange = vi.fn();
      await renderEditor({ models: [buildDraft({ model_name: "", protocol: "claude-code" })], onChange });

      await act(async () => input(t("modelRegistry.editor.modelNameAriaLabel"))?.focus());
      await act(async () => (document.querySelectorAll('[role="option"]')[1] as HTMLButtonElement).click());

      expect(onChange).toHaveBeenCalledTimes(1);
      expect(apply(onChange, 0, buildDraft({ model_name: "" })).model_name).toBe("claude-sonnet-4-8");
      expect(document.querySelector('[role="listbox"]')).toBeNull();
    });

    it("says so when discovery found nothing and still lets a name be typed", async () => {
      mockProviderModels = { provider: "claude-code", models: [], source: "unavailable", error: "Subscription token unavailable; log in, then refresh." };
      await renderEditor({ models: [buildDraft({ protocol: "claude-code" })] });

      await act(async () => input(t("modelRegistry.editor.modelNameAriaLabel"))?.focus());
      const status = document.querySelector('[role="listbox"] [role="status"]');
      expect(status?.textContent).toBe(modelDiscoveryNotice({ error: "Subscription token unavailable; log in, then refresh.", errorCode: null }));
      expect(input(t("modelRegistry.editor.modelNameAriaLabel"))?.disabled).toBe(false);
      expect(container.querySelector(".settings-model-detail-notice")?.textContent).toBe(
        modelDiscoveryNotice({ error: "Subscription token unavailable; log in, then refresh.", errorCode: null }),
      );
    });

    it("names a rejected login instead of a generic unavailable catalog", async () => {
      mockProviderModels = { provider: "openai-codex", models: [], source: "unavailable", error: "Subscription credentials unavailable.", error_code: "authentication_failed" };
      await renderEditor({ models: [buildDraft({ protocol: "openai-codex", model_name: "gpt-5.5" })] });

      const expected = modelDiscoveryNotice({ error: "Subscription credentials unavailable.", errorCode: "authentication_failed" });
      const generic = modelDiscoveryNotice({ error: "Subscription credentials unavailable.", errorCode: null });
      expect(container.querySelector(".settings-model-detail-notice")?.textContent).toBe(expected);
      expect(expected).not.toBe(generic);
    });

    it("preserves an unclassified provider error", async () => {
      mockProviderModels = { provider: "openai", models: [], source: "unavailable", error: "Provider returned HTTP 503." };
      await renderEditor();
      expect(container.querySelector(".settings-model-detail-notice")?.textContent).toContain("Provider returned HTTP 503.");
    });
  });

  describe("reasoning effort", () => {
    const effortTrigger = () => trigger(t("modelRegistry.editor.reasoningEffortLabel"));

    it("commits a chosen effort immediately", async () => {
      const onChange = vi.fn();
      const onCommit = vi.fn();
      mockProviderModels = { provider: "openai", models: [{ model_name: "gpt-4.5", display_name: "GPT-4.5", supported_efforts: ["low", "medium", "high"] }], source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ reasoning_effort: "low" })], onChange, onCommit });

      await act(async () => effortTrigger()?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      const high = [...document.querySelectorAll('[role="option"]')].find((candidate) => candidate.textContent === "high");
      await act(async () => {
        high?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
        high?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });

      expect(apply(onChange, 0).reasoning_effort).toBe("high");
      expect(onCommit).toHaveBeenCalledTimes(1);
    });

    it("is scoped to the selected model's efforts", async () => {
      mockProviderModels = { provider: "claude-code", models: [{ model_name: "claude-opus-4-8", display_name: "Claude Opus 4.8", supported_efforts: ["low", "high", "xhigh"] }], source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ protocol: "claude-code", model_name: "claude-opus-4-8" })] });

      await act(async () => effortTrigger()?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
      expect([...document.querySelectorAll('[role="option"]')].map((option) => option.textContent)).toEqual([
        t("modelRegistry.editor.reasoningEffortDefault"), "low", "high", "xhigh",
      ]);
    });

    it("stays visible and explains when the provider exposes no efforts", async () => {
      mockProviderModels = { provider: "claude-code", models: [{ model_name: "claude-haiku-4-5", display_name: "Claude Haiku 4.5", supported_efforts: [] }], source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ protocol: "claude-code", model_name: "claude-haiku-4-5" })] });

      expect(effortTrigger()?.disabled).toBe(true);
      expect(container.querySelector(".settings-model-fields small.settings-hint")?.textContent).toBe(t("modelRegistry.editor.reasoningEffortUnavailable"));
    });

    it("keeps a saved effort visible and reports when discovery has no exact model match", async () => {
      mockProviderModels = { provider: "openai", models: [{ model_name: "gpt-5.6", display_name: "GPT-5.6", supported_efforts: ["low", "high"] }], source: "dynamic", error: null };
      await renderEditor({ models: [buildDraft({ reasoning_effort: "xhigh" })] });

      expect(effortTrigger()?.disabled).toBe(true);
      expect(effortTrigger()?.textContent).toBe("xhigh");
      expect([...container.querySelectorAll(".settings-model-fields small.settings-hint")].map((hint) => hint.textContent)).toContain(t("modelRegistry.editor.reasoningEffortModelNotFound"));
    });
  });
});

describe("ModelRegistryToolbar", () => {
  it("keeps the default-model label and select in one shared toolbar", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onDefaultModelChange = vi.fn();

    await act(async () => {
      root.render(
        <ModelRegistryToolbar
          defaultModelLabel="Default model"
          defaultModelOptions={[
            { label: "GPT-5.5", value: "gpt-5.5" },
            { label: "GPT-5.4", value: "gpt-5.4" },
          ]}
          defaultModelValue="gpt-5.5"
          onDefaultModelChange={onDefaultModelChange}
        />,
      );
    });

    const toolbar = container.querySelector(".model-registry-detail-toolbar");
    const defaultControl = toolbar?.querySelector(".model-registry-default-control");
    expect(Array.from(defaultControl?.children ?? []).map((child) => child.tagName)).toEqual(["SPAN", "DIV"]);
    expect(defaultControl?.querySelector(".labeled-select-field")).toBeNull();
    expect(toolbar?.textContent).toContain("Default model");
    expect(toolbar?.textContent).toContain("GPT-5.5");

    const selectTrigger = toolbar?.querySelector('[aria-haspopup="listbox"]');
    await act(async () => selectTrigger?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    const option = [...document.querySelectorAll('[role="option"]')].find((candidate) => candidate.textContent === "GPT-5.4");
    await act(async () => {
      option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(onDefaultModelChange).toHaveBeenCalledWith("gpt-5.4");
    document.body.innerHTML = "";
  });
});
