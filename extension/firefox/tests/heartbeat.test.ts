import { afterEach, expect, setSystemTime, test } from "bun:test";
import { buildHeartbeatPayload, HEARTBEAT_INTERVAL_MS } from "../src/heartbeat";

afterEach(() => setSystemTime());

test("the heartbeat interval is five minutes", () => {
  expect(HEARTBEAT_INTERVAL_MS).toBe(300_000);
});

test("reports the current time, extension version, and enabled state on each heartbeat", () => {
  setSystemTime(new Date(1_700_000_000_000));
  expect(buildHeartbeatPayload("1.3.7", true)).toStrictEqual({
    type: "heartbeat",
    extension_version: "1.3.7",
    enabled_state: true,
    sent_at_ms: 1_700_000_000_000,
  });

  setSystemTime(new Date(1_700_000_300_000));
  expect(buildHeartbeatPayload("1.3.8", false, null)).toStrictEqual({
    type: "heartbeat",
    extension_version: "1.3.8",
    enabled_state: false,
    sent_at_ms: 1_700_000_300_000,
  });
});

test("reports the last error up to 512 characters", () => {
  const error = "Native host disconnected";
  expect(buildHeartbeatPayload("1.3.7", true, error).last_error_msg).toBe(error);

  const prefix = "x".repeat(512);
  expect(buildHeartbeatPayload("1.3.7", true, prefix + "overflow").last_error_msg).toBe(prefix);
});
