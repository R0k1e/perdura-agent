import { Cluster } from "@/primitives/StyleUtilities";
import { z } from "zod";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { ApiError } from "@/infra/platform/apiError";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { useContextTitle } from "./contextQueries";

const cause = z.enum(["definition_pin_unavailable", "parent_unavailable", "owner_failed", "being_created"]);
export type ContextUnavailableCauseKind = z.infer<typeof cause>;
const ownerFailure = z.enum(["records_invalid", "store_failed", "store_not_opened", "open_files_exhausted", "memory_exhausted", "disk_full", "other"]);
export type ContextOwnerFailureKind = z.infer<typeof ownerFailure>;
/** Nothing is known to be damaged: Perdura tries the workspace again by itself. */
const triedAgain: ReadonlySet<ContextOwnerFailureKind> = new Set<ContextOwnerFailureKind>(["store_not_opened", "open_files_exhausted", "memory_exhausted", "disk_full"]);

/** Which owner cannot open, why, what failed for an owner failure, and the Plugin packages a missing-package cause names. */
export type UnavailableOwner = { contextId: string; cause: ContextUnavailableCauseKind; failure: ContextOwnerFailureKind | null; plugins: readonly string[] };

const unavailableProblem = z.object({ context_id: z.string().min(1), cause, failure: ownerFailure.optional(), plugins: z.array(z.string()) });

/** The typed cause a 503 problem states for the owner it names. */
export function unavailableOwner(failure: unknown): UnavailableOwner | null {
  if (!(failure instanceof ApiError) || failure.failure.kind !== "problem" || failure.failure.problem.code !== "unavailable") return null;
  const detail = unavailableProblem.safeParse(failure.failure.problem.detail);
  return detail.success ? { contextId: detail.data.context_id, cause: detail.data.cause, failure: detail.data.failure ?? null, plugins: detail.data.plugins } : null;
}

/**
 * States which workspace is down and why, with the one action that helps:
 * a missing package is repaired in Plugins, a parent failure is read on the
 * parent, and an owner failure, which stays down for the Host's lifetime
 * whatever is retried, opens again when Perdura restarts. One whose store was
 * only refused for now opens by itself.
 * `observedTitle` is the title the caller already read for `contextId`.
 */
export function ContextUnavailableCause({ connectionId, contextId, owner, observedTitle }: { connectionId: string; contextId: string; owner: UnavailableOwner; observedTitle?: string | null }) {
  const title = useContextTitle();
  const { openPlugin, openContext } = useWorkspaceNavigation();
  const workspace = title(connectionId, contextId, observedTitle);
  const plugins = owner.plugins.join(", ");
  if (owner.cause === "parent_unavailable" || owner.contextId !== contextId) {
    const parent = title(connectionId, owner.contextId);
    return <Cluster as="p" align="baseline" gap="normal" className="context-unavailable-cause">{t("personal.unavailableCause.parent", { workspace, parent })}
      <Button variant="link" size="sm" onClick={() => openContext({ connectionId, contextId: owner.contextId, inferenceId: null })}>{t("personal.unavailableCause.openParent", { parent })}</Button></Cluster>;
  }
  if (owner.cause === "definition_pin_unavailable") {
    return <Cluster as="p" align="baseline" gap="normal" className="context-unavailable-cause">{t("personal.unavailableCause.packageMissing", { workspace, plugins })}
      {owner.plugins[0] === undefined ? null : <Button variant="link" size="sm" onClick={() => openPlugin(owner.plugins[0]!)}>{t("personal.unavailableCause.openPlugins")}</Button>}</Cluster>;
  }
  if (owner.cause === "being_created") return <p className="context-unavailable-cause">{t("personal.unavailableCause.beingCreated", { workspace })}</p>;
  return <Cluster as="p" align="baseline" gap="normal" className="context-unavailable-cause">{t(`personal.unavailableCause.ownerFailed.${owner.failure ?? "other"}`, { workspace })}
    <span>{t(owner.failure !== null && triedAgain.has(owner.failure) ? "personal.unavailableCause.triedAgain" : "personal.unavailableCause.restart")}</span></Cluster>;
}
