import { randomUUID } from "node:crypto";

function dashboardTestToken() {
  const token = process.env.PERDURA_TEST_API_TOKEN;
  if (!token) throw new Error("The browser flow requires a temporary Instance API token.");
  return token;
}

export async function authenticateDashboard(page) {
  const sessionUrl = new URL("/ui-api/v1/auth/session", page.url());
  const session = await page.request.get(sessionUrl.toString());
  if (session.status() === 204) return;
  if (session.status() !== 401) throw new Error(`Dashboard session probe returned ${session.status()}`);
  await page.locator(".runtime-boot-card [role=status]").waitFor({ state: "visible" });
  const issued = await page.request.post(new URL("/ui-api/v1/auth/sign-in-codes", page.url()).toString(), {
    headers: { Authorization: `Bearer ${dashboardTestToken()}`, "Idempotency-Key": randomUUID() },
  });
  if (issued.status() !== 200) throw new Error(`Dashboard code issuance returned ${issued.status()}`);
  const { code } = await issued.json();
  const handoff = new URL(page.url());
  handoff.hash = new URLSearchParams({ code }).toString();
  const exchanged = page.waitForResponse((response) => response.url() === sessionUrl.toString() && response.request().method() === "POST");
  await page.goto(handoff.toString(), { waitUntil: "domcontentloaded" });
  const response = await exchanged;
  if (response.status() !== 204) throw new Error(`Dashboard code exchange returned ${response.status()}`);
  await page.waitForFunction(() => window.location.hash === "");
}
