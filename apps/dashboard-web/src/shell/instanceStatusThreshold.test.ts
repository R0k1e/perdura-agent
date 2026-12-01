// @vitest-environment jsdom

import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT,
  INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY,
  getInstanceStatusAlertThreshold,
  setInstanceStatusAlertThreshold,
  subscribeInstanceStatusAlertThreshold,
} from "./instanceStatusThreshold";

describe("instanceStatusThreshold", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("defaults to 80% when nothing is stored", () => {
    expect(getInstanceStatusAlertThreshold()).toBe(80);
    expect(DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT).toBe(80);
  });

  it("persists a written threshold under the versioned storage key and reads it back", () => {
    setInstanceStatusAlertThreshold(60);

    expect(getInstanceStatusAlertThreshold()).toBe(60);
    expect(window.localStorage.getItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY)).toBe("60");
  });

  it("clamps an out-of-range write into 1..100 instead of storing a nonsensical threshold", () => {
    setInstanceStatusAlertThreshold(500);
    expect(getInstanceStatusAlertThreshold()).toBe(100);

    setInstanceStatusAlertThreshold(-5);
    expect(getInstanceStatusAlertThreshold()).toBe(1);
  });

  it("falls back to the default when the stored value is not a number", () => {
    window.localStorage.setItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY, "not-a-number");
    expect(getInstanceStatusAlertThreshold()).toBe(80);
  });

  it("notifies subscribers when the threshold changes", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeInstanceStatusAlertThreshold(listener);

    setInstanceStatusAlertThreshold(65);
    expect(listener).toHaveBeenCalledTimes(1);

    unsubscribe();
    setInstanceStatusAlertThreshold(70);
    expect(listener).toHaveBeenCalledTimes(1);
  });
});
