/**
 * Matches the Rust `ExtensionHeartbeat` struct in `crates/hippo-daemon/src/native_messaging.rs`.
 */
export interface HippoHeartbeat {
  type: "heartbeat";
  extension_version: string;
  enabled_state: boolean;
  sent_at_ms: number;
  last_error_msg?: string;
}

export interface PageVisitMessage {
  type: "page_visit";
  url: string;
  title: string;
  domain: string;
  dwell_ms: number;
  scroll_depth: number;
  extracted_text: string | null;
  referrer: string | null;
  timestamp: number;
}

export interface BrowserVisit {
  url: string;
  title: string;
  domain: string;
  dwell_ms: number;
  scroll_depth: number;
  extracted_text: string | null;
  search_query: string | null;
  referrer: string | null;
  timestamp: number;
}

export interface SearchEngine {
  domain: string;
  param: string;
  pathPrefix?: string;
}

export interface Settings {
  enabled: boolean;
  allowlist: string[];
  captureCount: number;
}
