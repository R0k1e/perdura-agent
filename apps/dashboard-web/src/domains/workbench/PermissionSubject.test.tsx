// @vitest-environment node
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { PermissionRequirement, ObjectPermissionRuleDraft } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { PermissionSubject } from "./PermissionSubject";

it("retains a canonical directory target, its extent and required level", () => {
  const path = "/srv/research";
  const subject = PermissionRequirement.parse({ object: {namespace:"host",owner_context_id:null, kind: "filesystem", instance_id: "instance", path, extent: "directory" }, level: "read" });
  const text = renderToStaticMarkup(<PermissionSubject subject={subject} />).replace(/<[^>]*>/g, "");
  expect(text).toContain(path);
  expect(text).toContain(t("personal.permissionObjectExtent.directory"));
  expect(text).toContain(t("personal.permissionLevels.read"));
});

it("distinguishes the Host and Task endpoint namespace without changing the endpoint", () => {
  const endpoint = { kind: "network_endpoint", instance_id: "instance", namespace: "host", host: "api.example.com", port: 443 };
  const host = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: endpoint, level: "read_write" })} />);
  const task = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...endpoint, namespace: "task" }, level: "read_write" })} />);
  for (const text of [host, task]) expect(text).toContain("api.example.com:443");
  expect(host).toContain(t("personal.permissionNetworkNamespace.host"));
  expect(task).toContain(t("personal.permissionNetworkNamespace.task"));
});

it("names the exact counterpart and the account through which it can be reached", () => {
  const account = { kind: "messaging_account", instance_id: "instance", owner: { scope: "context", owner_id: "workspace" }, platform: "email", profile_name: "supplier-mail", account_identity: "buyer@example.com", service_identity: "smtp.example.com" };
  const subject = PermissionRequirement.parse({ object: { kind: "messaging_counterpart", instance_id: "instance", account, counterpart_kind: "email", counterpart_id: "supplier@example.test" }, level: "read_write" });
  const text = renderToStaticMarkup(<PermissionSubject subject={subject} />);
  expect(text).toContain("supplier@example.test");
  expect(text).toContain(account.account_identity);
  expect(text).toContain(account.profile_name);
});

it("states an all-object operator prohibition as the same canonical object and level", () => {
  const rule = ObjectPermissionRuleDraft.parse({ id: null, object: { kind: "all", instance_id: "instance" }, level: "none", lifetime: "continuing" });
  const text = renderToStaticMarkup(<PermissionSubject subject={rule} />);
  expect(text).toContain(t("personal.permissionObjects.all"));
  expect(text).toContain(t("personal.permissionLevels.none"));
});

it("keeps the file realm and Task owner visible for the same logical path", () => {
  const base = { kind: "filesystem", instance_id: "instance", path: "/reports", extent: "directory" };
  const host = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, namespace: "host", owner_context_id: null }, level: "read" })} />);
  const task = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, namespace: "task", owner_context_id: "supplier-work" }, level: "read" })} />);
  expect(host).toContain(t("personal.permissionFilesystemNamespace.host"));
  expect(task).toContain(t("personal.permissionFilesystemNamespace.task"));
  expect(task).toContain("supplier-work");
  for (const text of [host, task]) expect(text).toContain("/reports");
});

it("distinguishes the actual webhook owner scope for the same endpoint", () => {
  const base = { kind: "webhook_endpoint", instance_id: "local", endpoint_identity: "release-hook" };
  const instance = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, owner: { scope: "instance", owner_id: "local" } }, level: "read_write" })} />);
  const context = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, owner: { scope: "context", owner_id: "local" } }, level: "read_write" })} />);
  for (const text of [instance, context]) expect(text).toContain("release-hook");
  expect(instance).toContain("instance:local");
  expect(context).toContain("context:local");
});

it("distinguishes the actual declaring owner scope of the same service endpoint", () => {
  const base = { kind: "service", instance_id: "local", service_identity: "release-monitor", endpoint_identity: "https://service.example.com/events" };
  const instance = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, owner: { scope: "instance", owner_id: "local" } }, level: "read" })} />);
  const context = renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, owner: { scope: "context", owner_id: "local" } }, level: "read" })} />);
  for (const text of [instance, context]) {
    expect(text).toContain(base.service_identity);
    expect(text).toContain(base.endpoint_identity);
  }
  expect(instance).toContain("instance:local");
  expect(context).toContain("context:local");
});


it("distinguishes declaring scopes for accounts, counterpart routes, MCP servers and credential bindings", () => {
  const rendered = [];
  for (const scope of ["instance", "context"] as const) {
    const owner = { scope, owner_id: "same-owner" };
    const account = { kind: "messaging_account", instance_id: "local", owner, platform: "email", profile_name: "supplier-mail", account_identity: "buyer@example.com", service_identity: "smtp.example.com" };
    const objects = [
      account,
      { kind: "messaging_counterpart", instance_id: "local", account, counterpart_kind: "email", counterpart_id: "supplier@example.test" },
      { kind: "mcp_server", instance_id: "local", owner, name: "research", endpoint_identity: "https://mcp.example.com" },
      { kind: "secret_binding", instance_id: "local", owner, name: "supplier-key", binding_identity: "binding-original" },
    ];
    const views = objects.map(object => renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object, level: "read" })} />));
    for (const text of views) expect(text).toContain(`${scope}:same-owner`);
    rendered.push(views);
  }
  expect(rendered[0]).not.toEqual(rendered[1]);
});

it("keeps a replacement credential binding distinct from the previous binding with the same name", () => {
  const base = { kind: "secret_binding", instance_id: "local", owner: { scope: "context", owner_id: "supplier-work" }, name: "supplier-key" };
  const identities = ["binding-original", "binding-replacement"];
  const views = identities.map(binding_identity => renderToStaticMarkup(<PermissionSubject subject={PermissionRequirement.parse({ object: { ...base, binding_identity }, level: "read" })} />));
  views.forEach((view, index) => {
    expect(view).toContain(identities[index]);
    expect(view).toContain(base.name);
  });
  expect(views[0]).not.toEqual(views[1]);
});
