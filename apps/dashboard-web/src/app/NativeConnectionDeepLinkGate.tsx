import {
  getCurrent,
  onOpenUrl,
} from "@tauri-apps/plugin-deep-link";
import type { UnlistenFn } from "@tauri-apps/api/event";
import {
  useEffect,
  useRef,
  useState,
  type PropsWithChildren,
} from "react";
import { useClientConnectionState } from "./clientConnectionState";
import type { ClientHostKind } from "./env";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { parseConnectionDeepLink } from "@/infra/platform/connectionLink";

export function NativeConnectionDeepLinkGate({
  children,
  mode,
}: PropsWithChildren<{ mode: ClientHostKind }>) {
  const { addRemoteConnection } = useClientConnectionState();
  const inFlightLinks = useRef(new Set<string>());
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    if (mode === "web-browser") {
      return () => undefined;
    }
    let disposed = false;
    let stopListening: UnlistenFn | null = null;

    async function consumeLinks(links: string[]) {
      for (const link of links) {
        if (disposed || inFlightLinks.current.has(link)) {
          continue;
        }
        inFlightLinks.current.add(link);
        try {
          const origin = parseConnectionDeepLink(link);
          const confirmed = window.confirm(
            t("app.clientConnectionGate.confirmConnection", { origin }),
          );
          if (confirmed) {
            await addRemoteConnection(origin);
            if (!disposed) setError(null);
          }
        } catch (cause) {
          if (!disposed) {
            setError(cause);
          }
        } finally {
          inFlightLinks.current.delete(link);
        }
      }
    }

    async function subscribe() {
      const unlisten = await onOpenUrl((links) => {
        void consumeLinks(links);
      });
      if (disposed) {
        unlisten();
        return;
      }
      stopListening = unlisten;
      const startupLinks = await getCurrent();
      if (!disposed && startupLinks !== null) {
        await consumeLinks(startupLinks);
      }
    }

    void subscribe().catch((cause: unknown) => {
      if (!disposed) {
        setError(cause);
      }
    });
    return () => {
      disposed = true;
      stopListening?.();
    };
  }, [addRemoteConnection, mode]);

  return (
    <>
      {children}
      <FailureNote className="native-connection-link-error" failure={error} />
    </>
  );
}
