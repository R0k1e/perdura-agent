// @vitest-environment jsdom
import { expect, it } from "vitest";

it("validates the trigger-presentation documents at the generated boundary", async () => {
  window.history.replaceState(null, "", "/?fixture=trigger-presentation");
  const transport = await import("../../../fixtures/transport");
  const response = await transport.fixtureApi.fetch("/ui-api/v1/contexts/supplier/events");
  const events = await response.json();
  expect(events.map((event: { event_id: string }) => event.event_id)).toEqual([
    "morning-export",
    "operator-replies",
    "overnight-cron",
    "stopped-digest",
    "weekly-limit",
    "failed-instruction",
    "inbox-check",
  ]);
  const activity = await transport.fixtureApi.fetch("/ui-api/v1/contexts/supplier/events/activity?event_id=failed-instruction");
  const fires = await activity.json();
  expect(fires[0].outcome).toBe("failed");
  expect(fires[0].execution.kind).toBe("code");
  expect(fires[0].execution.phase).toBe("settled");
  const delivered = await transport.fixtureApi.fetch("/ui-api/v1/contexts/supplier/events/activity?event_id=overnight-cron");
  const messages = await delivered.json();
  expect(messages.every((item: { outcome: null }) => item.outcome === null)).toBe(true);
});
