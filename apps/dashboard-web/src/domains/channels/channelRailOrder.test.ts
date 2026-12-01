import { describe, expect, it } from "vitest";
import type { DashboardChannelOutput } from "@/generated/ui/schemas";
import { orderChannelsForRail } from "./channelRailOrder";

function channel(overrides: Partial<DashboardChannelOutput> & { channel_id: string }): DashboardChannelOutput {
  return {
    created_at: 0,
    has_active_run: true,
    is_default: false,
    last_at: null,
    member_count: 0,
    members: [],
    message_count: 0,
    name: overrides.channel_id,
    pending_request_count: 0,
    source_context_ids: [],
    unread_count: 0,
    ...overrides,
  };
}

describe("channel rail order", () => {
  it("puts the most recent conversation first", () => {
    const ordered = orderChannelsForRail([
      channel({ channel_id: "a", last_at: 300 }),
      channel({ channel_id: "b", last_at: 900 }),
      channel({ channel_id: "c", last_at: 600 }),
    ]);

    expect(ordered.map((item) => item.channel_id)).toEqual(["b", "c", "a"]);
  });

  // Unread clears by being read. Ordering on it would move the row out from under
  // the pointer at the exact moment it is clicked.
  it("does not reorder a channel because it has unread", () => {
    const ordered = orderChannelsForRail([
      channel({ channel_id: "a", last_at: 900, unread_count: 0 }),
      channel({ channel_id: "b", last_at: 300, unread_count: 5 }),
    ]);

    expect(ordered.map((item) => item.channel_id)).toEqual(["a", "b"]);
  });

  // A pending request blocks a Task and is cleared by answering, not by looking.
  it("promotes a channel holding a pending request above a more recent one", () => {
    const ordered = orderChannelsForRail([
      channel({ channel_id: "a", last_at: 900 }),
      channel({ channel_id: "b", last_at: 100, pending_request_count: 1 }),
    ]);

    expect(ordered.map((item) => item.channel_id)).toEqual(["b", "a"]);
  });

  it("orders equal timestamps stably rather than by input order", () => {
    const forward = orderChannelsForRail([
      channel({ channel_id: "a", last_at: 100 }),
      channel({ channel_id: "b", last_at: 100 }),
    ]);
    const reversed = orderChannelsForRail([
      channel({ channel_id: "b", last_at: 100 }),
      channel({ channel_id: "a", last_at: 100 }),
    ]);

    expect(forward.map((item) => item.channel_id)).toEqual(
      reversed.map((item) => item.channel_id),
    );
  });

  it("falls back to creation time for a channel that never spoke", () => {
    const ordered = orderChannelsForRail([
      channel({ channel_id: "a", created_at: 100, last_at: null }),
      channel({ channel_id: "b", created_at: 900, last_at: null }),
    ]);

    expect(ordered.map((item) => item.channel_id)).toEqual(["b", "a"]);
  });
});
