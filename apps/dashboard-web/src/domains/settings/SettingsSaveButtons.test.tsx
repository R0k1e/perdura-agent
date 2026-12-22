// @vitest-environment jsdom

import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LocalizedSettingsDocument as DashboardScopedSettingsDocumentView,
  LocalizedSettingsField as DashboardScopedSettingsFieldView,
  LocalizedSettingsGroup,
} from "./settingsPresentation";
import { ModelsSection } from "./ModelsSection";
import { ScopedSettingsSection } from "./ScopedSettingsSection";

vi.mock("@/app/noticeStore", () => ({
  useNoticeStore: () => ({
    pushNotice: vi.fn(),
  }),
}));

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    clientFor: () => ({
      url: (path: string) => path,
    }),
    runtime: {
      mode: "desktop",
    },
  }),
}));

vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual<typeof import("@tanstack/react-query")>(
    "@tanstack/react-query",
  );
  return {
    ...actual,
    useQuery: () => ({
      data: null,
      isLoading: false,
    }),
  };
});

vi.mock("@/domains/modelRegistry/ModelRegistryEditor", async () => {
  const actual = await vi.importActual<
    typeof import("@/domains/modelRegistry/ModelRegistryEditor")
  >("@/domains/modelRegistry/ModelRegistryEditor");
  return {
    ...actual,
    ModelRegistryEditor: ({ detailToolbar }: { detailToolbar?: ReactNode }) => (
      <div>
        {detailToolbar}
        Model registry editor
      </div>
    ),
  };
});

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// The timezone/locale/default-model controls render through the shared
// `Select` primitive, which positions its popover through floating-ui
// (observes element size) and scrolls the active option into view on open —
// jsdom implements neither, so both are stubbed here the same way
// ScopedSettingsSection.test.tsx and PluginsRouteView.test.tsx stub them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// A field's id sits on its `Select` trigger; the options live in a
// portal-rendered listbox, each carrying its own value on the DOM.
function openListbox(container: HTMLElement): void {
  const trigger = container.querySelector('[aria-haspopup="listbox"]');
  if (!(trigger instanceof HTMLButtonElement)) {
    throw new Error("Expected a Select trigger button.");
  }
  trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
}

function findOptionByValue(value: string): HTMLButtonElement | undefined {
  return Array.from(document.querySelectorAll<HTMLButtonElement>('[role="option"]')).find(
    (option) => option.dataset.value === value,
  );
}

function findOptionByLabel(text: string): HTMLButtonElement | undefined {
  return Array.from(document.querySelectorAll<HTMLButtonElement>('[role="option"]')).find(
    (option) => option.querySelector(".select-option__label")?.textContent === text,
  );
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

function buildModelsDocument(): DashboardScopedSettingsDocumentView {
  return {
    scope: "instance",
    context_id: null,
    inference_id: null,
    revision: null,
    lineage: [],
    read_only: false,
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
        effective_value: "gpt-5",
        local_value: "gpt-5",
        metadata: null,
      }),
      buildField({
        key: "models.models",
        title: "Registered models",
        description: "Shared registry.",
        section: "models",
        control_kind: "models",
        effective_value: [],
        local_value: [],
        metadata: {
          protocol_details: [],
        },
      }),
    ],
  };
}

describe("settings page-level save buttons", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("removes the header save button from scoped settings sections", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ScopedSettingsSection
          readOnly={false}
          document={{
            scope: "context",
            context_id: "context-123",
            inference_id: null,
            revision: 7,
            lineage: [],
            read_only: false,
            surfaces: [{
              id: "general",
              title: "General",
              groups: [{ id: "profile", title: "Profile", kind: "scoped-fields", field_keys: ["profile.user_timezone"] }],
            }],
            fields: [
              buildField({
                effective_value: "UTC",
                inherited_from: "instance",
                local_value: null,
              }),
            ],
          }}
          onSave={async () => undefined}
          saveLabel="Profile"
          fieldKeys={["profile.user_timezone"]}
          target={{ scope: "context", contextId: "context-123", inferenceId: null }}
        />,
      );
    });

    expect(container.querySelector(".settings-section-action")).toBeNull();
    expect(container.querySelector(".settings-section-head")).toBeNull();
    expect(container.querySelector("h2")).toBeNull();
    expect(container.textContent).not.toContain("Profile");
    expect(container.textContent).not.toContain("Saving");
    const trigger = container.querySelector('[aria-haspopup="listbox"]');
    expect(trigger?.textContent).toBe("UTC (inherit)");

    await act(async () => {
      root.unmount();
    });
  });

  it("labels the Instance profile reset action and submits null", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onSave = vi.fn(async () => undefined);

    await act(async () => {
      root.render(
        <ScopedSettingsSection
          readOnly={false}
          document={{
            scope: "instance",
            context_id: null,
            inference_id: null,
            revision: null,
            lineage: [],
            read_only: false,
            surfaces: [],
            fields: [buildField({
              effective_value: "Asia/Shanghai",
              inherited_from: "instance",
              local_value: "Asia/Shanghai",
            })],
          }}
          fieldKeys={["profile.user_timezone"]}
          onSave={onSave}
          saveLabel="Profile"
          target={{ scope: "instance" }}
        />,
      );
    });

    await act(async () => openListbox(container));
    const resetOption = findOptionByLabel("Use the builtin default");
    expect(resetOption).not.toBeUndefined();
    await act(async () => {
      resetOption?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      resetOption?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await act(async () => undefined);

    expect(onSave).toHaveBeenCalledWith({ profile: { user_timezone: null } });
    await act(async () => root.unmount());
  });

  it("groups execution controls without rendering page-level scope copy", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const fields = [
      buildField({ key: "execution.temperature", section: "execution", title: "Temperature", control_kind: "number" }),
      buildField({ key: "execution.context_budget_measured_factor", section: "execution", title: "Context budget (measured)", control_kind: "number" }),
      buildField({ key: "execution.retry", section: "execution", title: "Retry policy", control_kind: "retry" }),
    ];

    await act(async () => {
      root.render(
        <>
          <ScopedSettingsSection
            readOnly={false}
            document={{ scope: "instance", context_id: null, inference_id: null,
    revision: null,
    lineage: [],
    read_only: false, surfaces: [], fields }}
            fieldKeys={["execution.temperature"]}
            groupTitle="Inference"
            onSave={async () => undefined}
            saveLabel="Execution"
            target={{ scope: "instance" }}
          />
          <ScopedSettingsSection
            readOnly={false}
            document={{ scope: "instance", context_id: null, inference_id: null,
    revision: null,
    lineage: [],
    read_only: false, surfaces: [], fields }}
            fieldKeys={["execution.context_budget_measured_factor"]}
            groupTitle="Context"
            onSave={async () => undefined}
            saveLabel="Execution"
            target={{ scope: "instance" }}
          />
          <ScopedSettingsSection
            readOnly={false}
            document={{ scope: "instance", context_id: null, inference_id: null,
    revision: null,
    lineage: [],
    read_only: false, surfaces: [], fields }}
            fieldKeys={["execution.retry"]}
            groupTitle="Retry policy"
            onSave={async () => undefined}
            saveLabel="Execution"
            target={{ scope: "instance" }}
          />
        </>,
      );
    });

    expect(Array.from(container.querySelectorAll(".settings-group-head h2")).map((heading) => heading.textContent)).toEqual(["Inference", "Context", "Retry policy"]);
    expect(container.textContent).not.toContain("Instance scope");
    expect(container.textContent).not.toContain("Leave this unset");
    await act(async () => root.unmount());
  });

  it("removes the header save button from the models section", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ModelsSection
          onRefreshScopedSettings={async () => { throw new Error("Unexpected descriptor refresh"); }}
          api={{ fetch: vi.fn<typeof fetch>(), rootUrl: () => "", url: (path: string) => path }}
          readOnly={false}
          groups={buildModelsDocument().surfaces[0]?.groups ?? []}
          onSaveScopedSettings={async () => undefined}
          accountUsage={null}
          scopedSettingsDocument={buildModelsDocument()}
          scopedSettingsTarget={{ scope: "instance" }}
          showBackendBlocks
        />,
      );
    });

    expect(container.querySelector(".settings-section-action")).toBeNull();
    expect(container.querySelector(".settings-section-head")).toBeNull();
    expect(container.textContent).not.toContain("Save");

    await act(async () => {
      root.unmount();
    });
  });

  it("shows the inherited effective default model in the owner-scope option label", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onSaveScopedSettings = vi.fn(async () => undefined);
    const ownerGroups: LocalizedSettingsGroup[] = [
      {
        id: "default-model",
        title: "Default model",
        kind: "default-model" as const,
        field_keys: ["models.default_model_id"],
      },
    ];

    await act(async () => {
      root.render(
        <ModelsSection
          onRefreshScopedSettings={async () => { throw new Error("Unexpected descriptor refresh"); }}
          api={{ fetch: vi.fn<typeof fetch>(), rootUrl: () => "", url: (path: string) => path }}
          readOnly={false}
          groups={ownerGroups}
          onSaveScopedSettings={onSaveScopedSettings}
          accountUsage={null}
          scopedSettingsDocument={{
            scope: "context",
            context_id: "context-123",
            inference_id: null,
            revision: 7,
            lineage: [],
            read_only: false,
            surfaces: [{ id: "models", title: "Models", groups: ownerGroups }],
            fields: [
              buildField({
                key: "models.default_model_id",
                title: "Default model",
                description: "Choose the default model.",
                section: "models",
                control_kind: "model_id",
                effective_value: "gpt-5",
                inherited_from: "instance",
                local_value: null,
                metadata: { available_model_ids: ["gpt-5"] },
              }),
            ],
          }}
          scopedSettingsTarget={{ scope: "context", contextId: "context-123", inferenceId: null }}
          showBackendBlocks={false}
        />,
      );
    });

    const trigger = container.querySelector('[aria-haspopup="listbox"]');
    expect(trigger?.textContent).toBe("gpt-5 (inherit)");
    expect(container.textContent).not.toContain("Model registry editor");
    expect(container.textContent).not.toContain("Test");
    expect(container.querySelector('button[aria-label="Remove model"]')).toBeNull();
    // Owner scopes render no registry list at all.
    expect(container.querySelector(".settings-model-list-item")).toBeNull();
    expect(container.textContent).not.toContain("Model registry metadata is unavailable.");

    await act(async () => openListbox(container));
    const gpt5Option = findOptionByValue("gpt-5");
    expect(gpt5Option).not.toBeUndefined();
    await act(async () => {
      gpt5Option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      gpt5Option?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(onSaveScopedSettings).toHaveBeenCalledWith({
      models: { default_model_id: "gpt-5" },
    });

    await act(async () => {
      root.unmount();
    });
  });
});
