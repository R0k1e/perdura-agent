import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { queryKeys } from "./keys";

describe("native Context cache ownership", () => {
  it("refreshes one Context without invalidating another owner with the same execution identity", async () => {
    const client = new QueryClient();
    const local = queryKeys.contextStep("local", "research", "run", "step");
    const sibling = queryKeys.contextStep("local", "travel", "run", "step");
    const remote = queryKeys.contextStep("remote", "research", "run", "step");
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
