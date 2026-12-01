import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useAppServices } from "@/app/providers";
import { scopedSettingsDocumentQueryOptions } from "@/infra/query/scopedSettingsDocumentQuery";
import { setPreferredTimeZone } from "@/primitives/timeFormat";

const USER_TIMEZONE_FIELD_KEY = "profile.user_timezone";

/**
 * The zone every rendered timestamp resolves in is a backend-persisted
 * preference, so nothing can honour it until the active connection's
 * Instance-scope settings document has been read. Shares the query key every
 * other reader of that document already uses, so it costs no extra request.
 *
 * A blank or absent value means "no preference": timestamps then resolve in
 * the viewer's own zone, which is what they did before this existed.
 */
export function PreferredTimeZoneSync(): null {
  usePreferredTimeZoneSync();
  return null;
}

function usePreferredTimeZoneSync(): void {
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  const connectionId = activeConnection?.id ?? null;
  const settingsQuery = useQuery({
    ...scopedSettingsDocumentQueryOptions(
      api,
      connectionId ?? "",
      { scope: "instance" },
    ),
    enabled: connectionId !== null,
  });
  const configuredZone = settingsQuery.data?.fields.find(
    (field) => field.key === USER_TIMEZONE_FIELD_KEY,
  )?.effective_value;
  useEffect(() => {
    if (typeof configuredZone !== "string" || configuredZone.trim().length === 0) {
      setPreferredTimeZone(null);
      return;
    }
    setPreferredTimeZone(configuredZone);
  }, [configuredZone]);
}
