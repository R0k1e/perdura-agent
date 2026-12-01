import type {
  JsonObjectOutput,
  ContextRevisionOutput,
  OwnerScopeKind,
  PluginConfigEntryRemovalOutput,
  PluginConfigInheritanceUnitOutput,
  PluginConfigValueSourceOutput,
} from "@/generated/ui/schemas";

/**
 * The part of an owner-scoped configuration view that answers where a value
 * came from. Every editor kind carries these four, so no surface needs the
 * discriminated union to ask the question.
 */
export type PluginConfigOriginView = Readonly<{
  inheritance_units: readonly PluginConfigInheritanceUnitOutput[];
  inherited_sources: readonly PluginConfigValueSourceOutput[];
  local_values?: JsonObjectOutput;
  removals: readonly PluginConfigEntryRemovalOutput[];
}>;

/**
 * Where one rendered value came from. `unset` means no scope in the chain has
 * set it, so what renders is the package's own default or a value its editor
 * derives — not something an owner decided.
 */
export type PluginConfigOrigin =
  | Readonly<{ kind: "local" }>
  | Readonly<{ kind: "inherited"; scope: OwnerScopeKind; contextOrigin: ContextRevisionOutput | null }>
  | Readonly<{ kind: "unset" }>;

export type PluginConfigEntry = Readonly<Record<string, unknown>>;

/** The key a declared inheritance unit merges by, or null for a flat field. */
export function pluginConfigIdentityKey(
  view: PluginConfigOriginView,
  fieldName: string,
): string | null {
  const unit = view.inheritance_units.find(
    (candidate) => candidate.field_name === fieldName,
  );
  return unit?.identity_key ?? null;
}

/**
 * The addressable entries one payload holds under `fieldName`. A payload that
 * carries no list there holds no entries; an entry missing its identity is a
 * value nothing can address, and is reported rather than silently dropped.
 */
export function pluginConfigEntries(
  values: JsonObjectOutput | undefined,
  fieldName: string,
  identityKey: string,
): readonly PluginConfigEntry[] {
  const raw = values?.[fieldName];
  if (raw === undefined || raw === null) {
    return [];
  }
  if (!Array.isArray(raw)) {
    throw new Error(
      `pluginConfigEntries: field_name="${fieldName}" is a declared inheritance `
      + `unit, so its value must be a list of entries; actual=${JSON.stringify(raw)}`,
    );
  }
  return raw.map((entry, index) => {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry)) {
      throw new Error(
        `pluginConfigEntries: field_name="${fieldName}" entry at index=${index} `
        + `must be an object; actual=${JSON.stringify(entry)}`,
      );
    }
    const identity = (entry as Record<string, unknown>)[identityKey];
    if (typeof identity !== "string" || identity === "") {
      throw new Error(
        `pluginConfigEntries: field_name="${fieldName}" entry at index=${index} `
        + `must carry a non-empty identity_key="${identityKey}"; `
        + `actual=${JSON.stringify(identity)}`,
      );
    }
    return entry as PluginConfigEntry;
  });
}

/**
 * Where the value addressed by `fieldName` (and `entryKey` when its field is a
 * declared inheritance unit) came from.
 *
 * The wire states a totality: a value is either in this scope's own payload or
 * has exactly one source record naming the scope that supplied it. Both at once
 * is a contradiction upstream, and a renderer must not paper over it.
 */
export function pluginConfigValueOrigin(
  view: PluginConfigOriginView,
  fieldName: string,
  entryKey: string | null,
): PluginConfigOrigin {
  const identityKey = pluginConfigIdentityKey(view, fieldName);
  if (identityKey !== null && entryKey === null) {
    throw new Error(
      `pluginConfigValueOrigin: field_name="${fieldName}" is a declared `
      + `inheritance unit with identity_key="${identityKey}", so its origin is `
      + "per entry and requires an entry key",
    );
  }
  if (identityKey === null && entryKey !== null) {
    throw new Error(
      `pluginConfigValueOrigin: field_name="${fieldName}" is not a declared `
      + `inheritance unit, so it has no addressable entries; `
      + `received entry_key="${entryKey}"`,
    );
  }
  const setLocally = identityKey === null
    ? view.local_values?.[fieldName] !== undefined
    : pluginConfigEntries(view.local_values, fieldName, identityKey).some(
      (entry) => entry[identityKey] === entryKey,
    );
  const source = view.inherited_sources.find(
    (candidate) =>
      candidate.field_name === fieldName
      && (candidate.entry_key ?? null) === entryKey,
  );
  if (setLocally && source !== undefined) {
    throw new Error(
      `pluginConfigValueOrigin: a value cannot be both set here and inherited; `
      + `field_name="${fieldName}" entry_key="${entryKey ?? ""}" `
      + `owner_kind="${source.owner_kind}"`,
    );
  }
  if (setLocally) {
    return { kind: "local" };
  }
  if (source !== undefined) {
    return { kind: "inherited", scope: source.owner_kind, contextOrigin: source.context_origin ?? null };
  }
  return { kind: "unset" };
}

/** The inherited entries this scope stated do not apply to it, under one field. */
export function pluginConfigRemovedEntryKeys(
  view: PluginConfigOriginView,
  fieldName: string,
): readonly string[] {
  return view.removals
    .filter((removal) => removal.field_name === fieldName)
    .map((removal) => removal.entry_key);
}

/**
 * One payload with `fieldName` set to `value`, or without it when `value` is
 * `undefined`. Absent is how a scope says it sets nothing here, so removing the
 * key is the only way to hand a field back to the chain.
 */
export function pluginConfigWithField(
  values: JsonObjectOutput,
  fieldName: string,
  value: unknown,
): JsonObjectOutput {
  const rest = Object.fromEntries(
    Object.entries(values).filter(([key]) => key !== fieldName),
  );
  return value === undefined ? rest : { ...rest, [fieldName]: value };
}

/**
 * How the entries of one declared inheritance unit read at this scope: the ones
 * it set, the ones reaching it from an ancestor, and the ones it stated do not
 * apply. A removed entry leaves the inherited group, because the statement is
 * what the scope holds about it.
 */
export type PluginConfigEntryGroups = Readonly<{
  local: readonly PluginConfigEntry[];
  inherited: readonly Readonly<{ entry: PluginConfigEntry; scope: OwnerScopeKind; contextOrigin: ContextRevisionOutput | null }>[];
  removed: readonly string[];
}>;

export function pluginConfigEntryGroups(
  view: PluginConfigOriginView,
  effectiveEntries: readonly PluginConfigEntry[],
  fieldName: string,
): PluginConfigEntryGroups {
  const identityKey = pluginConfigIdentityKey(view, fieldName);
  if (identityKey === null) {
    throw new Error(
      `pluginConfigEntryGroups: field_name="${fieldName}" is not a declared `
      + "inheritance unit, so it has no addressable entries",
    );
  }
  const removed = pluginConfigRemovedEntryKeys(view, fieldName);
  const local = pluginConfigEntries(view.local_values, fieldName, identityKey);
  const inherited = effectiveEntries.flatMap((entry) => {
    const entryKey = String(entry[identityKey]);
    if (removed.includes(entryKey)) {
      return [];
    }
    const origin = pluginConfigValueOrigin(view, fieldName, entryKey);
    return origin.kind === "inherited" ? [{ entry, scope: origin.scope, contextOrigin: origin.contextOrigin }] : [];
  });
  return { inherited, local, removed };
}
