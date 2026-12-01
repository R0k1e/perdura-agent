import type {
  DashboardContextWorkItemDetailView,
  DashboardWorkTransitionKind,
} from "@/generated/ui/schemas";
import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import { titleCase } from "./format";

/**
 * The kernel's `WorkPhase`, which is the single vocabulary every Work Item
 * surface groups by. A phase carries no waiting reason and no availability:
 * those refine the phase's wording (see `workItemPhaseLabel`) rather than
 * adding a second classification.
 */
export enum WorkItemBucket {
  Ready = "ready",
  Active = "active",
  Waiting = "waiting",
  Completed = "completed",
  Cancelled = "cancelled",
}

const BUCKET_BY_PHASE: Readonly<Record<string, WorkItemBucket>> = {
  ready: WorkItemBucket.Ready,
  active: WorkItemBucket.Active,
  waiting: WorkItemBucket.Waiting,
  completed: WorkItemBucket.Completed,
  cancelled: WorkItemBucket.Cancelled,
};

/**
 * The bucket a recorded phase belongs to, or null when the recording names a
 * phase this build does not know. Null is not folded into a neighbour: a Task
 * that finished and one that was cancelled must never read alike, and neither
 * may an unrecognised phase.
 */
export function workItemBucket(phase: string): WorkItemBucket | null {
  return BUCKET_BY_PHASE[phase.trim().toLowerCase()] ?? null;
}

export const WORK_ITEM_BUCKET_LABEL_KEYS: Readonly<Record<WorkItemBucket, TranslationKey>> = {
  [WorkItemBucket.Ready]: "workbench.taskCanvas.workPhaseReady",
  [WorkItemBucket.Active]: "workbench.taskCanvas.workPhaseActive",
  [WorkItemBucket.Waiting]: "workbench.taskCanvas.workPhaseWaiting",
  [WorkItemBucket.Completed]: "workbench.taskCanvas.workPhaseCompleted",
  [WorkItemBucket.Cancelled]: "workbench.taskCanvas.workPhaseCancelled",
};

// `WorkWaitKind` refines a waiting item: what it is waiting on.
const WAIT_KIND_KEYS: Readonly<Record<string, TranslationKey>> = {
  deadline: "workbench.taskCanvas.workPhaseWaitingDeadline",
  message: "workbench.taskCanvas.workPhaseWaitingMessage",
};

export type WorkItemPhaseFacts = {
  phase: string;
  wait: DashboardContextWorkItemDetailView["wait"];
};

/**
 * One phase chip's wording. Availability and wait kind are folded in here
 * because both answer the same question the phase already asks — what state is
 * this Work Item in — and a second chip would state it twice.
 */
export function workItemPhaseLabel(item: WorkItemPhaseFacts): string {
  const bucket = workItemBucket(item.phase);
  if (bucket === null) {
    return titleCase(item.phase);
  }
  if (bucket === WorkItemBucket.Waiting) {
    const refined = WAIT_KIND_KEYS[(item.wait?.wait.kind ?? "").trim().toLowerCase()];
    return t(refined ?? WORK_ITEM_BUCKET_LABEL_KEYS[bucket]);
  }
  return t(WORK_ITEM_BUCKET_LABEL_KEYS[bucket]);
}

/** Names each recorded Work transition for Step change rows. */
const WORK_TRANSITION_LABEL_KEYS: Readonly<Record<DashboardWorkTransitionKind, TranslationKey>> = {
  created: "workbench.taskCanvas.actionCreated",
  started: "workbench.taskCanvas.actionStarted",
  revised: "workbench.taskCanvas.actionRevised",
  completed: "workbench.taskCanvas.actionCompleted",
  cancelled: "workbench.taskCanvas.actionCancelled",
  ref_added: "workbench.taskCanvas.actionAdded",
  ref_removed: "workbench.taskCanvas.actionRemoved",
  dependency_added: "workbench.taskCanvas.actionAdded",
  dependency_removed: "workbench.taskCanvas.actionRemoved",
  wait_registered: "workbench.taskCanvas.actionWaitRegistered",
  wait_resolved: "workbench.taskCanvas.actionWaitResolved",
};

/**
 * One transition's own word, or the recorded value itself when this build
 * cannot name it — the same closed-vocabulary fallback `workItemBucket` and
 * `workRefRoleLabel` already use for a member outside what they know.
 */
export function workTransitionLabel(transition: string): string {
  const key =
    WORK_TRANSITION_LABEL_KEYS[
      transition.trim().toLowerCase() as DashboardWorkTransitionKind
    ];
  return key === undefined ? titleCase(transition) : t(key);
}
