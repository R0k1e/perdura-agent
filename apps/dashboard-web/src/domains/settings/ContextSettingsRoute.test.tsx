// @vitest-environment jsdom
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ContextSettingsRoute } from "./ContextSettingsRoute";
import { t } from "@/infra/i18n/t";
vi.mock("./SettingsRouteView", () => ({ SettingsDocumentSurface: ({ contextConfiguration }: { contextConfiguration?: ReactNode }) => <main>{contextConfiguration}</main> }));
vi.mock("@/domains/resources/ResourceAccess", () => ({ ResourceAccess: ({ resource }: { resource: { kind: string } }) => <section data-resource={resource.kind} /> }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: {} }) }));

it.each([null, "frozen-run"])("offers the Context memory access beside the settings of a live Context and states a frozen one (%s)", async (inferenceId) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ContextSettingsRoute target={{ connectionId: "remote", contextId: "owner", inferenceId }} />));
    const surface = container.querySelector("main");
    if (inferenceId === null) expect(surface?.querySelector("[data-resource]")?.getAttribute("data-resource")).toBe("memory");
    else expect(surface?.querySelector('[role="status"]')?.textContent).toBe(t("personal.frozenConfiguration"));
  } finally { await act(async () => root.unmount()); }
});
