import type { DashboardChannelOutput } from "@/generated/ui/schemas";

// A pending request blocks a Task until it is answered, and is cleared by acting
// rather than by looking — so promoting it cannot make a row move under the
// pointer that is reading it. Unread deliberately earns no promotion for exactly
// that reason: it clears by being read.
function railRank(channel: DashboardChannelOutput): number {
  return (channel.pending_request_count ?? 0) > 0 ? 0 : 1;
}

function lastActivity(channel: DashboardChannelOutput): number {
  return channel.last_at ?? channel.created_at;
}

export function orderChannelsForRail(channels: readonly DashboardChannelOutput[]): DashboardChannelOutput[] {
  return [...channels].sort((left, right) => {
    const byRank = railRank(left) - railRank(right);
    if (byRank !== 0) {
      return byRank;
    }
    const byRecency = lastActivity(right) - lastActivity(left);
    if (byRecency !== 0) {
      return byRecency;
    }
    // Two Channels can share a timestamp; ordering them by identity keeps the
    // rail from reshuffling equal rows between renders.
    return left.channel_id.localeCompare(right.channel_id);
  });
}
