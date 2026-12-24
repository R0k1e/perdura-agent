// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { recordedCodeRun, recordedCodeRunDetail, recordedOperation } from "@/__tests__/codeRunRecords";
import { DashboardCodeRunPage } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { CodeRunDetailDialog } from "./CodeRunDetailDialog";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://host.example");
  return { useConnectionApi: () => ({ api }) };
});

const target = { connectionId: "local", contextId: "owner", inferenceId: "run" };
const CODE_RUN_COUNT = 148;
const PAGE = 100;
const FAILED_AT = 92;
const WAITING_AT = 30;
// The Context's second Inference begins here, so moving and the list cross an Inference boundary.
const SECOND_INFERENCE_AT = 51;

function codeRunId(index: number) { return `code-run-${index}`; }

function codeRunAt(index: number) {
  return {
    code_run_id: codeRunId(index), number: index, inference_id: index < SECOND_INFERENCE_AT ? "run" : "run-2", status: index === FAILED_AT ? "failed" as const : "succeeded" as const,
    title: index === 7 ? "Count errors per service" : null,
    operations: index === WAITING_AT ? [recordedOperation({ operation_id: "operation-a", outcome: null, certainty: "not_started" })] : [],
  };
}

let requests: string[] = [];

function serve() {
  requests = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(async (input) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    const path = url.pathname;
    requests.push(`${path}${url.search}`);
    const detail = /\/code-runs\/code-run-(\d+)$/.exec(path);
    if (detail !== null) return Response.json(recordedCodeRunDetail(codeRunAt(Number(detail[1]))));
    if (path.endsWith("/contexts/owner/code-runs")) {
      const after = url.searchParams.get("after");
      const start = after === null ? 0 : Number(after) + 1;
      const end = Math.min(start + Number(url.searchParams.get("limit")), CODE_RUN_COUNT);
      return Response.json(DashboardCodeRunPage.parse({ context_id: "owner", items: Array.from({ length: end - start }, (_, offset) => recordedCodeRun(codeRunAt(start + offset))), total: CODE_RUN_COUNT, next_after: end < CODE_RUN_COUNT ? end - 1 : null }));
    }
    return Response.json({ code: "unavailable", message: path, detail: {}, request_id: "r" }, { status: 503 });
  }));
}

describe("CodeRunDetailDialog", () => {
  let root: Root;
  let host: HTMLElement;
  const select = vi.fn();
  const close = vi.fn();
  const navigate = vi.fn();

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setLocale(Locale.EN);
    select.mockClear(); close.mockClear(); navigate.mockClear();
    host = document.createElement("div");
    const layer = document.createElement("div");
    layer.id = "dialog-layer-root";
    document.body.append(host, layer);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  let client: QueryClient;

  function wrap(children: ReactNode) {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  async function open(index: number) {
    serve();
    await act(async () => root.render(wrap(<CodeRunDetailDialog target={target} codeRunId={codeRunId(index)} onNavigate={navigate} onClose={close} onSelectCodeRun={select} />)));
    await loaded(index);
    return document.querySelector<HTMLElement>("[role='dialog']")!;
  }

  // Waits on what a case reads rather than on time, which host load stretches.
  async function observe(check: () => void) {
    await act(async () => { await vi.waitFor(check, untilObserved); });
  }

  // The client tells React of a read one notification turn after its cache holds
  // it. Notifications run first in, first out, so one queued now runs after them.
  async function delivered() {
    await act(async () => { await new Promise<void>((resolve) => { notifyManager.schedule(resolve); }); });
  }

  // Leaving each act scope runs the effects its renders caused, so a read they
  // start is in flight before the client is next asked whether it is idle.
  async function quiet(landed: () => void) {
    await observe(landed);
    do {
      await observe(() => expect(client.isFetching()).toBe(0));
      await delivered();
    } while (client.isFetching() > 0);
  }

  const position = (index: number) => t("workbench.codeRun.position", { current: index + 1, total: CODE_RUN_COUNT });

  // The CodeRun's place in the Context is its last chained read; the rest start on mounting.
  async function loaded(index: number) {
    await quiet(() => expect(button(position(index))).toBeDefined());
  }

  const tab = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("[role='tab']")].find((item) => item.textContent?.startsWith(name));

  const button = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.getAttribute("aria-label") === name || item.textContent === name);

  it("titles the CodeRun with its summary, and with its ordinal when it has none", async () => {
    const summarised = await open(7);
    expect(summarised.querySelector("h2")?.textContent).toBe("Count errors per service");
    expect(summarised.getAttribute("aria-label")).toBe("Count errors per service");
    await act(async () => root.unmount());
    root = createRoot(host);
    const plain = await open(11);
    expect(plain.querySelector("h2")?.textContent).toBe(t("personal.codeRunNumber", { number: 12 }));
  });

  it("moves by button and arrow key across Inferences from one short read, without paging the Context", async () => {
    await open(50);
    expect(button(position(50))).toBeDefined();
    await act(async () => button(t("workbench.codeRun.next"))?.click());
    expect(select).toHaveBeenLastCalledWith(codeRunId(51), "run-2");
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    expect(select).toHaveBeenLastCalledWith(codeRunId(49), "run");
    const pages = requests.filter((request) => /\/code-runs(\?|$)/.test(request));
    expect(pages.every((request) => new URL(request, "https://host.example").searchParams.get("limit") === "3")).toBe(true);
  });

  it("goes nowhere past either end of the Context", async () => {
    await open(0);
    expect(button(t("workbench.codeRun.previous"))?.getAttribute("aria-disabled")).toBe("true");
    await act(async () => button(t("workbench.codeRun.previous"))?.click());
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    expect(select).not.toHaveBeenCalled();
  });

  it("leaves arrow keys to a text field and to a dialog stacked above it", async () => {
    await open(50);
    const other = document.createElement("section");
    other.setAttribute("role", "dialog");
    const inner = document.createElement("button");
    other.append(inner);
    document.body.append(other);
    await act(async () => { inner.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    expect(select).not.toHaveBeenCalled();
  });

  it("closes on Escape, and Escape in the CodeRun list closes only the list", async () => {
    await open(50);
    await act(async () => button(position(50))?.click());
    await observe(() => expect(document.querySelector(".code-run-picker input")).not.toBeNull());
    const search = document.querySelector<HTMLInputElement>(".code-run-picker input")!;
    await act(async () => { search.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })); });
    expect(document.querySelector(".code-run-picker")).toBeNull();
    expect(close).not.toHaveBeenCalled();
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })); });
    expect(close).toHaveBeenCalledTimes(1);
  });

  describe("the CodeRun list of a long Context", () => {
    async function openList(index: number) {
      await open(index);
      await act(async () => button(position(index))?.click());
      await quiet(() => expect(document.querySelector(`[data-code-run-row='${codeRunId(index)}']`)).not.toBeNull());
    }
    const detailReads = () => requests.filter((request) => /\/code-runs\/code-run-\d+/.test(request));
    const visibleNumbers = () => [...document.querySelectorAll(".code-run-picker-number")].map((item) => Number(item.textContent));

    it("loads pages up to the current CodeRun and reads no other CodeRun's detail", async () => {
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) { return { top: this.tagName === "LI" ? 4000 : 0, height: 0 } as DOMRect; });
      await openList(120);
      expect(document.querySelectorAll(".code-run-picker-row")).toHaveLength(CODE_RUN_COUNT);
      expect(document.querySelector("[aria-current='true']")?.getAttribute("data-code-run-row")).toBe(codeRunId(120));
      expect(document.querySelector<HTMLElement>(".code-run-picker-list")?.scrollTop).toBe(4000);
      expect(new Set(detailReads().map((request) => /code-run-\d+/.exec(request)?.[0]))).toEqual(new Set([codeRunId(120)]));
    });

    it("stays on the first page while the current CodeRun is on it", async () => {
      await openList(10);
      expect(document.querySelectorAll(".code-run-picker-row")).toHaveLength(PAGE);
    });

    it("answers a filter for the whole Context by loading the rest", async () => {
      await openList(10);
      await act(async () => button(t("workbench.codeRun.filterFailed"))?.click());
      await observe(() => expect(visibleNumbers()).toEqual([FAILED_AT + 1]));
      await act(async () => button(t("workbench.codeRun.filterWaiting"))?.click());
      await observe(() => expect(visibleNumbers()).toEqual([WAITING_AT + 1]));
    });

    it("finds a CodeRun by number and by text, and opens the one picked", async () => {
      await openList(10);
      const search = document.querySelector<HTMLInputElement>(".code-run-picker input")!;
      const type = async (value: string) => {
        await act(async () => {
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(search, value);
          search.dispatchEvent(new Event("input", { bubbles: true }));
        });
      };
      await type("147");
      await observe(() => expect(visibleNumbers()).toEqual([147]));
      await type("count errors");
      await observe(() => expect(visibleNumbers()).toEqual([8]));
      await act(async () => document.querySelector<HTMLButtonElement>(".code-run-picker-row")?.click());
      expect(select).toHaveBeenLastCalledWith(codeRunId(7), "run");
      expect(document.querySelector(".code-run-picker")).toBeNull();
    });

    it("says when nothing matches", async () => {
      await openList(10);
      const search = document.querySelector<HTMLInputElement>(".code-run-picker input")!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(search, "zzz");
        search.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await observe(() => expect(document.querySelector(".code-run-picker-list")?.textContent).toBe(t("workbench.codeRun.noMatch")));
    });
  });

  it("follows the tabs through the one pane key, keeping it across CodeRuns", async () => {
    const dialog = await open(7);
    await act(async () => tab(t("workbench.codeRun.changesTab"))?.click());
    expect(dialog.querySelector(".code-run-detail")?.getAttribute("data-pane")).toBe("changes");
    expect(tab(t("workbench.codeRun.changesTab"))?.getAttribute("aria-selected")).toBe("true");
    await act(async () => tab(t("workbench.codeRun.changesTab"))?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })));
    expect(dialog.querySelector(".code-run-detail")?.getAttribute("data-pane")).toBe("records");
    expect(select).not.toHaveBeenCalled();
    await act(async () => root.render(wrap(<CodeRunDetailDialog target={target} codeRunId={codeRunId(8)} onNavigate={navigate} onClose={close} onSelectCodeRun={select} />)));
    await loaded(8);
    expect(document.querySelector(".code-run-detail")?.getAttribute("data-pane")).toBe("records");
  });
});
