import { describe, expect, it } from "vitest";
import { queryBelongsToConnection, queryKeys } from "./keys";

describe("native projection invalidation ownership", () => {
  it("refreshes only queries actually served by that connection", () => {
    const own = [queryKeys.contextDirectory("one"), queryKeys.contextChannels("one", "work"), queryKeys.channelMessages("one", "work", "channel"), queryKeys.scopedSettingsDocument("one", "context", "work", null), ["plugins", "catalog", "one"], queryKeys.providerModels("https://one", "driver")];
    expect(own.every((key) => queryBelongsToConnection(key, "one", "https://one"))).toBe(true);
    const other = [queryKeys.contextDirectory("two"), queryKeys.contextChannels("two", "work"), queryKeys.scopedSettingsDocument("two", "instance", null, null), ["plugins", "catalog", "two"], queryKeys.providerModels("https://two", "driver")];
    expect(other.some((key) => queryBelongsToConnection(key, "one", "https://one"))).toBe(false);
  });
});
