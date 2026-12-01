import type { DashboardChannelOutput } from "@/generated/ui/schemas";

function normalizedText(value: string): string {
  return value.trim().toLowerCase();
}

export function channelTitle(channel: DashboardChannelOutput): string {
  const name = channel.name ?? "";
  if (name.trim() !== "") {
    return name;
  }
  return "Untitled channel";
}

export function filterChannels(
  channels: DashboardChannelOutput[],
  rawQuery: string,
): DashboardChannelOutput[] {
  const query = normalizedText(rawQuery);
  if (query.length === 0) {
    return channels;
  }
  return channels.filter((channel) => {
    const haystack = [
      channel.channel_id,
      channel.name ?? "",
      (channel.source_context_ids ?? []).join(" "),
      channelTitle(channel),
      ...(channel.members ?? []).map((member) => member.name ?? ""),
      ...(channel.members ?? []).map((member) => member.endpoint_id),
    ]
      .map(normalizedText)
      .join("\n");
    return haystack.includes(query);
  });
}
