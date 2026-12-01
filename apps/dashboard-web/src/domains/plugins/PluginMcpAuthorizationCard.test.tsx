// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PluginMcpAuthorizationCard } from "./PluginMcpAuthorizationCard";

const mockBegin = vi.fn();
const mockStatus = vi.fn();
const mockRefresh = vi.fn();
const mockStepUp = vi.fn();

vi.mock("@/generated/ui/client", () => ({
  beginMcpOauthUiApiV1McpOauthConnectIdBeginPost: (...args: unknown[]) => mockBegin(...args),
  mcpOauthStatusUiApiV1McpOauthConnectIdGet: (...args: unknown[]) => mockStatus(...args),
  refreshMcpOauthUiApiV1McpOauthConnectIdRefreshPost: (...args: unknown[]) => mockRefresh(...args),
  stepUpMcpOauthUiApiV1McpOauthConnectIdStepUpPost: (...args: unknown[]) => mockStepUp(...args),
}));

const routeApi = {
  fetch: vi.fn(),
  rootUrl: () => "",
  url: (path: string) => path,
};

const server = {
  connect_id: "linear/cloud",
  description: "Linear MCP server",
  key: "cloud",
  transport: "streamable-http" as const,
  url: "http://127.0.0.1:43123/mcp",
};

describe("PluginMcpAuthorizationCard", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mockStatus.mockResolvedValue({
      access_token_present: false,
      connect_id: "linear/cloud",
      issuer: null,
      scopes: [],
      status: "needs_authorization",
    });
    mockBegin.mockResolvedValue({
      authorization_url: "https://issuer.example/authorize?state=opaque",
      connect_id: "linear/cloud",
      created_at: 1,
      expires_at: 301,
      scopes: ["issues:read"],
    });
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
  });

  it("starts package authorization with the qualified identity and no token state", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<PluginMcpAuthorizationCard routeApi={routeApi} server={server} />);
    });

    const inputs = [...container.querySelectorAll<HTMLInputElement>("input")];
    const clientIdInput = inputs[0];
    const scopesInput = inputs[2];
    if (clientIdInput === undefined || scopesInput === undefined) {
      throw new Error("PluginMcpAuthorizationCard rendered incomplete authorization form");
    }
    const valueSetter = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      "value",
    )?.set;
    if (valueSetter === undefined) {
      throw new Error("PluginMcpAuthorizationCard could not set a test input value");
    }
    await act(async () => {
      valueSetter.call(clientIdInput, "linear-client");
      clientIdInput.dispatchEvent(new Event("input", { bubbles: true }));
      valueSetter.call(scopesInput, "issues:read, projects:read");
      scopesInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const authorizeButton = container.querySelector<HTMLButtonElement>("button.btn--primary");
    if (authorizeButton === null) {
      throw new Error("PluginMcpAuthorizationCard rendered no authorize button");
    }
    await act(async () => authorizeButton.click());

    expect(mockBegin).toHaveBeenCalledWith(
      "linear/cloud",
      {
        client_id: "linear-client",
        client_id_metadata_document: null,
        scopes: ["issues:read", "projects:read"],
      },
      expect.objectContaining({ headers: expect.any(Object) }),
      routeApi.fetch,
    );
    expect(container.textContent).toContain("Open authorization");
    expect(container.textContent).not.toContain("linear-access");

    await act(async () => root.unmount());
  });
});
