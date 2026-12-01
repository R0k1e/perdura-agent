const DEFAULT_TIMEOUT_MS = 6000;

function readBaseUrl() {
  const argValue = process.argv[2]?.trim();
  const envValue = process.env.PERDURA_REMOTE_BASE_URL?.trim();
  const rawValue = argValue && argValue.length > 0 ? argValue : envValue;
  if (!rawValue) {
    console.error(
      "Usage: node ./scripts/check-remote-instance.mjs <base-url>\n" +
        "or set PERDURA_REMOTE_BASE_URL.",
    );
    process.exit(2);
  }
  return rawValue.endsWith("/") ? rawValue.slice(0, -1) : rawValue;
}

function readTimeoutMs() {
  const raw = process.env.PERDURA_REMOTE_TIMEOUT_MS?.trim();
  if (!raw) {
    return DEFAULT_TIMEOUT_MS;
  }
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    throw new Error(`Invalid PERDURA_REMOTE_TIMEOUT_MS: ${raw}`);
  }
  return parsed;
}

async function requestJson(baseUrl, path, init, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${baseUrl}${path}`, {
      ...init,
      headers: {
        "content-type": "application/json",
        ...(init?.headers ?? {}),
      },
      signal: controller.signal,
    });
    if (!response.ok) {
      const detail = await response.text().catch(() => "");
      throw new Error(
        `${response.status} ${response.statusText}${detail ? `: ${detail}` : ""}`,
      );
    }
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

async function checkRemoteInstance(baseUrl, timeoutMs) {
  const summary = [];

  const health = await requestJson(
    baseUrl,
    "/ui-api/v1/health/check",
    {
      method: "POST",
      body: JSON.stringify({ profile: "startup" }),
    },
    timeoutMs,
  );
  const healthStatus =
    typeof health?.status === "string" ? health.status : "invalid";
  if (healthStatus !== "ok") {
    const failedItems = Array.isArray(health?.items)
      ? health.items
          .filter((item) => item?.status === "failed")
          .map((item) => `${String(item?.id ?? "unknown")}: ${String(item?.message ?? "")}`)
      : [];
    throw new Error(
      "check-remote-instance.mjs:checkRemoteInstance: startup health must be " +
        `'ok'; status=${JSON.stringify(healthStatus)} ` +
        `failed_items=${JSON.stringify(failedItems)}`,
    );
  }
  summary.push(`health: ${health.status}`);

  const setupStatus = await requestJson(baseUrl, "/ui-api/v1/setup/status", {}, timeoutMs);
  summary.push(`setup.phase: ${String(setupStatus.phase ?? "unknown")}`);

  const scopedSettings = await requestJson(
    baseUrl,
    "/ui-api/v1/settings/instance?surface_kind=mobile-app",
    {},
    timeoutMs,
  );
  const fieldCount = Array.isArray(scopedSettings.fields)
    ? scopedSettings.fields.length
    : 0;
  summary.push(`settings.instance.fields: ${String(fieldCount)}`);

  const pluginCatalog = await requestJson(
    baseUrl,
    "/ui-api/v1/plugins/catalog",
    {},
    timeoutMs,
  );
  const pluginCount = Array.isArray(pluginCatalog.packages)
    ? pluginCatalog.packages.length
    : 0;
  summary.push(`plugins.count: ${String(pluginCount)}`);

  const dashboards = await requestJson(
    baseUrl,
    "/ui-api/v1/dashboards",
    {},
    timeoutMs,
  );
  summary.push(
    `dashboards: ${String(Array.isArray(dashboards) ? dashboards.length : 0)}`,
  );

  const jobs = await requestJson(baseUrl, "/ui-api/v1/jobs", {}, timeoutMs);
  const jobCount = Array.isArray(jobs) ? jobs.length : 0;
  summary.push(`jobs.count: ${String(jobCount)}`);

  if (jobCount > 0 && typeof jobs[0]?.job_id === "string") {
    const jobId = jobs[0].job_id;
    const ledger = await requestJson(
      baseUrl,
      `/ui-api/v1/jobs/${encodeURIComponent(jobId)}/ledger`,
      {},
      timeoutMs,
    );
    const taskCount = Array.isArray(ledger.tasks) ? ledger.tasks.length : 0;
    summary.push(`ledger.tasks[${jobId}]: ${String(taskCount)}`);

    if (taskCount > 0 && typeof ledger.tasks[0]?.task_id === "string") {
      const taskId = ledger.tasks[0].task_id;
      const [process, timeline, steps] = await Promise.all([
        requestJson(
          baseUrl,
          `/ui-api/v1/jobs/${encodeURIComponent(jobId)}/tasks/${encodeURIComponent(taskId)}/process`,
          {},
          timeoutMs,
        ),
        requestJson(
          baseUrl,
          `/ui-api/v1/jobs/${encodeURIComponent(jobId)}/tasks/${encodeURIComponent(taskId)}/timeline`,
          {},
          timeoutMs,
        ),
        requestJson(
          baseUrl,
          `/ui-api/v1/jobs/${encodeURIComponent(jobId)}/tasks/${encodeURIComponent(taskId)}/steps`,
          {},
          timeoutMs,
        ),
      ]);
      summary.push(`task.process.loaded: ${typeof process === "object" ? "yes" : "no"}`);
      summary.push(
        `task.timeline.groups: ${String(Array.isArray(timeline.groups) ? timeline.groups.length : 0)}`,
      );
      summary.push(`task.steps.count: ${String(Array.isArray(steps) ? steps.length : 0)}`);
    }
  }

  return summary;
}

const baseUrl = readBaseUrl();
const timeoutMs = readTimeoutMs();

try {
  const summary = await checkRemoteInstance(baseUrl, timeoutMs);
  console.log(`Remote mobile-shell smoke check passed: ${baseUrl}`);
  for (const row of summary) {
    console.log(`- ${row}`);
  }
} catch (error) {
  const message = error instanceof Error ? error.message : String(error);
  console.error(`Remote mobile-shell smoke check failed for ${baseUrl}`);
  console.error(message);
  process.exit(1);
}
