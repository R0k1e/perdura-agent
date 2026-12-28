// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { t } from "@/infra/i18n/t";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";

const served = vi.hoisted(() => ({ paths: [] as string[] }));
const ref = (request_id: string, purpose: string, turn: number) => ({ request_id, purpose, turn, model_id: "model", requested_at: 1793173200 });
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: { rootUrl: () => "", fetch: (input: string) => {
  served.paths.push(String(input));
  const body = String(input).includes("/requests/")
    ? { ...ref("failed", "reply", 1), context_id: "work", inference_id: "run", tools: [], sections: { current: 18 }, inputs: [], guides: [], memory_hits: ["notes/quorum.md"], media: [{ resource_id: "image", filename: "quorum.png", media_type: "image/png" }], messages: [{ role: "user", content: "Compare both bills", tool_calls: [], tool_call_id: null }] }
    : { context_id: "work", inference_id: "run", items: [ref("failed", "reply", 1), ref("name", "naming", 0)], next_before: null };
  return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
} } }) }));
import { InferenceRequests } from "./InferenceRequests";

it("reads the requests of an Inference, and the content of the chosen one, only when asked", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const press = async (label: string) => {
    await act(async () => [...container.querySelectorAll("button")].find((button) => button.textContent === label)?.click());
  };
  await act(async () => root.render(<QueryClientProvider client={client}><InferenceRequests target={{ connectionId: "remote", contextId: "work", inferenceId: "run" }} /></QueryClientProvider>));
  expect(served.paths).toHaveLength(0);
  await press(t("workbench.codeRun.loadPrompt"));
  await untilSettled(client);
  expect(container.textContent).toContain(t("workbench.inferenceRequest.naming"));
  expect(container.textContent).not.toContain("Compare both bills");
  await press(t("workbench.inferenceRequest.turn", { number: 2 }));
  await untilSettled(client);
  expect(container.textContent).toContain("Compare both bills");
  expect(container.textContent).toContain(t("workbench.inferenceRequest.memory", { count: 1 }));
  expect([...container.querySelectorAll("button")].some(button => button.textContent?.includes("quorum.png"))).toBe(true);
  expect(served.paths).toHaveLength(2);
  await act(async () => root.unmount());
});
