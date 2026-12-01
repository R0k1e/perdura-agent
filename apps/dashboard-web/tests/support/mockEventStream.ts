import type { openManagedEventSource } from "../../src/infra/eventSourceLifecycle";

/** Consumer tests drive lifecycle events independently of the fetch transport. */
export const mockEventStream: typeof openManagedEventSource = (options) => {
  const source = new EventSource(options.url);
  let opened = false;
  let closed = false;
  const close = (): void => {
    if (closed) return;
    closed = true;
    source.onopen = null;
    for (const name of options.eventNames) source.removeEventListener(name, message);
    source.removeEventListener("error", error);
    source.close();
  };
  const message = (event: Event): void => { if (event instanceof MessageEvent && options.onMessage(event)) close(); };
  const error = (): void => { options.onError?.(opened); if (!options.reconnectOnError) close(); };
  for (const name of options.eventNames) source.addEventListener(name, message);
  source.onopen = () => { opened = true; options.onOpen?.(); };
  source.addEventListener("error", error);
  return { close };
};
