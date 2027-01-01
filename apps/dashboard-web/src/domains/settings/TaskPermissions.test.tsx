// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { untilObserved } from "@/__tests__/observedUpdate";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { createApiClient } from "@/infra/platform/apiClient";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { TaskPermissions } from "./TaskPermissions";

const openContext = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({ openContext }),
}));

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  openContext.mockReset();
  setLocale(Locale.EN);
});

afterEach(() => {
  setLocale(Locale.EN);
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

async function mountTaskPermissions(
  fetchImpl: typeof globalThis.fetch,
  options: { readOnly?: boolean } = {},
) {
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetchImpl));
  const api = createApiClient("https://host.example");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <TaskPermissions api={api} connectionId="local" readOnly={options.readOnly ?? false} />
      </QueryClientProvider>,
    );
  });
  const observe = (assertion: () => void) =>
    act(async () => {
      await vi.waitFor(assertion, untilObserved);
    });
  return {
    container,
    observe,
    close: async () => {
      await act(async () => root.unmount());
      client.clear();
    },
  };
}

it("shows loading, error with retry, and empty states", async () => {
  let resolveFirst!: (value: Response) => void;
  let calls = 0;
  const page = await mountTaskPermissions(async () => {
    calls += 1;
    if (calls === 1) {
      return await new Promise<Response>((resolve) => {
        resolveFirst = resolve;
      });
    }
    return Response.json({ contexts: [], unavailable: [] });
  });
  try {
    expect(page.container.textContent).toContain(t("settings.permissions.taskPermissionsLoading"));
    await act(async () => {
      resolveFirst(
        Response.json(
          { detail: { code: "internal", message: "boom", request_id: "r1", detail: null } },
          { status: 500 },
        ),
      );
    });
    await page.observe(() => {
      expect(page.container.querySelector(".failure-note__statement")?.textContent).toBe(
        t("failure.kind.internal"),
      );
    });
    const retry = [...page.container.querySelectorAll("button")].find(
      (button) => button.textContent === t("settings.permissions.taskPermissionsRetry"),
    );
    expect(retry).toBeDefined();
    await act(async () => retry!.click());
    await page.observe(() => {
      expect(page.container.textContent).toContain(t("settings.permissions.taskPermissionsEmpty"));
    });
    expect(calls).toBe(2);
  } finally {
    await page.close();
  }
});

it("groups grants by workspace and helper Agent, uses card phrasing, links to the Agent, and revokes one entry", async () => {
  const grantedAt = 1793173200;
  let workspaceEntries = [
    {
      entry: { kind: "network", target: "api.example.com", extent: "containing", command: null },
      granted_at: grantedAt,
    },
    {
      entry: {
        kind: "shell-external",
        target: "git status",
        extent: "exact",
        command: { argv: ["git", "status"], cwd: "/home/fixture/project", elevated: true },
      },
      granted_at: null,
    },
  ];
  const childEntries = [
    {
      entry: {
        kind: "write-outside",
        target: "/home/fixture/shared",
        extent: "containing",
        command: null,
      },
      granted_at: grantedAt,
    },
  ];
  const revokes: { url: string; idempotencyKey: string | null; body: unknown }[] = [];

  const page = await mountTaskPermissions(async (input, init) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/task-permissions") && (init?.method ?? "GET") === "GET") {
      return Response.json({
        contexts: [
          ...(workspaceEntries.length > 0
            ? [
                {
                  context_id: "ws-1",
                  display_name: "Release prep",
                  layer: "workspace",
                  parent_context_id: "personal",
                  entries: workspaceEntries,
                },
              ]
            : []),
          {
            context_id: "child-1",
            display_name: "Log checker",
            layer: "child",
            parent_context_id: "ws-1",
            entries: childEntries,
          },
        ],
        unavailable: [],
      });
    }
    if (url.pathname.endsWith("/contexts/ws-1/task-permissions/revoke") && init?.method === "POST") {
      const headers = new Headers(init.headers);
      const parsed = JSON.parse(String(init.body));
      revokes.push({
        url: url.pathname,
        idempotencyKey: headers.get("Idempotency-Key"),
        body: parsed,
      });
      workspaceEntries = workspaceEntries.filter(
        (item) =>
          item.entry.kind !== parsed.entry.kind ||
          item.entry.target !== parsed.entry.target ||
          item.entry.extent !== parsed.entry.extent,
      );
      return Response.json({ context_id: "ws-1", entry: parsed.entry, revoked: true });
    }
    return Response.json({ detail: "unexpected" }, { status: 404 });
  });

  try {
    await page.observe(() => {
      expect(page.container.querySelectorAll(".task-permission-group")).toHaveLength(2);
    });

    const groups = [...page.container.querySelectorAll<HTMLElement>(".task-permission-group")];
    const wsLink = groups[0].querySelector<HTMLAnchorElement>(".task-permission-agent-link")!;
    const childLink = groups[1].querySelector<HTMLAnchorElement>(".task-permission-agent-link")!;
    expect(wsLink.textContent).toBe("Release prep");
    expect(wsLink.getAttribute("href")).toContain("context=ws-1");
    expect(childLink.textContent).toBe("Log checker");
    expect(childLink.getAttribute("href")).toContain("context=child-1");

    expect(groups[0].textContent).toContain(t("settings.permissions.taskPermissionsRole.workspace"));
    expect(groups[0].textContent).toContain(
      t("chat.interactionCards.sandbox.scopeHost", { host: "api.example.com" }),
    );
    expect(groups[0].textContent).toContain(formatAbsoluteInstant(grantedAt));
    expect(groups[0].textContent).toContain("git status");
    expect(groups[0].textContent).toContain(
      t("chat.interactionCards.sandbox.directory", { path: "~/project" }),
    );
    expect(groups[0].textContent).toContain(t("chat.interactionCards.sandbox.runsAsRoot"));

    expect(groups[1].textContent).toContain(t("settings.permissions.taskPermissionsRole.child"));
    expect(groups[1].textContent).toContain(
      t("chat.interactionCards.sandbox.scopeFolder", { path: "~/shared/" }),
    );

    await act(async () => wsLink.click());
    expect(openContext).toHaveBeenCalledWith(
      { connectionId: "local", contextId: "ws-1", inferenceId: null },
      "progress",
    );

    const firstRevoke = groups[0].querySelector<HTMLButtonElement>(".task-permission-revoke")!;
    await act(async () => firstRevoke.click());
    await page.observe(() => {
      expect(groups[0].querySelectorAll(".task-permission-entry")).toHaveLength(1);
    });
    expect(revokes).toHaveLength(1);
    expect(revokes[0].idempotencyKey).toBeTruthy();
    expect(revokes[0].body).toEqual({
      entry: { kind: "network", target: "api.example.com", extent: "containing", command: null },
    });
  } finally {
    await page.close();
  }
});

it("lists unreadable Contexts without hiding readable ones and supports zh-CN", async () => {
  setLocale(Locale.ZH_CN);
  const page = await mountTaskPermissions(async () =>
    Response.json({
      contexts: [
        {
          context_id: "ws-good",
          display_name: "报价核对",
          layer: "workspace",
          parent_context_id: "personal",
          entries: [
            {
              entry: { kind: "shell-external", target: "git *", extent: "containing", command: null },
              granted_at: null,
            },
          ],
        },
      ],
      unavailable: [
        {
          context_id: "ws-broken",
          title: "损坏工作区",
          layer: "workspace",
          unavailable_context_id: "ws-broken",
          cause: "owner_failed",
          failure: "records_invalid",
          plugins: [],
          opening: false,
        },
        {
          context_id: "ws-busy",
          title: "启动中工作区",
          layer: "workspace",
          unavailable_context_id: null,
          cause: null,
          failure: null,
          plugins: [],
          opening: true,
        },
      ],
    }),
  );

  try {
    await page.observe(() => {
      expect(page.container.querySelector(".task-permission-group")).not.toBeNull();
    });
    expect(page.container.textContent).toContain(t("settings.permissions.taskPermissions"));
    expect(page.container.textContent).toContain("报价核对");
    expect(page.container.textContent).toContain(
      t("chat.interactionCards.sandbox.scopeCommand", { command: "git" }),
    );
    expect(page.container.textContent).toContain(
      t("settings.permissions.taskPermissionsUnavailable", { count: 2 }),
    );
    expect(page.container.textContent).toContain("损坏工作区");
    expect(page.container.textContent).toContain("启动中工作区");
  } finally {
    await page.close();
  }
});
