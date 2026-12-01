// @vitest-environment jsdom

import { describe, expect, it } from "vitest";
import {
  addRemoteConnection,
  emptyRemoteConnectionBook,
  loadClientConnectionBook,
  normalizeConnectionOrigin,
  persistClientConnectionBook,
} from "./connectionBook";

describe("mobile client connection repository", () => {
  it("starts without a synthetic local backend", () => {
    window.localStorage.clear();

    expect(loadClientConnectionBook("mobile-app")).toEqual({
      entries: [],
      activeId: null,
    });
  });

  it("normalizes a remote dashboard URL to its HTTPS origin", () => {
    expect(normalizeConnectionOrigin("https://device.tailnet.ts.net/dashboard/ui")).toBe(
      "https://device.tailnet.ts.net",
    );
    expect(normalizeConnectionOrigin("https://device.tailnet.ts.net/")).toBe(
      "https://device.tailnet.ts.net",
    );
    expect(normalizeConnectionOrigin("https://device.tailnet.ts.net:8443/dashboard/ui")).toBe(
      "https://device.tailnet.ts.net:8443",
    );
  });

  it("rejects credentials, query strings, fragments, and non-HTTPS origins", () => {
    expect(() => normalizeConnectionOrigin("http://device.tailnet.ts.net")).toThrow(
      "require HTTPS",
    );
    expect(() => normalizeConnectionOrigin("https://u:p@example.invalid")).toThrow(
      "credentials",
    );
    expect(() => normalizeConnectionOrigin("https://device.tailnet.ts.net/?x=1")).toThrow(
      "query",
    );
    expect(() => normalizeConnectionOrigin("https://example.com")).toThrow(
      "*.ts.net",
    );
  });

  it("persists exactly one active opaque connection after validation", () => {
    const book = addRemoteConnection(
      emptyRemoteConnectionBook(),
      "https://device.tailnet.ts.net",
      () => "remote-1",
    );
    persistClientConnectionBook("mobile-app", book);

    expect(book.entries).toHaveLength(1);
    expect(book.activeId).toBe(book.entries[0]?.id);
    expect(book.entries[0]?.apiBaseUrl).toBe("https://device.tailnet.ts.net");
    expect(loadClientConnectionBook("mobile-app")).toEqual(book);
  });
});
