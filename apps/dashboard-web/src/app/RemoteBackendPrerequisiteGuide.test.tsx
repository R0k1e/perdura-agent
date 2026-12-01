// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { RemoteBackendPrerequisiteGuide } from "./RemoteBackendPrerequisiteGuide";

function buttonWithText(
  container: HTMLElement,
  text: string,
): HTMLButtonElement {
  const button = Array.from(container.querySelectorAll("button")).find(
    (candidate) => candidate.textContent === text,
  );
  if (button === undefined) {
    throw new Error(`Expected button ${JSON.stringify(text)}.`);
  }
  return button;
}

async function reachSignInStage(
  container: HTMLElement,
  deviceLabel: string,
): Promise<void> {
  await act(async () => buttonWithText(container, deviceLabel).click());
  await act(async () =>
    buttonWithText(container, "I installed Tailscale").click(),
  );
}

describe("Tailscale installation authority", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("links every supported target device to one official download page", async () => {
    const downloadPages: ReadonlyArray<readonly [string, string]> = [
      ["iPhone / iPad", "https://tailscale.com/download/ios"],
      ["Android", "https://tailscale.com/download/android"],
      ["Windows", "https://tailscale.com/download/windows"],
      ["macOS", "https://tailscale.com/download/mac"],
      ["Linux", "https://tailscale.com/download/linux"],
    ];
    for (const [deviceLabel, downloadPage] of downloadPages) {
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createRoot(container);
      await act(async () => {
        root.render(
          <RemoteBackendPrerequisiteGuide className="guide">
            <p>ready</p>
          </RemoteBackendPrerequisiteGuide>,
        );
      });
      await act(async () => buttonWithText(container, deviceLabel).click());

      expect(
        container.querySelector(".remote-backend-install-link")?.getAttribute("href"),
        deviceLabel,
      ).toBe(downloadPage);

      await act(async () => root.unmount());
    }
  });
});

describe("RemoteBackendPrerequisiteGuide sign-in stage", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("asks the operator to sign in with an account that can access the host", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <RemoteBackendPrerequisiteGuide className="guide">
          <p>ready</p>
        </RemoteBackendPrerequisiteGuide>,
      );
    });
    await reachSignInStage(container, "Android");

    expect(container.textContent).toContain(
      "sign in with the account that can access the Perdura host",
    );

    await act(async () => root.unmount());
  });

  it("gives Linux a terminal command instead of the GUI-app sentence", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <RemoteBackendPrerequisiteGuide className="guide">
          <p>ready</p>
        </RemoteBackendPrerequisiteGuide>,
      );
    });
    await reachSignInStage(container, "Linux");

    expect(container.querySelector("code")?.textContent).toBe("tailscale up");
    expect(container.textContent).toContain("Open a terminal and run:");
    expect(container.textContent).not.toContain(
      "prompts you to sign in automatically",
    );

    await act(async () => root.unmount());
  });

  it("tells GUI platforms the app prompts sign-in, with no terminal command", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <RemoteBackendPrerequisiteGuide className="guide">
          <p>ready</p>
        </RemoteBackendPrerequisiteGuide>,
      );
    });
    await reachSignInStage(container, "Android");

    expect(container.textContent).toContain(
      "prompts you to sign in automatically",
    );
    expect(container.querySelector("code")).toBeNull();

    await act(async () => root.unmount());
  });

  // Completed steps in the progress rail are the only ones that can jump the
  // operator back — the current step is already where they are, and a step
  // ahead has not been earned yet.
  it("lets a completed progress step return to it, and renders no button for the current or later ones", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <RemoteBackendPrerequisiteGuide className="guide">
          <p>ready</p>
        </RemoteBackendPrerequisiteGuide>,
      );
    });
    await reachSignInStage(container, "Android");

    const progressList = container.querySelector(".remote-backend-progress");
    const stepButtons = [...(progressList?.querySelectorAll("button") ?? [])];
    // Steps 1 (choose device) and 2 (install) are behind the current step
    // (sign-in, step 3); steps 4 and 5 are still ahead.
    expect(stepButtons.map((button) => button.textContent)).toEqual(["1", "2"]);
    expect(
      [...(progressList?.querySelectorAll("[aria-disabled]") ?? [])].map(
        (node) => node.textContent,
      ),
    ).toEqual(["3", "4", "5"]);

    await act(async () => {
      stepButtons[0]?.click();
    });

    expect(container.textContent).toContain("Choose the device you want to connect");

    await act(async () => root.unmount());
  });
});
