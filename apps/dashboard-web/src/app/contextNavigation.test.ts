import { describe, expect, it } from "vitest";
import { buildWorkspaceSearch, readWorkspaceUrlSnapshot } from "./workspaceUrlState";

describe("native Context navigation URLs", () => {
  it("round-trips Context pages and exact Run CodeRun evidence", () => {
    const snapshot = {
      ...readWorkspaceUrlSnapshot("", "work"),
      contextTarget: { connectionId: "local", contextId: "ctx:research", inferenceId: "run:one" },
      contextPage: "records" as const,
      contextFocus: { kind: "code_run" as const, codeRunId: "code-run:opaque" },
    };
    const restored = readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot), "home");
    expect(restored.contextTarget).toEqual(snapshot.contextTarget);
    expect(restored.contextPage).toBe("records");
    expect(restored.contextFocus).toEqual(snapshot.contextFocus);
  });

  it("keeps file root and mount identity with the path", () => {
    const snapshot = {
      ...readWorkspaceUrlSnapshot("", "work"),
      contextTarget: { connectionId: "remote", contextId: "context", inferenceId: null },
      contextPage: "files" as const,
      contextFocus: { kind: "file" as const, root: "agent" as const, path: "notes/a:b.md" },
    };
    const restored = readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot), "home");
    expect(restored.contextFocus).toEqual(snapshot.contextFocus);
    expect(restored.contextTarget?.inferenceId).toBeNull();
  });

  it("normalizes malformed selections without inventing an execution", () => {
    const orphan = readWorkspaceUrlSnapshot("?center=work&context=one&inference=two&page=unknown", "home");
    expect(orphan.contextTarget).toBeNull();
    expect(orphan.contextPage).toBe("progress");
    const withoutInference = readWorkspaceUrlSnapshot("?center=work&connection=local&context=one&item=" + encodeURIComponent(JSON.stringify({ kind: "code_run", codeRunId: "code_run" })), "home");
    expect(withoutInference.contextTarget?.inferenceId).toBeNull();
    expect(withoutInference.contextFocus).toEqual({ kind: "code_run", codeRunId: "code_run" });
  });

  it("keeps global destinations free of a stale work owner", () => {
    const global = readWorkspaceUrlSnapshot("?center=settings&connection=local&context=research&inference=run&page=records", "home");
    expect(global.contextTarget).toBeNull();
    expect(global.contextFocus).toBeNull();
  });

  it("addresses a folder independently of the file preview it can open", () => {
    const snapshot = { ...readWorkspaceUrlSnapshot("", "work"), contextTarget: { connectionId: "local", contextId: "research", inferenceId: null }, contextPage: "files" as const, contextFocus: { kind: "directory" as const, root: "agent" as const, path: "sources/papers" } };
    const restored = readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot), "home");
    expect(restored.contextFocus).toEqual(snapshot.contextFocus);
    expect(restored.contextPage).toBe("files");
  });
});
