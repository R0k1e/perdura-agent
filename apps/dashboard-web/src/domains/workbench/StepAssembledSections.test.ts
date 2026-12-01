import { describe, expect, it } from "vitest";
import type { AgentDataPlaneSection } from "@/generated/ui/schemas";
import { assembledProseSections, capabilityLine } from "./StepAssembledSections";

describe("capabilityLine", () => {
  it("renders structured Handle type members below their module", () => {
    const capability = {
      kind: "module",
      name: "shell",
      description: "Run managed commands.",
      state: null,
      members: [
        { kind: "handle", name: "ShellInvocationHandle" },
        { kind: "handle", name: "ShellSessionHandle" },
      ],
    } as const;

    expect(capabilityLine(capability)).toBe(
      "module shell: Run managed commands.\n" +
        "  handle ShellInvocationHandle\n" +
        "  handle ShellSessionHandle",
    );
  });

  it("keeps historical capability rows readable when members are absent", () => {
    const capability = {
      kind: "skill",
      name: "review",
      description: "Review a change.",
      state: "active",
    } as const;

    expect(capabilityLine(capability)).toBe(
      "skill review [active]: Review a change.",
    );
  });
});

// The live namespace sections the runtime renders top level -- handles,
// functions, variables -- are already drawn structured by
// `StepObservationSection`. They must not also fall through as raw-text
// leaves in the 组装文本 tree, which is what leaving a kind out of the
// exclusion set lets happen. A kind a declared surface contributed is prose
// the Agent was told, and stays.
describe("assembledProseSections", () => {
  it("excludes every section with its own renderer, keeping unrelated prose sections", () => {
    const sections: readonly AgentDataPlaneSection[] = [
      { body: "What this Step was told.", kind: "context", title: "Me", placement: "definition" },
      { body: "digest: TaskWorkItemHandle  # phase=ready", kind: "handles", title: "Handles", placement: "state" },
      { body: "await parse(text: str) -> dict", kind: "functions", title: "Functions", placement: "state" },
      { body: "rows: list = [1]", kind: "variables", title: "Variables", placement: "state" },
      { body: "Some declared surface's own content.", kind: "custom_surface", title: "Custom", placement: "definition" },
    ];

    const prose = assembledProseSections(sections);

    expect(prose.map((section) => section.kind)).toEqual(["context", "custom_surface"]);
  });
});
