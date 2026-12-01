import { describe, expect, it } from "vitest";
import type { DashboardChannelOutput } from "@/generated/ui/schemas";
import { channelTitle, filterChannels } from "./channelSearch";

function channel(overrides: Partial<DashboardChannelOutput>): DashboardChannelOutput {
  return {
    has_active_run: false, unread_count: 0, pending_request_count: 0,
    channel_id: "channel-1",
    name: "",
    members: [
      { endpoint_id: "im:dashboard:default:task-a", endpoint_kind: "im", is_user: true, name: "Operator", context_id: null },
      { endpoint_id: "task:task-a", endpoint_kind: "task", is_user: false, name: "Planner", context_id: "task-a" },
    ],
    member_count: 2,
    created_at: 100,
    message_count: 4,
    is_default: false,
    source_context_ids: ["task-a"],
    ...overrides,
  };
}

describe("channelTitle", () => {
  it("prefers the explicit channel name", () => {
    expect(channelTitle(channel({ name: "Launch thread" }))).toBe("Launch thread");
  });

  it("uses a neutral label when no explicit name exists", () => {
    expect(channelTitle(channel({}))).toBe("Untitled channel");
  });
});

describe("filterChannels", () => {
  const channels = [
    channel({ channel_id: "channel:planner", name: "Planner thread" }),
    channel({
      channel_id: "broadcast:ops",
      name: "",
      members: [
        { endpoint_id: "im:dashboard:default:task-a", endpoint_kind: "im", is_user: true, name: "Operator", context_id: null },
        { endpoint_id: "ops", endpoint_kind: "im", is_user: false, name: "Ops Relay", context_id: null },
      ],
      source_context_ids: ["task-ops"],
    }),
  ];

  it("matches title, member name, and source task ids", () => {
    expect(filterChannels(channels, "planner")).toHaveLength(1);
    expect(filterChannels(channels, "ops relay")).toHaveLength(1);
    expect(filterChannels(channels, "task-ops")).toHaveLength(1);
  });

  it("returns all channels for an empty query", () => {
    expect(filterChannels(channels, "   ")).toHaveLength(2);
  });
});
