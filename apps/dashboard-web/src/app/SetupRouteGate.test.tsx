// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardSetupStatusView, SetupPhase } from "@/generated/ui/schemas";
import { ConnectionError, type ConnectionFailure } from "@/infra/platform/apiClient";
import { t, type TranslationKey, type TranslationParams } from "@/infra/i18n/t";
import { SetupRouteGate } from "./SetupRouteGate";

const SETUP_PHASES = ["not_started", "incomplete", "complete"] as const satisfies readonly SetupPhase[];
type SetupPhasesAreExhaustive =
  SetupPhase extends (typeof SETUP_PHASES)[number]
    ? (typeof SETUP_PHASES)[number] extends SetupPhase
      ? true
      : false
    : false;
const SETUP_PHASES_ARE_EXHAUSTIVE: SetupPhasesAreExhaustive = true;

let setupStatusData: DashboardSetupStatusView | undefined;
let setupStatusError = false;
let setupStatusFailure: unknown = null;
let setupStatusFetching = false;
let reconnecting = false;
const refetchSetupStatus = vi.fn();
const setSetupOverlayOpen = vi.fn();

vi.mock("@/domains/setup/setupStatusQuery", () => ({
  useSetupStatusQuery: () => ({ data: setupStatusData, isError: setupStatusError, error: setupStatusFailure, isFetching: setupStatusFetching, refetch: refetchSetupStatus }),
}));

vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: null }) }));
vi.mock("@/app/useApiReconnecting", () => ({ useApiReconnecting: () => reconnecting }));

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({
    setSetupOverlayOpen,
  }),
}));

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const GATED_CHILD = "gated workbench content";

const HOST = "http://127.0.0.1:8533";

function renderDom(): { container: HTMLDivElement; unmount: () => void } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(
      <SetupRouteGate>
        <div>{GATED_CHILD}</div>
      </SetupRouteGate>,
    );
  });
  return { container, unmount: () => { act(() => root.unmount()); container.remove(); } };
}

function renderGate() {
  return renderToStaticMarkup(
    <SetupRouteGate>
      <div>{GATED_CHILD}</div>
    </SetupRouteGate>,
  );
}

describe("SetupRouteGate", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setupStatusData = undefined;
    setupStatusError = false;
    setupStatusFailure = null;
    setupStatusFetching = false;
    reconnecting = false;
    refetchSetupStatus.mockClear();
    setSetupOverlayOpen.mockClear();
  });

  it("defines exactly the three shared setup phases", () => {
    expect(SETUP_PHASES).toEqual(["not_started", "incomplete", "complete"]);
    expect(SETUP_PHASES_ARE_EXHAUSTIVE).toBe(true);
  });

  it("renders a neutral loading placeholder while setup status is undefined", () => {
    setupStatusData = undefined;

    const markup = renderGate();

    expect(markup).toContain("Checking setup status");
    expect(markup).not.toContain(GATED_CHILD);
  });

  it("keeps the app gated and offers retry when setup status cannot be read", () => {
    setupStatusError = true;

    const markup = renderGate();

    expect(markup).toContain('role="alert"');
    expect(markup).toContain("Unable to verify setup status");
    expect(markup).not.toContain(GATED_CHILD);
  });

  it.each([
    [{ kind: "unreachable" }, "failure.hostUnreachable", { origin: HOST }, "failure.connectionKind.unreachable", undefined],
    [{ kind: "no-response", budgetSeconds: 30 }, "failure.hostNoResponse", { origin: HOST, seconds: 30 }, "failure.connectionKind.noResponse", { seconds: 30 }],
  ] satisfies [ConnectionFailure, TranslationKey, TranslationParams, TranslationKey, TranslationParams | undefined][])(
    "states a %o Host on its origin with Retry and the endpoint as evidence",
    (failure, statementKey, statementParams, kindKey, kindParams) => {
      setupStatusError = true;
      setupStatusFailure = new ConnectionError(HOST, `${HOST}/ui-api/v1/auth/session`, failure, new DOMException("signal timed out", "TimeoutError"));
      const page = renderDom();

      const card = page.container.querySelector(".runtime-boot-card[role=alert]");
      expect(card?.querySelector(".failure-note__statement")?.textContent).toBe(t(statementKey, statementParams));
      expect([...(card?.querySelectorAll(".failure-note__details .failure-note__origin-text, .failure-note__details .failure-note__origin") ?? [])].map(node => node.textContent)).toEqual([`${HOST}/ui-api/v1/auth/session`, t(kindKey, kindParams)]);
      expect(card?.querySelector(".runtime-boot-actions button")?.hasAttribute("disabled")).toBe(false);
      expect(card?.querySelector("[role=status]")).toBeNull();
      page.unmount();
    },
  );

  it("shows the reconnecting indicator while a retry is reconnecting", () => {
    setupStatusError = true;
    setupStatusFailure = new ConnectionError(HOST, `${HOST}/ui-api/v1/auth/session`, { kind: "unreachable" }, new TypeError("Failed to fetch"));
    setupStatusFetching = true;
    reconnecting = true;
    const page = renderDom();

    const card = page.container.querySelector(".runtime-boot-card[role=alert]");
    expect(card?.querySelector("[role=status]")?.textContent).toBe(t("app.apiCredential.reconnecting"));
    expect(card?.querySelector(".runtime-boot-actions button")?.hasAttribute("disabled")).toBe(true);
    page.unmount();
  });

  it.each(["not_started", "incomplete"] satisfies SetupPhase[])(
    "keeps the app shell mounted while setup phase is %s",
    (phase) => {
      setupStatusData = { phase };

      const markup = renderGate();

      expect(markup).toContain(GATED_CHILD);
    },
  );

  it.each(["not_started", "incomplete"] satisfies SetupPhase[])(
    "forces the shared setup overlay open while setup phase is %s",
    async (phase) => {
      setupStatusData = { phase };
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createRoot(container);

      await act(async () => {
        root.render(
          <SetupRouteGate>
            <div>{GATED_CHILD}</div>
          </SetupRouteGate>,
        );
      });

      expect(setSetupOverlayOpen).toHaveBeenCalledWith(true);

      await act(async () => {
        root.unmount();
      });
      container.remove();
    },
  );

  it("renders the gated children once setup is complete", () => {
    setupStatusData = { phase: "complete" };

    const markup = renderGate();

    expect(markup).toContain(GATED_CHILD);
  });
});
