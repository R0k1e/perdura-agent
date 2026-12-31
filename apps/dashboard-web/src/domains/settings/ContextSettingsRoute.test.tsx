// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { untilSettled } from "@/__tests__/observedUpdate";
import type { ContextTarget } from "@/app/contextTarget";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { ContextSettingsRoute } from "./ContextSettingsRoute";

const request = vi.hoisted(() => vi.fn<typeof fetch>());
vi.mock("./SettingsRouteView", () => ({ SettingsDocumentSurface: ({ contextConfiguration }: { contextConfiguration?: ReactNode }) => <main>{contextConfiguration}</main> }));
vi.mock("@/domains/resources/ResourceAccess", () => ({ ResourceAccess: ({ resource }: { resource: { kind: string } }) => <section data-resource={resource.kind} /> }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: { fetch: request } }) }));

const live = { connectionId: "remote", contextId: "owner", inferenceId: null };
const ancestor = { context_id: "parent", revision: 1 };
const catalog = { kind: "plugin_catalog", instance_id: "instance", catalog_identity: "Internal tools" };
const prohibition = {
  id: "inherited",
  object: catalog,
  level: "none",
  lifetime: "continuing",
  owner_context_id: "parent",
  goal_epoch: null,
  provenance: "operator_edit",
  approval_message_id: null,
};

function permissions(target: ContextTarget, local: unknown[] = [], inherited: unknown[] = []) {
  const owner = { context_id: target.contextId, revision: 2 };
  return Response.json({
    ...owner,
    inference_id: target.inferenceId,
    read_only: target.inferenceId !== null,
    lineage: [ancestor, owner],
    local_permissions: { rules: local },
    effective_scopes: [
      { origin: ancestor, permissions: { rules: inherited } },
      { origin: owner, permissions: { rules: local } },
    ],
  });
}

let container: HTMLDivElement;
let root: Root;
let client: QueryClient;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  root = createRoot(container);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.contextDirectory(live.connectionId), {
    items: [{ context_id: "parent", title: "Design" }],
  });
  request.mockReset();
});

afterEach(async () => {
  await act(async () => root.unmount());
  client.clear();
});

async function show(target: ContextTarget) {
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <ContextSettingsRoute target={target} />
    </QueryClientProvider>,
  ));
}

it.each([null, "frozen-run"])("offers the Context memory access beside the settings of a live Context and states a frozen one (%s)", async (inferenceId) => {
  const target = { ...live, inferenceId };
  request.mockResolvedValueOnce(permissions(target));
  await show(target);
  await untilSettled(client);
  const surface = container.querySelector("main");
  if (inferenceId === null) expect(surface?.querySelector("[data-resource]")?.getAttribute("data-resource")).toBe("memory");
  else expect(surface?.querySelector('[role="status"]')?.textContent).toBe(t("personal.frozenConfiguration"));
  expect(surface?.textContent).toContain(t("settings.permissions.noProhibitions"));
});

it("distinguishes prohibitions on the same object by their source and lifetime without offering edits", async () => {
  const local = { ...prohibition, id: "own", owner_context_id: "owner", lifetime: "task", goal_epoch: 0 };
  const grant = { ...local, id: "grant", level: "read", object: { ...catalog, catalog_identity: "Public tools" } };
  request.mockResolvedValueOnce(permissions(live, [local, grant], [prohibition]));
  await show(live);
  await untilSettled(client);
  const rows = Array.from(container.querySelectorAll("li"), ({ textContent }) => textContent);
  expect(rows).toHaveLength(2);
  expect(rows[0]).toContain("Internal tools");
  expect(rows[0]).toContain(t("settings.permissions.inheritedProhibition", { workspace: "Design" }));
  expect(rows[0]).toContain(t("personal.permissionLifetimes.continuing"));
  expect(rows[1]).toContain("Internal tools");
  expect(rows[1]).toContain(t("settings.permissions.localProhibition"));
  expect(rows[1]).toContain(t("personal.permissionLifetimes.task"));
  expect(container.textContent).not.toContain("Public tools");
  expect(container.querySelector("button, input, select, form")).toBeNull();
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith("/ui-api/v1/contexts/owner/permissions", expect.objectContaining({ method: "GET" }));
});

it("reads the selected inference and keeps other workspaces and connections separate", async () => {
  request.mockResolvedValueOnce(permissions(live, [], [prohibition]));
  await show(live);
  await untilSettled(client);
  expect(container.textContent).toContain("Internal tools");

  const snapshot = { ...live, inferenceId: "frozen-run" };
  const recorded = { ...prohibition, object: { ...catalog, catalog_identity: "Recorded tools" } };
  request.mockResolvedValueOnce(permissions(snapshot, [], [recorded]));
  await show(snapshot);
  await untilSettled(client);
  expect(request).toHaveBeenLastCalledWith("/ui-api/v1/contexts/owner/inferences/frozen-run/permissions", expect.objectContaining({ method: "GET" }));
  expect(container.textContent).toContain("Recorded tools");
  expect(container.textContent).not.toContain("Internal tools");

  for (const target of [{ ...live, contextId: "sibling" }, { ...live, connectionId: "other" }]) {
    request.mockResolvedValueOnce(permissions(target));
    await show(target);
    await untilSettled(client);
    expect(container.textContent).toContain(t("settings.permissions.noProhibitions"));
    expect(container.textContent).not.toContain("Internal tools");
    expect(container.textContent).not.toContain("Recorded tools");
  }
});

it("distinguishes a pending or failed permissions read from an empty list", async () => {
  let fail!: (error: Error) => void;
  request.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
  await show(live);
  expect(container.querySelector('[role="status"]')?.textContent).toBe(t("app.router.pendingLabel"));
  expect(container.textContent).not.toContain(t("settings.permissions.noProhibitions"));
  await act(async () => fail(new Error("Unavailable")));
  await untilSettled(client);
  expect(container.textContent).toContain(t("personal.retry"));
  expect(container.textContent).not.toContain(t("settings.permissions.noProhibitions"));
});
