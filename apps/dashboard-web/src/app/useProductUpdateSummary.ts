import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { productUpdateSummaryUiApiV1ProductUpdateSummaryGet } from "@/generated/ui/client";
import { queryKeys } from "@/infra/query/keys";

export function useProductUpdateSummary() {
  const { api, runtime } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  return useQuery({
    enabled: activeConnection !== null,
    queryKey: queryKeys.productUpdateSummary(activeConnection?.id ?? "inactive", runtime.mode),
    queryFn: ({ signal }) =>
      productUpdateSummaryUiApiV1ProductUpdateSummaryGet(
        { surface_kind: runtime.mode },
        { signal },
        api.fetch,
      ),
    staleTime: 60_000,
  });
}
