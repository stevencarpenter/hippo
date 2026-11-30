import { DEFAULT_ALLOWLIST, MIN_DWELL_MS, NATIVE_HOST, SEARCH_ENGINES } from "./config";
import { HEARTBEAT_INTERVAL_MS, buildHeartbeatPayload } from "./heartbeat";
import type { BrowserVisit, PageVisitMessage, Settings } from "./types";

export { HEARTBEAT_INTERVAL_MS, buildHeartbeatPayload };

const MAX_ERROR_MSG_LEN = 512;

function truncateError(msg: string): string {
  return msg.slice(0, MAX_ERROR_MSG_LEN);
}

async function sendHeartbeat(): Promise<void> {
  const manifest = browser.runtime.getManifest();
  const stored = await browser.storage.local.get(["lastSendError"]);
  const lastError =
    typeof stored.lastSendError === "string" && stored.lastSendError.length > 0
      ? stored.lastSendError
      : null;
  const msg = buildHeartbeatPayload(manifest.version, settings.enabled, lastError);
  try {
    const resp = (await browser.runtime.sendNativeMessage(NATIVE_HOST, msg)) as {
      status?: string;
      error?: string;
    };
    if (resp?.status === "ok") {
      await browser.storage.local.set({
        lastHeartbeatTs: msg.sent_at_ms,
        lastHeartbeatOk: true,
      });
      await browser.storage.local.remove("lastSendError");
    } else {
      const err = truncateError(resp?.error ?? `daemon status: ${resp?.status ?? "unknown"}`);
      console.warn("[hippo] heartbeat daemon error:", resp);
      await browser.storage.local.set({ lastHeartbeatOk: false, lastSendError: err });
    }
  } catch (e) {
    const err = truncateError(String(e));
    console.warn("[hippo] heartbeat failed:", e);
    await browser.storage.local.set({ lastHeartbeatOk: false, lastSendError: err });
  }
}

const settings: Settings = {
  enabled: true,
  allowlist: DEFAULT_ALLOWLIST.slice(),
  captureCount: 0,
};

let registrationChain: Promise<void> = Promise.resolve();

function loadSettings(): Promise<void> {
  return browser.storage.local.get(["enabled", "allowlist", "captureCount"]).then((result) => {
    if (typeof result.enabled === "boolean") {
      settings.enabled = result.enabled;
    }
    if (Array.isArray(result.allowlist)) {
      settings.allowlist = result.allowlist as string[];
    }
    if (typeof result.captureCount === "number") {
      settings.captureCount = result.captureCount;
    }
  });
}

function persistCaptureCount(): void {
  browser.storage.local.set({ captureCount: settings.captureCount });
}

function isDomainAllowed(domain: string): boolean {
  const domainLower = domain.toLowerCase();
  return settings.allowlist.some((entry) => {
    const entryLower = entry.toLowerCase();
    return domainLower === entryLower || domainLower.endsWith("." + entryLower);
  });
}

// The MV2 background must stay persistent: Firefox removes these registrations
// when the extension page that registered them unloads.
let registeredScript: browser.contentScripts.RegisteredContentScript | null = null;

async function updateContentScripts(): Promise<void> {
  if (registeredScript) {
    await registeredScript.unregister();
    registeredScript = null;
  }

  if (!settings.enabled || settings.allowlist.length === 0) return;

  const patterns = settings.allowlist.flatMap((domain) => [
    `*://${domain}/*`,
    `*://*.${domain}/*`,
  ]);

  try {
    registeredScript = await browser.contentScripts.register({
      matches: patterns,
      js: [{ file: "lib/Readability.js" }, { file: "dist/content.js" }],
      runAt: "document_idle",
    });
  } catch (error) {
    console.error("[hippo] content script registration failed:", error);
  }
}

function extractSearchQuery(referrer: string | null): string | null {
  if (!referrer) return null;

  let url: URL;
  try {
    url = new URL(referrer);
  } catch (_e) {
    return null;
  }

  const hostname = url.hostname.toLowerCase();
  const pathname = url.pathname;

  for (const engine of SEARCH_ENGINES) {
    const domainMatch =
      hostname === engine.domain || hostname.endsWith("." + engine.domain);
    if (!domainMatch) continue;

    if (engine.pathPrefix && !pathname.startsWith(engine.pathPrefix)) continue;

    const query = url.searchParams.get(engine.param);
    if (query && query.trim().length > 0) {
      return query.trim();
    }
  }

  return null;
}

function isOwnExtension(sender: browser.runtime.MessageSender): boolean {
  return sender != null && sender.id === browser.runtime.id;
}

function isValidPageVisit(msg: unknown): msg is PageVisitMessage {
  if (typeof msg !== "object" || msg === null) return false;
  const m = msg as Record<string, unknown>;
  return (
    typeof m.url === "string" &&
    typeof m.domain === "string" &&
    typeof m.dwell_ms === "number" &&
    typeof m.scroll_depth === "number" &&
    typeof m.timestamp === "number" &&
    (m.url as string).length > 0 &&
    (m.domain as string).length > 0 &&
    (m.dwell_ms as number) >= 0 &&
    (m.scroll_depth as number) >= 0 &&
    (m.scroll_depth as number) <= 1.0
  );
}

browser.runtime.onMessage.addListener(
  (message: unknown, sender: browser.runtime.MessageSender): void | Promise<unknown> => {
    if (!isOwnExtension(sender)) return;

    if (typeof message !== "object" || message === null) return;
    const msg = message as Record<string, unknown>;
    if (msg.type !== "page_visit") return;

    return settingsReady.then(() => {
      if (!settings.enabled) return;

      if (!isValidPageVisit(message)) return;

      if (!isDomainAllowed(message.domain)) return;

      if (message.dwell_ms < MIN_DWELL_MS) return;

      const searchQuery = extractSearchQuery(message.referrer);

      const visit: BrowserVisit = {
        url: String(message.url),
        title: String(message.title || ""),
        domain: String(message.domain),
        dwell_ms: Math.round(message.dwell_ms),
        scroll_depth: parseFloat(message.scroll_depth.toFixed(3)),
        extracted_text: typeof message.extracted_text === "string" ? message.extracted_text : null,
        search_query: searchQuery,
        referrer: typeof message.referrer === "string" ? message.referrer : null,
        timestamp: Math.round(message.timestamp),
      };

      browser.runtime.sendNativeMessage(NATIVE_HOST, visit).then(
        () => {
          settings.captureCount++;
          persistCaptureCount();
          browser.storage.local.set({ lastSendOk: true, lastSendAt: Date.now() });
          browser.storage.local.remove("lastSendError");
        },
        (error) => {
          console.error("[hippo] native messaging error:", error);
          browser.storage.local.set({
            lastSendOk: false,
            lastSendAt: Date.now(),
            lastSendError: truncateError(String(error)),
          });
        },
      );
    });
  },
);

browser.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  let needsReregister = false;
  if (changes.enabled) {
    settings.enabled = changes.enabled.newValue as boolean;
    needsReregister = true;
  }
  if (changes.allowlist) {
    settings.allowlist = changes.allowlist.newValue as string[];
    needsReregister = true;
  }
  if (changes.captureCount) {
    settings.captureCount = changes.captureCount.newValue as number;
  }
  if (needsReregister) {
    registrationChain = registrationChain.then(() => updateContentScripts());
  }
});

const settingsReady: Promise<void> = loadSettings();
settingsReady.then(() => updateContentScripts());

settingsReady.then(() => {
  sendHeartbeat();
  browser.alarms.create("hippo-heartbeat", {
    periodInMinutes: HEARTBEAT_INTERVAL_MS / 60_000,
  });
});

browser.alarms.onAlarm.addListener(async (alarm) => {
  await settingsReady;
  if (alarm.name === "hippo-heartbeat") {
    sendHeartbeat();
  }
});
