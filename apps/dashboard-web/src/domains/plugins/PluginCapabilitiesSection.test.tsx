// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DashboardContextApplicationView } from "@/generated/ui/schemas";
import type {
  DashboardPluginDetailViewOutput,
  DashboardPluginPortListViewOutput,
  PluginSurface,
} from "@/generated/ui/schemas";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { t } from "@/infra/i18n/t";
import { PluginCapabilitiesSection } from "./PluginCapabilitiesSection";

const mocks = vi.hoisted(() => ({
  directory: vi.fn(() => ({ data: { items: [] as { context_id: string; title: string }[] }, isPending: false, isError: false })),
  applications: vi.fn(),
  openContext: vi.fn(),
  detail: vi.fn<() => DashboardPluginDetailViewOutput | undefined>(),
  detailError: vi.fn<() => unknown>(() => null),
  detailIsError: vi.fn<() => boolean>(() => false),
  detailIsLoading: vi.fn<() => boolean>(() => false),
  detailRefetch: vi.fn(),
  asset: vi.fn<() => string | undefined>(),
  ports: vi.fn<() => DashboardPluginPortListViewOutput | undefined>(() => undefined),
  portsEnabled: vi.fn<(enabled: boolean) => void>(),
  configuration: vi.fn<() => unknown>(() => undefined),
}));

vi.mock("./pluginRouteQueries", () => ({
  usePluginDetailQuery: () => ({
    data: mocks.detail(),
    // The field the real hook's query result carries and this mock used to
    // omit entirely, which is why the failure region under test rendered a
    // retry control beside nothing: `FailureNote` returns null for an absent
    // failure, including its context line.
    error: mocks.detailError(),
    isError: mocks.detailIsError(),
    isLoading: mocks.detailIsLoading(),
    refetch: mocks.detailRefetch,
  }),
  usePluginAssetQuery: (
    _connectionId: string,
    _name: string,
    _version: string,
    _path: string,
    enabled: boolean,
  ) => ({
    data: enabled ? mocks.asset() : undefined,
    isError: false,
    isLoading: false,
  }),
  usePluginPortsQuery: (
    _connectionId: string,
    _name: string,
    enabled: boolean,
  ) => {
    mocks.portsEnabled(enabled);
    return { data: enabled ? mocks.ports() : undefined, isError: false, isLoading: false };
  },
  usePluginConfigurationQuery: () => ({
    data: mocks.configuration(),
    error: null,
    isLoading: false,
    refetch: vi.fn(),
  }),
}));

vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openContext: mocks.openContext }) }));
vi.mock("@/domains/personal/contextQueries", () => ({
  useContextDirectoryQuery: () => mocks.directory(),
  useContextApplicationsQuery: (...args: unknown[]) => mocks.applications(...args) ?? ({ data: { items: [] }, isPending: false, isError: false }),
}));

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      fetch: globalThis.fetch,
      rootUrl: () => "http://backend.invalid",
      url: (path: string) => `http://backend.invalid${path}`,
    },
  }),
}));

const routeApi = {
  fetch: globalThis.fetch,
  rootUrl: () => "",
  url: (path: string) => path,
};


const ALL_SURFACES: readonly PluginSurface[] = [
  "tool",
  "skill",
  "memory",
  "data_plane",
  "message_guide",
  "hook",
  "provider",
  "im",
  "ui",
  "port",
  "config",
  "filesystem_plane",
];

const FULL_DETAIL: DashboardPluginDetailViewOutput = {
  components: [],
  mcp_servers: [],
  warnings: [],
  name: "acme",
  version: "1.0.0",
  filesystem: [
    {
      declaration: {
        scope: "context",
        package_relative_source: "seeds/context_memory",
        plugin_relative_target: "memory",
      },
      files: [{ path: "seeds/context_memory/README.md", size: 120 }],
    },
  ],
  message_definitions: [
    {
      name: "acme.tool_result",
      schema_version: 1,
      scope: "context",
      top_level_fields: [
        { name: "status", type: "string", required: true, description: "How it ended." },
        { name: "detail", type: "AcmeDetail", required: false, description: "" },
        { name: "category", type: "SyscallErrorCategory", required: false, description: "" },
      ],
      nested_models: [
        {
          name: "AcmeDetail",
          fields: [
            { name: "bytes", type: "integer", required: true, description: "Payload size." },
          ],
          values: [],
        },
        // An enum declares members and no fields. Both reach a reader the same
        // way, because a field naming a type nothing can look up discloses
        // nothing at all.
        {
          name: "SyscallErrorCategory",
          fields: [],
          values: ["not_found", "permission_denied", "timeout"],
        },
      ],
    },
  ],
  python_dependencies: [{ package: "httpx", import: "httpx", version: ">=0.27", optional: false }],
  plugin_dependencies: [{ name: "tool_web", version: "1.0.0", optional: true }],
  ui: {
    icon: "plug",
    path: "dashboard/index.html",
    requires_host_bridge: "",
    ports: [],
  },
  skills: [
    {
      declaration: {
        name: "drafting",
        description: "Draft a report.",
        entrypoint: "skills/drafting/SKILL.md",
        when_to_use: "When asked to draft.",
      },
      files: [
        { path: "skills/drafting/SKILL.md", size: 42 },
        { path: "skills/drafting/notes.py", size: 10 },
      ],
    },
  ],
  hooks: [
    {
      phase: "tool.pre_use",
      hook_name: "guard",
      tool_names: ["web.fetch"],
    },
  ],
  tools: [
    {
      availability: { own_context: false, roles: ["personal", "workspace", "child"] },
      name: "fetch",
      module: "web",
      description: "Fetch a URL.",
      effect: "observe",
      tier: "signed",
      secret_parameters: [],
      secret_inputs: [],
      signature: "await web.fetch(url: str) -> str",
      call_kind: "local",
      return_kind: "value",
      executor: "",
      external_ref_path: [],
      handle_type: "",
      owner: "",
      released_as: [],
      result_authority: "runtime",
      result_emission: "emit",
      source: "builtin",
    },
    {
      availability: { own_context: false, roles: ["personal", "workspace", "child"] },
      name: "download",
      module: "web",
      description: "Start a background download into the task workspace.",
      effect: "mutate",
      tier: "signed",
      secret_parameters: [],
      secret_inputs: [],
      signature: "await web.download(url: str) -> WebDownloadHandle",
      call_kind: "handle_factory",
      return_kind: "async_handle",
      executor: "",
      external_ref_path: [],
      handle_type: "WebDownloadHandle",
      owner: "",
      released_as: [],
      result_authority: "runtime",
      result_emission: "emit",
      source: "builtin",
    },
  ],
  handles: [
    {
      availability: { own_context: false, roles: ["personal", "workspace", "child"] },
      handle_type: "WebDownloadHandle",
      tier: "chain",
      description: "Cancel or await one asynchronous web download.",
      resource_type: "web_download",
      identity_fields: ["download_id"],
      custom_methods: [],
      attributes: [],
      omitted_methods: [],
      released_as: {},
      // `methods` is the whole callable list the back end derived. It is not a
      // restatement of `protocols`: `cancel` has no declared method object at
      // all, and `state` belongs to no protocol.
      methods: [
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "get",
          description: "Return the downloaded file path.",
          effect: "observe",
          executor_kind: "kernel_call",
          kernel_ops: ["operation.result.read"],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await web_download.get() -> str",
          closes_fd: false,
        },
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "cancel",
          description: "Cancel this running asynchronous operation.",
          effect: "mutate",
          executor_kind: "kernel_call",
          kernel_ops: ["web.download_cancel"],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "none",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.cancel() -> None",
          closes_fd: false,
        },
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "state",
          description:
            "Return this handle's local identity, the state of every capability it " +
            "declares, and its declared state projection, without reading an external " +
            "runtime.",
          effect: "observe",
          executor_kind: "python_handler",
          kernel_ops: [],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.state() -> object",
          closes_fd: false,
        },
      ],
      catalog_signed_methods: [],
      result_read_later: true,
      lifecycle_kind: "resource",
      protocols: [
        {
          kind: "async_result",
          required_identity_fields: ["operation_id"],
          result_authority: "runtime",
          return_handle_type: "",
          method: {
            availability: { own_context: false, roles: ["personal", "workspace", "child"] },
            name: "get",
            description: "Return the downloaded file path.",
            effect: "observe",
            executor_kind: "kernel_call",
            kernel_ops: ["operation.result.read"],
            payload_mode: "",
            result_authority: "runtime",
            result_emission: "emit",
            return_handle_type: "",
            return_kind: "value",
            secret_parameters: [],
            secret_inputs: [],
            signature: "await web_download.get() -> str",
            closes_fd: false,
          },
        },
        {
          kind: "cancellable",
          operation: "web.download_cancel",
          required_identity_fields: ["operation_id"],
          method: null,
        },
      ],
      visible_prefix: "web.download",
    },
    {
      availability: { own_context: false, roles: ["personal", "workspace", "child"] },
      handle_type: "WebChannelHandle",
      tier: "chain",
      description: "Send and inspect persisted messages on one channel.",
      resource_type: "communication",
      identity_fields: ["channel_id"],
      custom_methods: [],
      attributes: [],
      omitted_methods: [],
      released_as: {},
      methods: [
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "send",
          description: "Send a persisted message through this endpoint.",
          effect: "mutate",
          executor_kind: "kernel_call",
          kernel_ops: ["communication.send"],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.send(text: str) -> object",
          closes_fd: false,
        },
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "messages",
          description: "Read bounded persisted messages for this endpoint.",
          effect: "observe",
          executor_kind: "kernel_call",
          kernel_ops: ["communication.messages"],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.messages(*, limit: int = 50) -> list[object]",
          closes_fd: false,
        },
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "thread",
          description: "Read a bounded rooted reply thread for this endpoint.",
          effect: "observe",
          executor_kind: "kernel_call",
          kernel_ops: ["communication.channel.thread"],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.thread(*, reply_to: object | None = None) -> object",
          closes_fd: false,
        },
        {
          availability: { own_context: false, roles: ["personal", "workspace", "child"] },
          name: "state",
          description:
            "Return this handle's local identity, the state of every capability it " +
            "declares, and its declared state projection, without reading an external " +
            "runtime.",
          effect: "observe",
          executor_kind: "python_handler",
          kernel_ops: [],
          payload_mode: "",
          result_authority: "runtime",
          result_emission: "emit",
          return_handle_type: "",
          return_kind: "value",
          secret_parameters: [],
          secret_inputs: [],
          signature: "await handle.state() -> object",
          closes_fd: false,
        },
      ],
      catalog_signed_methods: [],
      result_read_later: false,
      lifecycle_kind: "resource",
      protocols: [
        {
          kind: "message_endpoint",
          required_identity_fields: ["channel_id"],
          send_operation: "communication.send",
          messages_operation: "communication.messages",
          thread_operation: "communication.channel.thread",
          send_method: null,
          messages_method: null,
          thread_method: null,
        },
      ],
      visible_prefix: "web.channel",
    },
  ],
  message_guides: [
    {
      target: "acme.tool_result",
      contributor_id: "acme",
      injection_rule: "Adds the retry budget left for this download.",
      runs: false,
    },
    {
      target: "communication.message_posted",
      contributor_id: "acme-posted",
      injection_rule: "Adds how to answer an order.",
      runs: true,
    },
  ],
  providers: [
    {
      name: "acme-llm",
      provider_names: ["acme-llm", "acme-llm-mini"],
      description: "Acme's own model.",
      catalog_provider_names: ["acme"],
      tokenizer_label: "acme-bpe",
      capabilities: [
        {
          provider_name: "acme-llm",
          credential_mode: "api_key",
          auth_label: "Acme API key",
          auth_copy: "Paste the key from the Acme console.",
          requires_api_key: true,
          accepts_auth_file: false,
          account_usage_access_mode: "api_key",
          login_hint: "console.acme.invalid",
          quick_setup_hint: "Create a project first.",
          media_capabilities: [
            {
              model: "*",
              accepts: ["image/png"],
              produces: ["text/plain"],
              input_presentations: [],
              max_bytes: null,
              max_items: null,
            },
          ],
          supports_prompt_cache: true,
          debug_default_base_url: "https://api.acme.invalid",
          debug_request_path: "chat/completions",
          supports_server_side_search: true,
          provides_model_listing: false,
          provides_auth_status: true,
        },
      ],
    },
  ],
  // Two contributions naming one section kind: a kind states what a section is,
  // so both stand, and neither is deduplicated away.
  data_plane: {
    contributions: [
      {
        section_kind: "deployment_rules",
        title: "Deployment rules",
        source_kind: "paths",
        paths: [
          { root: "context_shared", relative_path: "docs/deploy/RULES.md" },
          { root: "run_workdir", relative_path: "deploy.md" },
        ],
      },
      {
        section_kind: "deployment_rules",
        title: "Deployment exceptions",
        source_kind: "provider",
        paths: [],
      },
    ],
  },
  memory: {
    provider_name: "acme-memory",
    injection_rule: "Injected into memory_index once per Step assembly.",
  },
};

const EMPTY_DETAIL: DashboardPluginDetailViewOutput = {
  components: [],
  mcp_servers: [],
  warnings: [],
  name: "bare",
  version: "1.0.0",
  filesystem: [],
  message_definitions: [],
  python_dependencies: [],
  plugin_dependencies: [],
  ui: null,
  skills: [],
  hooks: [],
  tools: [],
  handles: [],
  message_guides: [],
  providers: [],
  data_plane: { contributions: [] },
  memory: null,
};

/** One package that declares exactly the surfaces named here, and nothing else. */
function detailDeclaring(
  parts: Partial<DashboardPluginDetailViewOutput>,
): DashboardPluginDetailViewOutput {
  return { ...EMPTY_DETAIL, ...parts };
}

const GATEWAY_CONFIG_VIEW = {
  config_state: "ready",
  editor_kind: "im",
  name: "acme",
  optional: [{ name: "timeout", label: "Timeout" }],
  read_only: false,
  required: [{ name: "endpoint", label: "Endpoint" }],
  runtime_view: { profiles: [] },
  values: { profiles: [{ name: "default", enabled: true }, { name: "staging", enabled: false }] },
  version: "1.0.0",
};

const PORT_LIST: DashboardPluginPortListViewOutput = {
  plugin_name: "acme",
  ports: [
    {
      name: "acme.observe",
      description: "Read the observability snapshot.",
      auth_mode: "host_bridge_token",
      scope: "context",
      activation_policy: "required",
      input_schema_ref: "observability.ObservabilityQuery",
      output_schema_ref: "observability.ObservabilityResult",
      im_attachment_supported: false,
      im_inbound_supported: true,
      im_ingress_mechanisms: ["webhook"],
      im_outbound_supported: false,
      im_reply_addressable: false,
    },
  ],
};

async function renderSection(surfaces: readonly PluginSurface[] = ALL_SURFACES) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <WorkspaceShellStoreProvider>
        <PluginCapabilitiesSection
          connectionId="backend-a"
          name="acme"
          routeApi={routeApi}
          surfaces={surfaces}
          version="1.0.0"
        />
      </WorkspaceShellStoreProvider>,
    );
  });
  return { container, root };
}

function sectionIds(container: HTMLElement): string[] {
  return [...container.querySelectorAll(".plugin-capability-section")].map((node) => node.id);
}

function sectionTextFor(container: HTMLElement, surface: PluginSurface): string {
  return container.querySelector(`#plugin-surface-${surface}`)?.textContent ?? "";
}

describe("PluginCapabilitiesSection", () => {
  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
    mocks.detailError.mockReturnValue(null);
    mocks.detailIsError.mockReturnValue(false);
    mocks.detailIsLoading.mockReturnValue(false);
    mocks.ports.mockReturnValue(undefined);
    mocks.configuration.mockReturnValue(undefined);
    mocks.directory.mockReturnValue({ data: { items: [] }, isPending: false, isError: false });
    mocks.applications.mockReturnValue(undefined);
  });

  it("keeps port controls visible and discloses the technical inventory in surface order", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.ports.mockReturnValue(PORT_LIST);
    mocks.configuration.mockReturnValue(GATEWAY_CONFIG_VIEW);
    const { container, root } = await renderSection();

    expect(container.querySelector("#plugin-capabilities-heading")?.textContent).toBe(
      "Capabilities",
    );
    // Config and im are absent: the configuration region renders both.
    expect(sectionIds(container)).toEqual([
      "plugin-surface-port",
      "plugin-surface-tool",
      "plugin-surface-skill",
      "plugin-surface-memory",
      "plugin-surface-data_plane",
      "plugin-surface-message_guide",
      "plugin-surface-hook",
      "plugin-surface-provider",
      "plugin-surface-ui",
      "plugin-surface-filesystem_plane",
      "plugin-package-requirements",
    ]);
    const technical = container.querySelector<HTMLDetailsElement>(".plugin-technical-details");
    expect(technical?.open).toBe(false);
    expect(technical?.querySelector("summary")?.textContent).toBe(t("plugins.detail.technicalDetails"));
    expect(container.querySelectorAll("#plugin-surface-port")).toHaveLength(1);
    expect(container.querySelector("#plugin-surface-port")?.closest("details")).toBeNull();
    expect(container.querySelector("#plugin-surface-tool")?.closest(".plugin-technical-details")).toBe(technical);
    const content = container.querySelector(".plugin-capabilities-content");
    expect([...(content?.children ?? [])].map((child) => child.className)).toEqual(
      Array.from({ length: 10 }, () => "plugin-capability-section"),
    );
    // Heading ladder stops at h4; there is no h5 anywhere in the region.
    expect(container.querySelectorAll("h5")).toHaveLength(0);

    await act(async () => root.unmount());
  });

  it("states every data plane contribution, its source, and the files a paths source reads", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["data_plane"]);

    const dataPlane = sectionTextFor(container, "data_plane");
    expect(dataPlane).toContain("Data plane");
    // Both contributions stand, though they name one section kind.
    expect(dataPlane).toContain("Deployment rules");
    expect(dataPlane).toContain("Deployment exceptions");
    expect(
      [...container.querySelectorAll("#plugin-surface-data_plane .plugin-capability-item")],
    ).toHaveLength(2);
    // A paths source opens onto the locations it reads, each with its root.
    expect(dataPlane).toContain("docs/deploy/RULES.md");
    expect(dataPlane).toContain("Context shared directory");
    expect(dataPlane).toContain("deploy.md");
    expect(dataPlane).toContain("Run working directory");
    expect(dataPlane).toContain("Read from files");
    // A provider source has no file to name; it is computed when the host asks.
    expect(dataPlane).toContain("Computed for each model call");

    await act(async () => root.unmount());
  });

  it("says a declared data plane surface carries nothing rather than omitting it", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(EMPTY_DETAIL);
    const { container, root } = await renderSection(["data_plane"]);

    expect(sectionTextFor(container, "data_plane")).toContain(
      "This version declares data plane contributions, but the loaded Registry reports none for it here.",
    );

    await act(async () => root.unmount());
  });

  it("reads Tools and Handles together in the one tool section", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(
      detailDeclaring({ handles: FULL_DETAIL.handles, tools: FULL_DETAIL.tools }),
    );
    const { container, root } = await renderSection(["tool"]);

    const tools = sectionTextFor(container, "tool");
    expect(tools).toContain("await web.fetch(url: str) -> str");
    expect(tools).toContain("await web.download(url: str) -> WebDownloadHandle");
    expect(tools).toContain("Creates the WebDownloadHandle Handle shown below.");
    expect(tools).toContain("Handles");
    expect(tools).toContain("Resource lifecycle");
    expect(tools).toContain("Async result");
    expect(tools).toContain("await web_download.get() -> str");
    expect(tools).toContain("Return the downloaded file path.");
    const returnBadges = [
      ...container.querySelectorAll(".plugin-capability-item-trailing .chip"),
    ].map((chip) => chip.textContent);
    expect(returnBadges).toContain("WebDownloadHandle");
    // Handles have no section of their own.
    expect(sectionIds(container)).toEqual(["plugin-surface-tool"]);

    await act(async () => root.unmount());
  });

  it("lists every method a Resource declares, in the order the package states them", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(
      detailDeclaring({ handles: FULL_DETAIL.handles, tools: FULL_DETAIL.tools }),
    );
    const { container, root } = await renderSection(["tool"]);

    const channelRow = [...container.querySelectorAll(".plugin-capability-item")].find(
      (row) =>
        row.querySelector(".plugin-capability-item-name")?.textContent ===
        "WebChannelHandle",
    );
    const methodNames = [
      ...(channelRow?.querySelectorAll(".plugin-capability-method-name") ?? []),
    ].map((node) => node.textContent);
    // `thread` reaches the reader only because the package states it; the
    // endpoint protocol carries no method object for any of these three, and
    // `state` belongs to no protocol at all. Each is shown under the path its
    // handle occupies, which is the name a call is recorded under.
    expect(methodNames).toEqual([
      "web.channel.send",
      "web.channel.messages",
      "web.channel.thread",
      "web.channel.state",
    ]);
    const signatures = [
      ...(channelRow?.querySelectorAll(".plugin-capability-signature") ?? []),
    ].map((node) => node.textContent);
    expect(signatures).toEqual([
      "await handle.send(text: str) -> object",
      "await handle.messages(*, limit: int = 50) -> list[object]",
      "await handle.thread(*, reply_to: object | None = None) -> object",
      "await handle.state() -> object",
    ]);

    await act(async () => root.unmount());
  });

  it("discloses every projected provider capability field, not one identifier chip", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["provider"]);

    const provider = sectionTextFor(container, "provider");
    expect(provider).toContain("acme-llm, acme-llm-mini");
    expect(provider).toContain("acme-bpe");
    expect(provider).toContain("API key");
    expect(provider).toContain("Acme API key");
    expect(provider).toContain("Paste the key from the Acme console.");
    expect(provider).toContain("Through the API key");
    expect(provider).toContain("console.acme.invalid");
    expect(provider).toContain("Create a project first.");
    expect(provider).toContain("accepts image/png, produces text/plain");
    expect(provider).toContain("https://api.acme.invalid");
    expect(provider).toContain("chat/completions");
    // The three bits standing in for callables are answerable from the row.
    expect(provider).toContain("Server-side search");
    expect(provider).toContain("Model listing");
    expect(provider).toContain("Auth status");
    expect(provider).toContain("Supported");
    expect(provider).toContain("Not supported");

    await act(async () => root.unmount());
  });

  // A row states its description once. The summary is that statement; the body
  // it opens carries the callable contract. Repeating the sentence as the
  // body's first paragraph printed every short description twice, because a
  // description short enough never to be clipped is already the whole sentence.
  it("states a contract row's description once, summary and body together", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["provider"]);

    const row = [...container.querySelectorAll(".plugin-capability-item")].find((item) =>
      item.textContent?.includes("acme-llm"),
    );
    const text = row?.textContent ?? "";
    expect(text).toContain("Acme's own model.");
    expect(text.split("Acme's own model.").length - 1).toBe(1);

    await act(async () => root.unmount());
  });

  // Two different facts: what the spec routes, and the subset the catalog
  // offers. A spec that narrows nothing reports them equal, and two rows
  // carrying one identical value state the second fact by repeating the first.
  it("names a provider's catalog identifiers only where they narrow what it routes", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const [declared] = FULL_DETAIL.providers;

    mocks.detail.mockReturnValue(
      detailDeclaring({
        providers: [{ ...declared, catalog_provider_names: [...declared.provider_names] }],
      }),
    );
    const unnarrowed = await renderSection(["provider"]);
    const withoutNarrowing = sectionTextFor(unnarrowed.container, "provider");
    expect(withoutNarrowing).toContain("Provider names");
    expect(withoutNarrowing).not.toContain("Catalog provider names");
    expect(withoutNarrowing.split("acme-llm, acme-llm-mini").length - 1).toBe(1);
    await act(async () => unnarrowed.root.unmount());

    mocks.detail.mockReturnValue(detailDeclaring({ providers: [declared] }));
    const narrowed = await renderSection(["provider"]);
    const withNarrowing = sectionTextFor(narrowed.container, "provider");
    expect(withNarrowing).toContain("Provider names");
    expect(withNarrowing).toContain("Catalog provider names");
    expect(withNarrowing).toContain("acme");
    await act(async () => narrowed.root.unmount());
  });

  it("renders message payload fields eagerly and nested models only by name", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["message_guide"]);

    const messages = sectionTextFor(container, "message_guide");
    // The guide states its trigger and what it adds, never the text it produces.
    expect(messages).toContain("Never runs: no agent is given acme.tool_result");
    expect(messages).toContain("Runs when communication.message_posted reaches the agent");
    expect(messages).toContain("Adds the retry budget left for this download.");
    expect(messages).toContain("Contributed by acme");
    // Top-level payload fields, on first render.
    expect(messages).toContain("status");
    expect(messages).toContain("How it ended.");
    expect(messages).toContain("Required");
    expect(messages).toContain("Message definitions");
    // The nested model is a name until it is opened; its own field is not shown.
    const nestedRow = [...container.querySelectorAll(".plugin-capability-item")].find((row) =>
      row.textContent?.includes("AcmeDetail"),
    );
    expect(nestedRow).not.toBeUndefined();
    const nestedDisclosure = nestedRow?.querySelector("details");
    expect(nestedDisclosure?.open).toBe(false);

    await act(async () => root.unmount());
  });

  // A collapsed row gets one line. It is spent on what the Message carries,
  // because the Message's scope is a function of the binding scope this page
  // already displays — printing it here stated one fact twice and buried the
  // fields the reader came for.
  it("names a message definition's own fields in the row, and never its scope", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["message_guide"]);

    const definitionRow = [...container.querySelectorAll(".plugin-capability-item")].find((row) =>
      row.textContent?.includes("acme.tool_result"),
    );
    expect(
      definitionRow?.querySelector(".plugin-capability-item-description")?.textContent,
    ).toBe("status, detail, category");
    const messages = sectionTextFor(container, "message_guide");
    expect(messages).not.toContain("Per Context");
    expect(messages).not.toContain("Backend-wide");
    // The types those fields name, labelled by where they sit rather than by
    // how they got there.
    expect(messages).toContain("Field types");
    expect(messages).not.toContain("Referenced types");

    await act(async () => root.unmount());
  });

  // POSC-009. A field typed by an enum names a type, and that type is only
  // worth naming if its members can be looked up where the name renders.
  it("discloses an enum's members while a model still expands to its own fields", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["message_guide"]);

    const enumRow = [...container.querySelectorAll(".plugin-capability-item")].find((row) =>
      row.textContent?.includes("SyscallErrorCategory"),
    );
    expect(enumRow).not.toBeUndefined();
    await act(async () => {
      const disclosure = enumRow?.querySelector("details");
      if (disclosure !== null && disclosure !== undefined) {
        disclosure.open = true;
      }
    });

    expect(enumRow?.textContent).toContain("not_found");
    expect(enumRow?.textContent).toContain("permission_denied");
    expect(enumRow?.textContent).toContain("timeout");

    // The model beside it is unchanged: opening it still lists its own fields.
    const modelRow = [...container.querySelectorAll(".plugin-capability-item")].find((row) =>
      row.textContent?.includes("AcmeDetail"),
    );
    await act(async () => {
      const disclosure = modelRow?.querySelector("details");
      if (disclosure !== null && disclosure !== undefined) {
        disclosure.open = true;
      }
    });
    expect(modelRow?.textContent).toContain("bytes");
    expect(modelRow?.textContent).toContain("Payload size.");

    await act(async () => root.unmount());
  });

  it("states the memory injection rule and never any recalled text", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["memory"]);

    const memory = sectionTextFor(container, "memory");
    expect(memory).toContain("acme-memory");
    // The provider's own injection rule already says where the injected text is
    // recorded, so the section states that once and sends nobody anywhere.
    expect(memory).toContain("Injected into memory_index once per Step assembly.");
    expect(memory).not.toContain("Open the Step surface");

    await act(async () => root.unmount());
  });

  it("renders every declared port field and calls a schema reference a declared name", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.ports.mockReturnValue(PORT_LIST);
    const { container, root } = await renderSection(["port"]);

    const ports = sectionTextFor(container, "port");
    expect(ports).toContain("acme.observe");
    expect(ports).toContain("Read the observability snapshot.");
    expect(ports).toContain("Host bridge token");
    expect(ports).toContain("Context");
    expect(ports).toContain("Requires an active binding");
    expect(ports).toContain("observability.ObservabilityQuery");
    expect(ports).toContain("observability.ObservabilityResult");
    expect(ports).toContain("Inbound");
    expect(ports).toContain("Webhook");
    expect(ports).toContain("No registry resolves them");

    await act(async () => root.unmount());
  });

  it("asks for ports only when that surface is declared", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const withoutEither = await renderSection(["tool"]);
    expect(mocks.portsEnabled).toHaveBeenCalledWith(false);
    await act(async () => withoutEither.root.unmount());

    vi.clearAllMocks();
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const withBoth = await renderSection(["port", "ui"]);
    expect(mocks.portsEnabled).toHaveBeenCalledWith(true);
    await act(async () => withBoth.root.unmount());
  });

  // The configuration region reads the same query and renders the same fields
  // as an editable form. Listing their names here beside a link back said
  // nothing the form did not, and made one declaration answer to two places.
  it("leaves the im and config surfaces entirely to the configuration region", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.configuration.mockReturnValue(GATEWAY_CONFIG_VIEW);
    const { container, root } = await renderSection(["im", "config"]);

    expect(container.querySelector("#plugin-surface-im")).toBeNull();
    expect(container.querySelector("#plugin-surface-config")).toBeNull();
    expect(container.textContent ?? "").not.toContain("declared profiles");
    // And no link back to a region this one no longer duplicates.
    expect(
      container.querySelector('a[href="#plugin-owner-settings-heading"]'),
    ).toBeNull();

    await act(async () => root.unmount());
  });

  it("shows the manifest UI and requires explicit work before opening an application", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    const { container, root } = await renderSection(["ui"]);
    const ui = sectionTextFor(container, "ui");
    expect(ui).toContain("dashboard/index.html");
    expect(ui).toContain("Choose work");
    expect(container.querySelector("iframe")).toBeNull();
    await act(async () => root.unmount());
  });

  it("opens only an explicitly selected Context's exact application descriptor", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = class implements ResizeObserver { observe() {} unobserve() {} disconnect() {} };
    Element.prototype.scrollIntoView = vi.fn();
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.directory.mockReturnValue({ data: { items: [{ context_id: "selected-context", title: "Selected work" }] }, isPending: false, isError: false });
    const application = DashboardContextApplicationView.parse({
      context_id: "descriptor-context", inference_id: "exact-run", id: "application", title: "Report application",
      plugin_name: "acme", plugin_version: "1.0.0", content_revision: 3, src: "/bridge/report.html", icon: null, bridge: null, unavailable_reason: null,
    });
    mocks.applications.mockReturnValue({ data: { items: [application] }, isPending: false, isError: false });
    const { container, root } = await renderSection(["ui"]);
    expect(mocks.openContext).not.toHaveBeenCalled();
    const trigger = container.querySelector<HTMLButtonElement>('#plugin-surface-ui [aria-haspopup="listbox"]');
    await act(async () => trigger?.click());
    const selected = document.querySelector<HTMLButtonElement>('[role="option"][data-value="selected-context"]');
    expect(selected).not.toBeNull();
    await act(async () => selected?.click());
    expect(mocks.applications).toHaveBeenLastCalledWith(expect.any(Object), { connectionId: "backend-a", contextId: "selected-context", inferenceId: null });
    const open = Array.from(container.querySelectorAll<HTMLButtonElement>("button")).find((button) => button.textContent === application.title);
    expect(open).toBeDefined();
    await act(async () => open?.click());
    expect(mocks.openContext).toHaveBeenCalledWith({ connectionId: "backend-a", contextId: "descriptor-context", inferenceId: "exact-run" }, "applications", { kind: "application", applicationId: "application" });
    expect(container.querySelector("iframe")).toBeNull();
    await act(async () => root.unmount());
  });

  it("lists the filesystem plane's own files through the Skill file tree", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.asset.mockReturnValue("# Seed\n");
    const { container, root } = await renderSection(["filesystem_plane"]);

    const filesystem = container.querySelector("#plugin-surface-filesystem_plane");
    expect(filesystem?.textContent).toContain("seeds/context_memory → memory");
    expect(filesystem?.textContent).toContain("Per Context");
    const tree = filesystem?.querySelector(".plugin-skill-file-tree");
    expect(tree).not.toBeNull();
    const fileRow = tree?.querySelector<HTMLButtonElement>(".tree-node--leaf .tree-node-row");
    expect(fileRow?.textContent).toContain("README.md");
    expect(mocks.asset).not.toHaveBeenCalled();

    await act(async () => fileRow?.click());
    expect(container.querySelector(".markdown-block h1")?.textContent).toBe("Seed");

    await act(async () => root.unmount());
  });

  it("keeps package requirements out of the surfaces and after every one of them", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(
      detailDeclaring({
        plugin_dependencies: FULL_DETAIL.plugin_dependencies,
        python_dependencies: FULL_DETAIL.python_dependencies,
        tools: FULL_DETAIL.tools,
      }),
    );
    const { container, root } = await renderSection(["tool"]);

    const ids = sectionIds(container);
    expect(ids.at(-1)).toBe("plugin-package-requirements");
    const requirements = container.querySelector("#plugin-package-requirements");
    expect(requirements?.textContent).toContain("Requirements");
    expect(requirements?.textContent).not.toContain(["Package", "requirements"].join(" "));
    expect(requirements?.textContent).toContain("tool_web");
    expect(requirements?.textContent).toContain("httpx");
    // A requirement is not a surface, so it owns no surface anchor.
    expect(ids.filter((id) => id.startsWith("plugin-surface-"))).toEqual(["plugin-surface-tool"]);

    await act(async () => root.unmount());
  });

  it("renders a declared surface the runtime cannot fill with a reason, never in silence", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(EMPTY_DETAIL);
    const { container, root } = await renderSection(["provider"]);

    expect(sectionIds(container)).toEqual(["plugin-surface-provider"]);
    expect(sectionTextFor(container, "provider")).toContain(
      "This version declares providers, but the loaded Registry reports none for it here.",
    );
    // No zero counter anywhere.
    expect(
      [...container.querySelectorAll(".plugin-capability-count")].map((n) => n.textContent),
    ).toEqual([""]);

    await act(async () => root.unmount());
  });

  it("renders the region empty state and no section for an empty aggregate", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(EMPTY_DETAIL);
    const { container, root } = await renderSection([]);

    expect(container.querySelector("#plugin-capabilities-heading")).not.toBeNull();
    expect(container.querySelector(".plugin-detail-section-note")).not.toBeNull();
    expect(container.querySelectorAll(".plugin-capability-section")).toHaveLength(0);
    expect(container.querySelectorAll(".section-empty-note")).toHaveLength(1);
    expect(container.querySelectorAll(".plugin-capability-count")).toHaveLength(0);

    await act(async () => root.unmount());
  });

  it("keeps Skill files lazy and renders purpose and when-to-use guidance", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.asset.mockReturnValue("# Drafting\n\nWrite it up.\n");
    const { container, root } = await renderSection(["skill"]);

    const skills = sectionTextFor(container, "skill");
    expect(skills).toContain("Draft a report.");
    expect(skills).toContain("When asked to draft.");
    expect(skills).toContain("42 B");

    const tree = container.querySelector(".plugin-skill-file-tree");
    if (tree === null) {
      throw new Error("Skill file tree was not rendered");
    }
    const fileRows = [...tree.querySelectorAll<HTMLButtonElement>(".tree-node--leaf .tree-node-row")];
    const markdownRow = fileRows.find((row) => row.textContent?.includes("SKILL.md"));
    if (markdownRow === undefined) {
      throw new Error("Skill entrypoint row was not rendered");
    }
    expect(container.querySelector(".markdown-block")).toBeNull();
    expect(mocks.asset).not.toHaveBeenCalled();

    await act(async () => markdownRow.click());
    expect(container.querySelector(".markdown-block h1")?.textContent).toBe("Drafting");

    await act(async () => root.unmount());
  });

  it("renders loading and one retryable error state under the same heading", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detailIsLoading.mockReturnValue(true);
    const loading = await renderSection();
    expect(loading.container.querySelector("#plugin-capabilities-heading")).not.toBeNull();
    expect(loading.container.querySelector(".plugin-capabilities-loading")).not.toBeNull();
    await act(async () => loading.root.unmount());

    mocks.detailIsLoading.mockReturnValue(false);
    mocks.detailIsError.mockReturnValue(true);
    mocks.detailError.mockReturnValue(new Error("Gateway timed out reading the package"));
    const failed = await renderSection();
    expect(failed.container.querySelector("#plugin-capabilities-heading")).not.toBeNull();
    const retry = [...failed.container.querySelectorAll<HTMLButtonElement>(".plugin-capabilities-error button")].find((button) => button.textContent === t("plugins.catalog.retry"));
    expect(retry?.textContent).toBe("Retry");
    expect(
      failed.container.querySelector(".plugin-capabilities-error .failure-note__statement")
        ?.textContent,
    ).toBe(t("failure.unexpected"));
    const details = failed.container.querySelector<HTMLDetailsElement>(".plugin-capabilities-error details");
    expect(details?.open).toBe(false);
    if (!(details instanceof HTMLDetailsElement)) throw new Error("Expected plugin load failure diagnostics.");
    details.open = true;
    expect(details.querySelector("code")?.textContent).toBe("Gateway timed out reading the package");
    await act(async () => retry?.click());
    expect(mocks.detailRefetch).toHaveBeenCalledTimes(1);
    await act(async () => failed.root.unmount());
  });

  // The second state this branch is reachable in, and the one the case above
  // used to stand in for by accident: no detail arrived and the query carries
  // no failure value to explain it. React Query reaches this by pausing the
  // request — `isLoading` false because nothing is fetching, `isError` false
  // because nothing failed, `data` undefined — which is what an offline reader
  // gets. `FailureNote` renders nothing at all for an absent failure, so the
  // region has to state its own sentence or state nothing.
  //
  // Asserted as a relation against the same region rendered with a real
  // failure: whatever the two states say, both say something, in the same
  // place, next to the same retry control.
  it("states a reason when no detail arrived and the query carries no failure", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(undefined);
    mocks.detailError.mockReturnValue(null);
    const paused = await renderSection();

    const region = paused.container.querySelector(".plugin-capabilities-error");
    const statement = region?.querySelector(".failure-note__statement")?.textContent ?? "";
    const context = region?.querySelector(".failure-note__context")?.textContent ?? "";

    expect(statement.length).toBeGreaterThan(0);
    expect(context).toBe("Could not load plugin detail.");
    expect(
      region?.querySelector<HTMLButtonElement>("button")?.textContent,
    ).toBe("Retry");

    await act(async () => paused.root.unmount());
  });

  it("does not expose package mutation controls in Capabilities", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.detail.mockReturnValue(FULL_DETAIL);
    mocks.ports.mockReturnValue(PORT_LIST);
    mocks.configuration.mockReturnValue(GATEWAY_CONFIG_VIEW);
    const { container, root } = await renderSection();

    expect(container.querySelector("input")).toBeNull();
    expect(container.querySelector("form")).toBeNull();
    expect(container.querySelector("textarea")).toBeNull();
    expect(container.querySelector("select")).toBeNull();


    await act(async () => root.unmount());
  });

});
