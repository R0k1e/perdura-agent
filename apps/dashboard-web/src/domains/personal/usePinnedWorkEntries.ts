import { useQueries } from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useAppServices } from "@/app/providers";
import { useWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { contextDirectoryQueryOptions, personalContextQueryOptions } from "./contextQueries";
import { presentedDirectoryStatus, presentedStatusTone } from "./AgentStatusLine";
import { t } from "@/infra/i18n/t";
import type { PinnedWorkEntry } from "./PersonalSidebar";

export function usePinnedWorkEntries(): readonly PinnedWorkEntry[] {
  const { pins } = useWorkDirectoryPreferences();
  const { connectionBook } = useClientConnectionState();
  const { clientFor } = useAppServices();
  const pinnedConnectionIds = new Set(pins.map((pin) => pin.connectionId));
  const connections = connectionBook.entries.filter((connection) => pinnedConnectionIds.has(connection.id));
  const directories = useQueries({ queries: connections.map((connection) => contextDirectoryQueryOptions(clientFor(connection.apiBaseUrl), connection.id)) });
  const personalContexts = useQueries({ queries: connections.map((connection) => personalContextQueryOptions(clientFor(connection.apiBaseUrl), connection.id)) });
  const workPins = pins.filter((pin) => {
    const index = connections.findIndex((connection) => connection.id === pin.connectionId);
    return index < 0 || (directories[index]?.data?.items.find(item => item.context_id === pin.contextId)?.lifecycle !== "closed" && personalContexts[index]?.isSuccess === true && personalContexts[index].data.context_id !== pin.contextId);
  });
  return workPins.map((pin) => {
    const index = connections.findIndex((connection) => connection.id === pin.connectionId);
    const directory = index < 0 ? undefined : directories[index];
    const owner = directory?.isSuccess ? directory.data.items.find((item) => item.context_id === pin.contextId) : undefined;
    const available = owner !== undefined && owner.availability === "available";
    const status = available ? presentedDirectoryStatus(owner) : null;
    const tone = status === null ? "neutral" : presentedStatusTone(status.state);
    const statusLabel = status === null ? t("personal.agentStatus.unavailable") : status.label;
    return { ...pin, tone, statusLabel, unavailable: owner?.availability !== "available", observedTitle: owner?.title ?? null, title: owner?.title ?? t("personal.unknownWorkSource") };
  });
}
