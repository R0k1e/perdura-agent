import { describe, expect, it } from "vitest";
import { ContextPluginConfigPatchRequest } from "@/generated/ui/schemas";
import {
  pluginConfigEntries,
  pluginConfigIdentityKey,
  pluginConfigRemovedEntryKeys,
  pluginConfigValueOrigin,
  type PluginConfigOriginView,
} from "./pluginConfigOrigin";

// A IM package at Context scope: `backup` is this Context's own connection and
// `main` reaches it from an ancestor Context. The two are told apart by where the value
// lives, never by a declared field name — a bespoke editor declares the fields
// of one profile while persisting a list of them.
function contextIMView(): PluginConfigOriginView {
  return {
    inheritance_units: [{ field_name: "profiles", identity_key: "name" }],
    inherited_sources: [
      { entry_key: "main", field_name: "profiles", owner_kind: "context", context_origin: { context_id: "parent-context", revision: 3 } },
      { entry_key: null, field_name: "timeout_ms", owner_kind: "instance" },
    ],
    local_values: {
      profiles: [
        { enabled: true, name: "backup", fields: {}, secret_refs: {} },
      ],
    },
    removals: [],
  };
}

describe("Plugin configuration origin", () => {
  it("reports an entry this scope set as its own", () => {
    expect(pluginConfigValueOrigin(contextIMView(), "profiles", "backup")).toEqual({
      kind: "local",
    });
  });

  it("reports an inherited entry by its identity and the scope that supplied it", () => {
    expect(pluginConfigValueOrigin(contextIMView(), "profiles", "main")).toEqual({
      kind: "inherited",
      scope: "context",
      contextOrigin: { context_id: "parent-context", revision: 3 },
    });
  });

  it("reports a flat field by the field itself", () => {
    expect(pluginConfigValueOrigin(contextIMView(), "timeout_ms", null)).toEqual({
      kind: "inherited",
      scope: "instance",
      contextOrigin: null,
    });
  });

  it("reports a value no scope set as unset", () => {
    expect(pluginConfigValueOrigin(contextIMView(), "retries", null)).toEqual({
      kind: "unset",
    });
  });

  it("refuses to address a declared inheritance unit as a whole field", () => {
    expect(() => pluginConfigValueOrigin(contextIMView(), "profiles", null)).toThrow(
      /field_name="profiles".*identity_key="name"/s,
    );
  });

  it("refuses to address a flat field by an entry", () => {
    expect(() => pluginConfigValueOrigin(contextIMView(), "timeout_ms", "main")).toThrow(
      /field_name="timeout_ms"/,
    );
  });

  it("names the identity key a declared unit merges by, and nothing for a flat field", () => {
    expect(pluginConfigIdentityKey(contextIMView(), "profiles")).toBe("name");
    expect(pluginConfigIdentityKey(contextIMView(), "timeout_ms")).toBeNull();
  });

  it("reads this scope's own entries out of its own payload", () => {
    expect(
      pluginConfigEntries(contextIMView().local_values, "profiles", "name"),
    ).toEqual([{ enabled: true, name: "backup", fields: {}, secret_refs: {} }]);
  });

  // The totality the wire contract states: every rendered value is either in
  // the local payload or has exactly one source record, never both and never
  // neither-but-present. A renderer that has to guess has a defect upstream.
  it("never reports a locally set entry as inherited", () => {
    const contradictory: PluginConfigOriginView = {
      ...contextIMView(),
      inherited_sources: [
        { entry_key: "backup", field_name: "profiles", owner_kind: "context", context_origin: { context_id: "parent-context", revision: 3 } },
      ],
    };

    expect(() => pluginConfigValueOrigin(contradictory, "profiles", "backup")).toThrow(
      /both set here and inherited.*entry_key="backup"/s,
    );
  });

  it("lists the inherited entries this scope stated do not apply", () => {
    const withRemoval: PluginConfigOriginView = {
      ...contextIMView(),
      removals: [
        { entry_key: "main", field_name: "profiles" },
        { entry_key: "other", field_name: "servers" },
      ],
    };

    expect(pluginConfigRemovedEntryKeys(withRemoval, "profiles")).toEqual(["main"]);
  });

  it("writes this scope's own payload back unchanged", () => {
    const view = contextIMView();

    expect(ContextPluginConfigPatchRequest.parse({expected_revision: 7, values: view.local_values, removals: view.removals})).toEqual({
      expected_revision: 7,
      values: {
        profiles: [{ enabled: true, name: "backup", fields: {}, secret_refs: {} }],
      },
      removals: [],
    });
  });

  it("writes an empty payload for a scope that has set nothing", () => {
    expect(ContextPluginConfigPatchRequest.parse({expected_revision: 7, values: {}, removals: []})).toEqual({
      expected_revision: 7,
      values: {},
      removals: [],
    });
  });
});
