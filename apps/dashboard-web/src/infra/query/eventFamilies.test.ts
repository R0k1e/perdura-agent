import { describe, expect, it } from "vitest";
import { DashboardQueryFamily } from "@/generated/ui/schemas";
import { FAMILY_READS, readIsChangedBy, readKind, readsOfFamilies } from "./eventFamilies";
import { queryKeys } from "./keys";

const contextReads = {
  detail: queryKeys.contextDetail("c", "x"),
  state: queryKeys.contextState("c", "x"),
  lifecycle: queryKeys.contextLifecycle("c", "x"),
  memory: queryKeys.contextMemory("c", "x"),
  events: queryKeys.contextEvents("c", "x"),
  progress: queryKeys.contextProgress("c", "x"),
  summary: queryKeys.contextSummary("c", "x"),
  files: queryKeys.contextFileTree("c", "x", null, "workspace", ""),
  results: queryKeys.contextResults("c", "x"),
  workspaceResults: queryKeys.workspaceResults("c", "x"),
  resource: queryKeys.contextResource("c", "x", "r"),
  result: queryKeys.contextResult("c", "x", "s"),
  history: queryKeys.contextHistory("c", "x"),
  applications: queryKeys.contextApplications("c", "x", null),
  conversation: queryKeys.contextConversation("c", "x", null),
  inferences: queryKeys.contextInferences("c", "x"),
  inference: queryKeys.contextInference("c", "x", "inference"),
  codeRun: queryKeys.contextCodeRun("c", "x", "code_run"),
  codeRuns: queryKeys.contextCodeRuns("c", "x"),
  namespace: queryKeys.contextNamespace("c", "x"),
  channels: queryKeys.contextChannels("c", "x"),
  channelMessages: queryKeys.channelMessages("c", "x", "ch"),
  channelActivity: queryKeys.channelActivity("c", "x", "ch"),
  plugins: queryKeys.contextPlugins("c", "x", null),
  pluginConfiguration: queryKeys.contextPluginConfiguration("c", "x", null, "p"),
  activity: queryKeys.contextActivity("c", "x", "all", "all"),
  directory: queryKeys.contextDirectory("c"),
  personal: queryKeys.personalContext("c"),
  attention: queryKeys.contextAttention("c"),
  receiptPeriod: queryKeys.receiptPeriod("c"),
  globalActivity: queryKeys.globalActivity("c", "all", "all", 20),
  usage: queryKeys.observabilityUsage("c", "x", null),
  messageHistory: queryKeys.recordedMessageHistory("c", "x"),
  settings: queryKeys.scopedSettingsDocument("c", "context", "x", null),
};

describe("the event family table", () => {
  it("lists every family the server names", () => {
    expect(Object.keys(FAMILY_READS).sort()).toEqual([...DashboardQueryFamily.options].sort());
  });

  it("places every Context-owned read under a family, so none is refetched only by default", () => {
    const listed = readsOfFamilies(DashboardQueryFamily.options.filter((family) => family !== "backend"));
    for (const [name, key] of Object.entries(contextReads)) {
      expect(readKind(key), name).toBeDefined();
      expect(listed?.has(readKind(key) ?? ""), `${name} (${readKind(key)})`).toBe(true);
    }
  });

  it("changes a read only through the families that list its kind", () => {
    const files = readsOfFamilies(["files"]);
    expect(readIsChangedBy(contextReads.files, "c", files)).toBe(true);
    expect(readIsChangedBy(contextReads.progress, "c", files)).toBe(false);
    expect(readIsChangedBy(contextReads.directory, "c", files)).toBe(false);
    expect(readIsChangedBy(contextReads.channelActivity, "c", readsOfFamilies(["code_runs"]))).toBe(true);
    expect(readIsChangedBy(contextReads.channelActivity, "c", readsOfFamilies(["conversation"]))).toBe(true);
    expect(readIsChangedBy(contextReads.channelActivity, "c", files)).toBe(false);
  });

  it("treats a family the table lacks, or none, as every read", () => {
    expect(readsOfFamilies(["a_family_the_table_lacks"])).toBeNull();
    expect(readsOfFamilies(["files", "a_family_the_table_lacks"])).toBeNull();
    expect(readsOfFamilies([])).toBeNull();
    expect(readIsChangedBy(contextReads.progress, "c", null)).toBe(true);
  });
});
