// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const KEY = "perdura.agent-panel";

function screen(docked: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: docked && query.includes("min-width"), media: query, addEventListener() {}, removeEventListener() {} }));
}

async function freshStore() {
  vi.resetModules();
  return (await import("./agentPanelStore")).useAgentPanelStore.getState();
}

describe("the chat column's first state", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  it("is open on a wide screen when nothing is stored", async () => {
    screen(true);
    expect((await freshStore()).open).toBe(true);
  });

  it("stays closed on a compact screen when nothing is stored", async () => {
    screen(false);
    expect((await freshStore()).open).toBe(false);
  });

  it("keeps a stored choice to close it on a wide screen", async () => {
    screen(true);
    window.localStorage.setItem(KEY, JSON.stringify({ version: 1, open: false, width: 390 }));
    expect((await freshStore()).open).toBe(false);
  });

  it("starts closed on a compact screen even when the column was left open", async () => {
    screen(false);
    window.localStorage.setItem(KEY, JSON.stringify({ version: 1, open: true, width: 390 }));
    expect((await freshStore()).open).toBe(false);
  });

  it("keeps a stored choice to open it on a wide screen", async () => {
    screen(true);
    window.localStorage.setItem(KEY, JSON.stringify({ version: 1, open: true, width: 480 }));
    expect(await freshStore()).toMatchObject({ open: true, width: 480 });
  });
});
