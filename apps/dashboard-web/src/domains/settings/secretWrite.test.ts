import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { describe, expect, it, vi } from "vitest";
import { DashboardScopedSettingsDocumentView } from "@/generated/ui/schemas";
import { createApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent } from "@/infra/platform/mutationIntent";
import { decideSecretAtScope, resolveSecretWriteTarget } from "./secretWrite";

const live = DashboardScopedSettingsDocumentView.parse({ scope: "context", context_id: "work", inference_id: null, revision: 7, read_only: false, lineage: [], surfaces: [], fields: [] });
describe("native secret mutation ownership", () => {
  it("requires a live explicit Context and refuses a frozen execution", () => {
    expect(resolveSecretWriteTarget(live)).toEqual({ scope: "context", contextId: "work", revision: 7 });
    expect(() => resolveSecretWriteTarget({ ...live, read_only: true, inference_id: "frozen" })).toThrow("Frozen");
    expect(() => resolveSecretWriteTarget({ ...live, context_id: null })).toThrow("explicit Context");
    expect(() => resolveSecretWriteTarget({ ...live, revision: undefined })).toThrow("observed revision");
  });
  it("submits a revision-checked decision at its exact Context with one mutation identity", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ ...live, revision: 8 }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const intent = createMutationIntent({ target: resolveSecretWriteTarget(live), key: "service-key", request: { decision: "disable" as const } });
    await decideSecretAtScope(createApiClient("https://remote.example"), intent);
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/work/secrets/service-key");
    const request = fetch.mock.calls[0]?.[1];
    expect(JSON.parse(String(request?.body))).toEqual({ expected_revision: 7, decision: "disable" });
    expect(new Headers(request?.headers).get("Idempotency-Key")).toBe(intent.idempotencyKey);
    vi.restoreAllMocks();
  });
});
