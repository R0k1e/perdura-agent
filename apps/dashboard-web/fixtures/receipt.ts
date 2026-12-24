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
  const codeRun = activity.items.find(item => item.kind === "code_run");
  const event = activity.items.find(item => item.kind === "event_fired");
  const work = activity.items.find(item => item.kind === "work_change");
  if (!request || !answer || !codeRun || !event || !work) throw new Error("Receipt fixture requires decision, CodeRun, event and work activity");
  const items: DashboardWorkActivityPageOutput["items"] = activity.items.filter(item => item.kind === "creation");
  const next = (recorded_at: number) => ({ source_seq: items.length + 1, message_id: `receipt-activity-${items.length + 1}`, recorded_at });
  let number = 0;
  const addCodeRuns = (count: number, at: number) => {
    for (let index = 0; index < count; index++) {
      const code_run_id = `receipt-code-run-${++number}`;
      items.push({ ...codeRun, ...next(at + index), code_run_id, number: number, terminal: null, detail: { ...codeRun.detail, code_run_id } });
    }
  };
  if (long) {
    const question = { ...request, ...next(created + 10), title: copy("Include freight?", "计入运费吗？"), current_handling: "answered" as const };
    items.push({ ...question, detail: { ...request.detail, message_id: question.message_id } });
    addCodeRuns(5, created + 20);
    items.push({ ...answer, ...next(created + 6743), request_message_id: question.message_id, request_title: question.title });
    for (let index = 0; index < 12; index++) {
      const at = created + 10_000 + index * 30_000;
      addCodeRuns(index < 11 ? 14 : 293, at);
      const eventId = `receipt-event-${index}`;
      items.push({ ...event, ...next(at + 1000), event_id: eventId, detail: { ...event.detail, event_id: eventId, activity_id: eventId } });
    }
  } else {
    addCodeRuns(2, created + 5);
  }
  for (const result of results) {
    const addDelivery = () => items.push({
      kind: "result_submission", category: "results", context_id: result.context_id, ...next(result.committed_at),
      result, title: result.title, version: result.version, work_item_id: result.work_item_id,
      source_context_id: result.source_context_id, source_inference_id: result.source_inference_id,
      associations: request.associations, detail: { kind: "result", context_id: result.context_id, result_id: result.result_id, observation: "current" },
    });
    addDelivery();
    if (long && result === results.at(-1)) addDelivery();
  }
  const summary = {
    context_id: result.context_id, cursor: "1", observed_at: now, created_at: created, outcome_at: now,
    originating_requests: long ? [{
      text: copy("Can you check the supplier quotes? I need a recommendation for this month's purchase. Please explain delivery dates, minimum orders, and freight, and keep the original tables so I can send them to purchasing. The recommendation should distinguish quoted facts from assumptions.", "能帮我把供应商的报价都核对一遍吗？这个月要下单了，麻烦给我一个采购建议。请说明交付日期、最低起订量和运费，并保留供应商的原始表格，方便我发给采购同事。也请把确认过的信息和你的假设分开写。"),
      sent_at: created - 60,
    }] : [],
    elapsed_seconds: now - created, active_seconds: long ? 3480 : 25, waiting_on_person_seconds: long ? 6733 : 0,
    code_run_count: number, request_count: long ? 1 : 0, open_request_count: 0, input_tokens: long ? 560_000 : 1200, output_tokens: long ? 48_000 : 220,
    cost_basis: "estimated", cost: long ? 1.86 : 0.02, unmeasured_call_count: 0,
  } satisfies DashboardContextSummaryViewOutput;
  return { title, goal, results, summary, activity: { ...activity, items, source_high_water: items.length } };
}
