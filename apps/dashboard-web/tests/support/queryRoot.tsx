import { notifyManager, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { createQueryClient } from "@/infra/query/client";

// `act` waits for microtasks, not for the timer the library reports through.
notifyManager.setScheduler(queueMicrotask);

/** A React root whose tree can read queries, with a cache of its own. */
export function createQueryRoot(container: Element) {
  const root = createRoot(container);
  const client = createQueryClient();
  return {
    render: (node: ReactNode) => root.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>),
    unmount: () => root.unmount(),
  };
}
