// @vitest-environment jsdom

import { beforeEach, describe, expect, it } from "vitest";
import {
  ClientConnectionKind,
  addRemoteConnection,
  loadClientConnectionBook,
  persistClientConnectionBook,
  removeConnection,
} from "./connectionBook";

describe("native client connection repository", () => {
  beforeEach(() => window.localStorage.clear());

  it("keeps one stable, non-removable local desktop connection", () => {
    const initial = loadClientConnectionBook("desktop-app");
    const local = initial.entries[0];

    expect(local).toEqual({
      id: "local",
      kind: ClientConnectionKind.Local,
      label: "local",
      apiBaseUrl: "",
    });
    expect(removeConnection(initial, "local")).toEqual(initial);
  });

  it("deduplicates normalized origins and persists the selected remote", () => {
    const initial = loadClientConnectionBook("desktop-app");
    const first = addRemoteConnection(
      initial,
      "https://backend.example-tailnet.ts.net/dashboard/ui",
      () => "remote-1",
    );
    const duplicate = addRemoteConnection(
      first,
      "https://backend.example-tailnet.ts.net/",
      () => "remote-2",
    );
    persistClientConnectionBook("desktop-app", duplicate);

    expect(duplicate.entries).toHaveLength(2);
    expect(duplicate.activeId).toBe("remote-1");
    expect(loadClientConnectionBook("desktop-app")).toEqual(duplicate);
  });

  it("falls back to local after removing the selected remote", () => {
    const initial = loadClientConnectionBook("desktop-app");
    const remote = addRemoteConnection(
      initial,
      "https://backend.example-tailnet.ts.net",
      () => "remote-1",
    );

    expect(removeConnection(remote, "remote-1")).toEqual(initial);
  });

  it("rejects a persisted book whose remote entry is not canonical", () => {
    window.localStorage.setItem(
      "perdura.client.connections",
      JSON.stringify({
        activeId: "remote-1",
        entries: [
          {
            id: "remote-1",
            kind: "remote",
            label: "example.com",
            apiBaseUrl: "https://example.com",
          },
        ],
      }),
    );

    expect(loadClientConnectionBook("mobile-app")).toEqual({
      entries: [],
      activeId: null,
    });
  });

  it("rejects duplicate persisted connection identities", () => {
    window.localStorage.setItem(
      "perdura.client.connections",
      JSON.stringify({
        activeId: "remote-1",
        entries: [
          {
            id: "remote-1",
            kind: "remote",
            label: "one.tailnet.ts.net",
            apiBaseUrl: "https://one.tailnet.ts.net",
          },
          {
            id: "remote-1",
            kind: "remote",
            label: "two.tailnet.ts.net",
            apiBaseUrl: "https://two.tailnet.ts.net",
          },
        ],
      }),
    );

    expect(loadClientConnectionBook("desktop-app")).toEqual(
      loadClientConnectionBook("web-browser"),
    );
  });
});
