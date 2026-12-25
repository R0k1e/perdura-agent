// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { PermissionsSettings, PermissionPresetChoices, permissionPresetId } from "./PermissionsSettings";
import type { ScopedSettingsPatch } from "@/generated/ui/schemas";
import type { LocalizedSettingsDocument } from "./settingsPresentation";

vi.mock("@/infra/query/backendSectionQuery", () => ({
  useBackendSectionQuery: () => ({ data: undefined }),
}));

vi.mock("./ExecutionEnvironment", () => ({
  ExecutionEnvironment: () => null,
}));

afterEach(() => {
  document.body.innerHTML = "";
});

it("shows the stored sandbox and approval when the pair matches no preset", async () => {
  expect(permissionPresetId("read-only", "never")).toBeNull();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <PermissionPresetChoices
        approval="never"
        disabled={false}
        onSelect={() => undefined}
        sandbox="read-only"
      />,
    );
  });
  const radios = [...container.querySelectorAll('[role="radio"]')];
  expect(radios).toHaveLength(4);
  expect(radios.every((radio) => radio.getAttribute("aria-checked") === "false")).toBe(true);
  const pair = container.querySelector('[data-permission-pair="custom"]');
  expect(pair?.textContent).toContain("Read-only");
  expect(pair?.textContent).toContain("Never");
  await act(async () => root.unmount());
});

it("names the network switch and keeps the label outside it", async () => {
  const settings = {
    fields: [
      { key: "execution.sandbox", effective_value: "workspace-write" },
      { key: "execution.approval", effective_value: "on-request" },
      { key: "execution.network", effective_value: true },
      { key: "execution.always_allow", effective_value: [] },
    ],
  } as LocalizedSettingsDocument;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <PermissionsSettings document={settings} onSave={() => undefined} readOnly={false} />,
    );
  });
  const toggle = container.querySelector('[role="switch"]');
  const row = toggle?.closest(".setting-row--field");
  expect(toggle?.getAttribute("aria-label")).toBe("Network");
  expect(toggle?.closest(".settings-switch")?.querySelector("span")?.textContent).toBe("");
  expect(row?.querySelector(".setting-row-title strong")?.textContent).toBe("Network");
  expect(row?.querySelector(".settings-inline-note")).toBeNull();
  expect(row?.querySelector(".setting-row-help")?.getAttribute("data-tooltip")).toContain("approval");
  await act(async () => root.unmount());
});

async function renderPermissions(alwaysAllow: unknown[], onSave: (patch: ScopedSettingsPatch) => void = () => undefined) {
  const settings = {
    fields: [
      { key: "execution.sandbox", effective_value: "workspace-write" },
      { key: "execution.approval", effective_value: "on-request" },
      { key: "execution.network", effective_value: true },
      { key: "execution.always_allow", effective_value: alwaysAllow },
    ],
  } as LocalizedSettingsDocument;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<PermissionsSettings document={settings} onSave={onSave} readOnly={false} />);
  });
  return container;
}

it("explains the four presets behind one help mark and writes nothing under the buttons", async () => {
  const container = await renderPermissions([]);
  const group = container.querySelector(".permission-presets")?.closest(".settings-group");
  const marks = group?.querySelectorAll(".settings-group-head .perdura-term-help") ?? [];
  expect(marks).toHaveLength(1);
  const help = marks[0]?.getAttribute("data-tooltip") ?? "";
  for (const preset of ["Workspace writable", "Read-only", "Unattended", "Full access"]) expect(help).toContain(preset);
  expect(container.querySelector(".permission-presets")?.textContent).toBe("Workspace writableRead-onlyUnattendedFull access");
});

it("lists a permanently allowed action by what it allows and says so when there are none", async () => {
  const empty = await renderPermissions([]);
  expect(empty.querySelector(".permission-allow-list")).toBeNull();
  expect(empty.textContent).toContain("No actions are permanently allowed yet.");
  document.body.innerHTML = "";

  const listed = await renderPermissions([{ kind: "write-outside", target: "/tmp/out" }]);
  const entry = listed.querySelector(".permission-allow-list li");
  expect(entry?.textContent).toContain("Write outside the workspace");
  expect(entry?.textContent).not.toContain("write-outside");
  expect(entry?.querySelector("code")?.textContent).toBe("/tmp/out");
});

it("revokes one action by naming it whole and says nothing about the others", async () => {
  const command = { kind: "shell-external", target: "git push", extent: "containing", command: { argv: ["git", "push"], cwd: "/work", elevated: false } };
  const save = vi.fn();
  const listed = await renderPermissions([command, { kind: "network", target: "example.com" }], save);
  await act(async () => listed.querySelector<HTMLElement>(".permission-allow-list li button")?.click());
  expect(save.mock.calls).toEqual([[{ revoke_always_allow: [expect.objectContaining(command)] }]]);
});
