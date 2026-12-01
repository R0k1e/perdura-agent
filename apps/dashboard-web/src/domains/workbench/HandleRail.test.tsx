// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { terms } from "@/infra/i18n/domains/terms";
import { HandleDetailInspector } from "./HandleRail";
import type { HandleViewModel } from "./recordedStepModels";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function handleFixture(publicPath: string): HandleViewModel {
  return {
    description: "",
    details: [],
    handleType: "file",
    identity: [],
    lifecycleKind: "opened",
    methods: [],
    observedStepIdx: 3,
    protocols: [],
    publicPath,
    reference: "open",
    resourceType: "file",
    result: null,
    session: null,
  };
}

type Mounted = { container: HTMLDivElement; root: Root };

const mounted: Mounted[] = [];

function mountHandleDetail(handle: HandleViewModel): Mounted {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<HandleDetailInspector handle={handle} />);
  });
  const entry: Mounted = { container, root };
  mounted.push(entry);
  return entry;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  while (mounted.length > 0) {
    const entry = mounted.pop();
    if (entry === undefined) {
      continue;
    }
    act(() => entry.root.unmount());
    entry.container.remove();
  }
});

describe("HandleDetailInspector — the state term", () => {
  it("renders the state term bare, never the authored sentence beside it", () => {
    const { container } = mountHandleDetail(handleFixture("workspace/report.csv"));

    const stateTerm = container.querySelector('[data-term="state"]');
    expect(stateTerm).not.toBeNull();
    expect(stateTerm?.textContent).toContain("State");
    expect(stateTerm?.textContent).not.toContain(terms.state);
    expect(stateTerm?.querySelector(".perdura-term-sentence")).toBeNull();
  });

  it("renders the same bare word on a later Handle's detail too — no first-sight distinction", () => {
    mountHandleDetail(handleFixture("workspace/first.csv"));

    const { container } = mountHandleDetail(handleFixture("workspace/second.csv"));

    const stateTerm = container.querySelector('[data-term="state"]');
    expect(stateTerm).not.toBeNull();
    expect(stateTerm?.textContent).not.toContain(terms.state);
    expect(stateTerm?.textContent).toContain("State");
  });

  it("carries the state term's one authored sentence in the permanent ? affordance", () => {
    const { container } = mountHandleDetail(handleFixture("workspace/report.csv"));

    const stateTerm = container.querySelector('[data-term="state"]');
    const helpButton = stateTerm?.querySelector(".perdura-term-help");
    expect(helpButton).not.toBeNull();
    expect(helpButton?.getAttribute("aria-label")).toBe(terms.state);
  });
});
