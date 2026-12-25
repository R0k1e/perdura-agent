import { z } from "zod";
import type { DashboardScopedSettingsDocumentView, ScopedSettingsPatch } from "@/generated/ui/schemas";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import { isRecord } from "./scopedFieldMetadata";

export type DraftRecord = Record<string, unknown>;

export function getByPath(source: DraftRecord, path: string): unknown {
  return path.split(".").reduce<unknown>((node, key) => {
    return isRecord(node) ? node[key] : undefined;
  }, source);
}

export function setByPath(source: DraftRecord, path: string, value: unknown): DraftRecord {
  const [head, ...rest] = path.split(".");
  if (rest.length === 0) {
    return { ...source, [head]: value };
  }
  const child = source[head];
  const childRecord = isRecord(child) ? child : {};
  return { ...source, [head]: setByPath(childRecord, rest.join("."), value) };
}

export function scopedSettingsDocumentMatchesTarget(document: DashboardScopedSettingsDocumentView, target: ScopedSettingsTarget): boolean {
  if (document.scope !== target.scope) return false;
  return target.scope === "instance" ? document.context_id == null && document.inference_id == null : document.context_id === target.contextId && (document.inference_id ?? null) === target.inferenceId;
}

export function buildScopedSettingsDraft(
  document: DashboardScopedSettingsDocumentView,
  fieldKeys: readonly string[],
): DraftRecord {
  let draft: DraftRecord = {};
  const visibleFields = new Set(fieldKeys);
  for (const field of document.fields) {
    if (!visibleFields.has(field.key)) {
      continue;
    }
    draft = setByPath(draft, field.key, field.local_value);
  }
  return draft;
}

// Field keys are the patch's own paths, and the Host alone judges the values.
const patchShape = z.custom<ScopedSettingsPatch>();

/** What this scope would state after the edits: the edited keys and nothing else. */
export function scopedSettingsPatch(draft: DraftRecord, editedKeys: Iterable<string>): ScopedSettingsPatch {
  let patch: DraftRecord = {};
  for (const key of editedKeys) patch = setByPath(patch, key, getByPath(draft, key));
  return patchShape.parse(patch);
}
