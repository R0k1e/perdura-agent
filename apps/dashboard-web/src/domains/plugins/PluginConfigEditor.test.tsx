// @vitest-environment jsdom

import { act } from "react";
import { createQueryRoot } from "../../../tests/support/queryRoot";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PluginConfigEditor } from "./PluginConfigEditor";
import { parsePluginConfigView } from "./pluginRouteQueries";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";

const routeApi = {
  fetch: vi.fn(async () => new Response(JSON.stringify({
    attachment_supported: false,
    display_name: "IM",
    fields: [],
    inbound_supported: true,
    ingress_mechanisms: [],
    known_limitations: [],
    outbound_supported: true,
    platform: "plugin",
    reply_addressable: true,
    setup_mode: "credential",
    setup_steps: [],
    startup_supported: true,
  }), { headers: { "content-type": "application/json" } })),
  rootUrl: () => "",
  url: (path: string) => path,
};

const common = {
  config_state: "ready" as const,
  inheritance_units: [],
  inherited_sources: [],
  local_values: {},
  name: "plugin",
  optional: [],
  owner_id: "local",
  owner_kind: "instance" as const,
  read_only: false,
  removals: [],
  required: [],
  version: "1.0.0",
};

const INVALID_TRANSPORT_SERVER = {
  args: [],
  command: "mcp-server",
  connect_timeout_ms: 30000,
  cwd: null,
  description: "",
  env: {},
  headers: {},
  name: "invalid-transport",
  transport: "http",
  url: null,
};

const DOCS_SERVER = {
  args: ["serve"],
  command: "mcp-server",
  connect_timeout_ms: 5000,
  cwd: "/srv/docs",
  env: { MODE: { kind: "text", value: "read" } },
  headers: { Authorization: { kind: "opaque_secret_ref", name: "DOCS_TOKEN" } },
  name: "docs",
  transport: "stdio",
  url: null,
};

const variants = [
  parsePluginConfigView({ ...common, editor_kind: "generic", values: {} }),
  parsePluginConfigView({
    ...common,
    editor_kind: "browser",
    values: { backend: "playwright_chromium", has_touch: false, headless: true },
  }),
  parsePluginConfigView({
    ...common,
    editor_kind: "im",
    inheritance_units: [{ field_name: "profiles", identity_key: "name" }],
    runtime_view: { profiles: [] },
    values: { profiles: [] },
  }),
  parsePluginConfigView({
    ...common,
    editor_kind: "mcp",
    inheritance_units: [{ field_name: "servers", identity_key: "name" }],
    values: { servers: [] },
  }),
  parsePluginConfigView({
    ...common,
    editor_kind: "web_search",
    values: {
      configured_keys: [],
      providers: ["tavily"],
      ready_providers: [],
    },
  }),
];

// The MCP transport and value-type selects render through the shared `Select`
// primitive, which positions its popover through floating-ui (observes
// element size) and scrolls the active option into view on open — jsdom
// implements neither, so both are stubbed the same way
// primitives/Select.test.tsx stubs them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

/**
 * The MCP transport and value-type selects sit inline among plain
 * `.plugin-config-field` inputs (Name, URL, Working directory, ...), so they
 * are given `ariaLabel` rather than a visible `label` — a `Select` with
 * `label` renders its own caption-carrying wrapper (`.labeled-select-field`),
 * which also opts it into the toolbar-chrome typography reserved for actual
 * toolbar pickers (styles/domains/workbench.css). `ariaLabel` puts the
 * accessible name directly on the trigger button instead, so it is found by
 * that attribute.
 */
function triggerByAriaLabel(root: ParentNode, ariaLabel: string): Element | null {
  return root.querySelector(`[aria-haspopup="listbox"][aria-label="${ariaLabel}"]`);
}

/** Opens a Select's popover and clicks the option whose text matches `optionText`. */
async function chooseOption(trigger: Element | null, optionText: string): Promise<void> {
  if (!(trigger instanceof HTMLButtonElement)) {
    throw new Error(`Expected a Select trigger button for option=${optionText}`);
  }
  await act(async () => {
    trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
  const option = [...document.querySelectorAll('[role="option"]')].find(
    (candidate) => candidate.textContent === optionText,
  );
  if (option === undefined) {
    throw new Error(`Select option text=${optionText} was not rendered`);
  }
  await act(async () => {
    option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    option.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

describe("PluginConfigEditor", () => {
  beforeEach(() => {
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it.each(variants)("renders exactly one $editor_kind renderer", async (view) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn()}
        routeApi={routeApi}
        view={view}
      />,
    ));

    expect(container.querySelectorAll("[data-plugin-config-editor]")).toHaveLength(1);
    expect(
      container.querySelector("[data-plugin-config-editor]")?.getAttribute(
        "data-plugin-config-editor",
      ),
    ).toBe(view.editor_kind);

    await act(async () => root.unmount());
  });

  it("renders a save control only when the editor has fields to submit", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const emptyView = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      values: {},
    });
    const populatedView = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      required: [{
        configured: false,
        default: "",
        description: "Service endpoint",
        examples: [],
        format: "string",
        label: "Endpoint",
        name: "endpoint",
        url: "",
      }],
      values: {},
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);

    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={emptyView} />,
    ));
    expect(container.textContent).toContain("This plugin declares no configuration fields.");
    // Absent rather than disabled: a disabled control still advertises an action
    // that does not exist for this plugin.
    expect(container.querySelectorAll('button[type="submit"]')).toHaveLength(0);
    expect(container.textContent).not.toContain("Save configuration");

    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={populatedView} />,
    ));
    expect(container.querySelectorAll('button[type="submit"]')).toHaveLength(1);
    expect(container.textContent).toContain("Save configuration");

    await act(async () => root.unmount());
  });

  it("edits and saves the generated Browser payload", async () => {
    const view = variants[1];
    if (view?.editor_kind !== "browser") {
      throw new Error("Browser fixture is missing");
    }
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    const headless = container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    await act(async () => headless?.click());
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    // What the editor submits is this scope's own payload, never the
    // effective values it renders: `backend` was not touched, so it stays
    // wherever the chain put it.
    expect(onSave).toHaveBeenCalledWith({
      removals: [],
      values: { headless: false },
    });
    await act(async () => root.unmount());
  });

  it("validates required integer fields and preserves the invalid draft", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      required: [{
        configured: false,
        default: "",
        description: "Worker count",
        examples: [],
        format: "integer",
        label: "Workers",
        name: "workers",
        url: "",
      }],
      values: {},
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));
    const input = container.querySelector<HTMLInputElement>('input[name="workers"], input[type="number"]');

    await changeInput(input, "2.5");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("must be an integer");
    expect(input?.value).toBe("2.5");
    expect(onSave).not.toHaveBeenCalled();

    await changeInput(input, "");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("requires a value");
    expect(onSave).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("preserves stored secrets, omits empty optional values, and saves booleans", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      optional: [
        {
          configured: true,
          default: "",
          description: "Existing credential",
          examples: [],
          format: "string",
          label: "API key",
          name: "api_key",
          url: "",
        },
        {
          configured: false,
          default: "",
          description: "Optional label",
          examples: [],
          format: "string",
          label: "Label",
          name: "label",
          url: "",
        },
        {
          configured: false,
          default: "false",
          description: "Enable feature",
          examples: [],
          format: "boolean",
          label: "Enabled",
          name: "enabled",
          url: "",
        },
      ],
      local_values: { enabled: false },
      values: { enabled: false },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    const enabled = container.querySelector<HTMLInputElement>('input[name="enabled"]');
    expect(enabled?.type).toBe("checkbox");
    await act(async () => enabled?.click());
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({
      removals: [],
      values: { enabled: true },
    });
    await act(async () => root.unmount());
  });

  it("keeps a configured required secret when saving another generic field", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      required: [
        {
          configured: true,
          default: "",
          description: "Existing credential",
          examples: [],
          format: "string",
          label: "API key",
          name: "api_key",
          url: "",
        },
        {
          configured: true,
          default: "",
          description: "Service endpoint",
          examples: [],
          format: "string",
          label: "Endpoint",
          name: "endpoint",
          url: "",
        },
      ],
      local_values: { endpoint: "https://old.invalid" },
      values: { endpoint: "https://old.invalid" },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    await changeInput(container.querySelector<HTMLInputElement>('input[name="endpoint"]'), "https://new.invalid");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({
      removals: [],
      values: { endpoint: "https://new.invalid" },
    });
    expect(container.querySelector('[role="alert"]')).toBeNull();
    await act(async () => root.unmount());
  });

  it("resets same-kind drafts when the plugin view identity changes", async () => {
    const firstView = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      name: "first",
      optional: [{
        configured: true,
        default: "",
        description: "Endpoint",
        examples: [],
        format: "string",
        label: "Endpoint",
        name: "endpoint",
        url: "",
      }],
      local_values: { endpoint: "first-value" },
      values: { endpoint: "first-value" },
    });
    const secondView = parsePluginConfigView({
      ...firstView,
      name: "second",
      local_values: { endpoint: "second-value" },
      values: { endpoint: "second-value" },
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={firstView} />,
    ));
    const firstInput = container.querySelector<HTMLInputElement>('input[name="endpoint"]');
    await changeInput(firstInput, "unsaved-first-draft");

    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={secondView} />,
    ));

    expect(container.querySelector<HTMLInputElement>('input[name="endpoint"]')?.value).toBe(
      "second-value",
    );
    await act(async () => root.unmount());
  });

  it("preserves an unsaved draft when the same plugin view refetches", async () => {
    const firstView = parsePluginConfigView({
      ...common,
      editor_kind: "generic",
      name: "stable-plugin",
      optional: [{
        configured: true,
        default: "",
        description: "Endpoint",
        examples: [],
        format: "string",
        label: "Endpoint",
        name: "endpoint",
        url: "",
      }],
      values: { endpoint: "server-before" },
    });
    const refetchedView = parsePluginConfigView({
      ...firstView,
      values: { endpoint: "server-after" },
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={firstView} />,
    ));
    await changeInput(
      container.querySelector<HTMLInputElement>('input[name="endpoint"]'),
      "unsaved-local",
    );

    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={refetchedView} />,
    ));

    expect(container.querySelector<HTMLInputElement>('input[name="endpoint"]')?.value).toBe(
      "unsaved-local",
    );
    await act(async () => root.unmount());
  });

  it("creates, edits, and removes typed MCP servers, environment, and headers", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "mcp",
      inheritance_units: [{ field_name: "servers", identity_key: "name" }],
      local_values: { servers: [] },
      values: { servers: [] },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    await clickButton(container, "Add MCP server");
    // Not chrome: the transport select sits beside a Name field styled at the
    // plain field role, so it must render through the unlabeled Select
    // composition (no `.labeled-select-field`) rather than the toolbar one.
    expect(container.querySelector(".labeled-select-field")).toBeNull();
    const transportTrigger = triggerByAriaLabel(container, "Transport");
    if (!(transportTrigger instanceof HTMLButtonElement)) {
      throw new Error("Expected MCP transport select trigger.");
    }
    expect(transportTrigger.closest(".plugin-config-field")?.querySelector("span")?.textContent).toBe(
      "Transport",
    );
    await act(async () => {
      transportTrigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect([...document.querySelectorAll('[role="option"]')].map((option) => option.textContent)).toEqual([
      "stdio",
      "streamable-http",
      "sse",
    ]);
    await act(async () => {
      transportTrigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-server-name-0"]'), "search");
    await changeInput(mcpField(container, "Command"), "mcp-server");
    await clickButton(container, "Add Environment entry");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-env-key-0-0"]'), "MODE");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-env-value-0-0"]'), "strict");
    await clickButton(container, "Add Headers entry");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-headers-key-0-0"]'), "Authorization");
    // Environment and Headers each render their own "Value type" Select, in
    // that DOM order — the second `.plugin-config-key-values` group is Headers.
    const headersGroup = [...container.querySelectorAll(".plugin-config-key-values")][1];
    await chooseOption(
      headersGroup === undefined ? null : triggerByAriaLabel(headersGroup, "Value type"),
      "Secret reference",
    );
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-headers-value-0-0"]'), "SEARCH_TOKEN");
    await clickButton(container, "Save configuration");

    expect(onSave).toHaveBeenLastCalledWith({
      removals: [],
      values: { servers: [{
        args: [],
        command: "mcp-server",
        connect_timeout_ms: 30000,
        cwd: null,
        description: "",
        env: { MODE: { kind: "text", value: "strict" } },
        headers: { Authorization: { kind: "opaque_secret_ref", name: "SEARCH_TOKEN" } },
        name: "search",
        transport: "stdio",
        url: null,
      }] },
    });

    await clickButton(container, "Remove Environment MODE");
    await clickButton(container, "Remove Headers Authorization");
    await clickButton(container, "Save configuration");
    expect(onSave).toHaveBeenLastCalledWith({
      removals: [],
      values: { servers: [expect.objectContaining({ env: {}, headers: {} })] },
    });

    await clickButton(container, "Remove server search");
    await clickButton(container, "Save configuration");
    expect(onSave).toHaveBeenLastCalledWith({ removals: [], values: { servers: [] } });
    await act(async () => root.unmount());
  });

  it("rejects the legacy HTTP transport at the API boundary", () => {
    expect(() => parsePluginConfigView({
      ...common,
      editor_kind: "mcp",
      inheritance_units: [{ field_name: "servers", identity_key: "name" }],
      local_values: { servers: [INVALID_TRANSPORT_SERVER] },
      values: { servers: [INVALID_TRANSPORT_SERVER] },
    })).toThrow();
  });

  it("rejects empty or duplicate MCP identities without overwriting entries", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "mcp",
      inheritance_units: [{ field_name: "servers", identity_key: "name" }],
      local_values: { servers: [] },
      values: { servers: [] },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    await clickButton(container, "Add MCP server");
    await clickButton(container, "Add MCP server");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-server-name-0"]'), "duplicate");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-server-name-1"]'), "duplicate");
    await clickButton(container, "Save configuration");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "server names must be unique",
    );
    expect(onSave).not.toHaveBeenCalled();

    await clickButton(container, "Remove server duplicate");
    await clickButton(container, "Add MCP server");
    const names = [...container.querySelectorAll<HTMLInputElement>('input[name^="mcp-server-name-"]')]
      .map((input) => input.value);
    expect(new Set(names).size).toBe(names.length);

    await clickButton(container, "Add Environment entry");
    await clickButton(container, "Add Environment entry");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-env-key-0-0"]'), "MODE");
    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-env-key-0-1"]'), "MODE");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "Environment key=MODE already exists",
    );
    expect([
      ...container.querySelectorAll<HTMLInputElement>('input[name^="mcp-env-key-0-"]'),
    ].map((input) => input.value)).toEqual(["MODE", "KEY_2"]);

    await changeInput(container.querySelector<HTMLInputElement>('input[name="mcp-env-key-0-1"]'), "");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "Environment keys must be non-empty",
    );
    await act(async () => root.unmount());
  });

  it("edits MCP arguments, timeout, environment, and headers before save", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "mcp",
      inheritance_units: [{ field_name: "servers", identity_key: "name" }],
      local_values: { servers: [DOCS_SERVER] },
      values: { servers: [DOCS_SERVER] },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));
    const inputs = [
      ...container.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>(
        "input, textarea",
      ),
    ];
    const inputByLabel = (label: string) => inputs.find((input) =>
      input.closest("label")?.textContent?.includes(label),
    );
    await changeInput(inputByLabel("Arguments"), "serve\n--stdio");
    await changeInput(inputByLabel("Connect timeout"), "7200");
    await changeInput(
      container.querySelector<HTMLInputElement>('input[name="mcp-env-value-0-0"]'),
      "write",
    );
    await changeInput(
      container.querySelector<HTMLInputElement>('input[name="mcp-headers-value-0-0"]'),
      "NEW_TOKEN",
    );
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({
      removals: [],
      values: { servers: [expect.objectContaining({
        args: ["serve", "--stdio"],
        command: "mcp-server",
        connect_timeout_ms: 7200,
        env: { MODE: { kind: "text", value: "write" } },
        headers: { Authorization: { kind: "opaque_secret_ref", name: "NEW_TOKEN" } },
      })] },
    });
    await act(async () => root.unmount());
  });

  it("saves an HTTP server without the fields of a started process, and asks a started process for its command", async () => {
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={parsePluginConfigView({ ...common, editor_kind: "mcp", inheritance_units: [{ field_name: "servers", identity_key: "name" }], local_values: { servers: [] }, values: { servers: [] } })} />,
    ));
    await clickButton(container, "Add MCP server");
    expect(mcpField(container, "Command")?.value).toBe("");
    await changeInput(mcpField(container, "Command"), "serve-tools");
    await chooseOption(triggerByAriaLabel(container, "Transport"), "streamable-http");
    expect(mcpField(container, "Command")).toBeNull();
    await changeInput(mcpField(container, "URL"), "http://127.0.0.1:9000/mcp");
    await clickButton(container, "Save configuration");
    expect(onSave).toHaveBeenLastCalledWith({
      removals: [],
      values: { servers: [expect.objectContaining({ transport: "streamable-http", url: "http://127.0.0.1:9000/mcp", command: null, args: [], cwd: null })] },
    });

    await chooseOption(triggerByAriaLabel(container, "Transport"), "stdio");
    expect(mcpField(container, "URL")).toBeNull();
    await changeInput(mcpField(container, "Command"), "serve-tools");
    await clickButton(container, "Save configuration");
    expect(onSave).toHaveBeenLastCalledWith({
      removals: [],
      values: { servers: [expect.objectContaining({ transport: "stdio", url: null, command: "serve-tools" })] },
    });
    await act(async () => root.unmount());
  });

  it("submits Web Search credentials as transient secret updates beside the configuration", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "web_search",
      values: {
        configured_keys: ["jina_api_key"],
        providers: ["jina"],
        ready_providers: ["jina"],
      },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));
    expect(container.textContent).toContain("Configured keys: jina_api_key");
    const jina = [...container.querySelectorAll<HTMLInputElement>('input[type="password"]')]
      .find((input) => input.closest("label")?.textContent?.includes("Jina"));
    const replacementValue = ["replacement", "value"].join("-");
    await changeInput(jina, replacementValue);
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith(
      { removals: [], values: {} },
      [{ key: "JINA_API_KEY", value: replacementValue }],
    );
    await act(async () => root.unmount());
  });

  it("saves the API radio as empty providers", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "web_search",
      values: {
        configured_keys: [],
        providers: ["tavily"],
        ready_providers: [],
      },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    const radioValues = [...container.querySelectorAll<HTMLInputElement>('input[type="radio"]')]
      .map((input) => input.value);
    expect(radioValues).toEqual(["api", "tavily", "brave", "serpapi", "jina"]);

    await clickRadio(container, "api");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({ removals: [], values: { providers: [] } });
    await act(async () => root.unmount());
  });

  it("saves the tavily radio as one keyed backend", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "web_search",
      values: {
        configured_keys: [],
        providers: [],
        ready_providers: [],
      },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));

    await clickRadio(container, "tavily");
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({ removals: [], values: { providers: ["tavily"] } });
    await act(async () => root.unmount());
  });

  it("drops a leftover failover field from the web search submit", async () => {
    const view = parsePluginConfigView({
      ...common,
      editor_kind: "web_search",
      local_values: { failover: true, providers: ["tavily"] },
      values: {
        configured_keys: [],
        providers: ["tavily"],
        ready_providers: [],
      },
    });
    const onSave = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor busy={false} onSave={onSave} routeApi={routeApi} view={view} />,
    ));
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(onSave).toHaveBeenCalledWith({
      removals: [],
      values: { providers: ["tavily"] },
    });
    await act(async () => root.unmount());
  });
});

function mcpField(container: HTMLElement, label: string): HTMLInputElement | null {
  const field = [...container.querySelectorAll(".plugin-config-field")].find((item) => item.querySelector("span")?.textContent === label);
  return field?.querySelector("input") ?? null;
}

async function changeInput(
  input: HTMLInputElement | HTMLTextAreaElement | undefined | null,
  value: string,
): Promise<void> {
  if (input === undefined || input === null) {
    throw new Error(`Test input for value=${value} was not rendered`);
  }
  await act(async () => {
    const prototype = input instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(
      prototype,
      "value",
    )?.set;
    setter?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function clickRadio(container: HTMLElement, value: string): Promise<void> {
  const input = container.querySelector<HTMLInputElement>(
    `input[type="radio"][value="${value}"]`,
  );
  if (input === null) {
    throw new Error(`Radio value=${value} was not rendered`);
  }
  await act(async () => {
    input.click();
  });
}

async function clickButton(container: HTMLElement, label: string): Promise<void> {
  const button = [...container.querySelectorAll<HTMLButtonElement>("button")]
    .find((candidate) => candidate.textContent?.includes(label));
  if (button === undefined) {
    throw new Error(`Button label=${label} was not rendered`);
  }
  await act(async () => button.click());
}

describe("localized configuration text", () => {
  const field = { name: "weight", label: { en: "Title weight", "zh-CN": "标题权重" }, description: { fr: "Poids du titre" }, format: "number", default: "1.0", examples: [], url: "", configured: false };
  const view = parsePluginConfigView({ ...common, editor_kind: "generic", optional: [field], values: {} });
  const initial = getLocale();
  afterEach(() => setLocale(initial));

  it.each([
    [Locale.ZH_CN, "标题权重"],
    [Locale.EN, "Title weight"],
  ])("shows the %s reader its own label and falls back to the only declared description", async (locale, label) => {
    setLocale(locale);
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(<PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={view} />));
    const rendered = container.querySelector(".plugin-config-field");
    expect(rendered?.querySelector("span")?.textContent).toBe(label);
    expect(rendered?.querySelector("small")?.textContent).toBe("Poids du titre");
    await act(async () => root.unmount());
  });
});

it.each([Locale.EN, Locale.ZH_CN])("preserves login results while editing a connection in %s", async (locale) => {
  const previous = getLocale();
  setLocale(locale);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const profile = { name: "main", enabled: false, fields: { account_id: "account-42", auth_dir: "/private/login-state", base_url: "https://old.example" }, secret_refs: { token: "saved-token-reference" }, account_identity: { principal: "account-42", service: "weixin" } };
  const view = parsePluginConfigView({ ...common, name: "weixin", editor_kind: "im", inheritance_units: [{ field_name: "profiles", identity_key: "name" }], local_values: { profiles: [profile] }, values: { profiles: [profile] }, runtime_view: { profiles: [] } });
  const api = { ...routeApi, fetch: vi.fn(async (input: RequestInfo | URL) => Response.json(String(input).includes("im/contract") ? {
    platform: "weixin", display_name: "Weixin", setup_mode: "qr", startup_supported: true,
    fields: [
      { key: "account_id", label: "Account", system_written: true },
      { key: "token", label: "Token", secret: true, system_written: true },
      { key: "auth_dir", label: "Login state", system_written: true },
      { key: "base_url", label: "API URL", advanced: true },
    ],
  } : [])) };
  const onSave = vi.fn(async () => undefined);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createQueryRoot(container);
  try {
    await act(async () => root.render(<PluginConfigEditor busy={false} onSave={onSave} routeApi={api} view={view} />));
    expect(container.querySelector('[role="status"]')?.textContent).toContain(profile.account_identity.principal);
    expect(container.querySelectorAll('input:not([type="checkbox"])')).toHaveLength(1);
    expect(container.textContent).not.toContain(profile.secret_refs.token);
    expect(container.querySelector('details')?.open).toBe(false);
    await act(async () => container.querySelector('summary')?.click());
    const input = container.querySelector<HTMLInputElement>('input[type="text"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "https://new.example");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')?.click());
    await act(async () => container.querySelector('form')?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    expect(onSave).toHaveBeenCalledWith({ values: { profiles: [{ ...profile, enabled: true, fields: { ...profile.fields, base_url: "https://new.example" } }] }, removals: [] });
  } finally {
    await act(async () => root.unmount());
    container.remove();
    setLocale(previous);
  }
});
