// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";
import { ObservabilityVerdict } from "./ObservabilityVerdict";
import type { Verdict } from "./ObservabilityVerdict";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const clearVerdict: Verdict = {
  needsAttention: false,
  failingCheckCount: 0,
  errorGroupCount: 0,
  warningGroupCount: 0,
  degradationCode: null,
  targets: [],
};

describe("ObservabilityVerdict", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("renders no success notice when the verdict is clear", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ObservabilityVerdict
          onSelect={vi.fn()}
          sampledAt="01:00:00"
          verdict={clearVerdict}
        />,
      );
    });

    expect(container.querySelector(".observability-verdict")).toBeNull();
    expect(container.textContent).toBe("");
    await act(async () => root.unmount());
  });

  it.each([Locale.EN, Locale.ZH_CN])("states no zero count when only failure groups need handling (%s)", async (locale) => {
    const previous = getLocale();
    setLocale(locale);
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <ObservabilityVerdict
            onSelect={vi.fn()}
            sampledAt="19:16:57"
            verdict={{ ...clearVerdict, needsAttention: true, errorGroupCount: 2 }}
          />,
        );
      });
      const sentences = [...container.querySelectorAll(".observability-verdict-body > strong, .observability-verdict-body > span")]
        .map(node => node.textContent ?? "");
      expect(sentences).toHaveLength(2);
      expect(sentences[0]).toMatch(/(^|\D)2(\D|$)/);
      for (const sentence of sentences) expect(sentence).not.toMatch(/(^|\D)0(\D|$)/);
    } finally {
      await act(async () => root.unmount());
      setLocale(previous);
    }
  });
});
