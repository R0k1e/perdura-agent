import { describe, expect, it } from "vitest";
import {
  readWorkDirectoryPreferences,
  toggleWorkPin,
  writeWorkDirectoryPreferences,
} from "./workDirectoryPreferences";

const KEY = "perdura.personal.work-pins";
const localResearch = { connectionId: "local", contextId: "research" };

function makeStorage(initial?: string) {
  const values = new Map<string, string>();
  if (initial !== undefined) values.set(KEY, initial);
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value); },
    stored: () => values.get(KEY) ?? null,
  };
}

describe("personal work-directory preferences", () => {
  it("persists pins across reads and isolates connections", () => {
    const storage = makeStorage();
    const first = toggleWorkPin([], localResearch);
    expect(writeWorkDirectoryPreferences(storage, { pins: first })).toBe(true);
    const restored = readWorkDirectoryPreferences(storage);
    expect(restored.pins).toEqual(first);
    const remote = toggleWorkPin(restored.pins, { connectionId: "remote", contextId: "research" });
    expect(remote).toHaveLength(2);
    expect(toggleWorkPin(remote, first[0]!)).toEqual([remote[1]]);
  });

  it("round trips the complete current preference document", () => {
    const storage = makeStorage();
    const preferences = { pins: [localResearch] };
    expect(writeWorkDirectoryPreferences(storage, preferences)).toBe(true);
    expect(readWorkDirectoryPreferences(storage)).toEqual(preferences);
    const current = JSON.parse(storage.stored() ?? "null");
    for (const version of [current.version - 1, current.version + 1]) {
      const bytes = JSON.stringify({ ...current, version });
      const other = makeStorage(bytes);
      expect(writeWorkDirectoryPreferences(other, preferences)).toBe(false);
      expect(other.stored()).toBe(bytes);
    }
  });

  it("does not overwrite malformed or unsupported preference documents", () => {
    const malformed = "{\"version\":1,\"pins\":[{\"connectionId\":\"local\"}]}";
    const storage = makeStorage(malformed);
    const unreadable = readWorkDirectoryPreferences(storage);
    expect(unreadable).toEqual({ pins: [] });
    expect(writeWorkDirectoryPreferences(storage, { pins: [localResearch] })).toBe(false);
    expect(storage.stored()).toBe(malformed);

    const unsupported = JSON.stringify({ version: 3, pins: [localResearch] });
    const futureStorage = makeStorage(unsupported);
    expect(writeWorkDirectoryPreferences(futureStorage, { pins: [] })).toBe(false);
    expect(futureStorage.stored()).toBe(unsupported);
  });

  it("keeps preferences usable for the visit when browser storage cannot be read or written", () => {
    expect(readWorkDirectoryPreferences({ getItem: () => { throw new Error("denied"); } })).toEqual({ pins: [] });
    expect(writeWorkDirectoryPreferences({ getItem: () => null, setItem: () => { throw new Error("quota"); } }, { pins: [localResearch] })).toBe(false);
  });
});
