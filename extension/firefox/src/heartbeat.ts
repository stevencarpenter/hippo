import type { HippoHeartbeat } from "./types";

export const HEARTBEAT_INTERVAL_MS = 5 * 60 * 1000;

export function buildHeartbeatPayload(
  version: string,
  enabledState: boolean,
  lastErrorMsg?: string | null,
): HippoHeartbeat {
  const payload: HippoHeartbeat = {
    type: "heartbeat",
    extension_version: version,
    enabled_state: enabledState,
    sent_at_ms: Date.now(),
  };
  if (lastErrorMsg) {
    payload.last_error_msg = lastErrorMsg.slice(0, 512);
  }
  return payload;
}
