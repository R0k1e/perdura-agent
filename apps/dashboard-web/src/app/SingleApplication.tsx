import { useEffect, useState } from "react";
import { z } from "zod";
import { DashboardFrame } from "@/dashboard/DashboardFrame";
import { DashboardContextApplicationView } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { apiErrorFromResponse } from "@/infra/platform/apiError";
import { t } from "@/infra/i18n/t";

const descriptor = DashboardContextApplicationView.pick({
  id: true,
  context_id: true,
  inference_id: true,
  plugin_name: true,
  content_revision: true,
  src: true,
  title: true,
}).extend({
  bridge: z.object({
    bridge_version: z.string(),
    context_port: z.string(),
    ports: z.array(z.string()),
    own_page: z.boolean().optional(),
  }),
});

const api: ApiClient = {
  rootUrl: () => window.location.origin,
  url: (path) => new URL(path, window.location.origin).href,
  async fetch(input, init) {
    const response = await fetch(input, { ...init, credentials: "omit", redirect: "error" });
    if (!response.ok) throw await apiErrorFromResponse(response);
    return response;
  },
};

export function SingleApplication() {
  const [app, setApp] = useState<z.infer<typeof descriptor> | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    void api.fetch("/_app/descriptor", { signal: controller.signal })
      .then(async (response) => setApp(descriptor.parse(await response.json())))
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);
  return <main className="personal-application-document" style={{ height: "100dvh" }}>
    {failed ? <div className="dashboard-frame-fallback" role="status">{t("app.dashboardFrame.unavailableTitle")}</div> : null}
    {app === null ? null : <DashboardFrame api={api}
      target={{ connectionId: window.location.origin, contextId: app.context_id, inferenceId: app.inference_id }}
      dashboardId={app.id} pluginName={app.plugin_name} contentRevision={app.content_revision}
      src={app.src} title={app.title} bridge={app.bridge} unavailable={null}
      callPort={callPort} />}
  </main>;
}

async function callPort(port: string, payload: unknown): Promise<unknown> {
  const response = await api.fetch(`/_app/ports/${encodeURIComponent(port)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return response.json();
}
