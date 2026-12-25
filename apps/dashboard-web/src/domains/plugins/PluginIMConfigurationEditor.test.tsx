// @vitest-environment jsdom

import { act } from "react";
import { createQueryRoot } from "../../../tests/support/queryRoot";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

import { Locale, setLocale } from "@/infra/i18n/locale";
import { PluginConfigEditor } from "./PluginConfigEditor";
import { parsePluginConfigView } from "./pluginRouteQueries";

const mocks = vi.hoisted(() => ({
  close: vi.fn(),
  contract: vi.fn(),
  presence: vi.fn(async (..._args: unknown[]) => []),
  refresh: vi.fn(),
  start: vi.fn(),
}));

vi.mock("@/generated/ui/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/generated/ui/client")>();
  return {
    ...original,
    getPluginImContractUiApiV1PluginsNameImContractGet: (...args: unknown[]) =>
      mocks.contract(...args),
    getPluginImSessionEventsUiApiV1PluginsNameImSessionEventsSessionIdGetUrl:
      (name: string, sessionId: string) => `/ui-api/v1/plugins/${name}/im/session-events/${sessionId}`,
    refreshPluginImSessionUiApiV1PluginsNameImSessionsSessionIdRefreshPost:
      (...args: unknown[]) => mocks.refresh(...args),
    startPluginImSessionUiApiV1PluginsNameImSessionsPost: (...args: unknown[]) =>
      mocks.start(...args),
    readImPresenceUiApiV1PluginsImPresenceGet: (...args: unknown[]) =>
      mocks.presence(...args),
  };
});

class TestEventSource {
  static instances: TestEventSource[] = [];
  onerror: (() => void) | null = null;
  onopen: (() => void) | null = null;
  closed = false;
  private readonly listeners = new Map<string, EventListener[]>();
  readonly url: string;

  constructor(url: string | URL) {
    this.url = String(url);
    TestEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: EventListener): void {
    const listeners = this.listeners.get(type) ?? [];
    this.listeners.set(type, [...listeners, listener]);
  }

  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.set(
      type,
      (this.listeners.get(type) ?? []).filter((candidate) => candidate !== listener),
    );
  }

  close(): void {
    this.closed = true;
    mocks.close();
  }

  emitError(): void {
    for (const listener of this.listeners.get("error") ?? []) {
      listener(new Event("error"));
    }
    this.onerror?.();
  }

  emitOpen(): void {
    this.onopen?.();
  }

  emitMessage(data: string, type = "message"): void {
    const event = new MessageEvent(type, { data });
    for (const listener of this.listeners.get(type) ?? []) {
      listener(event);
    }
  }
}

const routeApi = {
  fetch: vi.fn(),
  rootUrl: () => "",
  url: (path: string) => path,
};

// The persisted payload holds a credential as a reference; the view collapses
// that reference to the name of the secret backing it. The editor reads and
// writes the payload, so the two shapes stay apart here as they do on the wire.
const MAIN_PROFILE_PAYLOAD = {
  enabled: true,
  fields: {},
  name: "main",
  secret_refs: { token: { kind: "opaque_secret_ref", name: "gateway.telegram.main.token" } },
};

const GATEWAY_COMMON = {
  config_state: "required" as const,
  editor_kind: "im" as const,
  inheritance_units: [{ field_name: "profiles", identity_key: "name" }],
  inherited_sources: [],
  local_values: { profiles: [MAIN_PROFILE_PAYLOAD] },
  name: "telegram",
  optional: [],
  owner_id: "local",
  owner_kind: "instance" as const,
  read_only: false,
  removals: [],
  required: [],
  runtime_view: { profiles: [] },
  version: "1.0.0",
  values: {
    profiles: [{
      enabled: true,
      fields: {},
      name: "main",
      secret_refs: { token: "gateway.telegram.main.token" },
    }],
  },
};

const TWO_PROFILES = [
  { enabled: true, fields: { account: "first" }, name: "first", secret_refs: {} },
  { enabled: true, fields: { account: "second" }, name: "second", secret_refs: {} },
];

const NEXT_PROFILE = {
  enabled: false,
  fields: { token: "next-token" },
  name: "next",
  secret_refs: {},
};

const parsedView = parsePluginConfigView(GATEWAY_COMMON);
if (parsedView.editor_kind !== "im") {
  throw new Error("IM fixture is invalid");
}
const view = parsedView;

describe("PluginIMConfigurationEditor", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("EventSource", TestEventSource);
    routeApi.fetch.mockImplementation(async () => Response.json(GATEWAY_COMMON));
    mocks.contract.mockResolvedValue({
      attachment_supported: false,
      display_name: "Telegram",
      fields: [{
        advanced: false,
        helper: "Bot token",
        key: "token",
        label: "Token",
        required: true,
        secret: true,
        source_url: "",
        validation_hint: "",
      }],
      inbound_supported: true,
      ingress_mechanisms: ["polling"],
      known_limitations: [],
      outbound_supported: true,
      platform: "telegram",
      reply_addressable: true,
      setup_mode: "qr",
      setup_steps: [],
      startup_supported: true,
    });
    mocks.start.mockResolvedValue({
      expire_at: null,
      message: "scan again",
      platform: "telegram",
      qr_artifact: "",
      qr_content: "",
      session_id: "session-1",
      state: "expired",
    });
    mocks.refresh.mockResolvedValue({
      expire_at: null,
      message: "ready",
      platform: "telegram",
      qr_artifact: "",
      qr_content: "",
      session_id: "session-1",
      state: "ready",
    });
  });

  afterEach(() => {
    document.body.innerHTML = "";
    TestEventSource.instances = [];
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it("keeps an IM field editable while resolving the reader's language", async () => {
    const contract = await mocks.contract();
    contract.fields[0].label = { en: "Credential", "zh-CN": "凭据" };
    contract.fields[0].helper = { en: "Provided by the service", "zh-CN": "由服务提供" };
    mocks.contract.mockResolvedValue(contract);
    const labels: string[] = [];
    const helpers: string[] = [];
    try {
      for (const locale of [Locale.EN, Locale.ZH_CN]) {
        setLocale(locale);
        const container = document.createElement("div"), root = createQueryRoot(container);
        try {
          await act(async () => root.render(<PluginConfigEditor busy={false} onSave={vi.fn()} routeApi={routeApi} view={view} />));
          await act(async () => Promise.resolve());
          const input = container.querySelector<HTMLInputElement>('input[type="password"]');
          expect(input).not.toBeNull();
          expect(input?.disabled).toBe(false);
          expect(input?.required).toBe(false);
          labels.push(input?.closest("label")?.textContent ?? "");
          helpers.push(input?.closest("label")?.querySelector("small")?.textContent ?? "");
        } finally { await act(async () => root.unmount()); }
      }
      expect(labels[0]).not.toBe("");
      expect(labels[1]).not.toBe(labels[0]);
      expect(helpers[0]).not.toBe("");
      expect(helpers[1]).not.toBe(helpers[0]);
    } finally { setLocale(Locale.EN); }
  });

  it("uses only Plugin-owned contract, session, refresh, and SSE endpoints", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={view}
      />,
    ));
    await act(async () => Promise.resolve());

    const token = container.querySelector<HTMLInputElement>('input[type="password"]');
    expect(token?.placeholder).toBe("Stored value present");
    expect(token?.required).toBe(false);
    const start = [...container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent?.includes("Start QR login"));
    await act(async () => start?.click());

    expect(mocks.start).toHaveBeenCalledWith(
      "telegram",
      expect.objectContaining({
        name: "main",
        owner: { owner_id: "instance", scope: "instance" },
        platform: "telegram",
      }),
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      routeApi.fetch,
    );
    expect(TestEventSource.instances[0]?.url).toContain(
      "/ui-api/v1/plugins/telegram/im/session-events/session-1",
    );
    const refresh = [...container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent?.includes("Refresh QR"));
    await act(async () => refresh?.click());
    expect(mocks.refresh).toHaveBeenCalledWith(
      "telegram",
      "session-1",
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      routeApi.fetch,
    );

    await act(async () => root.unmount());
    expect(mocks.close).toHaveBeenCalled();
  });

  it("provides an explicit empty-profile state that can create the first profile", async () => {
    const emptyView = parsePluginConfigView({
      ...view,
      local_values: { profiles: [] },
      values: { profiles: [] },
    });
    if (emptyView.editor_kind !== "im") {
      throw new Error("IM fixture is invalid");
    }
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={emptyView}
      />,
    ));
    expect(container.textContent).toContain("No IM profiles are configured.");
    const add = [...container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent?.includes("Add IM profile"));
    await act(async () => add?.click());
    expect(container.querySelector("legend")?.textContent).toBe("Telegram");
    await act(async () => root.unmount());
  });

  it("starts QR login for the profile whose action was clicked", async () => {
    const multiProfileView = parsePluginConfigView({
      ...view,
      local_values: { profiles: TWO_PROFILES },
      values: { profiles: TWO_PROFILES },
    });
    if (multiProfileView.editor_kind !== "im") {
      throw new Error("IM fixture is invalid");
    }
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={multiProfileView}
      />,
    ));
    await act(async () => Promise.resolve());
    const fieldsets = container.querySelectorAll("fieldset");
    const secondStart = [...fieldsets[1]!.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent?.includes("Start QR login"));
    await act(async () => secondStart?.click());

    expect(mocks.start).toHaveBeenCalledWith(
      "telegram",
      expect.objectContaining({
        fields: { account: "second" },
        name: "second",
      }),
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      routeApi.fetch,
    );
    await act(async () => root.unmount());
  });

  it("closes after stream errors and rebuilds same-id refresh", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={view}
      />,
    ));
    await act(async () => Promise.resolve());
    await clickButton(container, "Start QR login");
    const firstSource = TestEventSource.instances[0];
    if (firstSource === undefined) {
      throw new Error("IM EventSource was not created");
    }

    await act(async () => firstSource.emitError());
    expect(firstSource.closed).toBe(true);
    expect(container.textContent).toContain(
      "The telegram IM sign-in stream never opened.",
    );

    await clickButton(container, "Start QR login");
    const openedSource = TestEventSource.instances[1];
    if (openedSource === undefined) {
      throw new Error("Restarted IM EventSource was not created");
    }
    await act(async () => openedSource.emitOpen());
    await act(async () => openedSource.emitError());
    expect(openedSource.closed).toBe(true);
    expect(container.textContent).not.toContain("session event stream failed before opening");

    await clickButton(container, "Refresh QR");
    expect(TestEventSource.instances).toHaveLength(3);
    expect(openedSource.closed).toBe(true);
    expect(TestEventSource.instances[2]?.url).toBe(openedSource.url);
    await act(async () => root.unmount());
  });

  it("refreshes a completed login without replacing draft options or other connections", async () => {
    mocks.contract.mockResolvedValue({
      platform: "weixin", display_name: "Weixin", setup_mode: "qr", startup_supported: true,
      fields: [
        { key: "account_id", label: "Account", system_written: true },
        { key: "token", label: "Token", secret: true, system_written: true },
        { key: "base_url", label: "API URL", helper: "", validation_hint: "", advanced: true },
      ],
    });
    const profiles = [
      { name: "main", enabled: false, fields: { base_url: "https://before.example" }, secret_refs: {} },
      { name: "second", enabled: false, fields: {}, secret_refs: {} },
    ];
    const currentView = parsePluginConfigView({ ...GATEWAY_COMMON, name: "weixin", local_values: { profiles }, values: { profiles } });
    routeApi.fetch.mockResolvedValue(Response.json({ ...GATEWAY_COMMON, name: "weixin", local_values: { profiles: [{ ...profiles[0], fields: { account_id: "account-42", base_url: "https://before.example" }, secret_refs: { token: { kind: "opaque_secret_ref", name: "saved-reference" } }, account_identity: { principal: "account-42", service: "weixin" } }] } }));
    const container = document.createElement("div"), root = createQueryRoot(container);
    const save = vi.fn(async () => undefined);
    try {
      await act(async () => root.render(<PluginConfigEditor busy={false} onSave={save} routeApi={routeApi} view={currentView} />));
      const first = container.querySelector("fieldset")!;
      await act(async () => first.querySelector("summary")?.click());
      const option = first.querySelector<HTMLInputElement>('input[type="text"]')!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(option, "https://draft.example");
        option.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () => first.querySelector<HTMLButtonElement>("button")?.click());
      const source = TestEventSource.instances[0]!;
      await act(async () => source.emitMessage(JSON.stringify({ session_id: "session-1", platform: "weixin", name: "main", state: "completed" })));
      expect(first.querySelector('[role="status"]')?.textContent).toContain("account-42");
      expect(option.value).toBe("https://draft.example");
      expect(container.querySelectorAll("fieldset")).toHaveLength(2);
      expect(container.textContent).not.toContain("saved-reference");
      await act(async () => container.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
      expect(save).toHaveBeenCalledWith({ removals: [], values: { profiles: [
        { ...profiles[0], fields: { account_id: "account-42", base_url: "https://draft.example" }, secret_refs: { token: { kind: "opaque_secret_ref", name: "saved-reference" } }, account_identity: { principal: "account-42", service: "weixin" } },
        profiles[1],
      ] } });
    } finally { await act(async () => root.unmount()); }
  });

  it.each(["completed", "expired", "failed", "cancelled"] as const)(
    "closes after terminal IM state %s",
    async (state) => {
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createQueryRoot(container);
      await act(async () => root.render(
        <PluginConfigEditor
          busy={false}
          onSave={vi.fn(async () => undefined)}
          routeApi={routeApi}
          view={view}
        />,
      ));
      await act(async () => Promise.resolve());
      await clickButton(container, "Start QR login");
      const source = TestEventSource.instances[0];
      if (source === undefined) {
        throw new Error("IM EventSource was not created");
      }

      await act(async () => source.emitMessage(JSON.stringify({
        expire_at: null,
        message: state,
        name: "main",
        platform: "telegram",
        qr_artifact: null,
        qr_content: null,
        recovery_code: null,
        session_id: "session-1",
        state,
      })));

      expect(source.closed).toBe(true);
      await act(async () => root.unmount());
    },
  );

  it("clears profile draft and active session when the IM view identity changes", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={view}
      />,
    ));
    await act(async () => Promise.resolve());
    await clickButton(container, "Start QR login");
    expect(container.textContent).toContain("scan again");

    const nextView = parsePluginConfigView({
      ...view,
      local_values: { profiles: [NEXT_PROFILE] },
      name: "telegram-next",
      values: { profiles: [NEXT_PROFILE] },
    });
    if (nextView.editor_kind !== "im") {
      throw new Error("IM fixture is invalid");
    }
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={nextView}
      />,
    ));
    await act(async () => Promise.resolve());

    expect(container.querySelector<HTMLInputElement>('input[type="password"]')?.value).toBe(
      "next-token",
    );
    expect(container.textContent).not.toContain("scan again");
    expect(TestEventSource.instances[0]?.closed).toBe(true);
    await act(async () => root.unmount());
  });

  it("keeps the active session when the same IM runtime projection updates", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createQueryRoot(container);
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={view}
      />,
    ));
    await act(async () => Promise.resolve());
    await clickButton(container, "Start QR login");
    const source = TestEventSource.instances[0];

    const runtimeUpdate = parsePluginConfigView({
      ...view,
      runtime_view: { profiles: [] },
    });
    if (runtimeUpdate.editor_kind !== "im") {
      throw new Error("IM fixture is invalid");
    }
    await act(async () => root.render(
      <PluginConfigEditor
        busy={false}
        onSave={vi.fn(async () => undefined)}
        routeApi={routeApi}
        view={runtimeUpdate}
      />,
    ));

    expect(container.textContent).toContain("scan again");
    expect(source?.closed).toBe(false);
    await act(async () => root.unmount());
  });
});

async function clickButton(container: HTMLElement, label: string): Promise<void> {
  const button = [...container.querySelectorAll<HTMLButtonElement>("button")]
    .find((candidate) => candidate.textContent?.includes(label));
  if (button === undefined) {
    throw new Error(`Button label=${label} was not rendered`);
  }
  await act(async () => button.click());
}
