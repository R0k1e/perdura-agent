import { describe, expect, it } from "vitest";
import { queryKeys } from "./keys";

describe("task CodeRun Full Context query identity", () => {
  // The read is addressed by `number`, so two CodeRuns of one Task are two entries —
  // including a CodeRun the Timeline has not loaded, which has no CodeRun id to name.
  it("keeps two CodeRuns of one Task in distinct caches", () => {
    expect(
      queryKeys.taskCodeRunFullContext("connection-1", "job-1", "task-1", 4),
    ).not.toEqual(
      queryKeys.taskCodeRunFullContext("connection-1", "job-1", "task-1", 5),
    );
  });

  it("keeps duplicate JobIds on different Backends in distinct caches", () => {
    expect(queryKeys.jobLedger("backend-a", "job-1")).not.toEqual(
      queryKeys.jobLedger("backend-b", "job-1"),
    );
    expect(queryKeys.taskProcess("backend-a", "job-1", "task-1")).not.toEqual(
      queryKeys.taskProcess("backend-b", "job-1", "task-1"),
    );
    expect(queryKeys.dashboards("backend-a", "job-1", null)).not.toEqual(
      queryKeys.dashboards("backend-b", "job-1", null),
    );
  });

  it("keeps Job and Task dashboard contexts in distinct caches", () => {
    expect(queryKeys.dashboards("backend-a", "job-1", null)).not.toEqual(
      queryKeys.dashboards("backend-a", "job-1", "task-1"),
    );
    expect(queryKeys.dashboardsForJob("backend-a", "job-1")).toEqual([
      "dashboards",
      "backend-a",
      "job-1",
    ]);
  });
});

describe("Job-scope Timeline query identity", () => {
  // Both prefix keys exist purely for invalidateQueries's prefix matching,
  // never as a second cache identity anything is fetched under, so each must
  // be a true array prefix of every day-window entry it is meant to reach.
  it("keeps jobTimelineForJob a true prefix of every day-window jobTimeline entry", () => {
    const dayEntry = queryKeys.jobTimeline("backend-a", "job-1", 100, 200);
    const otherDayEntry = queryKeys.jobTimeline("backend-a", "job-1", 300, 400);
    const jobPrefix = queryKeys.jobTimelineForJob("backend-a", "job-1");

    expect(jobPrefix).toEqual(["jobs", "timeline", "backend-a", "job-1"]);
    expect(dayEntry.slice(0, jobPrefix.length)).toEqual(jobPrefix);
    expect(otherDayEntry.slice(0, jobPrefix.length)).toEqual(jobPrefix);
  });

  it("keeps jobTimelineForConnection a true prefix of every job's jobTimeline entries", () => {
    const jobOneEntry = queryKeys.jobTimeline("backend-a", "job-1", 100, 200);
    const jobTwoEntry = queryKeys.jobTimeline("backend-a", "job-2", 100, 200);
    const connectionPrefix = queryKeys.jobTimelineForConnection("backend-a");

    expect(connectionPrefix).toEqual(["jobs", "timeline", "backend-a"]);
    expect(jobOneEntry.slice(0, connectionPrefix.length)).toEqual(connectionPrefix);
    expect(jobTwoEntry.slice(0, connectionPrefix.length)).toEqual(connectionPrefix);
  });

  it("keeps a different Job's Timeline entries out of jobTimelineForJob's own prefix", () => {
    const otherJobEntry = queryKeys.jobTimeline("backend-a", "job-2", 100, 200);
    const jobPrefix = queryKeys.jobTimelineForJob("backend-a", "job-1");

    expect(otherJobEntry.slice(0, jobPrefix.length)).not.toEqual(jobPrefix);
  });

  it("keeps a different connection's Timeline entries out of jobTimelineForConnection's own prefix", () => {
    const otherConnectionEntry = queryKeys.jobTimeline("backend-b", "job-1", 100, 200);
    const connectionPrefix = queryKeys.jobTimelineForConnection("backend-a");

    expect(otherConnectionEntry.slice(0, connectionPrefix.length)).not.toEqual(
      connectionPrefix,
    );
  });
});
