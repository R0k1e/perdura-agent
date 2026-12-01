import {
  getActiveClient,
  getActiveConnection,
  getRuntimeServices,
} from "@/app/runtimeServices";
import {
  setupConfigQueryOptions,
  setupProviderOptionsCatalogQueryOptions,
} from "@/domains/setup/setupQueries";
import { setupStatusQueryOptions } from "@/domains/setup/setupStatusQuery";

// Warm the setup overlay's data before it opens. Lives on its own (not in the
// contribution registry) because the setup overlay is not a dashboard.
export async function preloadSetupOverlay(): Promise<void> {
  const { queryClient } = getRuntimeServices();
  const api = await getActiveClient();
  const activeConnection = await getActiveConnection();
  await Promise.all([
    queryClient.ensureQueryData(setupStatusQueryOptions(api, activeConnection?.id ?? "inactive")),
    queryClient.ensureQueryData(setupConfigQueryOptions(api, activeConnection?.id ?? "inactive")),
    queryClient.ensureQueryData(
      setupProviderOptionsCatalogQueryOptions(api, activeConnection?.id ?? "inactive"),
    ),
  ]);
}
