import type { ScopedSettingsPatch } from "@/generated/ui/schemas";
import type { QueryClient } from "@tanstack/react-query";

function mergeSection<T extends object>(previous: T | null | undefined, next: T | null | undefined): T | null | undefined {
  return next === undefined ? previous : next === null ? null : { ...previous, ...next };
}

/** Both changes; where they set the same field, the next one. */
export function mergePatches(previous: ScopedSettingsPatch, next: ScopedSettingsPatch): ScopedSettingsPatch {
  const revoked = [...previous.revoke_always_allow ?? [], ...next.revoke_always_allow ?? []];
  return {
    diagnostics: mergeSection(previous.diagnostics, next.diagnostics),
    execution: mergeSection(previous.execution, next.execution),
    models: mergeSection(previous.models, next.models),
    notifications: mergeSection(previous.notifications, next.notifications),
    profile: mergeSection(previous.profile, next.profile),
    // Each removal names one entry; a later one does not replace it.
    ...(revoked.length > 0 ? { revoke_always_allow: revoked } : {}),
  };
}

type PendingSave = {
  patch: ScopedSettingsPatch;
  revision: number | null;
  write: SettingsWriter;
  waiters: { resolve: () => void; reject: (failure: unknown) => void }[];
};
type SettingsWriter = (patch: ScopedSettingsPatch, revision: number | null) => Promise<number | null>;

/** One scope owns its in-flight write and the latest committed intent for each field. */
function createScopedSettingsSaveQueue(onIdle: () => void) {
  let running = false;
  let active: PendingSave | null = null;
  let blocked: { failure: unknown } | null = null;
  const acknowledgedRevisions = new Map<number, number>();
  function admittedRevision(observed: number | null) {
    return observed === null ? null : acknowledgedRevisions.get(observed) ?? observed;
  }
  const queue: { pending: PendingSave | null } = { pending: null };
  function takePending() {
    const dispatched = queue.pending;
    queue.pending = null;
    return dispatched;
  }

  async function drain() {
    if (running) return;
    running = true;
    try {
      while (true) {
        const dispatched = takePending();
        if (dispatched === null) break;
        active = dispatched;
        try {
          const expectedRevision = admittedRevision(dispatched.revision);
          const revision = await dispatched.write(dispatched.patch, expectedRevision);
          if (expectedRevision !== null && revision !== null) {
            for (const [observed, acknowledged] of acknowledgedRevisions) {
              if (acknowledged === expectedRevision) acknowledgedRevisions.set(observed, revision);
            }
            acknowledgedRevisions.set(expectedRevision, revision);
          }
          dispatched.waiters.forEach(({ resolve }) => resolve());
        } catch (failure) {
          blocked = { failure };
          dispatched.waiters.forEach(({ reject }) => reject(failure));
          takePending()?.waiters.forEach(({ reject }) => reject(failure));
        }
      }
    } finally {
      running = false;
      active = null;
      onIdle();
    }
  }

  const save = (patch: ScopedSettingsPatch, revision: number | null, write: SettingsWriter): Promise<void> => new Promise((resolve, reject) => {
    if (blocked !== null) { reject(blocked.failure); return; }
    if (queue.pending === null && active !== null && admittedRevision(active.revision) === admittedRevision(revision) && JSON.stringify(active.patch) === JSON.stringify(patch)) {
      active.waiters.push({ resolve, reject });
      return;
    }
    const pendingRevision = queue.pending?.revision ?? revision;
    queue.pending = { patch: queue.pending === null ? patch : mergePatches(queue.pending.patch, patch), revision: pendingRevision === null || revision === null ? null : Math.min(pendingRevision, revision), write: queue.pending?.write ?? write, waiters: [...(queue.pending?.waiters ?? []), { resolve, reject }] };
    void drain();
  });
  return { save, resetFailure: () => { blocked = null; }, isIdle: () => !running };
}

type ScopeSaveOwner = { queue: ReturnType<typeof createScopedSettingsSaveQueue>; editors: number };
const scopeOwners = new WeakMap<QueryClient, Map<string, ScopeSaveOwner>>();

/** The handle publishes no owner until a committed editor retains it or a save starts. */
export function createScopedSettingsSaveQueueOwner(client: QueryClient, scope: string, write: SettingsWriter) {
  let retained: ScopeSaveOwner | null = null;
  function releaseIdle(owner: ScopeSaveOwner) {
    if (owner.editors !== 0 || !owner.queue.isIdle()) return;
    const scopes = scopeOwners.get(client);
    if (scopes?.get(scope) !== owner) return;
    scopes.delete(scope);
    if (scopes.size === 0) scopeOwners.delete(client);
  }
  function acquire() {
    const scopes = scopeOwners.get(client) ?? new Map<string, ScopeSaveOwner>();
    const existing = scopes.get(scope);
    if (existing !== undefined) return existing;
    const created: ScopeSaveOwner = { editors: 0, queue: createScopedSettingsSaveQueue(() => releaseIdle(created)) };
    scopes.set(scope, created);
    scopeOwners.set(client, scopes);
    return created;
  }
  return {
    retain() {
      if (retained !== null) return;
      retained = acquire();
      retained.editors += 1;
    },
    release() {
      if (retained === null) return;
      const previous = retained;
      retained = null;
      previous.editors -= 1;
      // Child cleanup may still commit its final draft during this same unmount.
      queueMicrotask(() => releaseIdle(previous));
    },
    save: (patch: ScopedSettingsPatch, revision: number | null) => (retained ?? acquire()).queue.save(patch, revision, write),
    resetFailure: () => (retained ?? scopeOwners.get(client)?.get(scope))?.queue.resetFailure(),
  };
}
