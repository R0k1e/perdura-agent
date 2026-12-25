import { useQuery } from "@tanstack/react-query";
import type { PropsWithChildren, ReactNode } from "react";
import type { QueryKey } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import { useAppServices } from "./providers";
import { checkHealthUiApiV1HealthCheckPost } from "@/generated/ui/client";
import type { DashboardHealthReportView } from "@/generated/ui/schemas";

/**
 * When the gate lets its children render. A remote backend is admitted only when
 * it reports healthy. The desktop app's own Runtime is admitted as soon as it
 * answers: a fresh instance reports failed only because setup has not run yet,
 * and the Dashboard's setup flow is what resolves that.
 */
export type RuntimeHealthGateOpensWhen = "healthy" | "answered";

type RuntimeHealthGateProps = PropsWithChildren<{
  opensWhen: RuntimeHealthGateOpensWhen;
  queryKey: QueryKey;
  /** A count of retries, or `true` to keep retrying until the caller stops rendering the gate. */
  retry: number | true;
  retryDelay: number;
  renderLoading: (apiRootUrl: string) => ReactNode;
  renderFailure: (args: {
    apiRootUrl: string;
    failure: unknown;
    refetch: () => void;
    report: DashboardHealthReportView | undefined;
  }) => ReactNode;
}>;

export function RuntimeHealthGate({
  children,
  opensWhen,
  queryKey,
  renderFailure,
  renderLoading,
  retry,
  retryDelay,
}: RuntimeHealthGateProps) {
  const { api } = useAppServices();

  const healthQuery = useQuery({
    queryKey,
    queryFn: () =>
      checkHealthUiApiV1HealthCheckPost({ profile: "startup" }, undefined, api.fetch),
    retry,
    retryDelay,
  });

  if (healthQuery.isPending) {
    return <>{renderLoading(api.rootUrl())}</>;
  }

  const report = healthQuery.data;
  if (
    healthQuery.isError ||
    report === undefined ||
    (opensWhen === "healthy" && report.status !== "ok")
  ) {
    return (
      <>
        {renderFailure({
          apiRootUrl: api.rootUrl(),
          failure:
            healthQuery.error ?? t("app.runtimeHealthGate.diagnosticsUnavailable"),
          refetch: () => void healthQuery.refetch(),
          report,
        })}
      </>
    );
  }

  return <>{children}</>;
}
