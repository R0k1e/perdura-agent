import { describe, expect, it } from "vitest";
import { resolveInstanceStatusDisplay } from "./instanceStatusDisplay";

describe("resolveInstanceStatusDisplay", () => {
  it.each([[true, "Connected"], [false, "Not responding"]])("states observed connection availability %s", (connected, label) => {
    const display = resolveInstanceStatusDisplay({ connectionName: "Local", connected: Boolean(connected) });
    expect(display).toEqual({ connectionName: "Local", connectionLabel: label });
  });
});
