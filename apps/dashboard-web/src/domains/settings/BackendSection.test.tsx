// @vitest-environment jsdom

import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { DEMO_BACKEND_SECTIONS } from "./__tests__/backendSectionFixtures";
import type { DemoBackendWalkthrough } from "./__tests__/backendSectionFixtures";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { ApiError } from "@/infra/platform/apiError";
import { DashboardRemoteAccessPhase } from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n/t";
import type {
  BackendAccessView,
  BackendSectionView,
  DashboardHealthReportView,
  ProductUpdateSummary,
} from "@/generated/ui/schemas";
import { ConnectionsGroup, ProductUpdatesGroup } from "./BackendSection";

const setActiveConnection = vi.fn();
const addRemoteConnection = vi.fn();
const removeConnection = vi.fn();
const setUpdateDialogOpen = vi.fn();
let runtimeMode = "web-browser";
let apiRootUrl = "http://127.0.0.1:8000";
let connectionBook = {
  activeId: "local",
  entries: [
    { id: "local", kind: "local", label: "Local", apiBaseUrl: "" },
  ],
};

vi.mock("@/app/providers", () => ({
  useAppServices: () => {
    const api = {
      rootUrl: () => apiRootUrl,
      url: (path: string) => path,
      fetch: vi.fn(),
    };
    return {
      api,
      clientFor: (origin: string) => ({ ...api, rootUrl: () => origin || apiRootUrl }),
      runtime: {
        mode: runtimeMode,
      },
    };
  },
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    addRemoteConnection,
    connectionBook,
    loading: false,
    removeConnection,
    setActiveConnection,
  }),
}));

const refetchSummary = vi.fn();
let productUpdateSummary: ProductUpdateSummary = {
  current_product_version: "0.0.1",
  current_backend_version: "0.0.1",
  latest_product_version: "0.0.1",
  status: "up-to-date",
  detail: "Perdura 0.0.1 is up to date.",
  guided_upgrade: {
    title: "Upgrade",
    summary: "Follow the upgrade guide.",
    steps: ["Upgrade."],
    primary_command: null,
    primary_url: null,
  },
};
let productUpdateData: ProductUpdateSummary | null | undefined;
let productUpdateError: unknown = null;
let productUpdateFetching = false;

vi.mock("@/app/useProductUpdateSummary", () => ({
  useProductUpdateSummary: () => ({
    data: productUpdateData === undefined ? productUpdateSummary : productUpdateData,
    error: productUpdateError,
    isLoading: false,
    isFetching: productUpdateFetching,
    refetch: refetchSummary,
  }),
}));

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({ setUpdateDialogOpen }),
}));

// The host's own phase payloads, shared with the demo walkthrough surface so both
// exercise identical projections (domains/demo_fixture/demoBackendSection.ts).
let accessView: BackendAccessView = DEMO_BACKEND_SECTIONS.disabled.access;

function sectionWith(access: BackendAccessView): BackendSectionView {
  return { ...DEMO_BACKEND_SECTIONS.disabled, access };
}

let sectionObservation: "loaded" | "loading" | "failed" = "loaded";
let sectionFetching = false;

vi.mock("@/infra/query/backendSectionQuery", () => ({
  useBackendSectionQuery: () => ({
    data: sectionObservation === "loaded" ? sectionWith(accessView) : undefined,
    error: sectionObservation === "failed" ? new Error("Connection interrupted") : null,
    isLoading: sectionObservation === "loading",
    isFetching: sectionFetching,
  }),
}));

let healthReport: DashboardHealthReportView = {
  profile: "quick",
  status: "ok",
  items: [],
};

const disableRemoteAccess = vi.hoisted(() => vi.fn());
const revokeDevice = vi.hoisted(() => vi.fn());
const renameDevice = vi.hoisted(() => vi.fn());
const enableRemoteAccess = vi.hoisted(() => vi.fn());
const loginRemoteAccess = vi.hoisted(() => vi.fn());
const pendingPairingRead = vi.hoisted(() => vi.fn());
const allowPairing = vi.hoisted(() => vi.fn());
const denyPairing = vi.hoisted(() => vi.fn());

vi.mock("@/generated/ui/client", async (importOriginal) => ({
  ...(await importOriginal()),
  checkHealthUiApiV1HealthCheckPost: vi.fn(() => Promise.resolve(healthReport)),
  disableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessDisablePost:
    disableRemoteAccess,
  enableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessEnablePost:
    enableRemoteAccess,
  loginBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessLoginPost:
    loginRemoteAccess,
  backendPendingPairing: pendingPairingRead,
  allowBackendPairingEndpointUiApiV1BackendPairingPairingIdAllowPost: allowPairing,
  denyBackendPairingEndpointUiApiV1BackendPairingPairingIdDenyPost: denyPairing,
  renameBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRenamePost: renameDevice,
  revokeBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRevokePost:
    revokeDevice,
}));

const qrToDataUrl = vi.hoisted(() =>
  vi.fn().mockResolvedValue("data:image/png;base64,qr"),
);

vi.mock("qrcode", () => ({
  default: { toDataURL: qrToDataUrl },
}));

const DEMO_ACCOUNT = "demo-operator@example.com";
// The host's own words for the phase that carries external output: the reason
// sentence is this surface's copy, the output underneath is the tool's.
const DEMO_SERVE_FAILURE_OUTPUT = "Access denied: serve config access denied";
const DEMO_PAIRING_URL =
  DEMO_BACKEND_SECTIONS.enabled.access.pairing?.dashboard_url ?? "";

function buttonWithText(
  container: HTMLElement,
  text: string,
): HTMLButtonElement {
  const button = Array.from(container.querySelectorAll("button")).find(
    (candidate) => candidate.textContent === text,
  );
  if (button === undefined) {
    throw new Error(`Expected button ${JSON.stringify(text)}.`);
  }
  return button;
}


type MountedSurface = {
  container: HTMLElement;
  refresh: () => Promise<void>;
  unmount: () => Promise<void>;
};

async function mountConnections(): Promise<MountedSurface> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  await act(async () => {
    root.render(
      <QueryClientProvider client={queryClient}>
        <ConnectionsGroupHarness />
      </QueryClientProvider>,
    );
  });
  await act(async () => {
    await Promise.resolve();
  });
  const refresh = async () => {
    await act(async () => root.render(
      <QueryClientProvider client={queryClient}>
        <ConnectionsGroupHarness />
      </QueryClientProvider>,
    ));
  };
  return { container, refresh, unmount: () => unmountRoot(root) };
}

async function unmountRoot(root: Root): Promise<void> {
  await act(async () => root.unmount());
}

function nextStep(container: HTMLElement): HTMLElement | null {
  return container.querySelector<HTMLElement>(".connection-next-step");
}

function nextStepControls(container: HTMLElement): HTMLElement | null {
  return container.querySelector<HTMLElement>(
    ".connection-row--next-step .connection-row-controls",
  );
}

async function chooseRemote(container: HTMLElement): Promise<void> {
  const { remote } = scopeOptions(container);
  if (remote.getAttribute("aria-pressed") !== "true") {
    await act(async () => remote.click());
  }
}
function scopeOptions(container: HTMLElement): {
  local: HTMLButtonElement;
  remote: HTMLButtonElement;
} {
  const options = Array.from(
    container.querySelectorAll<HTMLButtonElement>(".settings-scope-option"),
  );
  const [local, remote] = options;
  if (local === undefined || remote === undefined) {
    throw new Error("Expected both access scope options to render.");
  }
  return { local, remote };
}

// Every host phase, plus the named reason variants that one phase alone cannot
// reach. Adding a phase to the wire contract fails the table below to compile.
const WALKTHROUGH_NAMES = [
  ...DashboardRemoteAccessPhase.options,
  "daemon-not-running",
] as const satisfies readonly DemoBackendWalkthrough[];

/**
 * What each host state is allowed to offer. Every entry is the observable action
 * set and the observable copy of one walkthrough entry, so a projection change
 * that widens or narrows what an operator can do, or is told, has to be
 * restated here. The next step is the block a person sees after choosing
 * anywhere access (or that the host forces open by opening or failing);
 * `primaryKey` is the catalog key of the button this surface renders for the
 * projected action; enable and disable are absent from it by contract, because
 * the scope switch is their only control. `reasonKey` is the sentence rendered
 * for the host's structured reason kind; hostOutput is the external tool's own
 * output, which no surface rewrites.
 */
type WalkthroughContract = {
  accountShown: boolean;
  hostOutput: string | null;
  loginHref: string | null;
  nextStep: boolean;
  nextStepBeforeChoice: boolean;
  primaryKey: TranslationKey | null;
  reasonKey: TranslationKey;
  reasonIsFailure: boolean;
  recheck: boolean;
  remoteGuide: boolean;
  setupCommand: string | null;
};

const WALKTHROUGH_CONTRACT: Readonly<
  Record<DemoBackendWalkthrough, WalkthroughContract>
> = {
  unavailable: {
    accountShown: false,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: false,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.clientNotInstalled",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: "perdura remote-access setup",
  },
  "daemon-not-running": {
    accountShown: false,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: false,
    primaryKey: "settings.backendSection.access.actions.setup",
    reasonKey: "settings.backendSection.access.reasons.daemonNotRunning",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  "signed-out": {
    accountShown: false,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: false,
    primaryKey: "settings.backendSection.access.actions.login",
    reasonKey: "settings.backendSection.access.reasons.deviceNotSignedIn",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  disabled: {
    accountShown: true,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: false,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.daemonReady",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  "approval-required": {
    accountShown: true,
    hostOutput: null,
    loginHref: "https://login.tailscale.com/a/demo-authorization",
    nextStep: true,
    nextStepBeforeChoice: false,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.funnelAuthorizationRequired",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  opening: {
    accountShown: true,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: true,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.funnelOriginNotReady",
    reasonIsFailure: false,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  // Running: nothing is left to do, so there is no next step to show.
  enabled: {
    accountShown: true,
    hostOutput: null,
    loginHref: null,
    nextStep: false,
    nextStepBeforeChoice: false,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.daemonReady",
    reasonIsFailure: false,
    recheck: false,
    remoteGuide: true,
    setupCommand: null,
  },
  conflict: {
    accountShown: false,
    hostOutput: null,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: true,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.funnelPortConflict",
    reasonIsFailure: true,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
  failed: {
    accountShown: true,
    hostOutput: DEMO_SERVE_FAILURE_OUTPUT,
    loginHref: null,
    nextStep: true,
    nextStepBeforeChoice: true,
    primaryKey: null,
    reasonKey: "settings.backendSection.access.reasons.funnelCommandFailed",
    reasonIsFailure: true,
    recheck: true,
    remoteGuide: false,
    setupCommand: null,
  },
};

describe("BackendSection remote access phases", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    runtimeMode = "web-browser";
    accessView = DEMO_BACKEND_SECTIONS.disabled.access;
    sectionObservation = "loaded";
    sectionFetching = false;
    productUpdateFetching = false;
    disableRemoteAccess.mockReset();
    enableRemoteAccess.mockReset();
    loginRemoteAccess.mockReset();
    refetchSummary.mockReset().mockResolvedValue(undefined);
    pendingPairingRead.mockReset().mockResolvedValue([]);
    qrToDataUrl.mockClear();
  });

  afterEach(() => {
    document.body.innerHTML = "";
    setLocale(Locale.EN);
  });

  it.each(WALKTHROUGH_NAMES)(
    "offers only the %s host state's own actions",
    async (name) => {
      accessView = DEMO_BACKEND_SECTIONS[name].access;
      enableRemoteAccess.mockResolvedValue(accessView);
      const contract = WALKTHROUGH_CONTRACT[name];
      const { container, unmount } = await mountConnections();

      // The next step is held back until anywhere access is chosen, unless the
      // host itself forces it open.
      expect(nextStep(container) !== null).toBe(contract.nextStepBeforeChoice);
      await chooseRemote(container);
      expect(scopeOptions(container).remote.getAttribute("aria-pressed")).toBe(
        String(accessView.mapping !== "unknown" && accessView.primary_action !== "enable"),
      );
      expect(nextStep(container) !== null).toBe(contract.nextStep);

      expect(container.querySelector(".settings-remote-guide") !== null).toBe(
        contract.remoteGuide,
      );
      if (contract.remoteGuide) {
        // The QR carries no code to read; the code is compared after scanning.
        expect(container.querySelector(".settings-remote-guide .pairing-code")).toBeNull();
      }

      const accountChip = container.querySelector(".identity-value");
      if (contract.accountShown) {
        expect(accountChip?.textContent).toBe(DEMO_ACCOUNT);
      } else {
        expect(accountChip).toBeNull();
      }

      if (contract.nextStep) {
        const controls = nextStepControls(container);
        expect(
          controls?.querySelector(".btn--secondary.settings-access-action")
            ?.textContent ?? null,
        ).toBe(contract.recheck ? t("settings.backendSection.access.recheck") : null);
        const primary = controls?.querySelector(".btn--primary");
        expect(primary?.textContent ?? null).toBe(
          contract.primaryKey === null ? null : t(contract.primaryKey),
        );
        expect(
          primary?.classList.contains("settings-access-action") ?? false,
        ).toBe(contract.primaryKey !== null);

        const loginLink = nextStep(container)?.querySelector("a");
        expect(loginLink?.getAttribute("href") ?? null).toBe(contract.loginHref);
        if (contract.loginHref !== null) {
          expect(loginLink?.getAttribute("target")).toBe("_blank");
          expect(loginLink?.getAttribute("rel")).toContain("noopener");
        }

        expect(
          nextStep(container)?.querySelector(".settings-setup-command")
            ?.textContent ?? null,
        ).toBe(contract.setupCommand);

        const neutralNotes = Array.from(
          nextStep(container)?.querySelectorAll<HTMLElement>(".settings-inline-note") ?? [],
        ).map((note) => note.textContent);
        const failureNotes = Array.from(
          nextStep(container)?.querySelectorAll(".failure-note__statement") ?? [],
          (note) => note.textContent,
        );
        if (contract.reasonIsFailure) {
          expect(failureNotes).toContain(t(contract.reasonKey));
          expect(neutralNotes).not.toContain(t(contract.reasonKey));
        } else {
          expect(neutralNotes[0]).toBe(t(contract.reasonKey));
          expect(failureNotes).not.toContain(t(contract.reasonKey));
        }

        expect(
          nextStep(container)?.querySelector(".settings-json-block")?.textContent ??
            null,
        ).toBe(contract.hostOutput);
      }

      await unmount();
    },
  );

  it("renders a failed phase's reason exactly once", async () => {
    accessView = DEMO_BACKEND_SECTIONS.failed.access;
    const { container, unmount } = await mountConnections();

    const reason = t(WALKTHROUGH_CONTRACT.failed.reasonKey);
    const notes = Array.from(
      nextStep(container)?.querySelectorAll<HTMLElement>("*") ?? [],
    ).filter((node) => node.children.length === 0 && node.textContent === reason);
    expect(notes).toHaveLength(1);

    await unmount();
  });

  it("states a taken port at the same severity as a rejected command", async () => {
    const occupyingTarget = "HTTPS port 8443: http://127.0.0.1:9999";
    accessView = {
      ...DEMO_BACKEND_SECTIONS.conflict.access,
      reason: { kind: "funnel-port-conflict", detail: occupyingTarget },
    };
    const { container: conflict, unmount: unmountConflict } =
      await mountConnections();
    const conflictNote = conflict.querySelector<HTMLElement>(
      ".connection-next-step .failure-note__statement",
    );
    expect(conflictNote?.textContent).toBe(t(WALKTHROUGH_CONTRACT.conflict.reasonKey));
    expect(nextStep(conflict)?.querySelector(".settings-json-block")?.textContent).toBe(
      occupyingTarget,
    );
    await unmountConflict();

    accessView = DEMO_BACKEND_SECTIONS.failed.access;
    const { container: failed, unmount: unmountFailed } =
      await mountConnections();
    const failedNote = failed.querySelector<HTMLElement>(
      ".connection-next-step .failure-note__statement",
    );
    expect(failedNote?.textContent).toBe(t(WALKTHROUGH_CONTRACT.failed.reasonKey));
    expect(conflictNote?.className).toBe(failedNote?.className);
    await unmountFailed();
  });

  it.each([
    ["not installed", DEMO_BACKEND_SECTIONS.unavailable.access, "local"],
    ["not signed in", DEMO_BACKEND_SECTIONS["signed-out"].access, "local"],
    ["stopped", DEMO_BACKEND_SECTIONS["daemon-not-running"].access, "local"],
    ["not running", DEMO_BACKEND_SECTIONS["daemon-not-running"].access, "local"],
    ["off", DEMO_BACKEND_SECTIONS.disabled.access, "local"],
    ["on", DEMO_BACKEND_SECTIONS.enabled.access, "remote"],
    ["no answer", { ...DEMO_BACKEND_SECTIONS["daemon-not-running"].access, reason: { kind: "funnel-status-unavailable" }, primary_action: "disable", mapping: "unknown" }, "unknown"],
    ["status garbage", { ...DEMO_BACKEND_SECTIONS["daemon-not-running"].access, reason: { kind: "funnel-status-malformed" }, primary_action: "disable", mapping: "unknown" }, "unknown"],
    ["funnel error", { ...DEMO_BACKEND_SECTIONS.failed.access, reason: { kind: "funnel-status-unavailable" }, primary_action: "disable", mapping: "unknown" }, "unknown"],
    ["funnel garbage", { ...DEMO_BACKEND_SECTIONS.failed.access, reason: { kind: "funnel-status-malformed" }, primary_action: "disable", mapping: "unknown" }, "unknown"],
  ] as const)("shows the access scope and handles Local only when %s", async (_name, access, scope) => {
    accessView = access;
    disableRemoteAccess.mockResolvedValue(accessView);
    const { container, unmount } = await mountConnections();
    const { local, remote } = scopeOptions(container);
    expect(local.getAttribute("aria-pressed")).toBe(String(scope === "local"));
    expect(remote.getAttribute("aria-pressed")).toBe(String(scope === "remote"));
    expect(container.textContent?.includes(t("settings.backendSection.access.maybePublic"))).toBe(scope === "unknown");
    if (scope === "unknown") {
      expect(remote.disabled).toBe(true);
      expect(nextStep(container)?.textContent).toContain(t("settings.backendSection.access.localOnlyTitle"));
    }
    await act(async () => local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(scope === "local" ? 0 : 1);
    expect(enableRemoteAccess).not.toHaveBeenCalled();
    await unmount();
  });

  it.each([
    ["origin timeout", "funnel-origin-timeout", "open"],
    ["failed command", "funnel-command-failed", "unknown"],
    ["approval pending", "funnel-authorization-required", "unknown"],
  ] as const)("offers both retry and closure during %s", async (_state, kind, mapping) => {
    const access = {
      ...DEMO_BACKEND_SECTIONS.failed.access,
      phase: kind === "funnel-authorization-required" ? "approval-required" : "failed",
      reason: { kind },
      primary_action: "enable",
      mapping,
    } as const;
    accessView = access;
    disableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.disabled.access);
    enableRemoteAccess.mockResolvedValue(access);
    const { container, unmount } = await mountConnections();
    const { local, remote } = scopeOptions(container);
    expect(local.getAttribute("aria-pressed")).toBe("false");
    expect(remote.getAttribute("aria-pressed")).toBe("false");
    expect(nextStep(container)?.textContent).toContain(t("settings.backendSection.access.maybePublic"));
    await act(async () => remote.click());
    expect(enableRemoteAccess).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.waitFor(
        () => expect(scopeOptions(container).local.disabled).toBe(false),
        untilObserved,
      );
    });
    await act(async () => scopeOptions(container).local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(1);
    await unmount();
  });

  it.each([
    ["opening", DEMO_BACKEND_SECTIONS.opening.access, true, true],
    ["approval with mapping", { ...DEMO_BACKEND_SECTIONS["approval-required"].access, mapping: "open" }, false, true],
    ["failure with mapping", { ...DEMO_BACKEND_SECTIONS.failed.access, mapping: "open" }, false, true],
    ["mixed conflict", { ...DEMO_BACKEND_SECTIONS.conflict.access, mapping: "open", primary_action: "disable" }, false, true],
    ["foreign conflict", DEMO_BACKEND_SECTIONS.conflict.access, false, false],
    ["idle login with listener failure", { ...DEMO_BACKEND_SECTIONS.failed.access, mapping: "unknown", reason: { kind: "funnel-status-unavailable" }, primary_action: "disable" }, false, true],
  ] as const)("shows the mapping and available actions during %s", async (_state, access, selected, canClose) => {
    accessView = access;
    enableRemoteAccess.mockResolvedValue(accessView);
    disableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.disabled.access);
    const { container, unmount } = await mountConnections();
    const { local, remote } = scopeOptions(container);
    expect(local.getAttribute("aria-pressed")).toBe("false");
    expect(remote.getAttribute("aria-pressed")).toBe(String(selected));
    expect(local.disabled).toBe(!canClose);
    const warning = t(canClose
      ? "settings.backendSection.access.maybePublic"
      : "settings.backendSection.access.publicUnconfirmed");
    expect(nextStep(container)?.textContent?.includes(warning)).toBe(!selected);
    await act(async () => remote.click());
    expect(enableRemoteAccess).toHaveBeenCalledTimes(access.primary_action === "enable" ? 1 : 0);
    await act(async () => {
      await vi.waitFor(() => expect(local.disabled).toBe(!canClose), untilObserved);
    });
    await act(async () => local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(canClose ? 1 : 0);
    await unmount();
  });

  it.each(["approval-required", "failed"] as const)(
    "reports a closed mapping during %s and retries on the next click",
    async (phase) => {
      const { container, refresh, unmount } = await mountConnections();
      accessView = { ...DEMO_BACKEND_SECTIONS[phase].access, mapping: "closed" };
      enableRemoteAccess.mockResolvedValue(accessView);
      await chooseRemote(container);
      await refresh();
      const { local, remote } = scopeOptions(container);
      expect(remote.getAttribute("aria-pressed")).toBe("false");
      expect(nextStep(container)?.textContent).not.toContain(t("settings.backendSection.access.maybePublic"));
      expect(nextStep(container)?.textContent).not.toContain("Access from anywhere is ready.");
      expect(nextStep(container)?.textContent).toContain(t(WALKTHROUGH_CONTRACT[phase].reasonKey));
      await act(async () => remote.click());
      expect(enableRemoteAccess).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.waitFor(() => expect(local.disabled).toBe(false), untilObserved);
      });
      await act(async () => local.click());
      expect(local.getAttribute("aria-pressed")).toBe("true");
      expect(disableRemoteAccess).not.toHaveBeenCalled();
      await unmount();
    },
  );

  it("retries Anywhere after a sign-in ends with closed access", async () => {
    accessView = DEMO_BACKEND_SECTIONS["signed-out"].access;
    const { container, refresh, unmount } = await mountConnections();
    await chooseRemote(container);
    const login = buttonWithText(container, t("settings.backendSection.access.actions.login"));
    loginRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.disabled.access);
    await act(async () => login.click());
    expect(loginRemoteAccess).toHaveBeenCalledTimes(1);
    accessView = DEMO_BACKEND_SECTIONS.disabled.access;
    await refresh();
    expect(scopeOptions(container).remote.getAttribute("aria-pressed")).toBe("false");
    expect(nextStep(container)).toBeNull();
    expect(container.textContent).not.toContain("Access from anywhere is ready.");
    enableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.enabled.access);
    await act(async () => scopeOptions(container).remote.click());
    expect(enableRemoteAccess).toHaveBeenCalledTimes(1);
    await unmount();
  });

  it("clears the closed-access instructions once the Host confirms the opening", async () => {
    const { container, refresh, unmount } = await mountConnections();
    enableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.enabled.access);
    await chooseRemote(container);
    accessView = DEMO_BACKEND_SECTIONS.enabled.access;
    await refresh();
    expect(scopeOptions(container).remote.getAttribute("aria-pressed")).toBe("true");
    expect(nextStep(container)).toBeNull();
    await unmount();
  });

  it("offers exactly one control that turns remote access off", async () => {
    accessView = DEMO_BACKEND_SECTIONS.enabled.access;
    disableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.disabled.access);
    const { container, unmount } = await mountConnections();

    const options = scopeOptions(container);
    expect(options.local.disabled).toBe(false);
    await act(async () => options.local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(1);

    // Nothing else on this surface invokes the same command: no action row sits
    // beside the switch, and clicking every other control on the surface leaves
    // the count where the switch left it.
    expect(nextStepControls(container)).toBeNull();
    const others = Array.from(
      container.querySelectorAll<HTMLButtonElement>(
        ".settings-connection-surface button",
      ),
    ).filter((button) => button !== options.local);
    for (const other of others) {
      await act(async () => other.click());
    }
    expect(disableRemoteAccess).toHaveBeenCalledTimes(1);

    await unmount();
  });

  it("localizes the reason and leaves the host's own output untranslated", async () => {
    accessView = DEMO_BACKEND_SECTIONS.failed.access;
    const english = t(WALKTHROUGH_CONTRACT.failed.reasonKey);
    setLocale(Locale.ZH_CN);
    const { container, unmount } = await mountConnections();

    expect(
      container.querySelector(".connection-next-step .failure-note__statement")?.textContent,
    ).toBe(t(WALKTHROUGH_CONTRACT.failed.reasonKey));
    expect(t(WALKTHROUGH_CONTRACT.failed.reasonKey)).not.toBe(
      english,
    );
    expect(
      container.querySelector(".connection-next-step .settings-json-block")
        ?.textContent,
    ).toBe(DEMO_SERVE_FAILURE_OUTPUT);

    await unmount();
  });

  it("never offers a local-origin QR while approval is still pending", async () => {
    accessView = DEMO_BACKEND_SECTIONS["approval-required"].access;
    enableRemoteAccess.mockResolvedValue(accessView);
    const { container, unmount } = await mountConnections();
    await chooseRemote(container);

    const controls = nextStepControls(container);
    expect(controls?.textContent).toContain(t("settings.backendSection.access.recheck"));
    const link = nextStep(container)?.querySelector("a");
    expect(link?.getAttribute("href")).toBe(
      WALKTHROUGH_CONTRACT["approval-required"].loginHref,
    );
    expect(link?.textContent).toBe(
      WALKTHROUGH_CONTRACT["approval-required"].loginHref,
    );
    expect(qrToDataUrl).not.toHaveBeenCalled();
    expect(container.querySelector(".purpose-qr-panel")).toBeNull();

    await unmount();
  });

  it("keeps host access controls read-only when the backend projects no action", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.enabled.access,
      primary_action: null,
    };
    const { container, unmount } = await mountConnections();

    const options = scopeOptions(container);
    expect(options.local.disabled).toBe(true);
    expect(options.remote.disabled).toBe(false);
    expect(nextStepControls(container)).toBeNull();

    await unmount();
  });

  it("offers Anywhere only once the first answer says what choosing it does", async () => {
    sectionObservation = "loading";
    try {
      const { container, unmount } = await mountConnections();
      const { remote } = scopeOptions(container);
      expect(remote.disabled).toBe(true);
      await act(async () => remote.click());
      expect(remote.getAttribute("aria-pressed")).toBe("false");
      await unmount();
    } finally {
      sectionObservation = "loaded";
    }
  });

  it("sends disable when switching to Local only while sign-in waits", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS["signed-out"].access,
      phase: "approval-required",
      primary_action: null,
      authorization_url: "https://login.tailscale.com/a/waiting",
    };
    disableRemoteAccess.mockResolvedValue(accessView);
    const { container, unmount } = await mountConnections();

    await chooseRemote(container);
    const options = scopeOptions(container);
    expect(options.remote.getAttribute("aria-pressed")).toBe("true");
    await act(async () => options.local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(1);
    expect(options.local.getAttribute("aria-pressed")).toBe("true");

    await unmount();
  });

  it.each([Locale.EN, Locale.ZH_CN])("leaves access unconfirmed when the status cannot be read in %s", async (locale) => {
    setLocale(locale);
    for (const kind of ["funnel-status-unavailable", "funnel-status-malformed", "no-answer"] as const) {
      sectionObservation = kind === "no-answer" ? "failed" : "loaded";
      if (kind !== "no-answer") {
        accessView = {
          ...DEMO_BACKEND_SECTIONS.failed.access,
          reason: { kind },
          mapping: "unknown",
          primary_action: "disable",
        };
      }
      disableRemoteAccess.mockClear();
      enableRemoteAccess.mockClear();
      disableRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS.disabled.access);
      const { container, unmount } = await mountConnections();
      const { local, remote } = scopeOptions(container);
      expect(local.getAttribute("aria-pressed")).toBe("false");
      expect(remote.getAttribute("aria-pressed")).toBe("false");
      expect(nextStep(container)?.textContent).toContain(
        locale === Locale.EN ? "may still be reachable" : "可能仍可",
      );
      await act(async () => remote.click());
      expect(enableRemoteAccess).not.toHaveBeenCalled();
      await act(async () => local.click());
      expect(disableRemoteAccess).toHaveBeenCalledTimes(1);
      await unmount();
    }
  });

  it.each(["unavailable", "daemon-not-running"] as const)("keeps a known local scope for %s", async (kind) => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.unavailable.access,
      reason: { kind: kind === "unavailable" ? "client-not-installed" : kind },
    };
    const { container, unmount } = await mountConnections();
    expect(scopeOptions(container).local.getAttribute("aria-pressed")).toBe("true");
    expect(nextStep(container)?.textContent ?? "").not.toContain("may still be reachable");
    await unmount();
  });

  it("does not show Local only as reached until the closing is confirmed", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.failed.access,
      mapping: "unknown",
      reason: { kind: "funnel-closing-unconfirmed", detail: "access denied" },
      primary_action: "disable",
    };
    disableRemoteAccess.mockResolvedValue(accessView);
    enableRemoteAccess.mockResolvedValue(accessView);
    const { container, unmount } = await mountConnections();

    const options = scopeOptions(container);
    expect(options.local.getAttribute("aria-pressed")).toBe("false");
    expect(nextStep(container)?.textContent).toContain(
      t("settings.backendSection.access.reasons.funnelClosingUnconfirmed"),
    );
    await act(async () => options.local.click());
    expect(disableRemoteAccess).toHaveBeenCalledTimes(1);
    expect(options.local.getAttribute("aria-pressed")).toBe("false");
    await act(async () => options.remote.click());
    expect(enableRemoteAccess).toHaveBeenCalledTimes(1);

    await unmount();
  });

  it("does not swallow Start sign-in or update recheck clicks during a background refetch", async () => {
    accessView = DEMO_BACKEND_SECTIONS["signed-out"].access;
    sectionObservation = "loaded";
    sectionFetching = true;
    loginRemoteAccess.mockResolvedValue(DEMO_BACKEND_SECTIONS["approval-required"].access);
    const { container, unmount } = await mountConnections();

    await chooseRemote(container);
    const startButton = buttonWithText(
      container,
      t("settings.backendSection.access.actions.login"),
    );
    const recheckButton = buttonWithText(
      container,
      t("settings.backendSection.access.recheck"),
    );
    expect(startButton.disabled).toBe(false);
    expect(recheckButton.disabled).toBe(false);
    await act(async () => startButton.click());
    expect(loginRemoteAccess).toHaveBeenCalledTimes(1);
    await unmount();

    productUpdateFetching = true;
    const updateContainer = document.createElement("div");
    document.body.appendChild(updateContainer);
    const updateRoot = createRoot(updateContainer);
    await act(async () => {
      updateRoot.render(<ProductUpdatesGroup anchorId="update" />);
    });
    const updateRecheck = buttonWithText(
      updateContainer,
      t("settings.backendSection.updates.recheck"),
    );
    expect(updateRecheck.disabled).toBe(false);
    await act(async () => updateRecheck.click());
    expect(refetchSummary).toHaveBeenCalledTimes(1);
    await unmountRoot(updateRoot);
  });
});

describe("BackendSection phone pairing", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    pendingPairingRead.mockReset().mockResolvedValue([]);
    runtimeMode = "web-browser";
    accessView = DEMO_BACKEND_SECTIONS.enabled.access;
    qrToDataUrl.mockClear();
    revokeDevice.mockReset();
    renameDevice.mockReset();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("shows one QR for the Funnel Dashboard pairing URL once remote access is enabled", async () => {
    const { container, unmount } = await mountConnections();

    await act(async () => {
      await vi.waitFor(() =>
        expect(container.querySelector(".purpose-qr-frame img")).toBeInstanceOf(
          HTMLImageElement,
        ),
        untilObserved,
      );
    });

    expect(qrToDataUrl).toHaveBeenCalledWith(
      DEMO_PAIRING_URL,
      expect.objectContaining({ errorCorrectionLevel: "M" }),
    );
    expect(container.querySelectorAll(".purpose-qr-panel")).toHaveLength(1);
    const guide = container.querySelector(".settings-remote-guide");
    expect(guide?.closest("section")?.querySelector("h2")?.textContent).toBe(
      t("settings.backendSection.access.connectAnotherDevice"),
    );
    expect(guide?.querySelector(".pairing-code")).toBeNull();
    expect(guide?.textContent).not.toContain(DEMO_BACKEND_SECTIONS.enabled.access.pairing?.display_code ?? "");
    expect(guide?.textContent).toContain(
      t("settings.backendSection.access.openDashboardQr"),
    );
    const publicUrl = Array.from(container.querySelectorAll(".connection-row")).find(
      (row) =>
        row.querySelector(".connection-row-label")?.textContent ===
        t("settings.backendSection.access.publicUrl"),
    );
    expect(publicUrl?.querySelector(".connection-row-identity strong")?.textContent).toBe(
      DEMO_BACKEND_SECTIONS.enabled.access.remote_url,
    );
    expect(publicUrl?.querySelector("button")?.textContent).toBe(
      t("settings.backendSection.access.copy"),
    );

    await unmount();
  });

  it("answers a pending device request in place with its code, agent and source", async () => {
    const pending = {
      pairing_id: "pair-1",
      label: "Pixel · Chrome",
      display_code: "K7QM",
      source_address: "100.64.0.9",
      user_agent: "Mozilla/5.0 (Android)",
      created_at: "2026-10-28T12:00:00Z",
      last_seen_at: "2026-10-28T12:00:30Z",
      expires_in_seconds: 600,
    };
    pendingPairingRead.mockResolvedValue([pending]);
    allowPairing.mockResolvedValue(undefined);
    denyPairing.mockResolvedValue(undefined);
    const { container, unmount } = await mountConnections();
    await act(async () => {
      await vi.waitFor(() =>
        expect(container.querySelector("[data-pairing-id]")).toBeInstanceOf(HTMLElement),
        untilObserved,
      );
    });

    const row = container.querySelector<HTMLElement>('[data-pairing-id="pair-1"]');
    expect(row?.textContent).toContain(pending.display_code);
    expect(row?.textContent).toContain(pending.user_agent);
    expect(row?.textContent).toContain(pending.source_address);
    await act(async () =>
      buttonWithText(row!, t("settings.backendSection.access.allowDevice")).click(),
    );
    expect(allowPairing).toHaveBeenCalledWith("pair-1", expect.anything(), expect.anything());
    expect(denyPairing).not.toHaveBeenCalled();

    await act(async () =>
      buttonWithText(row!, t("settings.backendSection.access.denyDevice")).click(),
    );
    expect(denyPairing).toHaveBeenCalledWith("pair-1", expect.anything(), expect.anything());

    await unmount();
  });

  it("revokes one connected device from the list", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.enabled.access,
      devices: [
        {
          device_id: "device-1",
          label: "iPhone · Safari",
          last_seen_at: "2026-10-28T12:01:00Z", created_at: "2026-10-28T12:00:00+00:00",
        },
      ],
    };
    revokeDevice.mockResolvedValue({
      ...DEMO_BACKEND_SECTIONS.enabled.access,
      devices: [],
    });
    const { container, unmount } = await mountConnections();

    expect(container.textContent).toContain(t("settings.backendSection.access.devicesTitle"));
    await act(async () => buttonWithText(container, t("settings.backendSection.access.revokeDevice")).click());
    expect(revokeDevice).toHaveBeenCalledWith(
      "device-1",
      expect.anything(),
      expect.anything(),
    );

    await unmount();
  });

  it("shows device activity and submits an owner rename", async () => {
    accessView = { ...DEMO_BACKEND_SECTIONS.enabled.access, devices: [{ device_id: "phone", label: "iPhone · Safari", created_at: "2026-10-28T12:00:00Z", last_seen_at: "2026-10-28T12:01:00Z" }] };
    renameDevice.mockResolvedValue(accessView);
    const { container, unmount } = await mountConnections();
    expect(container.querySelector(".connection-row[data-device-id] .connection-row-label")?.textContent).toBe("iPhone · Safari");
    expect(container.querySelectorAll(".connection-row time")).toHaveLength(2);
    await act(async () => buttonWithText(container, t("settings.backendSection.access.renameDevice")).click());
    const input = container.querySelector<HTMLInputElement>(`input[aria-label="${t("settings.backendSection.access.deviceName")}"]`);
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      setter?.call(input, "Travel phone");
      input?.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => buttonWithText(container, t("settings.backendSection.access.saveName")).click());
    expect(renameDevice).toHaveBeenCalledWith("phone", { label: "Travel phone" }, expect.anything(), expect.anything());
    await unmount();
  });

  it.each(["disabled", "unavailable"] as const)("keeps authorization records visible when access is %s", async (phase) => {
    accessView = { ...DEMO_BACKEND_SECTIONS[phase].access, devices: [{ device_id: "retained", label: "Retained tablet", created_at: "2026-10-28T12:00:00Z", last_seen_at: "2026-10-28T12:01:00Z" }] };
    const { container, unmount } = await mountConnections();
    expect(container.querySelector('[data-device-id="retained"] .connection-row-label')?.textContent).toBe("Retained tablet");
    expect(container.querySelector<HTMLTimeElement>('[data-device-id="retained"] time')?.dateTime).toBe("2026-10-28T12:00:00Z");
    expect(container.querySelector(".purpose-qr-panel")).toBeNull();
    await unmount();
  });

  it.each(["web-browser", "desktop-app"])("shows the same read-only devices and current identity on %s", async (mode) => {
    runtimeMode = mode;
    const device = { device_id: "current", label: "Authorized tablet", created_at: "2026-10-28T12:00:00Z", last_seen_at: "2026-10-28T12:01:00Z" };
    accessView = { ...DEMO_BACKEND_SECTIONS.enabled.access, can_manage_devices: false, primary_action: null, pairing: null, paired_device: device, devices: [device, { ...device, device_id: "other", label: "Other laptop" }] };
    const { container, unmount } = await mountConnections();
    const current = container.querySelector('[data-device-id="current"]');
    expect(current?.textContent).toContain(t("settings.backendSection.access.currentDevice"));
    expect(container.querySelector('[data-device-id="other"] .connection-row-label')?.textContent).toBe("Other laptop");
    expect(container.querySelectorAll('[data-device-id] button')).toHaveLength(0);
    expect(container.querySelector(".purpose-qr-panel")).toBeNull();
    await unmount();
  });

  it.each(["loading", "failed"] as const)("does not present an unknown registry as empty while %s", async (observation) => {
    sectionObservation = observation;
    const { container, unmount } = await mountConnections();
    const row = container.querySelector("#settings-connections-authorized-devices")?.closest(".settings-connection-section");
    expect(row?.querySelector(".status-note")).toBeNull();
    expect(row?.textContent).toContain(observation === "loading" ? t("settings.backendSection.access.devicesLoading") : "Connection interrupted");
    await unmount();
    sectionObservation = "loaded";
  });

  it("marks the signed-in account as an identity value", async () => {
    const { container, unmount } = await mountConnections();

    const statusChip = container.querySelector(".connection-row .identity-value");
    expect(statusChip?.textContent).toBe(DEMO_ACCOUNT);
    expect(statusChip?.closest(".connection-row")?.querySelector(".connection-row-label")?.textContent).toBe(
      t("settings.backendSection.access.signedInAsLabel"),
    );

    await unmount();
  });

  it("renders no account shell when the host account is unknown", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.enabled.access,
      host_login_name: null,
    };
    const { container, unmount } = await mountConnections();

    expect(container.querySelector(".identity-value")).toBeNull();

    await unmount();
  });
});

describe("BackendSection backend connections", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    pendingPairingRead.mockReset().mockResolvedValue([]);
    setActiveConnection.mockReset();
    addRemoteConnection.mockReset();
    removeConnection.mockReset();
    setUpdateDialogOpen.mockReset();
    runtimeMode = "web-browser";
    connectionBook = {
      activeId: "local",
      entries: [
        { id: "local", kind: "local", label: "Local", apiBaseUrl: "" },
      ],
    };
    accessView = DEMO_BACKEND_SECTIONS.disabled.access;
    productUpdateSummary = {
      current_product_version: "0.0.1",
      current_backend_version: "0.0.1",
      latest_product_version: "0.0.1",
      status: "up-to-date",
      detail: "Perdura 0.0.1 is up to date.",
      guided_upgrade: {
        title: "Upgrade",
        summary: "Follow the upgrade guide.",
        steps: ["Upgrade."],
        primary_command: null,
        primary_url: null,
      },
    };
    productUpdateData = undefined;
    productUpdateError = null;
    refetchSummary.mockReset();
    qrToDataUrl.mockClear();
    window.localStorage.clear();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("projects a paired remote device without desktop administration controls", async () => {
    accessView = {
      ...DEMO_BACKEND_SECTIONS.enabled.access,
      paired_device: { device_id: "phone-1", label: "Phone", last_seen_at: "2026-10-28T12:01:00Z", created_at: "2026-10-28" },
      primary_action: null, pairing: null, devices: [], can_manage_devices: false,
    };
    const { container, unmount } = await mountConnections();
    const access = container.querySelector("#settings-connections-dashboard-access")?.closest(".connection-row");
    expect(access?.querySelector('[role="status"]')).not.toBeNull();
    expect(access?.querySelectorAll("button, input, canvas, img")).toHaveLength(0);
    expect(container.querySelector(".settings-remote-guide")).toBeNull();
    expect(container.querySelector(".settings-scope-switch")).toBeNull();
    await unmount();
  });

  it.each(["web-browser", "desktop-app"])("labels the current connection with its resolved origin on %s", async (mode) => {
    runtimeMode = mode;
    apiRootUrl = "https://actual-host.example.ts.net:8443";
    const { container, unmount } = await mountConnections();
    expect(container.querySelector(".connection-row.is-active strong")?.textContent).toBe("actual-host.example.ts.net:8443");
    expect(container.querySelector(".connection-row.is-active strong")?.getAttribute("data-tooltip")).toBe(apiRootUrl);
    await unmount();
    apiRootUrl = "http://127.0.0.1:8000";
  });

  it("shows the startup projection and health without configuration controls", async () => {
    const { container, unmount } = await mountConnections();

    expect(container.textContent).toContain("127.0.0.1:8000");
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain(t("settings.backendSection.connections.statusHealthy")), untilObserved);
    });
    expect(container.querySelector(".connection-status.is-ok")).toBeInstanceOf(HTMLElement);
    expect(container.querySelector(".health-item")).toBeNull();
    const activeConnection = container.querySelector(".connection-row.is-active");
    const connectionIdentity = activeConnection?.querySelector(".connection-row-identity");
    expect(connectionIdentity?.textContent).toContain("127.0.0.1:8000");
    expect(connectionIdentity?.closest("details")).toBeNull();
    expect(
      Array.from(container.querySelectorAll<HTMLButtonElement>(".connection-row button")).some(
        (button) => button.disabled,
      ),
    ).toBe(false);
    expect(container.querySelector(".settings-connection-form")).toBeNull();
    expect(container.querySelectorAll("input")).toHaveLength(0);
    // Rows, not cards: the local address, then the access scope switch, then the devices list.
    expect(
      Array.from(container.querySelectorAll(".connection-row-label")).map((label) => label.textContent),
    ).toEqual([
      t("settings.backendSection.connections.localAddress"),
      t("settings.backendSection.access.groupTitle"),
    ]);
    expect(container.querySelector(".connection-row .settings-scope-switch")).toBeInstanceOf(HTMLElement);
    expect(container.querySelector(".settings-connection-section h2")?.textContent).toBe(
      t("settings.backendSection.access.devicesTitle"),
    );

    await unmount();
  });

  it("lets a native desktop add, select, and remove a remote backend", async () => {
    runtimeMode = "desktop-app";
    connectionBook = {
      activeId: "local",
      entries: [
        { id: "local", kind: "local", label: "Local", apiBaseUrl: "" },
        {
          id: "remote",
          kind: "remote",
          label: "Remote",
          apiBaseUrl: "https://remote.example-tailnet.ts.net",
        },
      ],
    };
    const { container, unmount } = await mountConnections();

    expect(container.textContent).toContain("Add backend");
    const selectButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent === "Use backend",
    );
    const removeButton = Array.from(container.querySelectorAll("button")).find(
      (button) => button.textContent?.includes("Remove"),
    );
    await act(async () => {
      selectButton?.click();
      removeButton?.click();
    });
    expect(setActiveConnection).toHaveBeenCalledWith("remote");
    expect(removeConnection).toHaveBeenCalledWith("remote");

    await unmount();
  });

  it("explains a failing backend instead of echoing the raw status", async () => {
    healthReport = {
      profile: "quick",
      status: "failed",
      items: [
        {
          id: "runtime",
          title: "Runtime",
          status: "failed",
          message: "The local runtime did not answer.",
          code: "RUNTIME_UNHEALTHY",
          guide: "Start the local host and re-check.",
        },
        {
          id: "config",
          title: "Configuration",
          status: "ok",
          message: "Configuration loaded.",
          code: null,
          guide: "",
        },
      ],
    };
    const { container, unmount } = await mountConnections();
    await act(async () => {
      await vi.waitFor(() =>
        expect(container.querySelector(".connection-status.is-failed")).toBeInstanceOf(
          HTMLElement,
        ),
        untilObserved,
      );
    });

    expect(container.textContent).toContain("Failing checks");
    expect(container.textContent).toContain("The local runtime did not answer.");
    expect(container.textContent).toContain("Start the local host and re-check.");
    expect(container.textContent).not.toContain("Configuration loaded.");

    healthReport = { profile: "quick", status: "ok", items: [] };
    await unmount();
  });

  it("shows version context and keeps the guide unemphasized when up to date", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProductUpdatesGroup anchorId="update" />);
    });

    const rowLabels = Array.from(
      container.querySelectorAll<HTMLElement>(".setting-row-label strong"),
    ).map((label) => label.textContent);
    expect(rowLabels).toEqual([t("settings.backendSection.updates.versionLabel")]);
    expect(container.textContent).toContain("0.0.1");

    const summary = container.querySelector(".settings-update-summary");
    expect(summary?.querySelector(".settings-update-line > span")?.textContent).toBe(
      t("app.productUpdate.currentStatus", { version: "0.0.1" }),
    );
    expect(summary?.querySelector(".failure-note__statement")).toBeNull();

    const guideButton = buttonWithText(container, t("settings.backendSection.guidedUpdates.openGuide"));
    expect(guideButton.className).not.toContain("btn--primary");

    await act(async () => guideButton.click());
    expect(setUpdateDialogOpen).toHaveBeenCalledWith(true);

    await unmountRoot(root);
  });

  it("emphasizes the guide when a newer release is available", async () => {
    productUpdateSummary = {
      ...productUpdateSummary,
      latest_product_version: "0.0.2",
      status: "available",
      detail: "Perdura 0.0.2 is available.",
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProductUpdatesGroup anchorId="update" />);
    });

    expect(container.textContent).toContain("0.0.2");
    expect(buttonWithText(container, t("settings.backendSection.guidedUpdates.openGuide")).className).toContain(
      "btn--primary",
    );

    await unmountRoot(root);
  });

  it.each([Locale.EN, Locale.ZH_CN])("localizes an unknown update status and retains its diagnostic at %s", async (locale) => {
    setLocale(locale);
    productUpdateSummary = {
      ...productUpdateSummary,
      latest_product_version: null,
      status: "unknown",
      detail: "Failed to query remote release tags: HTTP 503.",
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProductUpdatesGroup anchorId="update" />);
    });

    const summary = container.querySelector(".settings-update-summary");
    expect(summary?.querySelector(".failure-note__statement")?.textContent).toBe(
      t("app.productUpdate.unknownStatus"),
    );
    const diagnostic = container.querySelector("details");
    expect(diagnostic?.open).toBe(false);
    expect(diagnostic?.querySelector("code")?.textContent).toBe("Failed to query remote release tags: HTTP 503.");

    await act(async () => buttonWithText(container, t("settings.backendSection.updates.recheck")).click());
    expect(refetchSummary).toHaveBeenCalled();

    await unmountRoot(root);
  });

  it("grades unpublished as its own non-failure update state", async () => {
    setLocale(Locale.EN);
    productUpdateSummary = {
      ...productUpdateSummary,
      latest_product_version: null,
      status: "unpublished",
      detail: "No published GitHub Release was found.",
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProductUpdatesGroup anchorId="update" />);
    });

    const summary = container.querySelector(".settings-update-summary");
    expect(summary?.querySelector(".failure-note__statement")).toBeNull();
    const statusNote = summary?.querySelector(".settings-update-line > span");
    expect(statusNote).toBeInstanceOf(HTMLElement);
    expect(statusNote?.textContent).not.toBe(t("app.productUpdate.unknownStatus"));
    expect(container.querySelector("details")).toBeNull();
    expect(buttonWithText(container, t("settings.backendSection.guidedUpdates.openGuide")).className).not.toContain(
      "btn--primary",
    );

    await unmountRoot(root);
  });

  it.each([
    { status: "available", key: "app.productUpdate.availableStatus", version: "0.0.2" },
    { status: "up-to-date", key: "app.productUpdate.currentStatus", version: "0.0.1" },
  ] satisfies { status: ProductUpdateSummary["status"]; key: TranslationKey; version: string }[])("localizes the typed $status status independently of backend prose", async ({ status, key, version }) => {
    setLocale(Locale.ZH_CN);
    productUpdateSummary = { ...productUpdateSummary, status, latest_product_version: "0.0.2", detail: "Backend release diagnostic text." };
    const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
    await act(async () => root.render(<ProductUpdatesGroup anchorId="update" />));
    expect(container.querySelector(".settings-update-summary .settings-update-line > span")?.textContent).toBe(t(key, { version }));
    await unmountRoot(root);
  });

  it("shows one detailed failure when the release summary request fails", async () => {
    productUpdateData = null;
    productUpdateError = new ApiError(500, {
      kind: "problem",
      problem: {
        code: "internal",
        detail: null,
        message: "Release summary request failed.",
        request_id: "update-summary-request-1",
      },
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProductUpdatesGroup anchorId="update" />);
    });

    expect(container.querySelectorAll(".failure-note")).toHaveLength(1);
    expect(container.querySelectorAll(".failure-note__request-id")).toHaveLength(1);
    expect(container.textContent?.match(/update-summary-request-1/g)).toHaveLength(1);
    expect(container.textContent).toContain("Release summary request failed.");

    await unmountRoot(root);
  });
});

function ConnectionsGroupHarness() {
  const sectionQuery = useBackendSectionQuery();
  return (
    <ConnectionsGroup
      anchorId="settings-group-connections"
      sectionQuery={sectionQuery}
    />
  );
}
