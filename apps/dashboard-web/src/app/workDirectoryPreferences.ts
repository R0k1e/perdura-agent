import { useSyncExternalStore } from "react";
import { z } from "zod";

const WORK_DIRECTORY_PREFERENCES_KEY = "perdura.personal.work-pins";
const workContextSchema = z.object({ connectionId: z.string().min(1), contextId: z.string().min(1) });
const workDirectoryPreferencesSchema = z.object({
  version: z.literal(1),
  pins: z.array(workContextSchema),
});
export type WorkContextPreference = z.infer<typeof workContextSchema>;
export type WorkDirectoryPreferences = Readonly<{
  pins: readonly WorkContextPreference[];
}>;
type PreferenceStorageReader = Pick<Storage, "getItem">;
type PreferenceStorageWriter = Pick<Storage, "getItem" | "setItem">;
type StoredPreferences = Readonly<{
  preferences: WorkDirectoryPreferences;
  writable: boolean;
  extraFields: Readonly<Record<string, unknown>>;
}>;

const emptyPreferences: WorkDirectoryPreferences = { pins: [] };
const listeners = new Set<() => void>();
let currentPreferences: WorkDirectoryPreferences | undefined;
const serverPreferences = emptyPreferences;

function extrasFrom(value: Record<string, unknown>): Readonly<Record<string, unknown>> {
  return Object.fromEntries(Object.entries(value).filter(([key]) => key !== "version" && key !== "pins" && key !== "archivedContexts"));
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function readStoredPreferences(storage: PreferenceStorageReader): StoredPreferences {
  try {
    const raw = storage.getItem(WORK_DIRECTORY_PREFERENCES_KEY);
    if (raw === null) return { preferences: emptyPreferences, writable: true, extraFields: {} };
    const candidate: unknown = JSON.parse(raw);
    if (!isRecord(candidate)) return { preferences: emptyPreferences, writable: false, extraFields: {} };
    const current = workDirectoryPreferencesSchema.safeParse(candidate);
    if (current.success) {
      return {
        preferences: { pins: current.data.pins },
        writable: true,
        extraFields: extrasFrom(candidate),
      };
    }
    return { preferences: emptyPreferences, writable: false, extraFields: {} };
  } catch {
    return { preferences: emptyPreferences, writable: false, extraFields: {} };
  }
}

export function readWorkDirectoryPreferences(storage: PreferenceStorageReader): WorkDirectoryPreferences {
  return readStoredPreferences(storage).preferences;
}

export function writeWorkDirectoryPreferences(storage: PreferenceStorageWriter, preferences: WorkDirectoryPreferences): boolean {
  const current = readStoredPreferences(storage);
  if (!current.writable) return false;
  try {
    storage.setItem(WORK_DIRECTORY_PREFERENCES_KEY, JSON.stringify({
      ...current.extraFields,
      version: 1,
      pins: preferences.pins,
    }));
    return true;
  } catch {
    return false;
  }
}

export function isWorkPinned(pins: readonly WorkContextPreference[], target: WorkContextPreference): boolean {
  return pins.some((pin) => pin.connectionId === target.connectionId && pin.contextId === target.contextId);
}

export function toggleWorkPin(pins: readonly WorkContextPreference[], target: WorkContextPreference): readonly WorkContextPreference[] {
  return isWorkPinned(pins, target)
    ? pins.filter((pin) => pin.connectionId !== target.connectionId || pin.contextId !== target.contextId)
    : [...pins, target];
}

function snapshot(): WorkDirectoryPreferences {
  if (currentPreferences === undefined) {
    try { currentPreferences = readWorkDirectoryPreferences(window.localStorage); }
    catch { currentPreferences = emptyPreferences; }
  }
  return currentPreferences;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === WORK_DIRECTORY_PREFERENCES_KEY || event.key === null) {
      currentPreferences = undefined;
      listener();
    }
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

function updatePreferences(update: (preferences: WorkDirectoryPreferences) => WorkDirectoryPreferences): boolean {
  currentPreferences = update(snapshot());
  let persisted = false;
  try { persisted = writeWorkDirectoryPreferences(window.localStorage, currentPreferences); }
  catch { persisted = false; }
  listeners.forEach((listener) => listener());
  return persisted;
}

export function useWorkDirectoryPreferences() {
  const preferences = useSyncExternalStore(subscribe, snapshot, () => serverPreferences);
  return {
    ...preferences,
    removeDeletedPins(connectionId: string, contextIds: readonly string[]) {
      const deleted = new Set(contextIds);
      return updatePreferences((current) => ({ ...current, pins: current.pins.filter((pin) => pin.connectionId !== connectionId || !deleted.has(pin.contextId)) }));
    },
    togglePin(target: WorkContextPreference) {
      return updatePreferences((current) => ({ ...current, pins: toggleWorkPin(current.pins, target) }));
    },
  };
}
