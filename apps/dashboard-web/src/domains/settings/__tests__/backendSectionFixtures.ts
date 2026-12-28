import type {
  BackendSectionView,
  DashboardRemoteAccessPhase,
} from "@/generated/ui/schemas";

// Every phase carries the exact payload the host projects for it
// (packages/perdura/src/perdura/app/backend_dashboard.py read_access_view, whose reason
// and guide come from infra/transport/remote_access/access.py). The values below
// are demo-flavoured — a real host's own name and account never appear — but the
// shape and the phase/action/url combinations are the host's, so walking these
// exercises the same branches a real Funnel state would.
const DEMO_LOCAL_URL = "http://127.0.0.1:8420/dashboard/ui";
const DEMO_REMOTE_URL = "https://demo-host.demo-tailnet.ts.net:8443/dashboard/ui";
const DEMO_LOGIN_URL = "https://login.tailscale.com/a/demo-authorization";
const DEMO_ACCOUNT = "demo-operator@example.com";
// The host derives every guide from the reason it is reporting, so these
// fixtures pair each reason with the command that resolves that same reason —
// a walkthrough showing one reason beside another reason's command would not
// be reachable on a real host.
const DEMO_LOGIN_GUIDE = ["perdura remote-access login"];
const DEMO_NO_GUIDE: string[] = [];
const DEMO_SETUP_GUIDE = ["perdura remote-access setup"];
// A Funnel command failure carries the tool's own stderr, which no surface
// translates, so the walkthrough shows one host phase whose evidence stays in
// the language the external process emitted it in.
const DEMO_SERVE_FAILURE_OUTPUT = "Access denied: serve config access denied";

function demoSection(access: BackendSectionView["access"]): BackendSectionView {
  return {
    surface_kind: "web-browser",
    access: { ...access, can_manage_devices: true },
    diagnostics: { messages: [] },
    account_usage: {
      access_mode: "none",
      access_ready: false,
      error: null,
      lines: [],
      model_name: null,
      plan: null,
      provider: null,
      supported: false,
      title: "Account limits",
    },
  };
}

// One phase can be reached by more than one host reason, and those variants
// differ in what the surface offers, so a walkthrough keyed by phase alone
// cannot reach all of them. The extra entry is named for the reason it carries.
export type DemoBackendWalkthrough =
  | DashboardRemoteAccessPhase
  | "daemon-not-running";

// Keyed by DashboardRemoteAccessPhase plus the named variants, so the generated
// contract decides what a complete walkthrough is: adding a phase to the host
// contract fails this table to compile until the demo surface covers it too.
export const DEMO_BACKEND_SECTIONS: Readonly<
  Record<DemoBackendWalkthrough, BackendSectionView>
> = {
  // Access client absent: the diagnostic is the whole reason and nothing the
  // Dashboard can act on, so the host offers only the shell command.
  unavailable: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "unavailable",
    mapping: "closed",
    reason: { kind: "client-not-installed" },
    guide: DEMO_SETUP_GUIDE,
    primary_action: null,
    host_login_name: null,
  }),
  // The same unavailable phase reached with the access client installed: the
  // daemon is down, which the Dashboard can start itself, so the host projects
  // setup.
  "daemon-not-running": demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "unavailable",
    mapping: "closed",
    reason: { kind: "daemon-not-running" },
    guide: ["perdura remote-access setup"],
    primary_action: "setup",
    host_login_name: null,
  }),
  // Daemon ready, nobody signed in: the diagnostic still reads daemon-ready and
  // the login action is what moves the host forward.
  "signed-out": demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "signed-out",
    mapping: "closed",
    reason: { kind: "device-not-signed-in" },
    guide: DEMO_LOGIN_GUIDE,
    primary_action: "login",
    host_login_name: null,
  }),
  // Login complete, Funnel off: the diagnostic reason is unchanged and enabling
  // access from anywhere is the remaining step.
  disabled: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "disabled",
    mapping: "closed",
    reason: { kind: "daemon-ready" },
    guide: DEMO_NO_GUIDE,
    primary_action: "enable",
    host_login_name: DEMO_ACCOUNT,
  }),
  // Funnel returned an authorization link, so the host replaces the diagnostic
  // reason with the one that explains the link.
  "approval-required": demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: DEMO_LOGIN_URL,
    phase: "approval-required",
    mapping: "unknown",
    reason: { kind: "funnel-authorization-required" },
    guide: DEMO_NO_GUIDE,
    primary_action: "enable",
    host_login_name: DEMO_ACCOUNT,
  }),
  opening: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: DEMO_REMOTE_URL,
    authorization_url: null,
    phase: "opening",
    mapping: "open",
    reason: { kind: "funnel-origin-not-ready" },
    guide: DEMO_NO_GUIDE,
    primary_action: "disable",
    host_login_name: DEMO_ACCOUNT,
    pairing: null,
  }),
  enabled: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: DEMO_REMOTE_URL,
    authorization_url: null,
    phase: "enabled",
    mapping: "open",
    reason: { kind: "daemon-ready" },
    guide: DEMO_NO_GUIDE,
    primary_action: "disable",
    host_login_name: DEMO_ACCOUNT,
    pairing: {
      display_code: "AB3K",
      dashboard_url: `${DEMO_REMOTE_URL}#code=${"c".repeat(43)}`,
    },
    devices: [],
  }),
  // The listener reports the port conflict itself and refuses to change Funnel
  // state, so the host projects no action for it.
  conflict: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "conflict",
    mapping: "unknown",
    reason: { kind: "funnel-port-conflict" },
    guide: DEMO_NO_GUIDE,
    primary_action: null,
    host_login_name: DEMO_ACCOUNT,
  }),
  // Any other listener failure keeps the enable action so the operator can act
  // on the tool's output and retry.
  failed: demoSection({
    local_url: DEMO_LOCAL_URL,
    remote_url: null,
    authorization_url: null,
    phase: "failed",
    mapping: "unknown",
    reason: {
      kind: "funnel-command-failed",
      detail: DEMO_SERVE_FAILURE_OUTPUT,
    },
    guide: DEMO_NO_GUIDE,
    primary_action: "enable",
    host_login_name: DEMO_ACCOUNT,
  }),
};

function isDemoBackendWalkthrough(
  request: string,
): request is DemoBackendWalkthrough {
  return Object.hasOwn(DEMO_BACKEND_SECTIONS, request);
}

/**
 * Resolves an operator-supplied walkthrough name to its demo section, or null
 * when the request names none. The table itself is the authority for what is
 * walkable, so an unknown name can never reach a render as a half-built view.
 */
export function demoBackendSection(request: string): BackendSectionView | null {
  return isDemoBackendWalkthrough(request)
    ? DEMO_BACKEND_SECTIONS[request]
    : null;
}
