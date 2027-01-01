import { DashboardCodeRunDetailView, DashboardCodeRunView, DashboardOperationView, type DashboardCodeRunDetailViewOutput, type DashboardCodeRunViewOutput, type DashboardOperationViewOutput } from "@/generated/ui/schemas";

/** One settled CodeRun as the Host serves it; a case names only what it is about. */
export function recordedCodeRun(overrides: Partial<DashboardCodeRunViewOutput> = {}): DashboardCodeRunViewOutput {
  return DashboardCodeRunView.parse({
    context_id: "owner", code_run_id: "code-run", number: 7, inference_id: "run", origin: "inference", wake_kind: "code", title: null, status: "succeeded",
    submitted_at: 1770000000, started_at: 1770000003, settled_at: 1770000004, inference_ms: 3100, execution_ms: 400,
    usage: { model_id: "primary", input_tokens: 18000, cached_input_tokens: 9000, output_tokens: 400 },
    ...overrides,
  });
}

export function recordedOperation(overrides: Partial<DashboardOperationViewOutput> & Pick<DashboardOperationViewOutput, "operation_id">): DashboardOperationViewOutput {
  return DashboardOperationView.parse({ name: "shell.run", outcome: "succeeded", certainty: "terminal_result", args_excerpt: "{}", external_effect: true, ...overrides });
}

export function recordedCodeRunDetail(codeRun: Partial<DashboardCodeRunViewOutput> = {}, overrides: Partial<Omit<DashboardCodeRunDetailViewOutput, "code_run">> = {}): DashboardCodeRunDetailViewOutput {
  return DashboardCodeRunDetailView.parse({ code_run: recordedCodeRun(codeRun), cursor: "1", observed_at: 1770000005, code: "a = 1\nb = 2\nc = 3\n", stdout: { text: "printed" }, ...overrides });
}
