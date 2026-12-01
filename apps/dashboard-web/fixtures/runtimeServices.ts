import { z } from "zod";
import { createQueryClient } from "@/infra/query/client";
import type { PlatformRuntime } from "@/infra/platform/runtime";
import { fixtureApi, subscribeFixtureChanges } from "./transport";
const queryClient = createQueryClient();
const runtime: PlatformRuntime = { mode: "web-browser", openExternal: url => { window.open(url, "_blank", "noopener"); } };
subscribeFixtureChanges(() => { void queryClient.invalidateQueries(); });
// The generated client parses every response at its real boundary; a fixture response it rejects is a fixture error, not a rendered failure.
const reportRejected = (error: unknown, operation: unknown) => { if (error instanceof z.ZodError) console.error(`Fixture response for ${JSON.stringify(operation)} does not match the generated Dashboard schema:\n${z.prettifyError(error)}`); };
queryClient.getQueryCache().subscribe(event => { if (event.type === "updated" && event.action.type === "error") reportRejected(event.action.error, event.query.queryKey); });
queryClient.getMutationCache().subscribe(event => { if (event.type === "updated" && event.action.type === "error") reportRejected(event.action.error, event.mutation.options.mutationKey ?? "mutation"); });
const clientRegistry = { clientFor: () => fixtureApi };
export function getRuntimeServices() { return { runtime, clientRegistry, queryClient }; }
export async function getActiveClient() { return fixtureApi; }
export async function getActiveConnection() { return { id: "local", label: "Fixture", kind: "local", apiBaseUrl: "" }; }
