import type { DashboardContextResultViewOutput, DashboardContextSummaryViewOutput, DashboardWorkActivityPageOutput } from "@/generated/ui/schemas";

export function receiptFixture(activity: DashboardWorkActivityPageOutput, result: DashboardContextResultViewOutput, now: number, english: boolean, long: boolean) {
  const copy = (en: string, zh: string) => english ? en : zh;
  const baseGoal = copy("Compare three suppliers and recommend one that can ship within two weeks.", "比较三家供应商，推荐一家能在两周内交货的供应商。");
  const goal = long ? [
    baseGoal,
    copy("Compare the delivered cost including tax, freight, and minimum order quantities.", "核对含税价、运费和最低起订量，计算实际到货成本。"),
    copy("Use the revised quotes and flag any price that the supplier has yet to confirm.", "使用最新报价，标记还没有得到供应商确认的价格。"),
    copy("Keep the source tables and explain any assumptions in the final recommendation.", "保留原始报价表，并在采购建议中说明所有假设。"),
    copy("Explain which delivery and stock details the purchasing team still needs to verify before ordering.", "列出采购团队在下单之前仍然需要核实的交期和库存信息，并说明这些信息会怎样影响最终的采购决定。"),
  ].join(" ") : baseGoal;
  const title = copy("Supplier comparison", "供应商报价比较");
  const created = now - (long ? 424_987 : 235);
  const results = (long ? [
    copy("Source quotes", "原始报价"),
    copy("Price comparison", "价格对比"),
    copy("Delivery schedule", "交付日期"),
    copy("Risk notes", "采购风险"),
    copy("Cost breakdown", "成本明细"),
    copy("Recommendation", "采购建议"),
  ] : [copy("Recommendation", "采购建议")]).map((title, index, titles) => ({
    ...result, title, result_id: `receipt-result-${index}`, series_id: `receipt-series-${index}`, version: 1,
    committed_at: now - titles.length + index, resources: [result.resources[0]],
  }));
  const request = activity.items.find(item => item.kind === "interaction_request");
  const answer = activity.items.find(item => item.kind === "interaction_response");
  const step = activity.items.find(item => item.kind === "step");
  const event = activity.items.find(item => item.kind === "event_fired");
  const work = activity.items.find(item => item.kind === "work_change");
  if (!request || !answer || !step || !event || !work) throw new Error("Receipt fixture requires decision, Step, event and work activity");
  const items: DashboardWorkActivityPageOutput["items"] = activity.items.filter(item => item.kind === "creation");
  const next = (recorded_at: number) => ({ source_seq: items.length + 1, message_id: `receipt-activity-${items.length + 1}`, recorded_at });
  let stepSeq = 0;
  const addSteps = (count: number, at: number) => {
    for (let index = 0; index < count; index++) {
      const step_id = `receipt-step-${++stepSeq}`;
      items.push({ ...step, ...next(at + index), step_id, step_seq: stepSeq, terminal: null, detail: { ...step.detail, step_id } });
    }
  };
  if (long) {
    const question = { ...request, ...next(created + 10), title: copy("Include freight?", "计入运费吗？"), current_handling: "answered" as const };
    items.push({ ...question, detail: { ...request.detail, message_id: question.message_id } });
    addSteps(5, created + 20);
    items.push({ ...answer, ...next(created + 6743), request_message_id: question.message_id, request_title: question.title });
    items.push({ ...work, ...next(created + 6744), message_name: "work.wait.registered", wait: { registered_at: created + 6744, subjects: [{ kind: "event", event_id: event.event_id, source_kind: event.source_kind, source: null }] } });
    for (let index = 0; index < 12; index++) {
      const at = created + 10_000 + index * 30_000;
      addSteps(index < 11 ? 14 : 293, at);
      const eventId = `receipt-event-${index}`;
      items.push({ ...event, ...next(at + 1000), event_id: eventId, detail: { ...event.detail, event_id: eventId, activity_id: eventId } });
    }
  } else {
    addSteps(2, created + 5);
  }
  for (const result of results) {
    const addDelivery = () => items.push({
      kind: "result_submission", category: "results", context_id: result.context_id, ...next(result.committed_at),
      result, title: result.title, version: result.version, work_item_id: result.work_item_id,
      source_context_id: result.source_context_id, source_run_id: result.source_run_id,
      associations: request.associations, detail: { kind: "result", context_id: result.context_id, result_id: result.result_id, observation: "current" },
    });
    addDelivery();
    if (long && result === results.at(-1)) addDelivery();
  }
  const summary = {
    context_id: result.context_id, cursor: "1", observed_at: now, created_at: created, outcome_at: now, goal_status: "returned",
    originating_requests: long ? [{
      text: copy("Can you check the supplier quotes? I need a recommendation for this month's purchase. Please explain delivery dates, minimum orders, and freight, and keep the original tables so I can send them to purchasing. The recommendation should distinguish quoted facts from assumptions.", "能帮我把供应商的报价都核对一遍吗？这个月要下单了，麻烦给我一个采购建议。请说明交付日期、最低起订量和运费，并保留供应商的原始表格，方便我发给采购同事。也请把确认过的信息和你的假设分开写。"),
      sent_at: created - 60,
    }] : [],
    elapsed_seconds: now - created, active_seconds: long ? 3480 : 25, waiting_on_person_seconds: long ? 6733 : 0,
    step_count: stepSeq, request_count: long ? 1 : 0, open_request_count: 0, input_tokens: long ? 560_000 : 1200, output_tokens: long ? 48_000 : 220,
    cost_basis: "estimated", cost: long ? 1.86 : 0.02,
  } satisfies DashboardContextSummaryViewOutput;
  return { title, goal, results, summary, activity: { ...activity, items, source_high_water: items.length } };
}

/**
 * A job that waited out each minute itself, ten times, instead of subscribing
 * a timer: nothing but waits for a time, their resumptions and the Steps they woke.
 */
export function waitsReceiptFixture(activity: DashboardWorkActivityPageOutput, now: number, english: boolean) {
  const copy = (en: string, zh: string) => english ? en : zh;
  const goal = copy("Sample the price every minute for 10 minutes and report the high, the low and the trend.", "十分钟内每分钟记录一次价格，最后报告最高价、最低价和走势。");
  const step = activity.items.find(item => item.kind === "step");
  const work = activity.items.find(item => item.kind === "work_change");
  if (!step || !work) throw new Error("Waits receipt fixture requires Step and work activity");
  const workItemId = `${work.context_id}-work`;
  const created = now - 700;
  const items: DashboardWorkActivityPageOutput["items"] = activity.items.filter(item => item.kind === "creation");
  const next = (recorded_at: number) => ({ source_seq: items.length + 1, message_id: `waits-activity-${items.length + 1}`, recorded_at });
  const wait = (message_name: string, registered_at: number, recorded_at: number) => {
    const fact = next(recorded_at);
    items.push({ ...work, ...fact, message_name, goal, work_item_ids: [workItemId], resolution_message_ids: null,
      wait: { registered_at, deadline_at: null, subjects: [{ kind: "time", at: registered_at + 55 }] }, detail: { ...work.detail, message_id: fact.message_id } });
  };
  for (let index = 0; index < 10; index++) {
    const registered = created + 5 + index * 66;
    wait("work.wait.registered", registered, registered);
    wait("work.wait.resolved", registered, registered + 55);
    const step_id = `waits-step-${index + 1}`;
    items.push({ ...step, ...next(registered + 56), step_id, step_seq: index + 1, terminal: null, detail: { ...step.detail, step_id } });
  }
  const summary = {
    context_id: work.context_id, cursor: "1", observed_at: now, created_at: created, outcome_at: now, goal_status: "returned",
    originating_requests: [], elapsed_seconds: now - created, active_seconds: 29, waiting_on_person_seconds: 0,
    step_count: 10, request_count: 0, open_request_count: 0, input_tokens: 68_700, output_tokens: 2_100,
    cost_basis: "subscription", cost: 0.32,
  } satisfies DashboardContextSummaryViewOutput;
  return { title: copy("Price samples", "价格采样"), goal, results: [], summary, activity: { ...activity, items, source_high_water: items.length } };
}
