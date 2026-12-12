//! Optional native context for captured Pi excerpts. This does not classify corrections.

use anyhow::{Result, ensure};
use hippo_core::redaction::RedactionEngine;
use serde::de::{self, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fmt;

pub(super) const MAX_BYTES: usize = 24_000;
const MAX_EVENTS: usize = 32;
const MAX_BLOCKS: usize = 8;
const MAX_ASSISTANT_TEXTS: usize = 5;

pub(super) fn hash(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

struct StrictValue(Value);

impl<'de> Deserialize<'de> for StrictValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> std::result::Result<Self, D::Error> {
        struct StrictVisitor;
        impl<'de> Visitor<'de> for StrictVisitor {
            type Value = StrictValue;
            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("JSON without duplicate keys")
            }
            fn visit_map<M: MapAccess<'de>>(
                self,
                mut map: M,
            ) -> std::result::Result<Self::Value, M::Error> {
                let mut values = serde_json::Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    if values.contains_key(&key) {
                        return Err(de::Error::custom("duplicate context key"));
                    }
                    values.insert(key, map.next_value::<StrictValue>()?.0);
                }
                Ok(StrictValue(Value::Object(values)))
            }
            fn visit_seq<S: SeqAccess<'de>>(
                self,
                mut seq: S,
            ) -> std::result::Result<Self::Value, S::Error> {
                let mut values = Vec::new();
                while let Some(value) = seq.next_element::<StrictValue>()? {
                    values.push(value.0);
                }
                Ok(StrictValue(Value::Array(values)))
            }
            fn visit_str<E: de::Error>(self, value: &str) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(json!(value)))
            }
            fn visit_bool<E: de::Error>(self, value: bool) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(json!(value)))
            }
            fn visit_i64<E: de::Error>(self, value: i64) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(json!(value)))
            }
            fn visit_u64<E: de::Error>(self, value: u64) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(json!(value)))
            }
            fn visit_f64<E: de::Error>(self, value: f64) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(json!(value)))
            }
            fn visit_unit<E: de::Error>(self) -> std::result::Result<Self::Value, E> {
                Ok(StrictValue(Value::Null))
            }
        }
        deserializer.deserialize_any(StrictVisitor)
    }
}

/// False when the line is not JSON or repeats a key inside one object.
pub(super) fn strict_line(line: &str) -> bool {
    serde_json::from_str::<StrictValue>(line).is_ok()
}

fn identifier(value: &Value, engine: &RedactionEngine) -> Option<String> {
    let value = value.as_str()?;
    if value.is_empty()
        || value.len() > 200
        || !value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_.:/-".contains(&byte))
        || !value.as_bytes()[0].is_ascii_alphanumeric()
        || engine.redact(value).text != value
    {
        return None;
    }
    Some(value.to_owned())
}

#[derive(Debug, Clone)]
pub(crate) struct CaptureContext {
    source_sha256: String,
    events: Vec<Value>,
    gaps: BTreeSet<&'static str>,
    omitted_events: usize,
}

impl CaptureContext {
    pub(super) fn new(source_sha256: &str) -> Self {
        Self {
            source_sha256: source_sha256.to_owned(),
            events: Vec::new(),
            gaps: BTreeSet::from(["context_outside_segment_unknown"]),
            omitted_events: 0,
        }
    }

    pub(super) fn gap(&mut self, reason: &'static str) {
        self.gaps.insert(reason);
    }

    pub(super) fn omit(&mut self, reason: &'static str) {
        self.gap(reason);
        self.omitted_events += 1;
    }

    pub(super) fn record(
        &mut self,
        line: usize,
        raw_line: &str,
        object: &Value,
        assistant_before: usize,
        engine: &RedactionEngine,
    ) -> Result<()> {
        if self.events.len() >= MAX_EVENTS {
            self.omit("event_budget_exceeded");
            return Ok(());
        }
        let reviewer = object.get("recordType").and_then(Value::as_str) == Some("message");
        // Every reviewer-shaped record has a recordType, not only its message records.
        let reviewer_shape = object.get("recordType").is_some_and(Value::is_string);
        let message = &object["message"];
        let role = if reviewer {
            object["role"]
                .as_str()
                .filter(|role| !role.is_empty())
                .or_else(|| message["role"].as_str())
        } else {
            message["role"].as_str()
        };
        let native_role = role.filter(|role| matches!(*role, "user" | "assistant" | "toolResult"));
        let is_message = reviewer || object["type"].as_str() == Some("message");
        if !is_message || native_role.is_none() {
            self.gap("unprojected_native_record");
        }
        if reviewer
            && object["role"].is_string()
            && message["role"].is_string()
            && object["role"] != message["role"]
        {
            self.gap("conflicting_native_roles");
            self.omitted_events += 1;
            return Ok(());
        }
        let id = identifier(&object["id"], engine);
        let parent = identifier(&object["parentId"], engine);
        let parent_known =
            object.get("parentId").is_some() && (object["parentId"].is_null() || parent.is_some());
        if id.is_none() || !parent_known {
            self.gap("native_identity_or_parent_unavailable");
        }
        if id.is_some()
            && self
                .events
                .iter()
                .any(|event| event["id"].as_str() == id.as_deref())
        {
            self.gap("duplicate_native_id");
        }
        let mut blocks = Vec::new();
        let mut assistant_count = assistant_before;
        if is_message && matches!(native_role, Some("user" | "assistant")) {
            if let Some(content) = message["content"].as_array() {
                if content.len() > MAX_BLOCKS {
                    self.gap("block_budget_exceeded");
                }
                for (index, block) in content.iter().take(MAX_BLOCKS).enumerate() {
                    match block["type"].as_str() {
                        Some("text") => {
                            let Some(original) = block["text"].as_str() else {
                                self.gap("unsupported_content");
                                continue;
                            };
                            let text = original.trim();
                            if text.is_empty() {
                                continue;
                            }
                            if native_role == Some("assistant") {
                                assistant_count += 1;
                                if assistant_count > MAX_ASSISTANT_TEXTS {
                                    self.gap("legacy_assistant_excerpt_limit");
                                    continue;
                                }
                            }
                            let limit = if native_role == Some("user") {
                                500
                            } else {
                                300
                            };
                            let capped: String = text.chars().take(limit).collect();
                            let redacted = engine.redact(&capped).text;
                            let truncated = text.chars().count() > limit;
                            let changed = redacted != capped;
                            if truncated {
                                self.gap("text_truncated");
                            }
                            if changed {
                                self.gap("text_redacted");
                            }
                            blocks.push(json!({"index": index, "kind": "text", "text": redacted,
                                "truncated": truncated, "redacted": changed, "trimmed": original != text}));
                        }
                        Some("toolCall") if native_role == Some("assistant") => {
                            if block["name"].as_str().is_none_or(str::is_empty) {
                                self.gap("unsupported_content");
                                continue;
                            }
                            let summary = engine
                                .redact(&super::tool_summary(&block["arguments"]))
                                .text;
                            blocks.push(json!({"index": index, "kind": "tool_call",
                                "name": identifier(&block["name"], engine),
                                "call_id": identifier(&block["id"], engine), "summary": summary}));
                            self.gap("tool_arguments_summarized");
                        }
                        _ => {
                            self.gap("unsupported_content");
                        }
                    }
                }
            } else {
                self.gap("unsupported_content");
            }
        }
        if is_message && native_role == Some("toolResult") {
            self.gap("tool_result_body_not_retained");
        }
        let event = json!({"line": line, "record_sha256": hash(raw_line.as_bytes()),
            "format": if reviewer_shape { "reviewer" } else { "main" },
            "id": id, "parent_id": parent, "parent_known": parent_known,
            "role": if is_message { native_role } else { None }, "blocks": blocks,
            "tool_call_id": if is_message && native_role == Some("toolResult") { identifier(&message["toolCallId"], engine) } else { None },
            "reported_is_error": if is_message && native_role == Some("toolResult") { message["isError"].as_bool() } else { None }});
        self.events.push(event);
        if serde_json::to_vec(&self.value(0, &"0".repeat(64), 1, "pending", 0))?.len()
            > MAX_BYTES - 1024
        {
            self.events.pop();
            self.omitted_events += 1;
            self.gap("context_byte_budget_exceeded");
        }
        Ok(())
    }

    fn value(
        &self,
        captured_at_ms: i64,
        legacy_hash: &str,
        row_id: i64,
        session_id: &str,
        segment_index: i64,
    ) -> Value {
        let container = hash(
            json!(["pi", session_id, segment_index])
                .to_string()
                .as_bytes(),
        );
        json!({"version": "pi-capture-context-v1", "source_sha256": self.source_sha256,
            "source_ref": format!("pi-{row_id}"), "container_sha256": container,
            "captured_at_ms": captured_at_ms, "legacy_content_sha256": legacy_hash,
            "events": self.events, "gaps": self.gaps, "omitted_events": self.omitted_events,
            "record_hash_basis": "source_line_without_terminator", "completeness": "partial",
            "human_authorship_verified": false, "correction_application_verified": false})
    }

    pub(super) fn encode(
        &self,
        captured_at_ms: i64,
        legacy_hash: &str,
        row_id: i64,
        session_id: &str,
        segment_index: i64,
    ) -> Result<String> {
        ensure!(captured_at_ms >= 0, "invalid context capture time");
        ensure!(
            row_id > 0 && segment_index >= 0,
            "invalid context source identity"
        );
        let raw = serde_json::to_string(&self.value(
            captured_at_ms,
            legacy_hash,
            row_id,
            session_id,
            segment_index,
        ))?;
        ensure!(
            raw.len() <= MAX_BYTES,
            "Pi capture context exceeds byte limit"
        );
        Ok(raw)
    }
}
