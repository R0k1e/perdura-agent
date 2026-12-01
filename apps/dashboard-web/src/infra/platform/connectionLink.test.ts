import { describe, expect, it } from "vitest";
import { parseConnectionDeepLink } from "./connectionLink";

describe("native backend connection links", () => {
  it("reads one Tailscale Serve origin and normalizes it", () => {
    const link =
      "perdura://connect?origin=https%3A%2F%2Fbackend.example-tailnet.ts.net%2Fdashboard%2Fui";

    expect(parseConnectionDeepLink(link)).toBe(
      "https://backend.example-tailnet.ts.net",
    );
  });

  it("rejects unknown commands, extra parameters, and arbitrary HTTPS hosts", () => {
    expect(() =>
      parseConnectionDeepLink(
        "perdura://open?origin=https%3A%2F%2Fbackend.example-tailnet.ts.net",
      ),
    ).toThrow("connect");
    expect(() =>
      parseConnectionDeepLink(
        "perdura://connect?origin=https%3A%2F%2Fbackend.example-tailnet.ts.net&extra=1",
      ),
    ).toThrow("one origin");
    expect(() =>
      parseConnectionDeepLink(
        "perdura://connect?origin=https%3A%2F%2Fexample.com",
      ),
    ).toThrow("*.ts.net");
  });
});
