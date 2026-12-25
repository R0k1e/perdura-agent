import { z } from "zod";
import { apiErrorFromResponse } from "@/infra/platform/apiError";
import type { ApiClient } from "@/infra/platform/apiClient";
import { DashboardContextRequestView, DashboardContextSummaryView, DashboardCodeRunDetailView, DashboardCodeRunFilesView, DashboardCodeRunPage, DashboardCodeRunPromptView, DashboardCodeRunView, DashboardInferenceDetailView, DashboardInferenceRequestPage, DashboardInferenceRequestView, DashboardNamespaceView, DashboardItemReceipt, DashboardReceiptPeriod, DashboardReceiptRow, DashboardReceiptsPeriodParams, DashboardWorkspaceReceipts, DashboardWorkspaceDirectoryView, DashboardWorkspaceResultListView } from "@/generated/ui/schemas";
import { AlwaysAllowEntry, DashboardPluginCatalogView, DashboardContextPluginListView, DashboardContextApplicationListView, ContextPermissionsPatchRequest, DashboardContextPermissionsView, DashboardPermissionObjectCatalogView, PermissionConfiguration, ObjectPermissionRule, ContextSettingsPatchRequest, ScopedSettingsPatch, ExecutionSettings, DashboardInteractionReply, DashboardContextWorkItemDetailView, DashboardWorkActivityPage, DashboardWorkActivityWorkChange, DashboardGlobalActivityQuery, DashboardScopedSettingsDocumentView, DashboardContextDetailView, DashboardContextProgressView, DashboardContextResultView, DashboardApplicationListView, DashboardContextApplicationView, DashboardContextEvent, DashboardContextEventListResponse, DashboardEventActivityListResponse, DashboardEventCancellation, DashboardEventResumption, DashboardRevokeTaskPermissionRequest, DashboardTaskPermissionsView, DashboardTaskPermissionRevokeReceipt } from "@/generated/ui/schemas";
import { DEMO_BACKEND_SECTIONS } from "@/domains/settings/__tests__/backendSectionFixtures";
import supplierReport from "./resources/supplier-comparison.html?raw";
import investmentTool from "./resources/investment-bot.html?raw";
import navigationReport from "./resources/navigation.html?raw";
import readingBoard from "./resources/reading-board.html?raw";
import fixture from "./workspace.json";
import systemDiagnostics from "@/domains/observability/fixtures/system-diagnostics.json";
import { receiptFixture } from "./receipt";

const fixtureMode = new URLSearchParams(location.search).get("fixture");
const manyWorkspaces = fixtureMode === "home-many";
const headerReview = fixtureMode === "workspace-header";
const emptyReceipts = fixtureMode === "receipts-empty" || fixtureMode === "receipts-messages-only";
const firstRun = fixtureMode === "first-run" || emptyReceipts;
// The ordinary scenario has no boundary-crossing requests. Other scenarios exercise approvals.
const permissionsPreview = fixtureMode !== "permissions-off";
const now = 1793173200;
/** Parse one fixture document with its generated schema, naming the document and every rejected field when it drifts. */
function valid<T extends z.ZodType>(document: string, schema: T, value: unknown): z.output<T> {
  const result = schema.safeParse(value);
  if (!result.success) {
    const message = `Fixture ${document} does not match the generated Dashboard schema:\n${z.prettifyError(result.error)}`;
    console.error(message);
    throw new Error(message);
  }
  return result.data;
}
const details = fixture.details.map((item, index) => valid(`workspace.json details[${index}]`, DashboardContextWorkItemDetailView, item));
let activity = valid("workspace.json activity", DashboardWorkActivityPage, fixture.activity);
const overviewReview = fixtureMode === "overview-review";
const reviewPlan = details.slice(0, 2).map((item) => ({ ...item, context_id: "personal", phase: "completed" as const }));
if (overviewReview) {
  const template = activity.items.find(item => item.kind === "code_run");
  if (template === undefined) throw new Error("Overview review requires a recorded CodeRun");
  activity.items.unshift(...[1, 2].map(index => ({
    ...template, kind: "inference_returned" as const, context_id: "personal", message_id: `personal-return-${index}`,
    inference_id: `personal-run-${index}`, recorded_at: now - index, inference_title: `核对资料 ${index}`,
    trigger: "message" as const, produced: false, result_count: 0,
    detail: { kind: "inference" as const, observation: template.detail.observation, context_id: "personal", inference_id: `personal-run-${index}` },
  })));
}
if (fixtureMode === "long-cancellation") {
  const item = details.at(-1);
  if (item === undefined) throw new Error("Cancellation fixture requires a recorded plan item");
  item.phase = "cancelled";
  item.cancellation_outcome = "failed";
  const template = activity.items.find(item => item.kind === "work_change");
  if (template === undefined) throw new Error("Cancellation fixture requires work activity");
  activity.items.push(valid("long cancellation", DashboardWorkActivityWorkChange, {
    ...template, message_id: "long-cancellation", source_seq: 100, recorded_at: now - 1,
    message_name: "work.cancelled", work_item_ids: [item.work_item_id], goal: item.goal,
    cancellation_outcome: "failed",
    note: "The supplier export could not be reconciled with the purchase order. The first worksheet contains twelve quoted lines, while the invoice lists thirteen. The extra line has no source identifier, so the recorded comparison cannot establish which total is correct.\n\nThe original files and the comparison produced before cancellation remain available. No purchase order was sent, and this cancellation does not change the other plan items.\n\nThe final missing detail is the supplier reference for the unmatched invoice line. This paragraph belongs to this recorded cancellation; it does not describe the current state of another job.",
    detail: { kind: "raw_message", context_id: "supplier", message_id: "long-cancellation", observation: "current" },
  }));
  activity.source_high_water = 100;
}
if (fixtureMode === "activity-volume") {
  const template = activity.items.find((item): item is z.output<typeof DashboardWorkActivityWorkChange> => item.kind === "work_change" && item.message_name === "work.completed");
  const sourceItem = template === undefined ? undefined : details.find(item => template.work_item_ids.includes(item.work_item_id));
  if (template === undefined || sourceItem === undefined) throw new Error("High-volume fixture requires an owned completion example");
  activity.items.push(...Array.from({ length: 1250 }, (_, index) => {
    const messageId = `volume-${index}`, workItemId = `volume-work-${index}`;
    const item = valid(`volume plan ${index}`, DashboardContextWorkItemDetailView, { ...sourceItem, work_item_id: workItemId, code_runs: [], result_ids: [] });
    details.push(item);
    return valid(`volume completion ${index}`, DashboardWorkActivityWorkChange, {
      ...template, message_id: messageId, source_seq: 100 + index, recorded_at: now - index,
      work_item_ids: [workItemId],
      associations: { ...template.associations, plans: { availability: "available", references: [{ context_id: item.context_id, work_item_id: workItemId, title: item.goal }] } },
      detail: { ...template.detail, message_id: messageId },
    });
  }));
  activity.source_high_water = 1349;
}
const names = [["personal", "Perdura"], ["supplier", "供应商价格比较"], ["website", "官网文案更新"], ["research", "每周研究整理"], ["reports", "月度报告"], ["archive", "九月采购复盘"], ["reclaimed", "八月发票归档"]];
if (manyWorkspaces) {
  const english = new URLSearchParams(location.search).get("locale") === "en";
  if (english) names.splice(1, 4, ["supplier", "Supplier prices"], ["website", "Website copy"], ["research", "Weekly research"], ["reports", "Monthly report"]);
  names.splice(5, 2, ...Array.from({ length: 26 }, (_, index) => [
    `home-${index}`, english ? `Project ${index + 1}` : `项目 ${index + 1}`,
  ]));
}
const contexts = names.filter(([id]) => !firstRun || id === "personal").map(([context_id, title]) => valid("DashboardContextDetailView", DashboardContextDetailView, { context_id, title, instructions: context_id === "supplier" ? "比较三家供应商的含税到货成本，给出采购建议。" : `完成${title}`, layer: context_id === "personal" ? "personal" : "workspace", parent_context_id: context_id === "personal" ? null : "personal", // The person archived "archive"; Perdura reclaimed "reclaimed" after its Run returned (its close advanced the revision twice), so a message reopens it.
  lifecycle: context_id === "archive" || context_id === "reclaimed" ? "closed" : "open", revision: context_id === "reclaimed" ? 3 : 1, reopens_on_message: context_id === "reclaimed", cursor: "1", observed_at: now, application_count: 0, responsible: null }));
if (fixtureMode === "long-text") { const supplier = contexts.find(item => item.context_id === "supplier");if (supplier) { supplier.title = "供应商价格比较：华成、远达与北辰的完整含税到货成本、交付时间和采购风险核对".repeat(4); supplier.instructions = supplier.instructions.repeat(12); }details[12].goal = "逐项核对全部供应商的报价、包装、最低起订量、配送范围及付款条款".repeat(5);
  for (const fact of activity.items) if (fact.kind === "work_change" && fact.work_item_ids.includes(details[12].work_item_id)) fact.goal = details[12].goal;
}
if (headerReview) {
  const supplier = contexts.find(item => item.context_id === "supplier");
  if (supplier !== undefined) supplier.instructions = new URLSearchParams(location.search).get("locale") === "en"
    ? "Compare the landed costs and delivery terms for the three suppliers. Check which quotes include tax and minimum order quantities, then document the purchasing recommendation and the assumptions behind it."
    : "比较三家供应商的含税到货成本、配送范围、最低起订量和退货条款。核对报价和发货时间，记录每项假设和可能影响采购的风险，然后给出采购建议并解释选择依据。";
}
if (fixtureMode === "unread-landing") {
  const supplier = contexts.find(item => item.context_id === "supplier");
  if (supplier) supplier.title = "激活个人知识库与秘书能力：整理文档、日程和研究资料";
}
const runs: { context_id: string; inference_id: string; name: string; admitted_at: number; started_at: number; phase: "running" | "failed" | "succeeded" | "waiting"; settled_at: number | null; failure: string | null; failure_cause?: "model_request_failed" | "runtime_fault" }[] = contexts.filter(item => item.lifecycle === "open" && item.context_id !== "personal").map(item => ({ context_id: item.context_id, inference_id: item.context_id === "supplier" ? "supplier-run-1" : item.context_id + "-run", name: item.context_id === "supplier" ? "整理报价与计算成本" : `推进${item.title}`, admitted_at: now - 800, started_at: now - 800, failure: null,
  // The monthly report's last job failed on its model request, so its Overview offers Try again and See details.
  ...(item.context_id === "reports" ? { phase: "failed" as const, settled_at: now - 400, failure_cause: "model_request_failed" as const } : { phase: "running" as const, settled_at: null }) }));
if (manyWorkspaces) {
  for (const run of runs) {
    if (["supplier", "research"].includes(run.context_id)) run.phase = "waiting";
    else if (!["website", "home-0", "home-1"].includes(run.context_id)) {
      run.phase = "succeeded";
      run.settled_at = now - 100;
    }
  }
}
if (headerReview) {
  const supplier = runs.find(run => run.context_id === "supplier");
  if (supplier !== undefined) supplier.phase = "waiting";
}
if (fixtureMode === "internal-failure") {
  const run = runs.find(item => item.context_id === "reports");
  if (run !== undefined) {
    run.failure_cause = "runtime_fault";
    run.failure = "ValueError: the ledger returned an invalid account number (source ~/ledger.json, token=<redacted:credential>).";
  }
}
if (overviewReview) {
  runs.unshift(...[1, 2].map(index => ({
    context_id: "personal", inference_id: `personal-run-${index}`, name: `核对资料 ${index}`,
    phase: "succeeded" as const, admitted_at: now - 100 - index, started_at: now - 100 - index,
    settled_at: now - index, failure: null,
  })));
}
const reviewCodeRun = { context_id: "supplier", inference_id: "supplier-run-1", code_run_id: "code-run-3" };
const reviewCode = "await me.mailbox[2][0].reply('已核对三家供应商的含税价格和交付时间。剩余的问题是送货范围、最小订单量以及退货条件，确认后就能确定采购建议。')\nawait suspend()";
const codeRunDefaults = { origin: "inference", wake_kind: "message", started_at: null, settled_at: null } as const;
/** Every CodeRun of one Context, from the recorded activity and the fixture's failed workspace. */
function contextCodeRuns(id: string) {
  const recorded = activity.items.flatMap(item => item.kind === "code_run" && item.context_id === id ? [{
    ...codeRunDefaults, context_id: id, inference_id: item.inference_id, code_run_id: item.code_run_id, number: item.number, title: item.title ?? null,
    submitted_at: item.recorded_at, started_at: item.recorded_at, settled_at: item.terminal?.recorded_at ?? null, status: item.terminal?.status ?? "running",
    ...(fixtureMode === "owner-review" && item.code_run_id === reviewCodeRun.code_run_id ? { status: "succeeded", settled_at: now - 784, title: "核对报价并记录待确认的交付条件", usage: { model_id: "fixture-model", input_tokens: 56300, output_tokens: 111 } } : {}),
  }] : []);
  const failed = id === "reports" ? [{ ...codeRunDefaults, context_id: id, inference_id: "reports-run", code_run_id: "reports-code-run-1", number: 0, title: "汇总本月数据并生成报告", submitted_at: now - 790, started_at: now - 780, settled_at: now - 400, status: "failed", error: "The report service did not answer." }] : [];
  return [...recorded, ...failed].map(item => valid("CodeRun", DashboardCodeRunView, item)).sort((left, right) => left.number - right.number);
}
// A workspace app the Apps center lists and its workspace's Applications page renders; its page is inline, so the frame makes no network request.
// The frame appends a revision query to its address; the trailing comment opener keeps that text out of the rendered page.
const viewed = new Map<string, number>();
const seenKey = (contextId: string, kind: string, subject: string) => JSON.stringify([contextId, kind, subject]);
const withSeen = <T extends { unseen: boolean; context_id: string }>(item: T, subject: string, version = 1, kind = "application"): T =>
  ({ ...item, unseen: item.unseen && (viewed.get(seenKey(item.context_id, kind, subject)) ?? 0) < version });
const resultWithSeen = (item: z.output<typeof DashboardContextResultView>) =>
  withSeen(item, item.series_id ?? item.work_item_id ?? item.result_id, item.version, "result");
const applications = firstRun ? [] : [valid("DashboardContextApplicationView", DashboardContextApplicationView, { unseen: true, context_id: "research", inference_id: null, id: "context:research:plugin:reading-board", title: "每周阅读看板", src: "data:text/html;charset=utf-8," + encodeURIComponent(readingBoard + "<!--"), content_revision: 1, icon: null, plugin_name: "reading-board", plugin_version: "1.0.0", bridge: null, unavailable_reason: null })];
const results = [valid("DashboardContextResultView", DashboardContextResultView, { unseen: true, context_id: "supplier", result_id: "submission-comparison", title: "供应商报价对比与采购建议", primary_resource_id: "supplier-summary", version: 2, source_context_id: "supplier", source_inference_id: "supplier-run-1", work_item_id: "supplier-plan-10", resources: [{resource_id:"supplier-summary",name:"supplier-comparison.md",media_type:"text/markdown"},{resource_id:"supplier-report",name:"supplier-comparison.html",media_type:"text/html"}], committed_at: now - 300 }), valid("DashboardContextResultView", DashboardContextResultView, { context_id: "personal", result_id: "investment", title: "个人投资助手 · 极简离线版", primary_resource_id: null, version: 1, source_context_id: "personal", source_inference_id: null, work_item_id: "investment-plan", resources: [{resource_id:"investment-tool",name:"investment-bot.html",media_type:"text/html"}], committed_at: now - 1600 })];
const receipt = fixtureMode === "receipt" || fixtureMode === "receipt-short" || fixtureMode === "receipt-activity"
  ? receiptFixture(activity, results[0], now, new URLSearchParams(location.search).get("locale") === "en", fixtureMode !== "receipt-short")
  : null;
if (receipt !== null) {
  const supplier = contexts.find(item => item.context_id === "supplier");
  const run = runs.find(item => item.context_id === "supplier");
  if (supplier === undefined || run === undefined) throw new Error("Receipt fixture requires a workspace and a Run");
  supplier.title = receipt.title;
  supplier.instructions = receipt.goal;
  run.phase = "succeeded";
  run.settled_at = now;
  run.admitted_at = receipt.summary.created_at;
  run.started_at = receipt.summary.created_at;
  results.splice(0, 1, ...receipt.results.map(result => valid("receipt result", DashboardContextResultView, result)));
  activity = valid("receipt activity", DashboardWorkActivityPage, receipt.activity);
  if (fixtureMode === "receipt-activity") {
    receipt.summary.cost = 0.103;
    const template = fixture.activity.items.find(item => item.kind === "work_change");
    if (template === undefined) throw new Error("Receipt Activity needs a recorded change");
    const workItemId = receipt.results.find(result => result.work_item_id != null)?.work_item_id ?? "supplier-work";
    const noise = Array.from({ length: 58 }, (_, index) => valid("Receipt Activity page entry", DashboardWorkActivityWorkChange, {
      ...template, message_id: `receipt-page-${index}`, source_seq: activity.source_high_water + index + 1, recorded_at: now + index,
      work_item_ids: [workItemId], goal: supplier.instructions, detail: { ...template.detail, message_id: `receipt-page-${index}` },
    }));
    const creation = activity.items.find(item => item.kind === "creation");
    if (creation === undefined) throw new Error("Receipt Activity needs workspace creation evidence");
    const unassigned = { ...creation, message_id: "workspace-unassigned", source_seq: activity.source_high_water + 59, recorded_at: now + 60 };
    activity = { ...activity, items: [...activity.items.filter(item => item !== creation), ...noise, unassigned], source_high_water: unassigned.source_seq };
  }
}
const revisionHistory = fixtureMode === "result-versions" ? [
  valid("First file version", DashboardContextResultView, { ...results[0], series_id: "submission-original", result_id: "submission-original", title: "供应商报价对比与采购建议", unseen: false, version: 1, resources: [{ ...results[0].resources[0], resource_id: "report-original" }], committed_at: now - 1000 }),
  valid("Revised file version", DashboardContextResultView, { ...results[0], series_id: "submission-original", resources: [results[0].resources[0]] }),
] : [];
if (revisionHistory.length > 0) results[0] = revisionHistory[1];
if (firstRun) results.splice(0);
if (fixtureMode === "receipt-history") {
  results.push(...[
    { context_id: "supplier", age: 3600, title: "Weekly vendor digest" },
    { context_id: "supplier", age: 86400 * 3, title: "Spring forecast" },
    { context_id: "archive", age: 86400 * 5, title: "Old project handover" },
  ].map(({ context_id, age, title }, index) => valid("historical result", DashboardContextResultView, {
    ...results[0], context_id, source_context_id: context_id, source_inference_id: null, result_id: `history-${index}`,
    work_item_id: `history-work-${index}`, title, unseen: false, committed_at: now - age,
    resources: [{ resource_id: `history-file-${index}`, name: `history-${index}.md`, media_type: "text/markdown" }],
  })));
}
if (fixtureMode === "resource-navigation") results.push(...Array.from({ length: 9 }, (_, index) => valid("Personal report", DashboardContextResultView, {
  ...results[0], context_id: "personal", source_context_id: "personal", source_inference_id: null, work_item_id: `recorded-work-${index}`,
  result_id: `recorded-report-${index}`, title: `Recorded Personal report ${index + 1}`, committed_at: now - 1000 - index,
})));
// Approval requests and rules name objects in this one synthetic instance at its current goal epoch.
const fixtureInstanceId = "fixture-instance";
const fixtureGoalEpoch = 1;
const requests = [
 { intent: "confirmation", title: "确认验收标准", body: "12 个品项 · 含税到货成本与交期" },
 { intent: "choose_one", title: "采购优先考虑什么？", body: "选择后继续生成采购建议。", question: "请选择采购优先条件", options: [{value:"cost",label:"成本最低"},{value:"delivery",label:"交期最短"},{value:"balanced",label:"兼顾两者"}] },
 // Approval cards identify the exact target of a boundary-crossing request.
 ...permissionsPreview ? [{ intent: "approval", title: null, goal_epoch: fixtureGoalEpoch, allow_always: true, always_allow: [], allow_comment: true, permissions: [{ requirements: [{ object: { kind: "filesystem", instance_id: fixtureInstanceId, namespace: "host", owner_context_id: null, path: "/fixture/inbox/supplier-quotes", extent: "directory" }, level: "read" }], reason: "监视供应商报价文件夹，收到新报价后更新比较" }] },
 // An approval of a plugin install: the card names the plugin, says what it is and where it comes from.
 { intent: "approval", title: null, goal_epoch: fixtureGoalEpoch, allow_always: true, always_allow: [], allow_comment: true, permissions: [{ boundaries: ["plugin-change"], requirements: [{ object: { kind: "plugin_binding", instance_id: fixtureInstanceId, context_id: "supplier", package_name: "quote-tracker" }, level: "read_write" }], reason: "Installing or enabling a plugin", plugin: { action: "install", display_name: "Quote Tracker", description: "记录供应商报价的变化，并在价格上涨时提醒你", version: "0.1.0", source: "workspace", content_digest: "0".repeat(64) } }] }] : [],
];
if (fixtureMode === "receipt-history") {
  const workspace = contexts.find(item => item.context_id === "website");
  if (workspace && new URLSearchParams(location.search).has("longWorkspaceName")) {
    workspace.title = "Workspace with a long unbroken name " + "Forecast".repeat(20);
  }
}
if (fixtureMode === "long-decision") {
  requests[0].title = "确认采购比较方案与执行边界";
  requests[0].body = [
    "这次需要你确认的是采购比较报告的范围和验收标准，不是批准下单。计划对华成、远达和北辰三家供应商的十二个品项进行同口径核算，交付一份可复核的含税到货成本比较，以及分别以成本和交期为优先的建议。确认后我会整理现有报价、标记缺失信息并完成报告；不会向供应商发送订单、承诺付款或更改任何商业条款。",
    "一、核算口径。每个品项分别列出规格、含税单价、包装数量、最低起订量、运费和到货总价。报价中的折扣只按明确写出的适用条件计算。不同包装单位先换算为统一的使用单位，不能直接比较一箱和一件的价格。没有报价的费用保留为未知，不把未知费用填为零。",
    "二、交付时间。把现货状态、备货天数、预计发运日和运输时长分别记录。供应商口头提到的两周交货只作为待核实条件，不能当作已保证的到货承诺。周末和节假日对交期的影响单独注明。对于关键品项，报告同时给出最早与保守到货日期。",
    "三、证据保留。每个价格、规格和交期都链接到原始报价或已提供的邮件记录。报价日期、有效期和币种必须可见；如果出现两个不同版本，以较新且有明确生效时间的记录为准，并保留差异说明。不能根据供应商名称猜测哪一份报价仍然有效。",
    "四、比较结果。报告会逐项显示三家方案和当前采购基线，说明成本差额来自价格、运费还是采购数量。总体建议不只看单价：最低起订量增加的库存占用和资金成本也会列出。不能为了得到一个完整排名而把缺失数据补成未经核实的数值。",
    "五、风险与限制。当前运费报价仅在十四天内有效，三家供应商均未为我们保留库存。更低单价可能要求更大起订量，导致库存积压；较早发运也不代表全部品项能同时到货。报告会明确哪些结论依赖尚未确认的条件，并将这些条件列为采购前必须核实的事项。",
    "六、授权边界。此次确认仅允许使用当前工作区已提供的资料进行整理和分析。不联系供应商，不传送公司银行资料，不接受新的付款方式，不上传采购文件到外部服务。如果分析需要补充资料，我会在报告里列出问题并等待答复，而不是自行扩大访问范围。",
    "七、验收标准。交付物必须覆盖全部十二个品项，包含来源、计算过程、未知条件和两种不同优先级的建议。任何结论都应能由另一位审核人从原始报价复算。若资料不足以比较某个品项，应明确写出不足和下一步，不把报告完成等同于采购条件已经满足。",
    "最后，请确认上述范围是否符合你的预期。确认意味着可以开始制作这份比较报告；正式采购、对外承诺和付款仍需另一次明确授权。你也可以取消，并在补充说明中提出需要修改的范围或验收条件。",
  ].join("\n\n");
}
if (fixtureMode === "trigger-presentation") {
  requests.length = 0;
  requests.push({ intent: "confirmation", title: "perdura.plugins.quote-tracker.workspace.supplier.package-binding.quote-tracker-read-write.confirm-install", body: "请确认是否安装这个报价跟踪包。标题是包标识本身；确认后才会继续。" });
}
const responseBody = DashboardInteractionReply;
const activityReads: { contextId: string | null; since: number | null; until: number | null; cursor: unknown; limit: number }[] = [];
Object.defineProperty(window, "fixtureActivityReads", { get: () => activityReads });
const listeners = new Set<() => void>();
export function subscribeFixtureChanges(listener: () => void) { listeners.add(listener); return () => listeners.delete(listener); }
function changed() { queueMicrotask(() => listeners.forEach(listener => listener())); }
let ownerUnavailable = fixtureMode === "scoped-failure" || fixtureMode === "unavailable-workspace";
// A quarantined owner states its typed cause: its records failed validation when it opened.
const typedOwner = fixtureMode === "unavailable-workspace" ? { cause: "owner_failed", failure: "records_invalid", plugins: [] } : {};
Object.defineProperty(window, "fixtureSetOwnerUnavailable", { value: (unavailable: boolean) => { ownerUnavailable = unavailable; changed(); } });
const control = new Map<string, string>();
const controlRevisions = new Map<string, number>();
const textBody = z.object({ message: z.string() }).passthrough();
function row(id: string, text: string, user = false) { return { channel: "operator", message_id: id, observation_position: 1, created_at: now - 100, data: { kind: "text", text }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: user ? "user" : "agent", sender_name: user ? "你" : "Agent", sender_is_user: user, sender_identity: { avatar_label: user ? "你" : "A", display_name: user ? "你" : "Agent", endpoint_id: user ? "user" : "agent", endpoint_kind: user ? "user" : "context", is_user: user } } }; }
const messages: Record<string, object[]> = Object.fromEntries(contexts.map(item => [item.context_id, [row("question", item.context_id === "supplier" ? "优先考虑两周内能交货的方案。" : "帮我推进这项工作。", true), row("reply", "收到。我会核对资料、成本和交期，再给出建议。")]]));
if (fixtureMode === "result-versions") {
  messages.supplier.push(
    {
      ...row("sent-original", "这是本次收到的供应商报价。"),
      attachments: [{ resource_id: "report-original", name: "supplier-comparison.md", media_type: "text/markdown" }],
    },
    {
      ...row("sent-draft", ""),
      attachments: [{ resource_id: "draft-outline", name: "draft-outline.svg", media_type: "image/svg+xml" }],
    },
  );
}
if (overviewReview) {
  const reply = row("reply", "已核对资料，并整理了两项结果。");
  messages.personal[1] = { ...reply, meta: { ...reply.meta, sender_identity: { ...reply.meta.sender_identity, endpoint_kind: "context", context_id: "personal", display_name: "Personal" } } };
}
if (firstRun) messages.personal = fixtureMode === "receipts-messages-only" ? [row("receipt-message", "The assistant is ready.")] : [];
if (fixtureMode === "first-run") {
  window.addEventListener("fixture:first-replies", () => {
    messages.personal.push(...Array.from({ length: 24 }, (_, index) => row(`first-reply-${index}`, `Checkpoint ${index + 1}: evidence collected.`)));
    changed();
  });
  window.addEventListener("fixture:first-workspace", () => {
    const created = valid("first workspace", DashboardContextDetailView, { ...contexts[0], context_id: "created-work", layer: "workspace", parent_context_id: "personal", title: "First workspace", instructions: "Collect evidence" });
    contexts.push(created);
    messages[created.context_id] = [];
    runs.push({ context_id: created.context_id, inference_id: "created-run", name: "Collect evidence", phase: "running", admitted_at: now, started_at: now, settled_at: null, failure: null });
    changed();
  });
}
// An Agent that writes its files' absolute Host paths and Markdown into its message; the Host places the paths it owns.
const FIXTURE_WORKSPACE_ROOT = "/private/tmp/perdura/instance4/contexts/supplier/workspace";
function withOrigin(message: ReturnType<typeof row>, origin: { context_id: string; inference_id: string; code_run_id: string }) { return { ...message, meta: { ...message.meta, origin } }; }
if (fixtureMode === "message-paths") messages.supplier.push(withOrigin(row("paths", `## 对比完成\n\n[comparison.md](reports/comparison.md) **Path:** ${FIXTURE_WORKSPACE_ROOT}/reports/comparison.md\n\n- 报价表 \`${FIXTURE_WORKSPACE_ROOT}/supplier-quotes.csv\`\n- 外部文件 /srv/archive/notes.txt`), { context_id: "supplier", inference_id: "supplier-run-1", code_run_id: "code-run-3" }));
const unreadReplies = new Set(firstRun ? [] : ["personal", "archive", ...(fixtureMode === "message-paths" || fixtureMode === "unread-landing") ? ["supplier"] : []]);
const seenThrough = new Map<string, string>();
Object.defineProperty(window, "fixtureSeenThrough", { get: () => Object.fromEntries(seenThrough) });
const deliveryMessage = z.object({ message_id: z.string(), created_at: z.number(), data: z.object({ kind: z.literal("text"), text: z.string() }), meta: z.object({ sender_endpoint_id: z.string() }) });
function agentReplies(contextId: string) {
  return (messages[contextId] ?? []).flatMap(message => {
    const parsed = deliveryMessage.safeParse(message);
    return parsed.success && parsed.data.meta.sender_endpoint_id === "agent" ? [parsed.data] : [];
  });
}
function unreadMessages(contextId: string) {
  if (!unreadReplies.has(contextId)) return [];
  const replies = agentReplies(contextId);
  return replies.slice(replies.findIndex(reply => reply.message_id === seenThrough.get(contextId)) + 1);
}

if (fixtureMode === "sender-identity") {
  const personal = contexts.find(item => item.context_id === "personal");
  const supplier = contexts.find(item => item.context_id === "supplier");
  if (personal && supplier) {
    personal.responsible = { endpoint_id: "context:personal", display_name: "Assistant", role: "Personal assistant", driver: { kind: "llm", description: "" } };
    supplier.responsible = { endpoint_id: "context:supplier", display_name: "Mira", role: "Supplier analyst", driver: { kind: "llm", description: "" } };
    const operator = { avatar_label: "O", display_name: "Operator", endpoint_id: "im:dashboard:default:personal", endpoint_kind: "im", is_user: true, is_operator: true, context_id: "personal", transport_label: "Dashboard" };
    const assistant = { avatar_label: "A", display_name: "Assistant", endpoint_id: "context:personal", endpoint_kind: "context", is_user: false, is_operator: false, context_id: "personal" };
    const analyst = { ...assistant, display_name: "Old analyst name", endpoint_id: "context:supplier", context_id: "supplier" };
    const external = { ...operator, endpoint_id: "im:feishu:main:alice", is_operator: false, context_id: null, transport_label: "Feishu", display_name: "Alice Chen", avatar_label: "AC" };
    messages.personal = [
      { ...row("identity-question", "请核对报价中的交付日期。", true), meta: { ...row("", "", true).meta, sender_identity: operator } },
      { ...row("identity-answer", "我会整理需要核对的交付日期。"), meta: { ...row("", "").meta, sender_identity: assistant, reply_parent: { message_id: "identity-question", preview: "请核对报价中的交付日期。", sender_identity: operator } } },
      { ...row("identity-analyst", "已经发现两项交付日期需要供应商确认。"), meta: { ...row("", "").meta, sender_identity: analyst } },
      { ...row("identity-external", "我会向供应商核对。", true), meta: { ...row("", "", true).meta, sender_identity: external } },
    ];
  }
}
messages.supplier?.push(...requests.map((request, index) => ({ ...row("pending-" + index, ""), data: { kind: "interaction_request", context_id: "supplier", inference_id: "supplier-run-1", request, lifecycle: { state: "awaiting_response", delivery_id: "fixture", provider_message_id: "fixture" } }, meta: { ...row("", "").meta, name: "interaction.request" } })));
if (fixtureMode === "unread-landing") {
  messages.supplier.push(
    { ...row("older-unread", "整理工作已经开始。"), created_at: now - 60 },
    ...Array.from({ length: 12 }, (_, index) => row(`follow-up-${index}`, "请继续核对原始资料。", true)),
    { ...row("newest-unread", Array.from({ length: 24 }, (_, index) => `第 ${index + 1} 项资料已核对并归档。`).join("\n\n")), created_at: now - 20 },
  );
}
if (fixtureMode === "cross-workspace-decisions" || manyWorkspaces) {
  messages.research.push({ ...row("research-decision", ""), data: {
    kind: "interaction_request", context_id: "research", inference_id: "research-run",
    request: { intent: "confirmation", title: "确认研究范围", body: "核对本周的新资料。" },
    lifecycle: { state: "awaiting_response", delivery_id: "fixture", provider_message_id: "fixture" },
  }, meta: { ...row("", "").meta, name: "interaction.request" } });
}
const answered = new Set<string>();
function pending(id?: string) {
  const all = receipt !== null || headerReview ? [] : requests.map((request, index) => ({
    context_id: "supplier", channel_id: "operator", message_id: "pending-" + index,
    title: request.title, description: request.body ?? "", permissions: request.permissions ?? [], asked_at: now - 100 + index,
  }));
  if (fixtureMode === "cross-workspace-decisions" || manyWorkspaces) all.splice(1, 0, {
    context_id: "research", channel_id: "operator", message_id: "research-decision",
    title: "确认研究范围", description: "核对本周的新资料。", permissions: [], asked_at: now - 100,
  });
  const visible = manyWorkspaces ? all.filter(request => request.message_id === "pending-0" || request.message_id === "research-decision") : all;
  return visible.filter(request => (id === undefined || request.context_id === id) && !answered.has(request.message_id)
    && contexts.some(item => item.context_id === request.context_id && item.lifecycle === "open"));
}
export function catalogPendingRequests() {
  return valid("Catalog pending requests", DashboardContextRequestView.array(), pending("supplier").slice(0, 2));
}
// The backend attention rule: an open Context whose latest Run failed.
function failedRun(id: string) { const latest = contexts.find(item => item.context_id === id)?.lifecycle === "open" ? runs.find(run => run.context_id === id) : undefined; return latest?.phase === "failed" ? latest : undefined; }
function progress(id: string) { return valid("DashboardContextProgressView", DashboardContextProgressView, { context_id: id, cursor: "1", observed_at: now, work_items: id === "supplier" ? details : overviewReview && id === "personal" ? reviewPlan : [], inferences: contexts.find(item => item.context_id === id)?.lifecycle === "open" ? runs.filter(item => item.context_id === id) : [], pending_requests: pending(id), continuation_conditions: headerReview && id === "supplier" ? [{
  event_id: "morning-export", source_message_id: "recorded-morning-export", next_fire_at: now + 86400,
  source: { kind: "timer", schedule: "every", seconds: 86400, max_fires: 4 },
}] : [], attention_inference_id: failedRun(id)?.inference_id ?? null, plan_counts: id === "supplier" ? { completed: details.filter(item => item.phase === "completed").length, total: details.length } : overviewReview && id === "personal" ? { completed: reviewPlan.length, total: reviewPlan.length } : null }); }
// A directory row carries the Context's listing facts, not its detail-only fields; a reclaimed workspace has no active work.
function directory() { return contexts.map(item => fixtureMode === "unavailable-workspace" && item.context_id === "supplier" ? { context_id: item.context_id, title: item.title, instructions: null, layer: item.layer, parent_context_id: item.parent_context_id, lifecycle: null, revision: null, availability: "unavailable", unavailable_reason: "Context current state is unavailable", unavailable_context_id: item.context_id, ...Object.fromEntries(Object.entries(typedOwner).map(([key, value]) => [`unavailable_${key}`, value])) } : availableDirectoryItem(item)); }
function availableDirectoryItem({ context_id, title, instructions, layer, parent_context_id, lifecycle, revision, cursor, responsible, reopens_on_message }: (typeof contexts)[number]) { return ({ context_id, title, instructions, layer, parent_context_id, lifecycle, revision, cursor, responsible, availability: "available", ...directoryUnread(context_id), pending_request_count: pending(context_id).length, active_work_item_count: context_id === "supplier" ? 18 : layer === "personal" || reopens_on_message ? 0 : 1, result_head_count: results.filter(result => result.context_id === context_id).length, failed_inference_count: failedRun(context_id) === undefined ? 0 : 1, latest_activity_at: now - 60, latest_inference: lifecycle === "open" ? runs.find(run => run.context_id === context_id) ?? null : null }); }
function directoryUnread(id: string) {
  const replies = unreadMessages(id);
  return replies.length === 0 ? {} : {
    unread_count: replies.length, first_unread: { channel_id: "operator", message_id: replies[0].message_id },
    latest_unread_excerpt: replies.at(-1)?.data.text,
  };
}

const receiptReads: { contextId: string | null; since: number | null; until: number | null; includeOpen?: boolean; days?: number[] }[] = [];
Object.defineProperty(window, "fixtureReceiptReads", { get: () => receiptReads });

function receiptPeriod(params: URLSearchParams) {
  const { since, until, day_starts: days } = DashboardReceiptsPeriodParams.parse({
    since: Number(params.get("since")), until: Number(params.get("until")), day_starts: params.getAll("day_starts").map(Number),
  });
  receiptReads.push({ contextId: null, since, until, days: days ?? [] });
  const inside = (at: number) => at >= since && at < until;
  const facts = emptyReceipts ? [] : activity.items.filter(item => inside(item.recorded_at));
  const replies = contexts.flatMap(context => agentReplies(context.context_id)).filter(reply => inside(reply.created_at));
  const times = [...facts.map(fact => fact.recorded_at), ...replies.map(reply => reply.created_at), ...results.filter(result => inside(result.committed_at)).map(result => result.committed_at)];
  const codeRuns = facts.filter(fact => fact.kind === "code_run").length;
  return valid("receipt period", DashboardReceiptPeriod, {
    code_run_count: codeRuns, active_seconds: codeRuns * 20, input_tokens: codeRuns * 32_000, output_tokens: codeRuns * 410, cost_basis: headerReview ? "subscription" : "estimated", cost: codeRuns * (headerReview ? 0.02575 : 0.02),
    received_count: replies.length, answered_count: facts.filter(fact => fact.kind === "interaction_response").length,
    recorded_days: (days ?? []).filter((day, index) => times.some(at => at >= day && at < ((days ?? [])[index + 1] ?? until))),
  });
}

function receiptRows(id: string, contextInstructions: string) {
  const emptySummary = {
    context_id: id, cursor: "1", observed_at: now,
    created_at: null, outcome_at: null, elapsed_seconds: 0,
    waiting_on_person_seconds: 0, active_seconds: 0, code_run_count: 0,
    request_count: 0, open_request_count: 0, input_tokens: 0, output_tokens: 0,
    cost_basis: "billed", cost: 0,
  };
  const example = id === receipt?.summary.context_id ? receipt : null;
  const owned = results.filter(result => result.context_id === id && result.work_item_id != null);
  const work = example === null && id === "supplier" ? details : [];
  const byId = new Map(work.map(item => [item.work_item_id, { goal: item.goal, phase: item.phase }]));
  for (const result of owned) {
    if (result.work_item_id != null && !byId.has(result.work_item_id)) {
      byId.set(result.work_item_id, { goal: example?.goal ?? result.title, phase: "completed" });
    }
  }
  const uncountedTitle = "Confirm invoice totals";
  const countedTitle = "Reconcile delivery charges";
  if (headerReview && id === "supplier") {
    byId.set("no-counted-code-run", { goal: uncountedTitle, phase: "completed" });
    byId.set("counted-zero-cost", { goal: countedTitle, phase: "completed" });
  }
  const run = runs.find(item => item.context_id === id);
  // A job that delivered no file is still the example's one completed item.
  if (byId.size === 0 && example !== null) byId.set(`${id}-work`, { phase: "completed", goal: example.goal });
  if (byId.size === 0 && run !== undefined) byId.set(`${id}-work`, { phase: "active", goal: contextInstructions });
  const requests = pending(id);
  const items = [...byId].map(([work_item_id, { goal, phase }]) => {
    const submitted = owned.filter(result => result.work_item_id === work_item_id).map(resultWithSeen);
    const facts = activity.items.filter(item => item.context_id === id && "work_item_ids" in item && item.work_item_ids.includes(work_item_id));
    const delivered = phase === "completed";
    const sampleAt = work_item_id === "no-counted-code-run" ? now - 2 : work_item_id === "counted-zero-cost" ? now - 1 : null;
    const at = sampleAt ?? (Math.max(0, ...submitted.map(result => result.committed_at), ...facts.map(item => item.recorded_at)) || (run?.admitted_at ?? now));
    const sampleSummary = headerReview && work_item_id === "no-counted-code-run" ? { elapsed_seconds: 0, active_seconds: 0, code_run_count: 0 }
      : headerReview && work_item_id === "counted-zero-cost" ? { elapsed_seconds: 20, active_seconds: 12, code_run_count: 1 } : undefined;
    const decisions = phase === "active" ? requests : [];
    const unread = work_item_id === "supplier-plan-10" ? unreadMessages(id) : [];
    return valid("receipt row", DashboardReceiptRow, {
      context_id: id, work_item_id, goal, phase, updated_at: at,
      summary: example?.summary ?? { ...emptySummary, created_at: Math.min(at, run?.admitted_at ?? at),
        outcome_at: delivered ? at : null,
        elapsed_seconds: Math.max(0, at - (run?.admitted_at ?? at)), code_run_count: facts.filter(item => item.kind === "code_run").length, ...sampleSummary },
      outcome: decisions.length > 0 ? "needs_you" : delivered ? "delivered" : phase === "active" && run?.phase !== "failed" ? "running" : "not_finished",
      latest_inference: phase === "active" ? run : null, results: submitted, pending_requests: decisions,
      unread_message_count: unread.length, latest_unread_excerpt: unread.at(-1)?.data.text,
      unseen: submitted.some(result => result.unseen) && (viewed.get(seenKey(id, "receipt", work_item_id)) ?? 0) < 2,
      version: 2,
    });
  });
  const totals = example?.summary ?? { ...emptySummary,
    elapsed_seconds: items.reduce((sum, item) => sum + (item.summary.elapsed_seconds ?? 0), 0),
    code_run_count: items.reduce((sum, item) => sum + item.summary.code_run_count, 0),
    input_tokens: items.reduce((sum, item) => sum + item.summary.code_run_count * 32_000, 0),
    output_tokens: items.reduce((sum, item) => sum + item.summary.code_run_count * 410, 0),
  };
  return { items, totals, unattributed: emptySummary };
}

/** Personal answers requests itself: its CodeRuns belong to no Work item. */
function personalReceiptRows(id: string) {
  const codeRuns = emptyReceipts ? 0 : activity.items.filter(item => item.context_id === id && item.kind === "code_run").length;
  const { totals } = receiptRows(id, "");
  const unattributed = { ...totals, active_seconds: codeRuns * 20, code_run_count: codeRuns, cost_basis: codeRuns === 0 ? "unknown" : "estimated", cost: codeRuns === 0 ? null : codeRuns * 0.02 };
  return { items: [], totals: unattributed, unattributed };
}

let defaultModel = "primary";
const alwaysAllowKey = (entry: z.output<typeof AlwaysAllowEntry>) => JSON.stringify([
  entry.kind,
  entry.target,
  entry.extent,
  entry.command == null ? null : [entry.command.argv, entry.command.cwd, entry.command.elevated, entry.command.input_digest ?? null],
]);
let permissionSettings = {
  sandbox: "workspace-write",
  approval: "on-request",
  network: true,
  always_allow: [valid("AlwaysAllowEntry", AlwaysAllowEntry, { kind: "network", target: "api.fixture.invalid:443", extent: "exact", command: null })],
};
const settingsValues = new Map<string | null, {temperature: number; code_context_keep_steps: number; subagents_enabled: boolean}>();
function settings(id: string | null) { const document = valid("DashboardScopedSettingsDocumentView", DashboardScopedSettingsDocumentView, { scope: id === null ? "instance" : "context", context_id: id, inference_id: null, revision: 1, lineage: [], read_only: contexts.find(item => item.context_id === id)?.lifecycle === "closed", fields: [{ key: "execution.subagents_enabled", section: "execution", control_kind: "boolean", editable: true, secret: false, supported_scopes: ["instance", "context"], local_value: settingsValues.get(id)?.subagents_enabled ?? true, effective_value: settingsValues.get(id)?.subagents_enabled ?? true, inherited_from: id === null ? "instance" : "context", metadata: null }, { key: "execution.temperature", section: "execution", control_kind: "number", editable: true, secret: false, supported_scopes: ["instance", "context"], local_value: settingsValues.get(id)?.temperature ?? 0.2, effective_value: settingsValues.get(id)?.temperature ?? 0.2, inherited_from: id === null ? "instance" : "context", metadata: null }, { key: "execution.code_context_keep_steps", section: "execution", control_kind: "number", editable: true, secret: false, supported_scopes: ["instance", "context"], local_value: settingsValues.get(id)?.code_context_keep_steps ?? 10, effective_value: settingsValues.get(id)?.code_context_keep_steps ?? 10, inherited_from: "instance", metadata: null }], surfaces: [{ id: "execution", groups: [{ id: "inference", kind: "scoped-fields", field_keys: ["execution.temperature"] }, { id: "context", kind: "scoped-fields", field_keys: ["execution.code_context_keep_steps"] }, { id: "subagents", kind: "scoped-fields", field_keys: ["execution.subagents_enabled"] }] }] });
  if (id === null) {
    const models = [{ model_id: "primary", model_name: "gpt-5.5", protocol: "openai", api_base: "https://api.openai.com/v1", api_key_ref: "FIXTURE_MODEL_KEY", context_window: 128000, args: {} }, { model_id: "compact", model_name: "gpt-5.5-mini", protocol: "openai", api_base: "https://api.openai.com/v1", api_key_ref: "FIXTURE_MODEL_KEY", context_window: 128000, args: {} }, { model_id: "claude", model_name: "claude-sonnet-4-5", protocol: "claude-code", api_base: "", context_window: 200000, args: {} }];
    return valid("DashboardScopedSettingsDocumentView", DashboardScopedSettingsDocumentView, { ...document, fields: [...document.fields,
      ...Object.entries(permissionSettings).map(([key, value]) => ({ key: `execution.${key}`, section: "permissions", control_kind: key === "network" ? "boolean" : "text", editable: true, secret: false, supported_scopes: ["instance"], local_value: value, effective_value: value, inherited_from: "instance", metadata: null })),
      { key: "models.default_model_id", section: "models", control_kind: "text", editable: true, secret: false, supported_scopes: ["instance", "context"], local_value: defaultModel, effective_value: defaultModel, inherited_from: "instance", metadata: { available_model_ids: ["primary", "compact", "claude"] } },
      { key: "models.models", section: "models", control_kind: "models", editable: true, secret: false, supported_scopes: ["instance"], local_value: models, effective_value: models, inherited_from: "instance", metadata: { protocol_details: [{ name: "openai", auth_mode: "api_key", default_api_base_url: "https://api.openai.com/v1", auth_label: "API key", auth_copy: "Connect a model with its provider API key.", requires_api_key: true, accepts_auth_file: false, account_usage_access_mode: "api_key", auth_file_path: null, login_status: "not_applicable" }, { name: "claude-code", auth_mode: "local_subscription", default_api_base_url: null, auth_label: "Claude Code subscription", auth_copy: "Use the Claude Code account signed in on this machine.", requires_api_key: false, accepts_auth_file: true, account_usage_access_mode: "local_subscription", auth_file_path: null, login_status: "logged_in" }] } }
    ], surfaces: [...document.surfaces, { id: "permissions", groups: [{ id: "policy", kind: "scoped-fields", field_keys: ["execution.sandbox", "execution.approval", "execution.network", "execution.always_allow"] }] }, { id: "models", groups: [{ id: "default-model", kind: "default-model", field_keys: ["models.default_model_id"] }, { id: "model-registry", kind: "model-registry", field_keys: ["models.models"] }] }] });
  }
  return document;
}
// Synthetic policies exercise the generated Dashboard document and its real editor.
// Rules are canonical Host facts: the owner Context stamps identity, ownership and operator-edit provenance.
function operatorDirectoryRule(id: string, ownerContextId: string, path: string, level: "read" | "read_write") {
  return valid("ObjectPermissionRule", ObjectPermissionRule, { id, object: { kind: "filesystem", instance_id: fixtureInstanceId, namespace: "host", owner_context_id: null, path, extent: "directory" }, level, lifetime: "continuing", owner_context_id: ownerContextId, goal_epoch: null, provenance: "operator_edit", approval_message_id: null });
}
const inheritedPermissions = valid("PermissionConfiguration", PermissionConfiguration, { rules: [operatorDirectoryRule("personal-shared", "personal", "/fixture/shared", "read")] });
let permissionEditCount = 0;
/** Mirror the Host's materialization: keep unchanged local facts, stamp new operator decisions, refuse foreign or repeated ids. */
function materializeOperatorEdit(contextId: string, existing: z.output<typeof ObjectPermissionRule>[], draft: z.output<typeof ContextPermissionsPatchRequest>["permissions"]) {
  const edit = ++permissionEditCount, selected = new Set<string>();
  const rules = draft.rules.map((item, ordinal) => {
    const recorded = item.id == null ? undefined : existing.find(rule => rule.id === item.id);
    if (item.id != null && (recorded === undefined || recorded.owner_context_id !== contextId || selected.has(item.id))) return null;
    if (item.id != null) selected.add(item.id);
    if (recorded !== undefined && JSON.stringify(recorded.object) === JSON.stringify(item.object) && recorded.level === item.level && recorded.lifetime === item.lifetime) return recorded;
    return valid("ObjectPermissionRule", ObjectPermissionRule, { id: item.id ?? `${contextId}-edit-${edit}-${ordinal}`, object: item.object, level: item.level, lifetime: item.lifetime, owner_context_id: contextId, goal_epoch: item.lifetime === "task" ? fixtureGoalEpoch : null, provenance: "operator_edit", approval_message_id: null });
  });
  return rules.some(rule => rule === null) ? null : valid("PermissionConfiguration", PermissionConfiguration, { rules });
}
const permissionReadsAndWrites: { method: string; contextId: string; revision: number }[] = [];
Object.defineProperty(window, "fixturePermissionRequests", { get: () => permissionReadsAndWrites });
let quotaRefreshFailureArmed = false;
if (fixtureMode === "quota-retained-failure") {
  window.addEventListener("fixture:arm-quota-refresh-failure", () => { quotaRefreshFailureArmed = true; });
}
let conflictDelivered = false;
let reloadFailureDelivered = false;
const permissionDocuments = new Map(contexts.map(context => [context.context_id, valid("DashboardContextPermissionsView", DashboardContextPermissionsView, {
  context_id: context.context_id, inference_id: null, revision: context.revision,
  lineage: context.parent_context_id === null ? [{ context_id: context.context_id, revision: context.revision }] : [{ context_id: "personal", revision: 1 }, { context_id: context.context_id, revision: context.revision }],
  read_only: context.lifecycle === "closed",
  local_permissions: valid("PermissionConfiguration", PermissionConfiguration, { rules: [operatorDirectoryRule(`${context.context_id}-workspace`, context.context_id, "/fixture/workspace", "read_write")] }),
  effective_scopes: context.parent_context_id === null ? [] : [{ origin: { context_id: "personal", revision: 1 }, permissions: inheritedPermissions }],
})]));
/** Derive the add-rule catalog as the Host does, from the documents this fixture already serves: every object, rule objects in scope, pending request objects, and each open workspace with its channel. */
function permissionObjectCatalog(id: string) {
  const document = permissionDocuments.get(id);
  const objects: unknown[] = [{ kind: "all", instance_id: fixtureInstanceId },
    ...(document?.local_permissions.rules ?? []).map(rule => rule.object),
    ...(document?.effective_scopes ?? []).flatMap(scope => scope.permissions.rules.map(rule => rule.object)),
    ...pending(id).flatMap(request => request.permissions.flatMap(permission => permission.requirements.map(requirement => requirement.object))),
    ...contexts.filter(item => item.lifecycle === "open").flatMap(item => [{ kind: "context", instance_id: fixtureInstanceId, context_id: item.context_id }, { kind: "channel", instance_id: fixtureInstanceId, context_id: item.context_id, channel_id: "operator" }])];
  const unique = [...new Map(objects.map(object => [JSON.stringify(object), object])).values()];
  return valid("DashboardPermissionObjectCatalogView", DashboardPermissionObjectCatalogView, { context_id: id, revision: document?.revision ?? 0, objects: unique });
}
const bodyOf = (init?: RequestInit): unknown => typeof init?.body === "string" ? JSON.parse(init.body) : {};
const longTriggerAction = ["async def review_quotes(event):", "    # Review every supplier quote before the morning export.", "    # Keep each price, package size, and delivery date exactly as the source recorded it.", "    await compare_supplier_quotes(keep_recorded_values=True)"].join("\n");
const failedProgramError = "The comparison stopped before a price was written.";
function presentationEvents() {
  const owner = { owner_context_id: "supplier", origin: "agent" as const, registered_at: now - 5000 };
  return valid("DashboardContextEventListResponse", DashboardContextEventListResponse, [
    { ...owner, event_id: "morning-export", name: "Morning export", status: "active", source_runtime: "starting", fire_count: 0, last_fired_at: null, next_fire_at: now + 86400, action: null, source: { kind: "timer", schedule: "every", seconds: 86400, max_fires: 4 } },
    { ...owner, event_id: "operator-replies", name: null, status: "active", source_runtime: "ready", fire_count: 2, last_fired_at: now - 600, next_fire_at: null, action: null, source: { kind: "message", channel: "operator", sender: null, reply_to: "supplier-approval-card" } },
    { ...owner, event_id: "overnight-cron", name: null, status: "active", source_runtime: "unavailable", fire_count: 2, last_fired_at: now - 3600, next_fire_at: now + 3600, action: null, source: { kind: "timer", schedule: "cron", cron_expr: "0 8 * * *", timezone_name: "Asia/Shanghai", max_fires: 30 } },
    { ...owner, event_id: "stopped-digest", name: "已停止的摘要", status: "cancelled", source_runtime: "unavailable", fire_count: 1, last_fired_at: now - 7200, next_fire_at: null, action: null, source: { kind: "timer", schedule: "every", seconds: 3600, max_fires: 10 } },
    { ...owner, event_id: "weekly-limit", name: new URLSearchParams(location.search).has("long-trigger-name") ? "Long trigger name " + "x".repeat(62) : "Weekly limit", status: "exhausted", source_runtime: "failed", fire_count: 3, last_fired_at: now - 50, next_fire_at: null, action: null, source: { kind: "timer", schedule: "every", seconds: 604800, max_fires: 3 } },
    { ...owner, event_id: "failed-instruction", name: "长指令失败", status: "active", source_runtime: "ready", fire_count: 1, last_fired_at: now - 50, next_fire_at: now + 120, action: { name: "review_quotes", code: longTriggerAction }, notify: "on_failure" as const, source: { kind: "timer", schedule: "every", seconds: 3600, max_fires: 8 } },
    { ...owner, event_id: "inbox-check", name: "每 15 分钟检查 Inbox", status: "paused", source_runtime: "ready", fire_count: 41, last_fired_at: now - 900, next_fire_at: null, pause_reason: "consecutive_failures", pause_error: inboxDenied, action: { name: "check_inbox", code: "async def check_inbox(event):\n    await sort_inbox('/srv/notes/MindAtlas/00_Inbox')" }, notify: "always" as const, source: { kind: "timer", schedule: "every", seconds: 900, max_fires: 96 } },
  ]);
}
const inboxDenied = "PermissionError: [Errno 13] Permission denied: '/srv/notes/MindAtlas/00_Inbox/2026-11-27-evening-notes-and-everything-else-captured-today.md'";
function functionRun(activityId: string, ordinal: number, at: number, error: string | null) {
  return { activity_id: activityId, event_id: "inbox-check", kind: "fired" as const, occurred_at: at, occurrence: { kind: "timer" as const, schedule_id: "schedule-inbox-check", fire_ordinal: ordinal, fired_at: at }, execution: { kind: "code" as const, phase: "settled" as const, error }, outcome: error === null ? "succeeded" as const : "failed" as const };
}
function deliveredActivity(eventId: string, activityId: string, ordinal: number, at: number) {
  return { activity_id: activityId, event_id: eventId, kind: "fired" as const, occurred_at: at, occurrence: { kind: "timer" as const, schedule_id: `schedule-${eventId}`, fire_ordinal: ordinal, fired_at: at }, execution: { kind: "wake" as const, owner_context_id: "supplier" }, outcome: null };
}
let triggerEvents = fixtureMode === "trigger-presentation" ? presentationEvents() : [];
const triggerActivity = new Map<string, z.output<typeof DashboardEventActivityListResponse>>(fixtureMode === "trigger-presentation" ? [
  ["overnight-cron", valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, [deliveredActivity("overnight-cron", "cron-1", 1, now - 7200), deliveredActivity("overnight-cron", "cron-2", 2, now - 3600)])],
  ["stopped-digest", valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, [deliveredActivity("stopped-digest", "digest-1", 1, now - 7200)])],
  ["weekly-limit", valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, [deliveredActivity("weekly-limit", "week-1", 1, now - 172800), deliveredActivity("weekly-limit", "week-2", 2, now - 86400), deliveredActivity("weekly-limit", "week-3", 3, now - 50)])],
  ["inbox-check", valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, [functionRun("inbox-38", 38, now - 3600, null), functionRun("inbox-39", 39, now - 2700, inboxDenied), functionRun("inbox-40", 40, now - 1800, inboxDenied), functionRun("inbox-41", 41, now - 900, inboxDenied)])],
  ["failed-instruction", valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, [{ activity_id: "failed-1", event_id: "failed-instruction", kind: "fired" as const, occurred_at: now - 50, occurrence: { kind: "timer" as const, schedule_id: "schedule-failed-instruction", fire_ordinal: 1, fired_at: now - 50 }, execution: { kind: "code" as const, phase: "settled" as const, error: failedProgramError }, outcome: "failed" as const }])],
] : []);
const progressHold = fixtureMode === "loading" || fixtureMode === "receipts-loading" ? new Promise<void>(resolve => {
  Object.defineProperty(window, "releaseFixtureProgress", { value: resolve });
}) : null;

export const fixtureApi: ApiClient = {
 rootUrl: () => "https://fixture.invalid", url: path => new URL(path, "https://fixture.invalid").href,
 async fetch(input, init) {
  const url = new URL(typeof input === "string" ? input : input instanceof Request ? input.url : input.href, "https://fixture.invalid");
  const path = url.pathname, id = path.match(/\/(?:contexts|workspaces)\/([^/:]+)/)?.[1] ?? "personal", context = contexts.find(item => item.context_id === id), body = bodyOf(init);
  if (progressHold !== null && (fixtureMode === "loading" && path.endsWith("/progress") || fixtureMode === "receipts-loading" && path === "/ui-api/v1/receipts/period")) await progressHold;
  if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
  if (init?.headers && new Headers(init.headers).get("Accept") === "text/event-stream") return new Response(null, { status: 204 });
  if (ownerUnavailable && id === "supplier" && path.startsWith("/ui-api/v1/contexts/")) {
    throw await apiErrorFromResponse(Response.json({ detail: { code: "unavailable", detail: { context_id: id, ...typedOwner }, message: "Context owner is temporarily unavailable.", request_id: "fixture-owner-unavailable" } }, { status: 503, headers: { "X-Request-ID": "fixture-owner-unavailable" } }), { method: init?.method ?? "GET", url: url.href });
  }
  let data: unknown;
  if (path.endsWith("/product/update-summary")) data = { current_backend_version: "0.1.0", current_product_version: "0.1.0", latest_product_version: "0.1.0", status: "up-to-date", detail: "Offline fixture", guided_upgrade: { primary_command: null, primary_url: null, steps: [], summary: "Offline fixture", title: "Offline fixture" } };
  else if (path.includes("/auth/") || path.includes("/authentication/")) data = { authenticated: true };
  else if (path.endsWith("/backend/section")) {
    if (quotaRefreshFailureArmed) {
      throw await apiErrorFromResponse(new Response(JSON.stringify({ error: { code: "fixture_usage_unavailable", message: "Account usage temporarily unavailable.", request_id: "fixture-quota-refresh" } }), { status: 503 }), { method: "GET", url: url.href });
    }
    data = { ...DEMO_BACKEND_SECTIONS.unavailable, account_usage: {
      model_name: "gpt-5.5", provider: "openai", supported: true,
      access_mode: "api_key", access_ready: true, title: "Account limits", plan: "Pro", lines: [], error: null,
      windows: [
        { label: "Session", used_percent: fixtureMode === "quota-unknown" ? null : 38, reset_at: now + 5 * 3600, detail: null },
        { label: "Weekly", used_percent: 75, reset_at: now + 3 * 86400, detail: null },
      ],
    } };
  }
  else if (path === "/ui-api/v1/diagnostics/system") data = systemDiagnostics;
  else if (path === "/ui-api/v1/diagnostics/attention" || path === "/ui-api/v1/diagnostics/traces") data = [];
  else if (path === "/ui-api/v1/diagnostics/usage") data = { summary: {} };
  else if (path.endsWith("/health") || path.endsWith("/health/check")) data ={ status: "ok", items: [{ id: "runtime.core", title: "Runtime check: core", status: "ok", message: "Fixture runtime available", guide: "", code: null }], measured_at: now, profile: "runtime" };
  else if (path.endsWith("/setup/status")) data = { phase: "complete" };
  else if (path.endsWith("/personal-context")) data = { context_id: "personal", title: contexts.find(item => item.context_id === "personal")?.title ?? "Perdura", responsible: contexts.find(item => item.context_id === "personal")?.responsible ?? null };
  else if (path === "/ui-api/v1/receipts/period") data = receiptPeriod(url.searchParams);
  else if (/\/receipts(?:\/[^/]+)?$/.test(path) && context !== undefined) {
    if (fixtureMode === "receipts-unavailable" && id === "supplier") {
      throw await apiErrorFromResponse(Response.json({ detail: { code: "unavailable", message: "Workspace receipts are temporarily unavailable.", request_id: "fixture-receipts-unavailable" } }, { status: 503 }));
    }
    const { items, totals, unattributed } = context.layer === "personal" ? personalReceiptRows(id) : receiptRows(id, context.instructions);
    if (path.endsWith("/receipts")) {
      const since = url.searchParams.has("since") ? Number(url.searchParams.get("since")) : null;
      const until = url.searchParams.has("until") ? Number(url.searchParams.get("until")) : null;
      const includeOpen = url.searchParams.get("include_open") === "true";
      receiptReads.push({ contextId: id, since, until, includeOpen });
      data = valid("workspace receipts", DashboardWorkspaceReceipts, {
        context_id: id, title: context.title ?? context.instructions, totals, unattributed, pending_requests: pending(id),
        unassigned_results: results.filter(result => result.context_id === id && result.work_item_id == null).map(resultWithSeen),
        items: items.filter(item => {
          const times = [item.updated_at ?? 0, ...item.results.map(result => result.committed_at)];
          return times.some(at => (since === null || at >= since) && (until === null || at < until))
            || includeOpen && (item.outcome === "running" || item.outcome === "needs_you" || item.outcome === "waiting");
        }),
      });
    } else {
      const item = items.find(item => path.endsWith("/" + item.work_item_id));
      if (item === undefined) return new Response(null, { status: 404 });
      data = valid("item receipt", DashboardItemReceipt, {
        workspace_title: context.title ?? context.instructions, item,
        activity: id === receipt?.summary.context_id ? receipt.activity.items : activity.items.filter(fact =>
          fact.context_id === id && ("work_item_ids" in fact && fact.work_item_ids.includes(item.work_item_id)
            || fact.kind === "result_submission" && fact.work_item_id === item.work_item_id)),
        code_run_counts: {}, stopped_run: null, cancellation_note: null, compatibility: true,
      });
    }
  }
  else if (path.endsWith("/attention")) data = { observed_at: now, sources: directory(), failed_inferences: contexts.flatMap(item => { const failed = failedRun(item.context_id); return failed === undefined ? [] : [failed]; }), pending_requests: pending(), alerts: [], submissions: results.map(resultWithSeen) };
  else if (path.endsWith("/workspaces")) {
    const items = directory().filter(item => item.layer === "workspace");
    if (url.searchParams.get("include_home") === "true") {
      const home = items.flatMap((item, index) => {
        if (item.lifecycle !== "open") return [];
        const { items: workItems, totals } = receiptRows(item.context_id, item.instructions ?? "");
        const working = manyWorkspaces ? ["website", "home-0", "home-1"].includes(item.context_id) : item.latest_inference?.phase === "running" || item.latest_inference?.phase === "waiting";
        const goal = workItems.find(work => ["running", "waiting"].includes(work.outcome))?.goal ?? item.instructions ?? "";
        const trigger = manyWorkspaces && index >= 4 && index < 10;
        return [{
          context_id: item.context_id, updated_at: now - index * 60, working,
          totals: { active_seconds: totals.active_seconds, cost: totals.cost, cost_basis: totals.cost_basis, code_run_count: totals.code_run_count, input_tokens: totals.input_tokens, output_tokens: totals.output_tokens, received_count: 0, answered_count: 0 },
          work: working ? { context_id: item.context_id, work_item_id: item.context_id + "-work", goal,
            activity: manyWorkspaces ? [((result) => ({
              kind: "result_submission" as const, category: "results" as const, context_id: item.context_id, message_id: item.context_id + "-draft", source_seq: 2, recorded_at: result.committed_at,
              result, title: result.title, version: result.version, work_item_id: result.work_item_id,
              source_context_id: result.source_context_id, source_inference_id: result.source_inference_id,
              associations: { plans: { availability: "unavailable" as const, references: [] }, results: { availability: "unavailable" as const, references: [] } },
              detail: { kind: "result" as const, context_id: item.context_id, result_id: result.result_id },
            }))({ ...results[0]!, unseen: false, context_id: item.context_id, result_id: item.context_id + "-draft", title: goal, version: 1, source_context_id: item.context_id, source_inference_id: null, work_item_id: item.context_id + "-work", resources: [{ resource_id: item.context_id + "-draft", name: "draft.md", media_type: "text/markdown" }], primary_resource_id: item.context_id + "-draft", committed_at: now - index * 30 })] : [],
          } : null,
          triggers: trigger ? [{
            event_id: item.context_id + "-timer", source_message_id: item.context_id + "-registered",
            next_fire_at: now + (10 - index) * 3600,
            source: index === 5 ? { kind: "timer", schedule: "cron", cron_expr: "0 9 * * *", timezone_name: "Asia/Singapore", max_fires: 5 }
              : index === 6 ? { kind: "timer", schedule: "cron", cron_expr: "0 17 * * 5", max_fires: 5 }
              : { kind: "timer", schedule: "every", seconds: 3600, max_fires: 5 },
          }] : [],
        }];
      });
      data = valid("Home workspace directory", DashboardWorkspaceDirectoryView, { observed_at: now, items, home });
    } else data = { observed_at: now, items };
  }
  else if (path.endsWith("/contexts")) data = { observed_at: now, items: directory() };
  else if (/:(archive|restore|delete)$/.test(path) && context) {
    const action = path.split(":").at(-1); context.lifecycle = action === "archive" ? "closed" : "open";context.revision++;context.reopens_on_message = false;
    if (action === "delete") { contexts.splice(contexts.indexOf(context), 1);data = { workspace_id: id, deleted_context_ids: [id], phase: "deleted" }; }
    else data = { workspace_id: id, lifecycle: context.lifecycle, revision: context.revision, cursor: String(context.revision) };
  }
  // Try again: a revision-protected retry admits one new execution after a failed one, without a message.
  else if (path.endsWith(":retry") && init?.method === "POST") {
    const request = z.object({ expected_revision: z.number().int() }).parse(body), revision = controlRevisions.get(id) ?? 1, failed = runs.find(run => run.context_id === id);
    if (failed?.phase !== "failed" || request.expected_revision !== revision) throw await apiErrorFromResponse(Response.json({ detail: { code: "conflict", message: "The workspace changed. Reload it and try again.", request_id: "fixture-retry-conflict" } }, { status: 409 }), { method: "POST", url: url.href });
    runs.unshift({ context_id: failed.context_id, inference_id: failed.inference_id + "-retry", name: failed.name, phase: "running", admitted_at: now, started_at: now, settled_at: null, failure: null });
    control.set(id, "working");controlRevisions.set(id, revision + 1);
    data = { context_id: id, control_revision: revision + 1, status: "working" };
  }
  else if (/:(pause|resume|cancel)$/.test(path)) { control.set(id, path.endsWith(":pause") ? "paused" : "working");data = { context_id: id, control_revision: 2, status: control.get(id) }; }
  else if (/\/inferences\/[^/]+\/requests/.test(path)) {
    const [, inferenceId = "", requestId] = path.match(/inferences\/([^/]+)\/requests(?:\/([^/]+))?$/) ?? [];
    const requests = [{ request_id: "request-2", purpose: "reply", turn: 1 }, { request_id: "request-1", purpose: "reply", turn: 0 }, { request_id: "request-name", purpose: "naming", turn: 0 }]
      .map((request) => ({ ...request, model_id: "gpt-5.5", requested_at: now }));
    const request = requests.find((item) => item.request_id === requestId);
    if (requestId === undefined) data = valid("Inference requests", DashboardInferenceRequestPage, { context_id: id, inference_id: inferenceId, items: requests, next_before: null });
    else if (request === undefined) return new Response(null, { status: 404 });
    else data = valid("Inference request", DashboardInferenceRequestView, { ...request, context_id: id, inference_id: inferenceId, tools: [], messages: [
      { role: "system", content: "You are Perdura, the Agent responsible for this Context.", tool_calls: [], tool_call_id: null },
      { role: "user", content: "[Standing context]\n- The supplier quotes are in the workspace.\n\n[Input]\n比较这三家供应商的报价。", tool_calls: [], tool_call_id: null },
    ] });
  }
  else if (path.includes("/code-runs/")) {
    const codeRunId = path.match(/code-runs\/([^/]+)/)?.[1] ?? "", codeRun = contextCodeRuns(id).find(item => item.code_run_id === codeRunId);
    if (codeRun === undefined) return new Response(null, { status: 404 });
    if (path.endsWith("/prompt")) data = valid("CodeRun prompt", DashboardCodeRunPromptView, { context_id: id, code_run_id: codeRunId, messages: null });
    else if (path.endsWith("/files")) data = valid("CodeRun files", DashboardCodeRunFilesView, { context_id: id, code_run_id: codeRunId, changes: [], touched_file_count: 0, touched_files: [], touched_files_truncated: false });
    else {
      const failed = codeRun.status === "failed";
      data = valid("CodeRun detail", DashboardCodeRunDetailView, {
        code_run: codeRun, cursor: "1", observed_at: now,
        code: failed ? "# Summarise this month's figures into the report\nreport = summarise(load_month('2026-10'))" : fixtureMode === "owner-review" ? reviewCode : "# Compare the recorded supplier quotes\nprint('Comparison complete')",
        stdout: { text: failed ? "模型请求失败，报告未生成。" : "处理已完成" },
        error: failed ? { summary: "The report service did not answer.", executed_line_count: 1 } : null,
      });
    }
  }
  else if (path.endsWith("/code-runs")) {
    const inferenceId = url.searchParams.get("inference_id"), after = Number(url.searchParams.get("after") ?? -1), limit = Number(url.searchParams.get("limit") ?? 100);
    const codeRuns = contextCodeRuns(id).filter(codeRun => inferenceId === null || codeRun.inference_id === inferenceId);
    const remaining = codeRuns.filter(codeRun => codeRun.number > after), items = remaining.slice(0, limit);
    data = valid("CodeRuns", DashboardCodeRunPage, { context_id: id, inference_id: inferenceId, items, total: codeRuns.length, next_after: remaining.length > items.length ? items.at(-1)?.number ?? null : null });
  }
  else if (path.endsWith("/namespace")) data = valid("namespace", DashboardNamespaceView, { context_id: id, cursor: "1", observed_at: now, left_by: id === "supplier" ? reviewCodeRun : null, ...(id === "supplier" ? { total_bytes: 74, variables: [{ name: "quotes", type_label: "list", excerpt: "[...3 items]", estimated_bytes: 74, written_by: reviewCodeRun, written_by_title: "核对报价" }] } : {}) });
  else if (path.endsWith("/files/links")) data = (body as { destinations: string[] }).destinations.map(destination => destination.startsWith(FIXTURE_WORKSPACE_ROOT + "/") ? { destination, root: "workspace", path: destination.slice(FIXTURE_WORKSPACE_ROOT.length + 1) } : destination.startsWith("/") ? { destination, root: null, path: destination } : { destination, root: "workspace", path: destination });
  else if (path.endsWith("/files/roots")) data = { context_id: id, inference_id: null, cursor: "1", observed_at: now, roots: [{ root: "workspace", access: "read_write" }] };
  else if (path.endsWith("/memory")) data = { context_id: id, memory_root: null, available: false, section: null };
  else if (path.endsWith("/files/tree")) data = { context_id: id, inference_id: null, cursor: "1", observed_at: now, nodes: url.searchParams.get("path") ? [{ kind: "file", name: "comparison.md", path: "reports/comparison.md", size: 1850, modified_at: "2026-10-28T07:36:00Z" }] : [{ kind: "dir", name: "reports", path: "reports", size: null, modified_at: "2026-10-28T07:36:00Z" }, { kind: "file", name: "supplier-quotes.csv", path: "supplier-quotes.csv", size: 4200, modified_at: "2026-10-28T06:50:00Z" }] };
  else if (path.endsWith("/files/content")) return new Response("# Supplier comparison\n\nThe recorded quotes are ready for review.", { headers: { "content-type": "text/plain" } });
  else if (path.endsWith("/runtime/model-price")) { const model = url.searchParams.get("model_name") ?? ""; data = { provider: url.searchParams.get("provider") ?? "", model_name: model, price: model.startsWith("claude-sonnet") ? { input_per_1m: 3, output_per_1m: 15 } : model === "gpt-5.5" ? { input_per_1m: 1.25, output_per_1m: 10 } : null }; }
  else if (path.endsWith("/runtime/provider-models") && url.searchParams.get("provider") === "claude-code") data = { provider: "claude-code", source: "dynamic", models: [{ model_name: "claude-sonnet-4-5", display_name: "Claude Sonnet 4.5" }], default_auth_source: "keychain", default_auth_path: "/home/fixture/.claude/.credentials.json" };
  else if (path.endsWith("/runtime/provider-models")) data = { provider: "openai", source: "dynamic", models: [{ model_name: "gpt-5.5", display_name: "GPT-5.5" }, { model_name: "gpt-5.5-mini", display_name: "GPT-5.5 mini" }] };
  else if (path.endsWith("/progress")) data = progress(id);
  // A closed workspace runs nothing, whether Perdura reclaimed it or the person archived it.
  else if (path.endsWith("/summary") && id === receipt?.summary.context_id) data = valid("receipt summary", DashboardContextSummaryView, receipt.summary);
  else if (path.endsWith("/state")) data = { context_id: id, control_revision: controlRevisions.get(id) ?? 1, status: id === receipt?.summary.context_id || context?.lifecycle === "closed" || (headerReview && id === "supplier") ? "idle" : control.get(id) ?? (runs.some(run => run.context_id === id && run.phase === "failed") ? "failed" : "working") };
  else if (path.endsWith("/channels")) data = [{ channel_id: "operator", created_at: now - 1000, is_default: true, unread_count: unreadMessages(id).length, first_unread_message_id: unreadMessages(id)[0]?.message_id }];
  else if (path.endsWith("/seen") && init?.method === "POST" && !path.includes("/channels/")) { const request = z.object({ kind: z.enum(["result", "application", "receipt"]), subject: z.string().min(1), version: z.number() }).parse(body); viewed.set(seenKey(id, request.kind, request.subject), request.version); data = { kind: request.kind, subject: request.subject, seen_version: request.version }; }
  else if (path.endsWith("/seen") && init?.method === "POST") { const request = z.object({ through_message_id: z.string().min(1) }).parse(body);seenThrough.set(id, request.through_message_id);data = { channel_id: path.split("/").at(-2), last_seen_info_message_id: request.through_message_id }; }
  else if (path.endsWith("/messages") && init?.method === "POST" && context?.lifecycle === "closed" && !context.reopens_on_message) throw await apiErrorFromResponse(Response.json({ detail: { code: "conflict", message: "This workspace is archived. Restore it to send a message.", request_id: "fixture-archived-message" } }, { status: 409 }), { method: "POST", url: url.href });
  else if (path.endsWith("/messages") && init?.method === "POST") {
    // A message to a workspace Perdura reclaimed restores it first, as one more revision.
    if (context?.lifecycle === "closed") { context.lifecycle = "open";context.revision++;context.reopens_on_message = false; }
    const payload = textBody.parse(body);
    const message_id = "user-" + messages[id].length;
    messages[id].push(row(message_id, payload.message, true));
    if (fixtureMode === "first-run" && id === "personal" && !runs.some(run => run.context_id === id)) {
      runs.push({ context_id: id, inference_id: "first-run", name: payload.message, phase: "running", admitted_at: now, started_at: now, settled_at: null, failure: null });
    }
    data = { message_id };
  }
  else if (path.endsWith("/messages")) data = { messages: [...messages[id]].reverse(), has_more: false, next_cursor: null, stream_cursor: "1" };
  else if (path.endsWith("/channels/messages/respond") && init?.method === "POST") { const response = responseBody.parse(body);answered.add(response.reply_to_message_id);messages[id] = messages[id].map(message => { const record = z.object({ message_id: z.string(), data: z.record(z.string(), z.unknown()) }).passthrough().parse(message);return record.message_id === response.reply_to_message_id ? { ...record, data: { ...record.data, lifecycle: { state: "answered", delivery_id: "fixture", provider_message_id: "fixture" } } } : message; });messages[id].push({ ...row("response-" + messages[id].length, "", true), data: { kind: "interaction_response", response: response.response }, meta: { ...row("", "", true).meta, name: "interaction.response", reply_parent: { message_id: response.reply_to_message_id, preview: requests[Number(response.reply_to_message_id.split("-").at(-1))]?.title ?? "请求", sender_identity: row("", "").meta.sender_identity } } });data = { context_id: id, inference_id: "supplier-run-1", status: "ok", message_id: "response-" + (messages[id].length - 1) }; }
  else if (path.endsWith("/read")) return new Response(null, { status: 204 });
  else if (path === "/ui-api/v1/contexts/reports/inferences/reports-run/diagnosis" && fixtureMode === "internal-failure") {
    return new Response("Fixture diagnosis", { headers: { "Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="reports-run.zip"' } });
  }
  else if (/\/inferences\/[^/]+$/.test(path)) {
    const run = runs.find(run => run.context_id === id);
    const review = fixtureMode === "owner-review" && run?.inference_id === reviewCodeRun.inference_id;
    const codeRuns = contextCodeRuns(id).filter(codeRun => codeRun.inference_id === run?.inference_id);
    data = valid("Inference", DashboardInferenceDetailView, { context_id: id, inference_id: run?.inference_id ?? "supplier-run-1",
      inference: review ? { ...run, phase: "waiting", settled_at: now - 784, trigger_excerpt: "送货范围和退货条件确认了吗？" } : run,
      cursor: "1", observed_at: now, turn_count: codeRuns.length, code_run_count: codeRuns.length, failed_code_run_count: codeRuns.filter(codeRun => codeRun.status === "failed").length, active_code_run_count: codeRuns.filter(codeRun => codeRun.status === "running").length,
      naming_usage: review ? { model_id: "fixture-model", input_tokens: 65, output_tokens: 52 } : null,
      configuration: { lineage: [], permission_scopes: [], plugins: [], secrets: [], setting_origins: [], settings: ExecutionSettings.parse({}) } });
  }
  else if (path.endsWith("/inferences")) data = { context_id: id, cursor: "1", observed_at: now, items: runs.filter(run => run.context_id === id), next_cursor: null };
  else if (path.includes("/work-items/")) data = details.find(item => item.work_item_id === path.split("/").at(-1));
  else if (path.endsWith("/workspace-results")) data = valid("DashboardWorkspaceResultListView", DashboardWorkspaceResultListView, { workspace_context_id: id, observed_at: now, sources: [{ context_id: id, cursor: "1" }], items: results.filter(result => result.context_id === id).map(resultWithSeen) });

  else if (path.endsWith("/results")) data = { context_id: id, cursor: "1", observed_at: now, items: results.filter(result => result.context_id === id).map(resultWithSeen) };
  else if (path.endsWith("/resources/report-original")) return new Response("三家供应商的原始报价。", { headers: { "content-type": "text/markdown" } });
  else if (path.endsWith("/resources/draft-outline")) return new Response('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="100"><rect x="10" y="10" width="140" height="80" fill="steelblue"/></svg>', { headers: { "content-type": "image/svg+xml" } });
  else if (path.endsWith("/resources/supplier-summary")) return new Response("统一三家供应商的含税到货成本，华成方案比现有采购成本低 8.6%。", { headers: { "content-type": "text/markdown" } });
  else if (path.includes("/resources/")) return new Response(fixtureMode === "resource-navigation" ? navigationReport : path.endsWith("supplier-report") ? supplierReport : investmentTool, { headers: { "content-type": "text/html" } });
  else if (path.includes("/results/")) { const submission = [...results, ...revisionHistory].find(item => item.result_id === path.split("/").at(-1));data = { context_id: id, cursor: "1", observed_at: now, submission, versions: submission ? submission.series_id == null ? [submission] : revisionHistory : [] }; }
  else if ((path.endsWith("/activity") && !path.endsWith("/events/activity")) || path.endsWith("/activity/query")) {
    const global = path.endsWith("/activity/query");
    const query = global ? DashboardGlobalActivityQuery.parse(body) : {
      filter: url.searchParams.get("filter") ?? "work",
      limit: Number(url.searchParams.get("limit") ?? 50),
      cursor: url.searchParams.get("cursor"),
      since: url.searchParams.has("since") ? Number(url.searchParams.get("since")) : null,
      until: url.searchParams.has("until") ? Number(url.searchParams.get("until")) : null,
    };
    activityReads.push({ contextId: global ? null : id, since: query.since ?? null, until: query.until ?? null, cursor: query.cursor ?? null, limit: query.limit });
    const revisions = [...revisionHistory, ...results.filter(result => result.result_id.startsWith("recorded-report-"))].map((result, index) => ({
      kind: "result_submission" as const, category: "results" as const,
      context_id: result.context_id, source_seq: 80 + index, message_id: result.result_id,
      recorded_at: result.committed_at, title: result.title, version: result.version,
      work_item_id: result.work_item_id, source_context_id: result.source_context_id,
      source_inference_id: result.source_inference_id, result,
      associations: { plans: { availability: "available" as const, references: [] }, results: { availability: "available" as const, references: [] } },
      detail: { kind: "result" as const, context_id: result.context_id, result_id: result.result_id },
    }));
    const revisionsInFixture = revisionHistory.length === 0 ? activity.items : activity.items.filter(item => item.kind !== "result_submission" || item.detail.result_id !== "submission-comparison");
    const creation = activity.items.find(item => item.kind === "creation");
    const includesCreation = (query.filter === "all" || query.filter === "work") && !url.searchParams.has("work_item_id") && !url.searchParams.has("event_id");
    const creationUnavailable = fixtureMode === "creation-unavailable" || creation === undefined;
    const workspaceCreation = !global && id !== "supplier" && includesCreation && !creationUnavailable && creation !== undefined
      ? [{ ...creation, context_id: id, message_id: `activity-creation-${id}`, detail: { ...creation.detail, context_id: id } }]
      : [];
    const recordedActivity = creationUnavailable && !global ? revisionsInFixture.filter(item => item.kind !== "creation") : revisionsInFixture;
    const workItemId = url.searchParams.get("work_item_id");
    const workspaceId = "workspace_id" in query ? query.workspace_id : null;
    const workspace = directory().find(item => item.context_id === workspaceId);
    const descendants = workspace !== undefined && "descendant_context_ids" in workspace ? workspace.descendant_context_ids : [];
    const workspaceOwners = workspaceId == null ? null : new Set([workspaceId, ...(Array.isArray(descendants) ? descendants : [])]);
    const scopedReceiptIds = id === receipt?.summary.context_id ? new Set(receipt.activity.items.filter(item => item.kind !== "creation").map(item => item.message_id)) : null;
    const items = [...recordedActivity, ...revisions, ...workspaceCreation].filter(item =>
      (workspaceOwners === null || workspaceOwners.has(item.context_id)) &&
      (workItemId === null || scopedReceiptIds?.has(item.message_id)
        || item.associations.plans.references.some(reference => reference.work_item_id === workItemId)
        || "work_item_id" in item && item.work_item_id === workItemId
        || "work_item_ids" in item && item.work_item_ids.includes(workItemId)) &&
      (!firstRun && (global || item.context_id === id)) &&
      (query.since == null || item.recorded_at >= query.since) &&
      (query.until == null || item.recorded_at < query.until) &&
      (query.filter === "all" || query.filter === "work" || query.filter === "inferences" && item.kind === "inference_returned" || query.filter === "replies" && item.kind === "inference_returned" && item.trigger === "message" && !item.produced || query.filter === "briefing" && (item.kind === "result_submission" || item.kind === "inference_returned" || item.kind === "code_run_outcome" || item.kind === "interaction_request" || item.kind === "interaction_response" || item.kind === "work_change" && ["work.started", "work.completed", "work.cancelled"].includes(item.message_name)) || query.filter === "code_runs" && ["code_run", "code_run_outcome"].includes(item.kind) || query.filter === "results" && item.kind === "result_submission" || query.filter === "decisions" && item.kind.startsWith("interaction_") || query.filter === "plan" && item.kind === "work_change" || query.filter === "events" && item.kind.startsWith("event_"))
    ).sort((left, right) => right.recorded_at - left.recorded_at);
    const cursor = query.cursor;
    const offset = global && cursor !== null && cursor !== undefined && typeof cursor !== "string"
      ? items.findIndex(item => item.context_id === cursor.before.context_id && item.source_seq === cursor.before.source_seq) + 1 : !global && typeof cursor === "string" ? Number(cursor.replace("fixture-page-", "")) : 0;
    const limit = query.limit;
    const pageItems = items.slice(offset, offset + limit);
    const last = pageItems.at(-1);
    const sources = firstRun ? [] : [...new Set(["supplier", ...items.map(item => item.context_id)])].filter(contextId => workspaceOwners === null || workspaceOwners.has(contextId)).map(context_id => ({ context_id, high_water: Math.max(activity.source_high_water, ...items.filter(item => item.context_id === context_id).map(item => item.source_seq)) }));
    const next = global && offset + limit < items.length && last !== undefined
      ? { before: { context_id: last.context_id, recorded_at: last.recorded_at, source_seq: last.source_seq }, filter: query.filter, projection_version: 4, workspace_id: workspaceId, since: query.since, until: query.until, sources } : null;
    data = global
      ? { filter: query.filter, items: pageItems, next_cursor: next, ordering: "recorded_time_desc", projection_version: 4, sources }
      : { ...activity, context_id: id, creation_evidence: !includesCreation ? "not_applicable" : creationUnavailable ? "unavailable" : "available", source_high_water: id === "supplier" || overviewReview ? activity.source_high_water : workspaceCreation.length, filter: query.filter, items: pageItems, next_cursor: offset + limit < items.length ? `fixture-page-${offset + limit}` : null };
  }
  else if (path.endsWith("/plugins/catalog")) data = valid("DashboardPluginCatalogView", DashboardPluginCatalogView, { packages: [], bindings: { instance: [] } });
  else if (path.endsWith("/plugins") && context) data = valid("DashboardContextPluginListView", DashboardContextPluginListView, { context_id: id, inference_id: url.searchParams.get("inference_id"), revision: context.revision, lineage: [{ context_id: id, revision: context.revision }], read_only: context.lifecycle === "closed" || url.searchParams.has("inference_id"), bindings: [] });
  else if (path === "/ui-api/v1/applications") data = valid("DashboardApplicationListView", DashboardApplicationListView, { observed_at: now, items: applications.map(item => withSeen(item, item.id)), sources: directory().filter(item => applications.some(application => application.context_id === item.context_id)) });
  else if (path.endsWith("/applications") && context) data = valid("DashboardContextApplicationListView", DashboardContextApplicationListView, { context_id: id, cursor: "1", observed_at: now, items: applications.filter(application => application.context_id === id).map(item => withSeen(item, item.id)) });
  else if (path.endsWith("/permissions/objects") && context) data = permissionObjectCatalog(id);
  else if (path.endsWith("/permissions") && context) {
    const document = permissionDocuments.get(id);
    if (document === undefined) throw new Error("Missing synthetic permission document");
    const inferenceId = path.match(/\/inferences\/([^/]+)\/permissions$/)?.[1] ?? null;
    if (init?.method !== "PATCH" && fixtureMode === "permissions-conflict-reload-failure" && conflictDelivered && !reloadFailureDelivered) {
      reloadFailureDelivered = true;
      throw await apiErrorFromResponse(Response.json({ detail: { code: "unavailable", message: "Synthetic permission reload is unavailable once.", request_id: "fixture-permissions-reload" } }, { status: 503 }));
    }
    permissionReadsAndWrites.push({ method: init?.method ?? "GET", contextId: id, revision: init?.method === "PATCH" ? ContextPermissionsPatchRequest.parse(body).expected_revision : document.revision });
    if (init?.method === "PATCH") {
      const patch = ContextPermissionsPatchRequest.parse(body);
      if (inferenceId !== null || context.lifecycle === "closed") return Response.json({ detail: { code: "forbidden", message: "Recorded permissions are read-only.", request_id: "fixture-permissions-frozen" } }, { status: 403 });
      if (fixtureMode === "permissions-conflict" || ((fixtureMode === "permissions-conflict-once" || fixtureMode === "permissions-conflict-reload-failure") && !conflictDelivered) || patch.expected_revision !== document.revision) {
        conflictDelivered = true;
        document.revision++;
        document.local_permissions = valid("PermissionConfiguration", PermissionConfiguration, { rules: [operatorDirectoryRule(`${id}-server-revision-2`, id, "/fixture/server-revision-2", "read")] });
        throw await apiErrorFromResponse(Response.json({ detail: { code: "conflict", message: "Permissions changed. Reload the latest version and apply your changes again.", request_id: "fixture-permissions-conflict" } }, { status: 409 }));
      }
      const permissions = materializeOperatorEdit(id, document.local_permissions.rules, patch.permissions);
      if (permissions === null) return Response.json({ detail: { code: "validation", message: "Permission edit must name distinct locally owned rules.", request_id: "fixture-permissions-invalid" } }, { status: 400 });
      document.local_permissions = permissions;
      document.revision++;
    }
    data = valid("DashboardContextPermissionsView", DashboardContextPermissionsView, { ...document, inference_id: inferenceId, read_only: inferenceId !== null || context.lifecycle === "closed" });
  }
  else if (path.endsWith("/settings/instance/task-permissions")) {
    data = valid("DashboardTaskPermissionsView", DashboardTaskPermissionsView, { contexts: [], unavailable: [] });
  }
  else if (path.endsWith("/task-permissions/revoke") && init?.method === "POST") {
    const request = DashboardRevokeTaskPermissionRequest.parse(body);
    data = valid("DashboardTaskPermissionRevokeReceipt", DashboardTaskPermissionRevokeReceipt, { context_id: id, entry: request.entry, revoked: false });
  }
  else if (path.endsWith("/settings") || path.endsWith("/settings/instance")) {
    const owner = path.includes("/contexts/") ? id : null;
    if (init?.method === "PATCH") {
      const patch = owner === null ? ScopedSettingsPatch.parse(body) : ContextSettingsPatchRequest.parse(body).patch;
      if (owner === null) {
        const revoked = new Set(patch.revoke_always_allow.map(alwaysAllowKey));
        const remaining = revoked.size === 0 ? permissionSettings.always_allow : permissionSettings.always_allow.filter(entry => !revoked.has(alwaysAllowKey(entry)));
        if (patch.execution || revoked.size > 0) {
          permissionSettings = {
            sandbox: patch.execution?.sandbox ?? permissionSettings.sandbox,
            approval: patch.execution?.approval ?? permissionSettings.approval,
            network: patch.execution?.network ?? permissionSettings.network,
            always_allow: patch.execution?.always_allow ?? remaining,
          };
        }
      }
      if (typeof patch.models?.default_model_id === "string") defaultModel = patch.models.default_model_id;
      const previous = settingsValues.get(owner) ?? { temperature: 0.2, code_context_keep_steps: 10, subagents_enabled: true };
      settingsValues.set(owner, { temperature: patch.execution?.temperature ?? previous.temperature, code_context_keep_steps: patch.execution?.code_context_keep_steps ?? previous.code_context_keep_steps, subagents_enabled: patch.execution?.subagents_enabled ?? previous.subagents_enabled });
    }
    data = settings(owner);
  }
  else if (path.endsWith("/events/activity")) {
    if (fixtureMode !== "trigger-presentation") { console.error("Fixture route is not implemented", init?.method ?? "GET", path); return Response.json({ detail: "Fixture route is not implemented: " + path }, { status: 501 }); }
    data = valid("DashboardEventActivityListResponse", DashboardEventActivityListResponse, triggerActivity.get(url.searchParams.get("event_id") ?? "") ?? []);
  }
  else if (/\/events\/[^/]+\/cancel$/.test(path) && init?.method === "POST") {
    if (fixtureMode !== "trigger-presentation") { console.error("Fixture route is not implemented", "POST", path); return Response.json({ detail: "Fixture route is not implemented: " + path }, { status: 501 }); }
    const eventId = path.match(/\/events\/([^/]+)\/cancel$/)?.[1] ?? "";
    const index = triggerEvents.findIndex(event => event.event_id === eventId && event.owner_context_id === id);
    const current = index < 0 ? undefined : triggerEvents[index];
    if (current === undefined) return Response.json({ detail: "Unknown event" }, { status: 404 });
    const cancelled = valid("DashboardContextEvent", DashboardContextEvent, { ...current, status: "cancelled", next_fire_at: null });
    triggerEvents = triggerEvents.map((event, position) => position === index ? cancelled : event);
    data = valid("DashboardEventCancellation", DashboardEventCancellation, { status: "cancelled", context_id: id, event_id: eventId });
  }
  else if (/\/events\/[^/]+\/resume$/.test(path) && init?.method === "POST") {
    if (fixtureMode !== "trigger-presentation") { console.error("Fixture route is not implemented", "POST", path); return Response.json({ detail: "Fixture route is not implemented: " + path }, { status: 501 }); }
    const eventId = path.match(/\/events\/([^/]+)\/resume$/)?.[1] ?? "";
    const index = triggerEvents.findIndex(event => event.event_id === eventId && event.owner_context_id === id);
    const current = index < 0 ? undefined : triggerEvents[index];
    if (current === undefined) return Response.json({ detail: "Unknown event" }, { status: 404 });
    const resumed = valid("DashboardContextEvent", DashboardContextEvent, { ...current, status: "active", pause_reason: null, next_fire_at: now + 900 });
    triggerEvents = triggerEvents.map((event, position) => position === index ? resumed : event);
    data = valid("DashboardEventResumption", DashboardEventResumption, { status: "active", context_id: id, event_id: eventId });
  }
  else if (path.endsWith("/events")) data = fixtureMode === "trigger-presentation" && id === "supplier" ? valid("DashboardContextEventListResponse", DashboardContextEventListResponse, triggerEvents) : [];
  else if (context && path.endsWith("/contexts/" + id)) { if (init?.method === "PATCH") { const patch = z.object({ title: z.string().optional(), instructions: z.string().optional() }).parse(body);if (patch.title !== undefined) context.title = patch.title;if (patch.instructions !== undefined) context.instructions = patch.instructions;context.revision++; }data = context; }
  else { console.error("Fixture route is not implemented", init?.method ?? "GET", path);return Response.json({ detail: "Fixture route is not implemented: " + path }, { status: 501 }); }
  if (init?.method && init.method !== "GET" && !path.endsWith("/activity/query") && !path.endsWith("/files/links")) changed();
  return Response.json(data);
 }
};
