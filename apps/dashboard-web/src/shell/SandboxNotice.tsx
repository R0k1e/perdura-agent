import { Cluster, Grid } from "@/primitives/StyleUtilities";
import { ShieldWarning } from "@phosphor-icons/react";
import type { DashboardSandboxView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";

/**
 * A quiet, persistent line while this Host runs Tasks without an OS sandbox:
 * one sentence and, when preparation enables it, the command. A sandboxed Host
 * shows nothing.
 */
const PREPARE_SYSTEM_COMMAND = "./scripts/install.sh --prepare-system";

export function SandboxNotice({ sandbox }: { sandbox: DashboardSandboxView | undefined }) {
  const clipboard = useCopyToClipboard();
  // The contract states an omitted state as available.
  const state = sandbox?.state ?? "available";
  if (sandbox === undefined || state === "available") return null;
  const unavailable = state === "degraded";
  const command = unavailable ? sandbox.command ?? PREPARE_SYSTEM_COMMAND : sandbox.command ?? null;
  const sentence = unavailable
    ? "shell.sandboxNotice.noSystemSandbox"
    : state === "unsandboxed"
      ? "shell.sandboxNotice.fullAccess"
      : sandbox.requires_sudo
        ? "shell.sandboxNotice.enableWithSudo"
        : "shell.sandboxNotice.enable";
  return <Grid columns="implicit" gap="tight" className="perdura-text-supporting sandbox-notice" role="note" data-sandbox-state={state}>
    <p><ShieldWarning aria-hidden="true" size={14} />{t(sentence)}</p>
    {command === null ? null : <Cluster wrap="nowrap" gap="tight" className="sandbox-notice-command">
      <code>{command}</code>
      <Button variant="ghost" size="sm" onClick={() => clipboard.copy(command)}>{t(clipboard.copied ? "shell.sandboxNotice.copied" : "shell.sandboxNotice.copy")}</Button>
    </Cluster>}
  </Grid>;
}
