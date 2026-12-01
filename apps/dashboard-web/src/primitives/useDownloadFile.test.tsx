// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { useDownloadFile } from "./useDownloadFile";
import { t } from "@/infra/i18n/t";

const objectUrlBlobs: Blob[] = [];
const revokedUrls: string[] = [];
const clickedAnchors: HTMLAnchorElement[] = [];

function captureAnchorClick(event: Event): void {
  const target = event.target;
  if (target instanceof HTMLAnchorElement) {
    clickedAnchors.push(target);
    event.preventDefault();
  }
}

function attachmentResponse(body: string, filename: string): Response {
  return new Response(body, {
    headers: {
      "Content-Disposition": `attachment; filename="${filename}"`,
      "Content-Type": "application/zip",
    },
  });
}

function DownloadHarness({ request }: { request: () => Promise<Response> }) {
  const { download, downloading, error } = useDownloadFile();
  return (
    <>
      <button onClick={() => void download(request)} type="button">
        {downloading ? "Downloading" : "Download"}
      </button>
      <FailureNote failure={error} />
    </>
  );
}

async function mountHarness(request: () => Promise<Response>) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<DownloadHarness request={request} />);
  });
  return { container, root };
}

async function flushTimers(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

describe("useDownloadFile", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    objectUrlBlobs.length = 0;
    revokedUrls.length = 0;
    clickedAnchors.length = 0;
    URL.createObjectURL = vi.fn((blob: Blob) => {
      objectUrlBlobs.push(blob);
      return `blob:download-${objectUrlBlobs.length}`;
    });
    URL.revokeObjectURL = vi.fn((url: string) => {
      revokedUrls.push(url);
    });
    document.addEventListener("click", captureAnchorClick, true);
  });

  afterEach(() => {
    document.removeEventListener("click", captureAnchorClick, true);
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("saves one attachment under the filename the response declares", async () => {
    const { container, root } = await mountHarness(async () =>
      attachmentResponse("canonical-package-bytes", "tool_web-1.0.0.zip"),
    );

    await act(async () => container.querySelector("button")?.click());
    await flushTimers();

    expect(clickedAnchors).toHaveLength(1);
    expect(clickedAnchors[0].download).toBe("tool_web-1.0.0.zip");
    expect(clickedAnchors[0].getAttribute("href")).toBe("blob:download-1");
    expect(clickedAnchors[0].isConnected).toBe(false);
    expect(await objectUrlBlobs[0].text()).toBe("canonical-package-bytes");
    expect(revokedUrls).toEqual(["blob:download-1"]);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.querySelector("button")?.textContent).toBe("Download");

    await act(async () => root.unmount());
  });

  it("reports the in-progress state until the request settles", async () => {
    let release: ((response: Response) => void) | null = null;
    const { container, root } = await mountHarness(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );

    await act(async () => container.querySelector("button")?.click());
    expect(container.querySelector("button")?.textContent).toBe("Downloading");

    await act(async () => {
      release?.(attachmentResponse("bytes", "tool_web-1.0.0.zip"));
    });
    await flushTimers();
    expect(container.querySelector("button")?.textContent).toBe("Download");

    await act(async () => root.unmount());
  });

  it("surfaces a failed request instead of downloading nothing silently", async () => {
    const { container, root } = await mountHarness(() =>
      Promise.reject(new Error("404 Not Found: package is absent")),
    );

    await act(async () => container.querySelector("button")?.click());
    await flushTimers();

    expect(clickedAnchors).toHaveLength(0);
    expect(objectUrlBlobs).toHaveLength(0);
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.querySelector(".failure-note__statement")?.textContent).toBe(t("failure.unexpected"));
    const details = alert?.querySelector("details");
    expect(details?.open).toBe(false);
    if (details === null || details === undefined) throw new Error("Expected download failure diagnostics.");
    details.open = true;
    expect(details.querySelector("code")?.textContent).toBe("404 Not Found: package is absent");
    expect(container.querySelector("button")?.textContent).toBe("Download");

    await act(async () => root.unmount());
  });

  it("refuses a response that declares no attachment filename", async () => {
    const { container, root } = await mountHarness(async () =>
      new Response("bytes", { headers: { "Content-Type": "application/zip" } }),
    );

    await act(async () => container.querySelector("button")?.click());
    await flushTimers();

    expect(clickedAnchors).toHaveLength(0);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "Content-Disposition",
    );

    await act(async () => root.unmount());
  });

  it("does not update state after the owning component unmounts", async () => {
    const errors: unknown[] = [];
    const consoleError = vi.spyOn(console, "error").mockImplementation((...args) => {
      errors.push(args);
    });
    let release: ((response: Response) => void) | null = null;
    const { container, root } = await mountHarness(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );

    await act(async () => container.querySelector("button")?.click());
    await act(async () => root.unmount());
    await act(async () => {
      release?.(attachmentResponse("bytes", "tool_web-1.0.0.zip"));
    });
    await flushTimers();

    expect(errors).toEqual([]);
    consoleError.mockRestore();
  });
});
