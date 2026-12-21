// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { LocalizedSettingsGroup as DashboardSettingsGroupView } from "./settingsPresentation";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SecretsSection } from "./SecretsSection";

const invalidateQueriesMock = vi.fn(async () => undefined);
const decideInstanceSecretMock = vi.fn<
  (key: string, payload: unknown) => Promise<unknown>
>(async () => undefined);
const decideContextSecretMock = vi.fn<(contextId: string, key: string, payload: unknown) => Promise<void>>(async () => undefined);
const testApi = { fetch: vi.fn<typeof fetch>(), rootUrl: () => "", url: (path: string) => path };

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      url: (path: string) => path,
      fetch: vi.fn(),
    },
  }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    activeConnection: {
      id: "backend-1",
    },
  }),
}));

vi.mock("@/generated/ui/client", () => ({
  decideInstanceSecretEndpointUiApiV1SettingsInstanceSecretsKeyPatch: (
    key: string,
    payload: unknown,
  ) => decideInstanceSecretMock(key, payload),
  decideContextSecretEndpointUiApiV1ContextsContextIdSecretsKeyPatch: (contextId: string, key: string, payload: unknown) => decideContextSecretMock(contextId, key, payload),
}));

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function renderSecretsSection() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const queryClient = new QueryClient();
  queryClient.invalidateQueries = invalidateQueriesMock;
  return { container, queryClient, root };
}

const SECRET_GROUPS: DashboardSettingsGroupView[] = [
  { id: "add-secret", title: "Add secret", kind: "add-secret", field_keys: [] },
  { id: "stored-secrets", title: "Stored secrets", kind: "stored-secrets", field_keys: ["secrets.locators"] },
];

describe("SecretsSection", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    invalidateQueriesMock.mockClear();
    decideInstanceSecretMock.mockClear();
    decideContextSecretMock.mockClear();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("removes unrelated header buttons from the secrets page", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly={false}
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "instance",
              context_id: null,
              inference_id: null,
              revision: null,
              lineage: [],
              read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [],
            }}
          />
        </QueryClientProvider>,
      );
    });

    expect(container.querySelector(".settings-section-action")).toBeNull();
    expect(container.querySelector(".settings-section-head")).toBeNull();
    expect([...container.querySelectorAll("h2")].map(heading => heading.textContent)).toEqual(["Stored secrets"]);
    expect(container.textContent).not.toContain("Models");
    expect(container.textContent).not.toContain("Plugins");
    expect(container.textContent).not.toContain("Setup");

    await act(async () => {
      root.unmount();
    });
  });

  it("merges the add-secret and stored-secrets groups into a single entry with one add affordance", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly={false}
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "instance",
              context_id: null,
              inference_id: null,
              revision: null,
              lineage: [],
              read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [],
            }}
          />
        </QueryClientProvider>,
      );
    });

    // One settings group, not two side-by-side sections — the add form lives
    // behind the list's own plus-icon entry rather than a heading of its own.
    expect(container.querySelectorAll(".settings-group")).toHaveLength(1);
    expect(container.querySelectorAll("h2")).toHaveLength(1);
    expect(container.querySelector("h2")?.textContent).toBe("Stored secrets");
    const addButton = container.querySelector('button[aria-label="Add secret"]');
    expect(addButton).not.toBeNull();
    expect(container.querySelector('input[type="text"]')).toBeNull();
    expect(container.querySelector('input[type="password"]')).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("hides the add affordance and its heading in read-only mode, keeping only the reason as a note", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "instance",
              context_id: null,
              inference_id: null,
              revision: null,
              lineage: [],
              read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [],
            }}
          />
        </QueryClientProvider>,
      );
    });

    expect(container.querySelectorAll(".settings-group")).toHaveLength(1);
    expect(container.querySelectorAll("h2")).toHaveLength(1);
    expect(container.querySelector("h2")?.textContent).toBe("Stored secrets");
    expect(container.querySelector('button[aria-label="Add secret"]')).toBeNull();
    // The "Add secret" heading is gone, but the reason there is no add
    // affordance still reads as a note inside the one remaining group.
    expect(container.textContent).toContain(
      "This configuration is read only. Its secret bindings can be inspected but not changed.",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("lets the user add a secret from the secrets page", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly={false}
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "instance",
              context_id: null,
              inference_id: null,
              revision: null,
              lineage: [],
              read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [],
            }}
          />
        </QueryClientProvider>,
      );
    });

    const addToggle = container.querySelector('button[aria-label="Add secret"]');
    if (!(addToggle instanceof HTMLButtonElement)) {
      throw new Error("Expected the add-secret plus button.");
    }
    await act(async () => {
      addToggle.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    const keyInput = container.querySelector('input[type="text"]') as HTMLInputElement | null;
    const valueInput = container.querySelector(
      'input[type="password"]',
    ) as HTMLInputElement | null;
    const initialAddButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent?.includes("Add secret"),
    ) as HTMLButtonElement | undefined;

    expect(keyInput).not.toBeNull();
    expect(valueInput).not.toBeNull();
    expect(initialAddButton).toBeDefined();

    await act(async () => {
      const setInputValue = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "value",
      )?.set;
      setInputValue?.call(keyInput, "OPENAI_API_KEY");
      keyInput?.dispatchEvent(new Event("input", { bubbles: true }));
      keyInput?.dispatchEvent(new Event("change", { bubbles: true }));
      setInputValue?.call(valueInput, "secret-value");
      valueInput?.dispatchEvent(new Event("input", { bubbles: true }));
      valueInput?.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const enabledAddButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent?.includes("Add secret"),
    ) as HTMLButtonElement | undefined;
    expect(enabledAddButton?.disabled).toBe(false);

    await act(async () => {
      const addButton = Array.from(container.querySelectorAll("button")).find(
        (button) => button.textContent?.includes("Add secret"),
      ) as HTMLButtonElement | undefined;
      addButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(decideInstanceSecretMock).toHaveBeenCalledWith(
      "OPENAI_API_KEY",
      { decision: "bind", value: "secret-value" },
    );
    expect(invalidateQueriesMock).toHaveBeenCalledWith({
      queryKey: ["settings", "scoped", "backend-1"],
    });

    await act(async () => {
      root.unmount();
    });
  });

  it("routes scoped writes to the explicit Context owner and revision", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly={false}
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "context",
              context_id: "context-123",
              inference_id: null,
              revision: 7,
              lineage: [],
              read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [],
            }}
          />
        </QueryClientProvider>,
      );
    });

    const contextAddToggle = container.querySelector('button[aria-label="Add secret"]');
    if (!(contextAddToggle instanceof HTMLButtonElement)) {
      throw new Error("Expected the add-secret plus button.");
    }
    await act(async () => {
      contextAddToggle.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    const keyInput = container.querySelector('input[type="text"]') as HTMLInputElement;
    const valueInput = container.querySelector('input[type="password"]') as HTMLInputElement;
    await act(async () => {
      const setInputValue = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "value",
      )?.set;
      setInputValue?.call(keyInput, "PARENT_API_KEY");
      keyInput.dispatchEvent(new Event("input", { bubbles: true }));
      setInputValue?.call(valueInput, "context-secret");
      valueInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      const addButton = Array.from(container.querySelectorAll("button")).find(
        (button) => button.textContent?.includes("Add secret"),
      ) as HTMLButtonElement | undefined;
      addButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(decideContextSecretMock).toHaveBeenCalledWith(
      "context-123",
      "PARENT_API_KEY",
      { expected_revision: 7, decision: "bind", value: "context-secret" },
    );
    expect(decideInstanceSecretMock).not.toHaveBeenCalled();

    await act(async () => {
      root.unmount();
    });
  });

  it("renders inherited status values with local-only delete action", async () => {
    const { container, queryClient, root } = renderSecretsSection();

    await act(async () => {
      root.render(
        <QueryClientProvider client={queryClient}>
          <SecretsSection
            api={testApi}
            connectionId="backend-1"
            readOnly={false}
            groups={SECRET_GROUPS}
            scopedSettingsDocument={{
              scope: "context",
              context_id: "context-123",
              inference_id: null, revision: 7, lineage: [{context_id:"parent-context",revision:3},{context_id:"context-123",revision:7}], read_only: false,
              surfaces: [{ id: "secrets", title: "Secrets", groups: [...SECRET_GROUPS] }],
              fields: [
                {
                  key: "secrets.locators",
                  section: "secrets",
                  title: "Secret locators",
                  description: "Configured secret locator list.",
                  control_kind: "secret_locators",
                  editable: true,
                  secret: true,
                  supported_scopes: ["instance", "context"],
                  metadata: {
                    effective_sources: [
                      { key: "GLOBAL_API_KEY", source: "instance" },
                      { key: "PARENT_API_KEY", source: "context" },
                      { key: "LOCAL_API_KEY", source: "context" },
                    ],
                  },
                  local_value: [
                    { key: "LOCAL_API_KEY", configured: true, source: "context", local_decision: "bind", origin: { context_id: "context-123", revision: 7 } },
                  ],
                  effective_value: [
                    { key: "GLOBAL_API_KEY", configured: true, source: "instance", local_decision: "inherit" },
                    { key: "PARENT_API_KEY", configured: true, source: "context", local_decision: "inherit", origin: { context_id: "parent-context", revision: 3 } },
                    { key: "LOCAL_API_KEY", configured: true, source: "context", local_decision: "bind", origin: { context_id: "context-123", revision: 7 } },
                  ],
                  inherited_from: "context",
                },
              ],
            }}
          />
        </QueryClientProvider>,
      );
    });

    expect(container.textContent).toContain("Stored secrets");
    expect(container.textContent).not.toContain("Local secrets");
    expect(container.textContent).not.toContain("Effective secrets");
    expect(container.textContent).toContain("LOCAL_API_KEY");
    expect(container.textContent).toContain("GLOBAL_API_KEY");
    expect(container.textContent).toContain("PARENT_API_KEY");
    expect(container.textContent).toContain("parent-context @ 3");
    expect(container.textContent).toContain("context-123 @ 7");
    expect(container.textContent).toContain("instance scope");
    expect(container.textContent).toContain("configured (inherit)");
    expect(container.querySelector(".badge--inherited")).toBeNull();
    const disableButtons = Array.from(container.querySelectorAll("button")).filter(
      (button) => button.textContent?.includes("Disable here"),
    );
    expect(disableButtons).toHaveLength(2);

    await act(async () => {
      const localRow = Array.from(container.querySelectorAll(".settings-list-row")).find(
        (row) => row.textContent?.includes("LOCAL_API_KEY"),
      );
      const inheritButton = Array.from(localRow?.querySelectorAll("button") ?? []).find(
        (button) => button.textContent?.includes("Inherit"),
      ) as HTMLButtonElement | undefined;
      inheritButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(decideContextSecretMock).toHaveBeenCalledWith(
      "context-123",
      "LOCAL_API_KEY",
      { decision: "inherit", expected_revision: 7 },
    );
    expect(invalidateQueriesMock).toHaveBeenCalledWith({
      queryKey: ["settings", "scoped", "backend-1"],
    });

    await act(async () => {
      root.unmount();
    });
  });
});
