import { t } from "@/infra/i18n/t";

export function resolveInstanceStatusDisplay(input: {
  readonly connectionName: string;
  readonly connected: boolean;
}) {
  return {
    connectionName: input.connectionName,
    connectionLabel: input.connected
      ? t("shell.sidebarNav.instanceStatusConnected")
      : t("shell.sidebarNav.instanceStatusNotRunning"),
  };
}
