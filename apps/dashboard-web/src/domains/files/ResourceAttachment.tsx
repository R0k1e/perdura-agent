import { useConnectionApi } from "@/app/useConnectionApi";
import { whenTruncated } from "@/primitives/tooltip";
import { Button } from "@/primitives/Button";
import { useFileOpen } from "./useFileOpen";

export function ResourceAttachment({ connectionId, contextId, resourceId, name, chip = false, unreadLabel, onOpened }: { connectionId: string; contextId: string; resourceId: string; name: string; chip?: boolean; unreadLabel?: string; onOpened?: () => void }) {
  const { api } = useConnectionApi(connectionId);
  const { openFile, dialog } = useFileOpen(api);
  return <><Button variant={chip ? "chip" : "link"} size="sm" disabled={api === null} onClick={(event) => {
    event.currentTarget.focus();
    if (api !== null) void openFile(api.url(`/ui-api/v1/contexts/${encodeURIComponent(contextId)}/resources/${encodeURIComponent(resourceId)}`), name, onOpened);
  }}>{chip ? <span className="wa-text-truncate" {...whenTruncated()}>{name}</span> : name}{unreadLabel === undefined ? null : <i className="unread-dot" role="img" aria-label={unreadLabel} />}</Button>{dialog}</>;
}
