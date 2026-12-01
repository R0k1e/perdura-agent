import { afterEach, expect, it } from "vitest";
import type { PermissionRequestOutput } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { permissionObjectKindLabel } from "@/infra/i18n/permissionObjectLabels";
import { activityLine, type ActivityItem as Item } from "./activityLine";

afterEach(() => setLocale(Locale.EN));

const base = { context_id: "work", message_id: "m", recorded_at: 100, source_seq: 1 };
const network = {
  boundaries: [], reason: "Check the service",
  requirements: [{ level: "read", object: { kind: "network_endpoint", instance_id: "local", host: "example.com", port: 443, namespace: "host" } }],
} satisfies PermissionRequestOutput;
const work = (message_name: string, extra: object = {}) => ({ ...base, kind: "work_change", message_name, goal: "Write the report", work_item_ids: ["w"], prerequisite_goal: "Collect logs", wait: null, ...extra });
const wait = (subject: object, extra: object = {}) => ({ subjects: [subject], registered_at: 40, deadline_at: null, ...extra });
const SUBJECTS = {
  time: { kind: "time", at: 500 },
  approval: { kind: "answer", request_kind: "approval", title: null, permissions: [network] },
  answer: { kind: "answer", request_kind: "confirmation", title: "Ship it?", permissions: [] },
  reply: { kind: "reply" },
  file: { kind: "event", event_id: "e", source_kind: "file", source: { kind: "file", root: "run_workdir", paths: ["logs/app.log"], changes: ["created"] } },
  webhook: { kind: "event", event_id: "e", source_kind: "webhook", source: null },
  handle: { kind: "handle", handle_kind: "web_search", label: "perdura release" },
  operation: { kind: "operation", tool_names: ["web.request"], count: 1 },
  message: { kind: "message" },
};
// Each object the line must name, keyed by what the fact records.
const RECORDED: ReadonlyArray<readonly [string, object, string | null]> = [
  ["creation", { ...base, kind: "creation" }, null],
  ...["work.created", "work.started", "work.updated", "work.completed", "work.cancelled", "work.ref.added", "work.ref.removed", "work.dependency.added"].map(name => [name, work(name), "Write the report"] as const),
  ...Object.entries(SUBJECTS).flatMap(([kind, subject]) => ["work.wait.registered", "work.wait.resolved", "work.wait.withdrawn", "work.wait.deadline_noticed", "work.wait.condition_failed"].map(name => [`${name} ${kind}`, work(name, { wait: wait(subject) }), kind === "time" || kind === "reply" || kind === "webhook" || kind === "message" ? null : { approval: "example.com", answer: "Ship it?", file: "app.log", handle: "perdura release", operation: "web.request" }[kind] ?? null] as const)),
  ["step", { ...base, kind: "step", step_seq: 2, intent_summary: "Read the logs", terminal: { kind: "completed", recorded_at: 112 } }, "Read the logs"],
  ["step_outcome", { ...base, kind: "step_outcome", step_seq: 2, intent_summary: null, terminal: { kind: "failed" } }, null],
  ["result_submission", { ...base, kind: "result_submission", title: "Report", version: 1 }, "Report"],
  ["interaction_request approval", { ...base, kind: "interaction_request", title: null, permissions: [network] }, "example.com"],
  ["interaction_request question", { ...base, kind: "interaction_request", title: "Which format?", permissions: [] }, "Which format?"],
  ...(["approve", "always", "deny"] as const).map(decision => [`interaction_response ${decision}`, { ...base, kind: "interaction_response", request_title: null, request_permissions: [network], summary: { intent: "approval", decision } }, "example.com"] as const),
  ["interaction_response choice", { ...base, kind: "interaction_response", request_title: "Which format?", request_permissions: [], summary: { intent: "choose_one", selected_label: "Plain text", custom_text: "" } }, "Plain text"],
  ["interaction_response choices", { ...base, kind: "interaction_response", request_title: "Which files?", request_permissions: [], summary: { intent: "choose_many", selected_labels: ["Report", "Summary"], custom_text: "and the notes" } }, "Summary"],
  ["interaction_response typed choice", { ...base, kind: "interaction_response", request_title: "Which format?", request_permissions: [], summary: { intent: "choose_one", selected_label: null, custom_text: "Markdown" } }, "Markdown"],
  ["interaction_response secret", { ...base, kind: "interaction_response", request_title: "Mail password", request_permissions: [], summary: { intent: "collect_secret", rejected: false } }, "Mail password"],
  ["event_fired", { ...base, kind: "event_fired", event_id: "e", source_kind: "file", action_kind: "msg", source: { kind: "file", root: "run_workdir", paths: ["a/app.log"], changes: ["created"] } }, "app.log"],
  ["event_source_rejected", { ...base, kind: "event_source_rejected", event_id: "e", source_kind: "webhook", source: null }, null],
];
const NAMED = RECORDED.map(([name, item, subject]) => [name, item as Item, subject] as const);

it.each([Locale.EN, Locale.ZH_CN])("states every recorded fact with its object in %s", (locale) => {
  setLocale(locale);
  for (const [name, item, subject] of NAMED) {
    const line = activityLine(item);
    const words = [line.lead, line.subject, line.after, line.meta].filter((part): part is string => part !== undefined);
    expect(words.every(word => word.trim() !== "" && !word.includes("{")), name).toBe(true);
    if (subject === network.requirements[0].object.host) {
      const endpoint = network.requirements[0].object;
      expect(line.subject, name).toContain(`${endpoint.host}:${endpoint.port}`);
      // The network namespace remains distinguishable from the endpoint itself.
      expect(line.subject, name).not.toBe(`${endpoint.host}:${endpoint.port}`);
    } else if (subject !== null) expect(line.subject, name).toContain(subject);
  }
});

it("separates what a fact is about from the reason and the wait it explains", () => {
  const allowed = activityLine(NAMED.find(([name]) => name === "interaction_response approve")![1]);
  expect(allowed.details?.map(detail => detail.value)).toContain("Check the service");
  expect(allowed.meta).toBeUndefined();
  const resumed = activityLine(NAMED.find(([name]) => name === "work.wait.resolved file")![1]);
  expect(resumed.meta).toContain("1m");
  const several = activityLine(work("work.wait.registered", { wait: wait(SUBJECTS.file, { subjects: [SUBJECTS.file, SUBJECTS.time] }) }) as unknown as Item);
  expect(several.subject).toBe("app.log");
  expect(several.after).toBeDefined();
});

const CONTEXT = "c".repeat(64);
const UNKNOWN_REASON = "请核对这项尚未翻译的操作原因 — check this untranslated operation";

function pluginPermission(packageName: string) {
  return { boundaries: [], reason: UNKNOWN_REASON, requirements: [{ level: "read_write", object: { kind: "plugin_binding", instance_id: "local", context_id: CONTEXT, package_name: packageName } }] } satisfies PermissionRequestOutput;
}

it.each([Locale.EN, Locale.ZH_CN])("does not infer builtin provenance from a package name and keeps the recorded reason in %s", (locale) => {
  setLocale(locale);
  const trusted = activityLine({ ...base, kind: "interaction_request", title: null, permissions: [pluginPermission("email")] } as unknown as Item);
  expect(trusted.subject).toBe(permissionObjectKindLabel(pluginPermission("email").requirements[0]!.object));
  expect(trusted.subject).not.toContain(CONTEXT);
  expect(trusted.meta).toBe(t("personal.briefing.handlingUnavailable"));
  expect(trusted.details?.map(detail => detail.value)).toEqual(["email", CONTEXT, "local", UNKNOWN_REASON]);
  const unknown = activityLine({ ...base, kind: "interaction_response", request_title: null, request_permissions: [pluginPermission("custom_tool")], summary: { intent: "approval", decision: "approve" } } as unknown as Item);
  expect(unknown.subject).toBe(permissionObjectKindLabel(pluginPermission("custom_tool").requirements[0]!.object));
  expect(unknown.subject).not.toContain("custom_tool");
  expect(unknown.subject).not.toContain("Custom Tool");
  expect(unknown.details?.map(detail => detail.value)).toEqual(["custom_tool", CONTEXT, "local", UNKNOWN_REASON]);
});

it("keeps every recorded reason and catalog identity without inventing provenance or a version", () => {
  const digest = "ab".repeat(32);
  const catalog = { boundaries: [], reason: "Install the trusted package", requirements: [{ level: "read", object: { kind: "plugin_catalog", catalog_identity: "email", instance_id: "local" } }] } satisfies PermissionRequestOutput;
  const digested = { boundaries: [], reason: "Install the recorded digest", requirements: [{ level: "read", object: { kind: "plugin_catalog", catalog_identity: digest, instance_id: "local" } }] } satisfies PermissionRequestOutput;
  const named = activityLine({ ...base, kind: "interaction_request", title: null, permissions: [catalog] } as unknown as Item);
  expect(named.subject).toBe(permissionObjectKindLabel(catalog.requirements[0]!.object));
  expect(named.details?.map(detail => detail.value)).toEqual(["email", "local", "Install the trusted package"]);
  expect(named.details?.some(detail => detail.label.toLowerCase().includes("version"))).toBe(false);
  const unknownCatalog = activityLine({ ...base, kind: "interaction_request", title: null, permissions: [digested] } as unknown as Item);
  expect(unknownCatalog.subject).toBe(permissionObjectKindLabel(digested.requirements[0]!.object));
  expect(unknownCatalog.subject).not.toContain(digest);
  expect(unknownCatalog.details?.map(detail => detail.value)).toEqual([digest, "local", "Install the recorded digest"]);
  const second = { boundaries: [], reason: "A different recorded reason", requirements: pluginPermission("custom_tool").requirements };
  const several = activityLine({ ...base, kind: "interaction_request", title: null, permissions: [pluginPermission("email"), second, pluginPermission("email")] } as unknown as Item);
  expect(several.details?.filter(detail => detail.label === t("personal.activityDetail.reason")).map(detail => detail.value)).toEqual([UNKNOWN_REASON, "A different recorded reason"]);
  const answered = activityLine({ ...base, kind: "interaction_request", title: "Approve the transfer", permissions: [], current_handling: "answered" } as unknown as Item);
  expect(answered.meta).toBe(t("personal.briefing.handling.answered"));
  const unavailable = activityLine({ ...base, kind: "interaction_request", title: "Approve the transfer", permissions: [], current_handling: null } as unknown as Item);
  expect(unavailable.meta).toBe(t("personal.briefing.handlingUnavailable"));
  expect(unavailable.meta).not.toBe(t("personal.briefing.handling.answered"));
});

it("states the option or text the person gave, with the question it answered", () => {
  const response = (summary: object) => ({ ...base, kind: "interaction_response", request_title: "Which files?", request_permissions: [], summary }) as unknown as Item;
  const many = activityLine(response({ intent: "choose_many", selected_labels: ["Report", "Summary"], custom_text: "and the notes" }));
  for (const part of ["Report", "Summary", "and the notes"]) expect(many.subject).toContain(part);
  expect(many.meta).toBe("Which files?");
  const one = activityLine(response({ intent: "choose_one", selected_label: "Plain text", custom_text: "" }));
  expect(one.subject).toBe("Plain text");
  expect(activityLine(response({ intent: "choose_one", selected_label: null, custom_text: "Markdown" })).subject).toBe("Markdown");
});

it.each([Locale.EN, Locale.ZH_CN])("words a plugin install decision by the plugin and keeps raw ids as details in %s", (locale) => {
  setLocale(locale);
  const permission = { ...pluginPermission("ledger_book"), boundaries: ["plugin-change"], plugin: { action: "install", display_name: "Ledger Book", description: "A ledger", version: "0.1.0", source: "workspace", content_digest: "ab".repeat(32) } };
  const line = activityLine({ ...base, kind: "interaction_response", request_title: null, request_permissions: [permission], summary: { intent: "approval", decision: "approve" } } as unknown as Item);
  expect(line.subject).toContain("Ledger Book");
  expect(line.subject).not.toContain("ledger_book");
  expect(line.subject).not.toContain(CONTEXT);
  expect(line.details?.map(detail => detail.value)).toEqual(expect.arrayContaining(["ledger_book", CONTEXT]));
  setLocale(Locale.EN);
});
