import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { queryKeys } from "./keys";

describe("native Context cache ownership", () => {
  it("refreshes one Context without invalidating another owner with the same execution identity", async () => {
    const client = new QueryClient();
    const local = queryKeys.contextCodeRun("local", "research", "code_run");
    const sibling = queryKeys.contextCodeRun("local", "travel", "code_run");
    const remote = queryKeys.contextCodeRun("remote", "research", "code_run");
    client.setQueryData(local, { text: "research evidence" });
    client.setQueryData(sibling, { text: "travel evidence" });
    client.setQueryData(remote, { text: "remote evidence" });
    await client.invalidateQueries({ queryKey: queryKeys.contextScope("local", "research") });
    expect(client.getQueryState(local)?.isInvalidated).toBe(true);
    expect(client.getQueryState(sibling)?.isInvalidated).toBe(false);
    expect(client.getQueryState(remote)?.isInvalidated).toBe(false);
    expect(client.getQueryData(remote)).toEqual({ text: "remote evidence" });
    client.clear();
  });
});
