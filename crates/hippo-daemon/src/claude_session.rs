use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::io::BufRead;
use std::path::Path;

use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use hippo_core::events::{
    CapturedOutput, EventEnvelope, EventPayload, GitState, ShellEvent, ShellKind,
};
use hippo_core::redaction::RedactionEngine;
use rusqlite::{Connection, OptionalExtension, params};
use sha2::{Digest, Sha256};
use tracing::{debug, error, info, warn};
use uuid::Uuid;

use crate::commands::send_event_fire_and_forget;
use crate::segment_usage::{SegmentUsage, UsageTotals};

const MAX_OUTPUT_BYTES: usize = 4096;

const SEGMENT_GAP_MS: i64 = 5 * 60 * 1000;

const MAX_SEGMENT_CHARS: usize = 12_000;

struct PendingToolUse {
    tool_use_id: String,
    name: String,
    input: serde_json::Value,
    timestamp: DateTime<Utc>,
    session_id: String,
    cwd: String,
    git_branch: Option<String>,
    git_repo: Option<String>,
}

fn format_tool_command(name: &str, input: &serde_json::Value) -> String {
    match name {
        "Bash" => input
            .get("command")
            .and_then(|v| v.as_str())
            .unwrap_or("bash")
            .to_string(),
        "Read" => {
            let path = input
                .get("file_path")
                .and_then(|v| v.as_str())
                .unwrap_or("<unknown>");
            format!("read {}", path)
        }
        "Edit" => {
            let path = input
                .get("file_path")
                .and_then(|v| v.as_str())
                .unwrap_or("<unknown>");
            format!("edit {}", path)
        }
        "Write" => {
            let path = input
                .get("file_path")
                .and_then(|v| v.as_str())
                .unwrap_or("<unknown>");
            format!("write {}", path)
        }
        "Grep" => {
            let pattern = input.get("pattern").and_then(|v| v.as_str()).unwrap_or("*");
            let path = input.get("path").and_then(|v| v.as_str()).unwrap_or(".");
            format!("grep '{}' {}", pattern, path)
        }
        "Glob" => {
            let pattern = input.get("pattern").and_then(|v| v.as_str()).unwrap_or("*");
            format!("glob '{}'", pattern)
        }
        "Agent" => {
            let desc = input
                .get("description")
                .and_then(|v| v.as_str())
                .unwrap_or("agent task");
            format!("agent: {}", desc)
        }
        "TaskCreate" => {
            let subject = input
                .get("subject")
                .and_then(|v| v.as_str())
                .unwrap_or("task");
            format!("task: {}", subject)
        }
        "TaskUpdate" => {
            let task_id = input.get("taskId").and_then(|v| v.as_str()).unwrap_or("?");
            let status = input.get("status").and_then(|v| v.as_str()).unwrap_or("?");
            format!("task-update: {} {}", task_id, status)
        }
        other => other.to_string(),
    }
}

/// Extract text content from a tool_result content field.
/// Content can be either a string or an array of content blocks.
fn extract_result_content(content: &serde_json::Value) -> Option<String> {
    content.as_str().map(str::to_string).or_else(|| {
        let parts: Vec<&str> = content
            .as_array()?
            .iter()
            .filter_map(|b| b.get("text").and_then(|t| t.as_str()))
            .collect();
        (!parts.is_empty()).then(|| parts.join("\n"))
    })
}

fn truncate_to_bytes(s: &str, max_bytes: usize) -> (&str, bool) {
    if s.len() <= max_bytes {
        return (s, false);
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    (&s[..end], true)
}

fn build_envelope(
    pending: &PendingToolUse,
    result_content: Option<&str>,
    result_is_error: bool,
    result_timestamp: Option<DateTime<Utc>>,
    hostname: &str,
) -> EventEnvelope {
    let command = format_tool_command(&pending.name, &pending.input);

    let exit_code = if result_is_error { 1 } else { 0 };

    let duration_ms = result_timestamp
        .map(|rt| {
            let diff = rt.signed_duration_since(pending.timestamp);
            diff.num_milliseconds().max(0) as u64
        })
        .unwrap_or(0);

    let session_id = Uuid::parse_str(&pending.session_id)
        .unwrap_or_else(|_| Uuid::new_v5(&Uuid::NAMESPACE_URL, pending.session_id.as_bytes()));

    let git_state = if pending.git_repo.is_some() || pending.git_branch.is_some() {
        Some(GitState {
            repo: pending.git_repo.clone(),
            branch: pending.git_branch.clone(),
            commit: None,
            is_dirty: false,
        })
    } else {
        None
    };

    let stdout = result_content.map(|content| {
        let original_bytes = content.len();
        let (truncated_str, was_truncated) = truncate_to_bytes(content, MAX_OUTPUT_BYTES);
        CapturedOutput {
            content: truncated_str.to_string(),
            truncated: was_truncated,
            original_bytes,
        }
    });

    let envelope_id = Uuid::new_v5(&Uuid::NAMESPACE_URL, pending.tool_use_id.as_bytes());

    let event = ShellEvent {
        session_id,
        command,
        exit_code,
        duration_ms,
        cwd: pending.cwd.clone().into(),
        hostname: hostname.to_string(),
        shell: ShellKind::Unknown("claude-code".to_string()),
        stdout,
        stderr: None,
        env_snapshot: HashMap::new(),
        git_state,
        redaction_count: 0,
        tool_name: Some(pending.name.clone()),
    };

    EventEnvelope {
        envelope_id,
        producer_version: 1,
        timestamp: pending.timestamp,
        payload: EventPayload::Shell(Box::new(event)),
        probe_tag: None,
    }
}

fn process_line(
    line: &str,
    pending: &mut HashMap<String, PendingToolUse>,
    git_repo_cache: &mut HashMap<String, Option<String>>,
    hostname: &str,
) -> Result<Vec<EventEnvelope>> {
    let line = line.trim();
    if line.is_empty() {
        return Ok(vec![]);
    }

    let value: serde_json::Value = serde_json::from_str(line).context("invalid JSON line")?;

    let msg_type = value.get("type").and_then(|v| v.as_str()).unwrap_or("");

    match msg_type {
        "assistant" | "user" => {}
        _ => return Ok(vec![]),
    }

    let content_array = match value
        .get("message")
        .and_then(|m| m.get("content"))
        .and_then(|c| c.as_array())
    {
        Some(arr) => arr,
        None => return Ok(vec![]),
    };

    let mut envelopes = Vec::new();

    if msg_type == "assistant" {
        let timestamp_str = value
            .get("timestamp")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let timestamp = timestamp_str
            .parse::<DateTime<Utc>>()
            .unwrap_or_else(|_| Utc::now());
        let session_id = value
            .get("sessionId")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let cwd = value
            .get("cwd")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let git_branch = value
            .get("gitBranch")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());

        for block in content_array {
            if block.get("type").and_then(|v| v.as_str()) == Some("tool_use") {
                let tool_use_id = block
                    .get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let name = block
                    .get("name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let input = block
                    .get("input")
                    .cloned()
                    .unwrap_or(serde_json::Value::Object(serde_json::Map::new()));

                if !tool_use_id.is_empty() {
                    let git_repo = git_repo_cache
                        .entry(cwd.clone())
                        .or_insert_with(|| crate::git_repo::derive_git_repo(Path::new(&cwd)))
                        .clone();
                    pending.insert(
                        tool_use_id.clone(),
                        PendingToolUse {
                            tool_use_id,
                            name,
                            input,
                            timestamp,
                            session_id: session_id.clone(),
                            cwd: cwd.clone(),
                            git_branch: git_branch.clone(),
                            git_repo,
                        },
                    );
                }
            }
        }
    } else if msg_type == "user" {
        let result_timestamp_str = value
            .get("timestamp")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let result_timestamp = result_timestamp_str.parse::<DateTime<Utc>>().ok();

        for block in content_array {
            if block.get("type").and_then(|v| v.as_str()) == Some("tool_result") {
                let tool_use_id = block
                    .get("tool_use_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");

                if let Some(pending_tool) = pending.remove(tool_use_id) {
                    let is_error = block
                        .get("is_error")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);

                    let content_val = block.get("content");
                    let content_text = content_val.and_then(extract_result_content);

                    let envelope = build_envelope(
                        &pending_tool,
                        content_text.as_deref(),
                        is_error,
                        result_timestamp,
                        hostname,
                    );
                    envelopes.push(envelope);
                }
            }
        }
    }

    Ok(envelopes)
}

#[derive(Debug, Clone)]
pub(crate) struct SessionSegment {
    session_id: String,
    project_dir: String,
    cwd: String,
    git_branch: Option<String>,
    segment_index: i64,
    start_time: i64,
    end_time: i64,
    pub(crate) user_prompts: Vec<String>,
    pub(crate) assistant_texts: Vec<String>,
    pub(crate) tool_calls: Vec<ToolCallSummary>,
    message_count: i64,
    usage: SegmentUsage,
    hooks: HookStats,
    source_file: String,
    is_subagent: bool,
    parent_session_id: Option<String>,
    subagent: SubagentMeta,
}

impl SessionSegment {
    fn has_content(&self) -> bool {
        !self.user_prompts.is_empty()
            || !self.tool_calls.is_empty()
            || !self.assistant_texts.is_empty()
    }
}

/// Subagent identity read from `<stem>.meta.json`, the sibling of a subagent
/// transcript `<stem>.jsonl`. Each field is `None` when the file or the key is
/// absent or has an unexpected type.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct SubagentMeta {
    agent_type: Option<String>,
    spawn_depth: Option<i64>,
    tool_use_id: Option<String>,
    finished: Option<bool>,
}

fn read_subagent_meta(path: &Path) -> SubagentMeta {
    use serde_json::Value;

    if !SessionFile::from_path(path).is_subagent {
        return SubagentMeta::default();
    }
    let meta_path = path.with_extension("meta.json");
    let obj = match std::fs::read(&meta_path)
        .map_err(anyhow::Error::from)
        .and_then(|bytes| Ok(serde_json::from_slice::<Value>(&bytes)?))
    {
        Ok(Value::Object(obj)) => obj,
        Ok(_) => {
            warn!(path = %meta_path.display(), "subagent meta.json is not a JSON object");
            return SubagentMeta::default();
        }
        Err(e) => {
            warn!(path = %meta_path.display(), %e, "subagent meta.json missing or unreadable");
            return SubagentMeta::default();
        }
    };

    let meta = SubagentMeta {
        agent_type: obj
            .get("agentType")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(String::from),
        spawn_depth: obj.get("spawnDepth").and_then(Value::as_i64),
        tool_use_id: obj
            .get("toolUseId")
            .and_then(Value::as_str)
            .map(String::from),
        finished: obj.get("finished").and_then(Value::as_bool),
    };
    let unexpected: Vec<&str> = [
        ("agentType", meta.agent_type.is_none()),
        ("spawnDepth", meta.spawn_depth.is_none()),
        (
            "toolUseId",
            obj.contains_key("toolUseId") && meta.tool_use_id.is_none(),
        ),
        (
            "finished",
            obj.contains_key("finished") && meta.finished.is_none(),
        ),
    ]
    .into_iter()
    .filter_map(|(key, bad)| bad.then_some(key))
    .collect();
    if !unexpected.is_empty() {
        warn!(
            path = %meta_path.display(),
            fields = ?unexpected,
            "subagent meta.json has missing or unexpected fields"
        );
    }
    meta
}

/// Stop-hook outcomes and permission decisions of one segment.
///
/// Holds counts and hook command names only. Hook output and `stopReason` text
/// are never read.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct HookStats {
    runs: i64,
    errors: i64,
    prevented_continuations: i64,
    names: BTreeSet<String>,
    decisions: BTreeMap<String, i64>,
}

impl HookStats {
    fn observe_system(
        &mut self,
        entry: &serde_json::Value,
        redaction: &RedactionEngine,
        bad: &mut bool,
    ) {
        if entry.get("subtype").and_then(|v| v.as_str()) != Some("stop_hook_summary") {
            return;
        }
        match entry.get("hookCount") {
            None => {}
            Some(v) => match json_whole(v).filter(|n| *n >= 0) {
                Some(n) => self.runs = self.runs.saturating_add(n),
                None => *bad = true,
            },
        }
        match entry.get("hookErrors") {
            None => {}
            Some(serde_json::Value::Array(a)) => self.errors += a.len() as i64,
            Some(_) => *bad = true,
        }
        match entry.get("preventedContinuation") {
            None => {}
            Some(serde_json::Value::Bool(b)) => self.prevented_continuations += i64::from(*b),
            Some(_) => *bad = true,
        }
        match entry.get("hookInfos") {
            None => {}
            Some(serde_json::Value::Array(infos)) => {
                for info in infos {
                    match info.get("command").and_then(|v| v.as_str()) {
                        Some(c) if !c.trim().is_empty() => {
                            self.names.insert(redaction.redact(c).text);
                        }
                        _ => *bad = true,
                    }
                }
            }
            Some(_) => *bad = true,
        }
    }

    /// Count the decision of one `user` record's `permissionDecision`.
    /// Current transcripts carry an object `{decision, source, reasonType}`
    /// and the key is `decision`; older ones carry a bare string. `source` and
    /// `reasonType` are ignored.
    fn observe_user(&mut self, entry: &serde_json::Value, bad: &mut bool) {
        let decision = match entry.get("permissionDecision") {
            None | Some(serde_json::Value::Null) => return,
            Some(serde_json::Value::String(d)) => Some(d.as_str()),
            Some(serde_json::Value::Object(o)) => o.get("decision").and_then(|v| v.as_str()),
            Some(_) => None,
        };
        match decision {
            Some(d) if !d.is_empty() => *self.decisions.entry(d.to_string()).or_insert(0) += 1,
            _ => *bad = true,
        }
    }

    fn names_json(&self) -> String {
        serde_json::to_string(&self.names).unwrap_or_else(|_| "[]".into())
    }

    fn decisions_json(&self) -> String {
        serde_json::to_string(&self.decisions).unwrap_or_else(|_| "{}".into())
    }
}

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub(crate) struct PrLink {
    number: Option<i64>,
    repo: Option<String>,
    url: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct SessionFacts {
    cost_usd: Option<f64>,
    duration_ms: Option<i64>,
    tool_duration_ms: Option<i64>,
    lines_added: Option<i64>,
    lines_removed: Option<i64>,
    title: Option<String>,
    cli_version: Option<String>,
    pr_links: Vec<PrLink>,
}

fn json_whole(v: &serde_json::Value) -> Option<i64> {
    v.as_i64().or_else(|| {
        v.as_f64()
            .filter(|f| f.is_finite() && f.abs() < 9.0e15)
            .map(|f| f.round() as i64)
    })
}

fn observe_fact_record(
    path: &Path,
    facts: &mut SessionFacts,
    entry_type: &str,
    entry: &serde_json::Value,
    redaction: &RedactionEngine,
    warned: &mut bool,
) {
    let mut bad = |what: &str| {
        if !*warned {
            *warned = true;
            warn!(
                path = %path.display(),
                "{entry_type} record has a missing or unexpected {what}; stored as NULL"
            );
        }
    };
    match entry_type {
        "cost-state" => {
            let mut whole = |key: &str| {
                let v = entry.get(key).and_then(json_whole);
                if v.is_none() {
                    bad(key);
                }
                v
            };
            let (duration, tool, added, removed) = (
                whole("totalDuration"),
                whole("totalToolDuration"),
                whole("totalLinesAdded"),
                whole("totalLinesRemoved"),
            );
            facts.duration_ms = duration;
            facts.tool_duration_ms = tool;
            facts.lines_added = added;
            facts.lines_removed = removed;
            facts.cost_usd = entry
                .get("totalCostUSD")
                .and_then(|v| v.as_f64())
                .filter(|f| f.is_finite());
            if facts.cost_usd.is_none() {
                bad("totalCostUSD");
            }
        }
        "ai-title" => match entry.get("aiTitle").and_then(|v| v.as_str()) {
            Some(t) if !t.trim().is_empty() => {
                facts.title = Some(redaction.redact(t.trim()).text);
            }
            _ => bad("aiTitle"),
        },
        "pr-link" => {
            let link = PrLink {
                number: entry.get("prNumber").and_then(json_whole),
                repo: entry
                    .get("prRepository")
                    .and_then(|v| v.as_str())
                    .map(String::from),
                url: entry
                    .get("prUrl")
                    .and_then(|v| v.as_str())
                    .map(|u| redaction.redact(u).text),
            };
            if link.number.is_none() && link.url.is_none() {
                bad("prNumber and prUrl");
            } else if !facts.pr_links.contains(&link) {
                facts.pr_links.push(link);
            }
        }
        _ => {}
    }
}

#[derive(Debug, Clone, serde::Serialize)]
pub(crate) struct ToolCallSummary {
    pub(crate) name: String,
    pub(crate) summary: String,
}

pub(crate) fn compute_segment_content_hash(seg: &SessionSegment) -> String {
    let tool_calls_json = serde_json::to_string(&seg.tool_calls).unwrap_or_else(|_| "[]".into());
    let user_prompts_json =
        serde_json::to_string(&seg.user_prompts).unwrap_or_else(|_| "[]".into());
    let assistant_text = seg.assistant_texts.join("\n");

    let mut hasher = Sha256::new();
    hasher.update(tool_calls_json.as_bytes());
    hasher.update(b"|");
    hasher.update(user_prompts_json.as_bytes());
    hasher.update(b"|");
    hasher.update(assistant_text.as_bytes());

    hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// Claude Code stores main transcripts in `<project>/<session>.jsonl` and subagents under
/// `<project>/<parent>/subagents/`, sometimes beneath `workflows/<workflow>/`.
/// Workflow `journal.jsonl` files are orchestration records. Paths retain the encoded project name.
pub(crate) struct SessionFile<'a> {
    path: &'a Path,
    pub(crate) project_dir: String,
    session_id: String,
    pub(crate) is_subagent: bool,
    pub(crate) parent_session_id: Option<String>,
}

impl<'a> SessionFile<'a> {
    pub(crate) fn from_path(path: &'a Path) -> Self {
        let name = |p: Option<&Path>| {
            p.and_then(Path::file_name)
                .and_then(|n| n.to_str())
                .map(str::to_string)
        };
        let is_journal = path.file_name() == Some(std::ffi::OsStr::new("journal.jsonl"));
        let subagents_dir = path
            .ancestors()
            .skip(1)
            .find(|dir| dir.file_name() == Some(std::ffi::OsStr::new("subagents")))
            .filter(|_| !is_journal);

        let (project_dir, parent_session_id) = match subagents_dir {
            Some(dir) => {
                let parent_uuid_dir = dir.parent();
                (
                    name(parent_uuid_dir.and_then(Path::parent)).unwrap_or_default(),
                    name(parent_uuid_dir),
                )
            }
            None => (name(path.parent()).unwrap_or_default(), None),
        };

        Self {
            path,
            project_dir,
            session_id: path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_string(),
            is_subagent: subagents_dir.is_some(),
            parent_session_id,
        }
    }
}

fn extract_tool_summary(block: &serde_json::Value) -> Option<ToolCallSummary> {
    let name = block.get("name").and_then(|v| v.as_str()).unwrap_or("");
    if name.is_empty() {
        return None;
    }
    let inp = block
        .get("input")
        .cloned()
        .unwrap_or(serde_json::Value::Object(Default::default()));

    let summary = match name {
        "Bash" => inp
            .get("command")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .chars()
            .take(200)
            .collect::<String>(),
        "Read" | "Write" | "Edit" => inp
            .get("file_path")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        "Grep" => {
            let pattern = inp.get("pattern").and_then(|v| v.as_str()).unwrap_or("");
            let path = inp.get("path").and_then(|v| v.as_str()).unwrap_or("");
            if path.is_empty() {
                pattern.to_string()
            } else {
                format!("{} in {}", pattern, path)
            }
        }
        "Glob" => inp
            .get("pattern")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        "Agent" => {
            let description: String = inp
                .get("description")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .chars()
                .take(100)
                .collect();
            match inp
                .get("subagent_type")
                .and_then(|v| v.as_str())
                .filter(|t| !t.is_empty())
            {
                Some(subagent_type) => format!("{subagent_type}: {description}"),
                None => description,
            }
        }
        _ => {
            if let Some(obj) = inp.as_object()
                && let Some((k, v)) = obj.iter().next()
            {
                let v_str = match v {
                    serde_json::Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                let truncated: String = v_str.chars().take(80).collect();
                format!("{}={}", k, truncated)
            } else {
                String::new()
            }
        }
    };

    Some(ToolCallSummary {
        name: name.to_string(),
        summary,
    })
}

fn extract_user_text(msg: &serde_json::Value) -> Option<String> {
    // msg can be a JSON string, or a dict with `content` that is either a
    // string or an array of content blocks. Skip anything that looks like
    // Claude-Code tooling noise (wrapped in `<...>` tags).
    if let Some(s) = msg.as_str() {
        let trimmed = s.trim();
        if trimmed.is_empty() || trimmed.starts_with('<') {
            return None;
        }
        return Some(trimmed.to_string());
    }

    let content = msg.get("content")?;
    if let Some(s) = content.as_str() {
        let trimmed = s.trim();
        if trimmed.is_empty() || trimmed.starts_with('<') {
            return None;
        }
        return Some(trimmed.to_string());
    }

    if let Some(arr) = content.as_array() {
        let texts: Vec<String> = arr
            .iter()
            .filter_map(|block| {
                if block.get("type").and_then(|t| t.as_str()) == Some("text") {
                    let text = block.get("text").and_then(|t| t.as_str()).unwrap_or("");
                    let trimmed = text.trim();
                    if !trimmed.is_empty() && !trimmed.starts_with('<') {
                        Some(trimmed.to_string())
                    } else {
                        None
                    }
                } else {
                    None
                }
            })
            .collect();
        if texts.is_empty() {
            None
        } else {
            Some(texts.join("\n"))
        }
    } else {
        None
    }
}

fn extract_assistant_content(msg: &serde_json::Value) -> (Vec<String>, Vec<ToolCallSummary>) {
    let mut texts = Vec::new();
    let mut tools = Vec::new();
    let arr = match msg.get("content").and_then(|c| c.as_array()) {
        Some(a) => a,
        None => return (texts, tools),
    };
    for block in arr {
        let ty = block.get("type").and_then(|t| t.as_str()).unwrap_or("");
        if ty == "text" {
            let text = block
                .get("text")
                .and_then(|t| t.as_str())
                .unwrap_or("")
                .trim();
            if text.len() > 20 {
                let truncated: String = text.chars().take(300).collect();
                texts.push(truncated);
            }
        } else if ty == "tool_use"
            && let Some(tc) = extract_tool_summary(block)
        {
            tools.push(tc);
        }
    }
    (texts, tools)
}

fn observe_assistant_meta(
    usage: &mut SegmentUsage,
    entry: &serde_json::Value,
    msg: &serde_json::Value,
) {
    if let Some(model) = msg.get("model").and_then(|v| v.as_str()) {
        usage.observe_model(model);
    }
    if let Some(model) = entry.get("requestedModel").and_then(|v| v.as_str()) {
        usage.observe_requested_model(model);
    }
    if let Some(effort) = entry.get("effort").and_then(|v| v.as_str()) {
        usage.observe_effort(effort);
    }
}

/// Parse `message.usage` of one `assistant` record into its `message.id` and
/// token counts. `user` records carry no `usage`. A missing or non-object
/// `usage` yields `None`; a non-numeric field counts as 0.
fn parse_assistant_usage(
    path: &Path,
    msg: &serde_json::Value,
    warned: &mut bool,
) -> Option<(Option<String>, UsageTotals)> {
    let raw = msg.get("usage")?;
    let Some(raw) = raw.as_object() else {
        if !*warned {
            *warned = true;
            warn!(
                path = %path.display(),
                "assistant message.usage is not an object; token counts left at 0"
            );
        }
        return None;
    };
    let field = |key: &str| raw.get(key).and_then(|v| v.as_i64()).unwrap_or(0).max(0);
    Some((
        msg.get("id").and_then(|v| v.as_str()).map(String::from),
        UsageTotals {
            input_tokens: field("input_tokens"),
            output_tokens: field("output_tokens"),
            cache_read_tokens: field("cache_read_input_tokens"),
            cache_creation_tokens: field("cache_creation_input_tokens"),
        },
    ))
}

/// Claude Code sets `forkedFrom` on every record it copies from the source transcript when a
/// client forks a session. T3 Code forks a session when it continues one.
fn is_fork_copy(entry: &serde_json::Value) -> bool {
    entry.get("forkedFrom").is_some_and(|v| !v.is_null())
}

struct ExtractedSession {
    segments: Vec<SessionSegment>,
    /// Indices of segments that hold only history copied from the forked session. The source
    /// transcript already supplies that content, so these are not in `segments`.
    copied_indices: Vec<i64>,
    facts: SessionFacts,
}

#[cfg(test)]
fn extract_segments(
    session_file: &SessionFile<'_>,
    redaction: &RedactionEngine,
) -> Result<Vec<SessionSegment>> {
    extract_session(session_file, redaction).map(|extracted| extracted.segments)
}

/// Copied records move the segment boundaries but add no content, so a segment keeps the index
/// it had before copies were skipped and an upsert cannot land on another segment's row.
fn extract_session(
    session_file: &SessionFile<'_>,
    redaction: &RedactionEngine,
) -> Result<ExtractedSession> {
    let file = std::fs::File::open(session_file.path)
        .with_context(|| format!("failed to open {}", session_file.path.display()))?;
    let reader = std::io::BufReader::new(file);

    let mut segments: Vec<SessionSegment> = Vec::new();
    let mut current: Option<SessionSegment> = None;
    let mut current_chars: usize = 0;
    let mut current_has_copies = false;
    let mut saw_copy = false;
    let mut saw_own_content = false;
    let mut last_user_time_ms: i64 = 0;
    let mut warned_usage = false;
    let mut warned_facts = false;
    let mut bad_hooks = false;
    let mut facts = SessionFacts::default();
    let mut usage_owner: HashMap<String, usize> = HashMap::new();

    for line_result in reader.lines() {
        let line = match line_result {
            Ok(l) => l,
            Err(_) => continue,
        };
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let entry: serde_json::Value = match serde_json::from_str(line) {
            Ok(v) => v,
            Err(_) => continue,
        };

        let entry_type = entry.get("type").and_then(|v| v.as_str()).unwrap_or("");

        if matches!(
            entry_type,
            "file-history-snapshot" | "progress" | "queue-operation" | "last-prompt"
        ) {
            continue;
        }

        if matches!(entry_type, "cost-state" | "pr-link" | "ai-title") {
            observe_fact_record(
                session_file.path,
                &mut facts,
                entry_type,
                &entry,
                redaction,
                &mut warned_facts,
            );
            continue;
        }

        let ts_ms = entry
            .get("timestamp")
            .and_then(|v| v.as_str())
            .and_then(|s| s.parse::<DateTime<Utc>>().ok())
            .map(|dt| dt.timestamp_millis())
            .unwrap_or(0);

        let cwd = entry
            .get("cwd")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let git_branch = entry
            .get("gitBranch")
            .and_then(|v| v.as_str())
            .map(String::from);

        if current.is_none() && matches!(entry_type, "user" | "assistant" | "system") {
            let now_ms = if ts_ms > 0 {
                ts_ms
            } else {
                Utc::now().timestamp_millis()
            };
            current = Some(SessionSegment {
                session_id: session_file.session_id.clone(),
                project_dir: session_file.project_dir.clone(),
                cwd: cwd.clone(),
                git_branch: git_branch.clone(),
                segment_index: segments.len() as i64,
                start_time: now_ms,
                end_time: now_ms,
                user_prompts: Vec::new(),
                assistant_texts: Vec::new(),
                tool_calls: Vec::new(),
                message_count: 0,
                usage: SegmentUsage::default(),
                hooks: HookStats::default(),
                source_file: session_file.path.to_string_lossy().into_owned(),
                is_subagent: session_file.is_subagent,
                parent_session_id: session_file.parent_session_id.clone(),
                subagent: SubagentMeta::default(),
            });
        }

        let seg = match current.as_mut() {
            Some(s) => s,
            None => continue,
        };

        if entry_type == "user" && last_user_time_ms > 0 && ts_ms > 0 {
            let gap = ts_ms - last_user_time_ms;
            if (gap > SEGMENT_GAP_MS || current_chars > MAX_SEGMENT_CHARS)
                && (seg.has_content() || current_has_copies)
            {
                let finished = current.take().expect("seg exists");
                let next_index = segments.len() as i64 + 1;
                segments.push(finished);
                current = Some(SessionSegment {
                    session_id: session_file.session_id.clone(),
                    project_dir: session_file.project_dir.clone(),
                    cwd: if cwd.is_empty() {
                        segments.last().map(|s| s.cwd.clone()).unwrap_or_default()
                    } else {
                        cwd.clone()
                    },
                    git_branch: git_branch
                        .clone()
                        .or_else(|| segments.last().and_then(|s| s.git_branch.clone())),
                    segment_index: next_index,
                    start_time: ts_ms,
                    end_time: ts_ms,
                    user_prompts: Vec::new(),
                    assistant_texts: Vec::new(),
                    tool_calls: Vec::new(),
                    message_count: 0,
                    usage: SegmentUsage::default(),
                    hooks: HookStats::default(),
                    source_file: session_file.path.to_string_lossy().into_owned(),
                    is_subagent: session_file.is_subagent,
                    parent_session_id: session_file.parent_session_id.clone(),
                    subagent: SubagentMeta::default(),
                });
                current_chars = 0;
                current_has_copies = false;
            }
        }

        let seg = match current.as_mut() {
            Some(s) => s,
            None => continue,
        };

        // A compaction summary written before the fork has work of its own restates the copied
        // history, but carries no marker.
        let copied = is_fork_copy(&entry)
            || (saw_copy
                && !saw_own_content
                && entry.get("isCompactSummary").and_then(|v| v.as_bool()) == Some(true));
        if copied {
            saw_copy = true;
            let msg = entry.get("message").unwrap_or(&serde_json::Value::Null);
            let chars = if entry_type == "user" {
                if ts_ms > 0 {
                    last_user_time_ms = ts_ms;
                }
                extract_user_text(msg).map(|text| text.chars().take(500).map(char::len_utf8).sum())
            } else if entry_type == "assistant" {
                let (texts, tools) = extract_assistant_content(msg);
                (!texts.is_empty() || !tools.is_empty()).then(|| {
                    texts.iter().map(String::len).sum::<usize>()
                        + tools.iter().map(|t| t.summary.len()).sum::<usize>()
                })
            } else {
                None
            };
            if let Some(chars) = chars {
                current_chars += chars;
                current_has_copies = true;
            }
            continue;
        }

        if ts_ms > 0 {
            if seg.message_count == 0 {
                seg.start_time = ts_ms;
                seg.end_time = ts_ms;
            }
            seg.end_time = seg.end_time.max(ts_ms);
        }
        if seg.message_count == 0 && git_branch.is_some() {
            seg.git_branch = git_branch;
        }
        seg.message_count += 1;

        if !cwd.is_empty() {
            seg.cwd = cwd;
        }
        if let Some(entrypoint) = entry.get("entrypoint").and_then(|v| v.as_str()) {
            seg.usage
                .observe_launcher(&redaction.redact(entrypoint).text);
        }

        if entry_type == "system" {
            seg.hooks.observe_system(&entry, redaction, &mut bad_hooks);
        } else if entry_type == "user" {
            seg.hooks.observe_user(&entry, &mut bad_hooks);
            if ts_ms > 0 {
                last_user_time_ms = ts_ms;
            }
            let msg = entry
                .get("message")
                .cloned()
                .unwrap_or_else(|| entry.get("content").cloned().unwrap_or_default());
            if let Some(text) = extract_user_text(&msg) {
                let truncated: String = text.chars().take(500).collect();
                current_chars += truncated.len();
                seg.user_prompts.push(redaction.redact(&truncated).text);
                saw_own_content = true;
            }
        } else if entry_type == "assistant" {
            let msg = entry.get("message").cloned().unwrap_or_default();
            let (texts, tools) = extract_assistant_content(&msg);
            current_chars += texts.iter().map(|t| t.len()).sum::<usize>();
            current_chars += tools.iter().map(|t| t.summary.len()).sum::<usize>();
            saw_own_content |= !texts.is_empty() || !tools.is_empty();
            for t in texts {
                seg.assistant_texts.push(redaction.redact(&t).text);
            }
            for t in tools {
                seg.tool_calls.push(ToolCallSummary {
                    name: t.name,
                    summary: redaction.redact(&t.summary).text,
                });
            }
            observe_assistant_meta(&mut seg.usage, &entry, &msg);
            if let Some(v) = entry.get("version").and_then(|v| v.as_str()) {
                facts.cli_version = Some(v.to_string());
            }
            // Claude streams one API turn as several records sharing
            // `message.id`, and a segment split can fall between them. The
            // turn belongs to the segment where its id first appeared; later
            // records update that segment's maximum.
            if let Some((id, tokens)) =
                parse_assistant_usage(session_file.path, &msg, &mut warned_usage)
            {
                match id {
                    Some(id) => match usage_owner.get(&id).copied() {
                        Some(idx) if idx < segments.len() => {
                            segments[idx].usage.record_message(Some(&id), tokens)
                        }
                        Some(_) => seg.usage.record_message(Some(&id), tokens),
                        None => {
                            usage_owner.insert(id.clone(), segments.len());
                            seg.usage.record_message(Some(&id), tokens);
                        }
                    },
                    None => seg.usage.record_message(None, tokens),
                }
            }
        }
    }

    if bad_hooks {
        warn!(
            path = %session_file.path.display(),
            "stop_hook_summary or permissionDecision has a field of the wrong type; it contributed nothing"
        );
    }

    if let Some(last) = current
        && (last.has_content() || current_has_copies)
    {
        segments.push(last);
    }

    let (segments, copied): (Vec<_>, Vec<_>) =
        segments.into_iter().partition(SessionSegment::has_content);

    Ok(ExtractedSession {
        segments: collapse_adjacent_identical_segments(segments),
        copied_indices: copied.iter().map(|seg| seg.segment_index).collect(),
        facts,
    })
}

/// Returns whether the stored segment indices and hashes match the transcript, and its latest
/// segment end time. Claude can change metadata long after the final conversation event.
pub(crate) fn session_file_matches_db(
    conn: &Connection,
    path: &Path,
) -> Result<(bool, Option<i64>)> {
    let redaction = RedactionEngine::builtin();
    let session_file = SessionFile::from_path(path);
    let ExtractedSession {
        segments,
        copied_indices,
        ..
    } = extract_session(&session_file, &redaction)?;

    let mut stmt = conn.prepare(
        "SELECT segment_index, content_hash
         FROM agentic_sessions
         WHERE source_file = ?1
           AND harness = 'claude-code'
           AND probe_tag IS NULL",
    )?;
    let mut stored = stmt
        .query_map([path.to_string_lossy().as_ref()], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, Option<String>>(1)?))
        })?
        .collect::<rusqlite::Result<HashMap<_, _>>>()?;
    // Rows stored before copied history was skipped are not a capture gap.
    for index in &copied_indices {
        stored.remove(index);
    }

    let matches = stored.len() == segments.len()
        && segments.iter().all(|segment| {
            stored
                .get(&segment.segment_index)
                .and_then(Option::as_deref)
                .is_some_and(|hash| hash == compute_segment_content_hash(segment))
        });
    let latest_end = segments.iter().map(|segment| segment.end_time).max();

    Ok((matches, latest_end))
}

/// Return the newest timestamp carried by an extractable semantic segment.
///
/// Callers use this instead of filesystem mtime when deciding whether a
/// Claude transcript is active. Claude may retouch completed files for
/// metadata-only changes hours after the conversation ended. A fork with no work of its own
/// has nothing to capture and reports `Some(0)`.
pub(crate) fn session_file_latest_event_ms(path: &Path) -> Result<Option<i64>> {
    let redaction = RedactionEngine::disabled();
    let session_file = SessionFile::from_path(path);
    let extracted = extract_session(&session_file, &redaction)?;
    let latest = extracted.segments.iter().map(|seg| seg.end_time).max();
    Ok(latest.or((!extracted.copied_indices.is_empty()).then_some(0)))
}

fn collapse_adjacent_identical_segments(mut segments: Vec<SessionSegment>) -> Vec<SessionSegment> {
    while segments.len() >= 2 {
        let n = segments.len();
        if compute_segment_content_hash(&segments[n - 2])
            == compute_segment_content_hash(&segments[n - 1])
        {
            segments.pop();
        } else {
            break;
        }
    }
    segments
}

fn build_summary_text(seg: &SessionSegment) -> String {
    let mut out = String::new();
    let branch = seg.git_branch.as_deref().unwrap_or("unknown");
    out.push_str(&format!(
        "Claude Code session segment (project: {}, branch: {})\n",
        seg.cwd, branch
    ));
    if seg.start_time > 0 && seg.end_time > 0 {
        let start = DateTime::<Utc>::from_timestamp_millis(seg.start_time)
            .map(|d| d.format("%Y-%m-%d %H:%M").to_string())
            .unwrap_or_default();
        let end = DateTime::<Utc>::from_timestamp_millis(seg.end_time)
            .map(|d| d.format("%H:%M").to_string())
            .unwrap_or_default();
        out.push_str(&format!("Time: {} - {}\n", start, end));
    }
    if !seg.user_prompts.is_empty() {
        out.push_str("\nUser prompts:\n");
        for p in &seg.user_prompts {
            out.push_str(&format!("- {}\n", p));
        }
    }
    if !seg.tool_calls.is_empty() {
        out.push_str(&format!("\nTool calls ({}):\n", seg.tool_calls.len()));
        for t in &seg.tool_calls {
            out.push_str(&format!("- {}: {}\n", t.name, t.summary));
        }
    }
    if !seg.assistant_texts.is_empty() {
        out.push_str("\nAssistant reasoning:\n");
        out.push_str(&seg.assistant_texts.join("\n\n"));
        out.push('\n');
    }
    out
}

fn decide_enqueue(
    was_insert: bool,
    current_hash: &str,
    prior_last_enriched_hash: Option<&str>,
    prior_queue_status: Option<&str>,
) -> bool {
    if was_insert {
        return true;
    }
    if prior_queue_status == Some("processing") {
        return false;
    }
    if prior_last_enriched_hash == Some(current_hash) {
        return false;
    }
    true
}

#[cfg(test)]
fn insert_segments(
    conn: &Connection,
    segments: &[SessionSegment],
) -> rusqlite::Result<(usize, usize)> {
    insert_segments_with_facts(conn, segments, None)
}

fn insert_segments_with_facts(
    conn: &Connection,
    segments: &[SessionSegment],
    facts: Option<&SessionFacts>,
) -> rusqlite::Result<(usize, usize)> {
    let mut inserted = 0usize;
    let mut skipped = 0usize;
    let now_ms = Utc::now().timestamp_millis();

    let tx = conn.unchecked_transaction()?;

    for seg in segments {
        let summary_text = build_summary_text(seg);
        let tool_calls_json =
            serde_json::to_string(&seg.tool_calls).unwrap_or_else(|_| "[]".into());
        let user_prompts_json =
            serde_json::to_string(&seg.user_prompts).unwrap_or_else(|_| "[]".into());
        let is_subagent_int: i64 = if seg.is_subagent { 1 } else { 0 };

        let content_hash = compute_segment_content_hash(seg);

        #[allow(clippy::type_complexity)]
        let prior: Option<(i64, Option<String>, Option<String>, Option<String>)> = tx
            .query_row(
                "SELECT s.id, s.content_hash, s.last_enriched_content_hash,
                        q.status
                 FROM agentic_sessions s
                 LEFT JOIN agentic_enrichment_queue q ON q.session_id = s.id
                 WHERE s.session_id = ?1
                   AND s.harness = 'claude-code'
                   AND s.segment_index = ?2",
                params![seg.session_id, seg.segment_index],
                |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, Option<String>>(1)?,
                        row.get::<_, Option<String>>(2)?,
                        row.get::<_, Option<String>>(3)?,
                    ))
                },
            )
            .optional()?;

        let was_insert = prior.is_none();
        let prior_content_hash = prior.as_ref().and_then(|(_, h, _, _)| h.as_deref());
        let prior_last_enriched_hash = prior.as_ref().and_then(|(_, _, h, _)| h.as_deref());
        let prior_queue_status = prior.as_ref().and_then(|(_, _, _, s)| s.as_deref());

        tx.execute(
            "INSERT INTO agentic_sessions
                (session_id, harness, segment_index, model, agent, project_dir, cwd,
                 git_branch, slug, title, parent_session_id, is_subagent, summary_text,
                 tool_calls_json, user_prompts_json, source_file, snapshot_diffs_json,
                 commit_messages_json, message_count, token_count, start_time, end_time,
                 content_hash, created_at, requested_model, effort, input_tokens,
                 output_tokens, cache_read_tokens, cache_creation_tokens, spawn_depth,
                 parent_tool_use_id, subagent_finished, hook_runs, hook_errors,
                 prevented_continuations, hook_names_json, permission_decisions_json,
                 launcher)
             VALUES (?1, 'claude-code', ?2, ?22, ?18, ?3, ?4, ?5, '', ?29, ?6, ?7, ?8,
                     ?9, ?10, ?11, 'null', '[]', ?12, ?13, ?14, ?15, ?16, ?17,
                     ?23, ?24, ?25, ?26, ?27, ?28, ?19, ?20, ?21, ?30, ?31, ?32, ?33, ?34,
                     ?35)
             ON CONFLICT (session_id, harness, segment_index) DO UPDATE SET
                 end_time                  = excluded.end_time,
                 summary_text              = excluded.summary_text,
                 tool_calls_json           = excluded.tool_calls_json,
                 user_prompts_json         = excluded.user_prompts_json,
                 message_count             = excluded.message_count,
                 token_count               = excluded.token_count,
                 content_hash              = excluded.content_hash,
                 agent                     = excluded.agent,
                 model                     = excluded.model,
                 requested_model           = excluded.requested_model,
                 effort                    = excluded.effort,
                 launcher                  = excluded.launcher,
                 input_tokens              = excluded.input_tokens,
                 output_tokens             = excluded.output_tokens,
                 cache_read_tokens         = excluded.cache_read_tokens,
                 cache_creation_tokens     = excluded.cache_creation_tokens,
                 spawn_depth               = excluded.spawn_depth,
                 parent_tool_use_id        = excluded.parent_tool_use_id,
                 subagent_finished         = excluded.subagent_finished,
                 hook_runs                 = excluded.hook_runs,
                 hook_errors               = excluded.hook_errors,
                 prevented_continuations   = excluded.prevented_continuations,
                 hook_names_json           = excluded.hook_names_json,
                 permission_decisions_json = excluded.permission_decisions_json,
                 title                     = CASE WHEN excluded.title <> ''
                                             THEN excluded.title ELSE agentic_sessions.title END,
                 is_subagent               = excluded.is_subagent,
                 parent_session_id         = excluded.parent_session_id,
                 project_dir               = excluded.project_dir",
            params![
                seg.session_id,
                seg.segment_index,
                seg.project_dir,
                seg.cwd,
                seg.git_branch,
                seg.parent_session_id,
                is_subagent_int,
                summary_text,
                tool_calls_json,
                user_prompts_json,
                seg.source_file,
                seg.message_count,
                seg.usage.token_count(),
                seg.start_time,
                seg.end_time,
                content_hash,
                now_ms,
                seg.subagent.agent_type.as_deref().unwrap_or(""),
                seg.subagent.spawn_depth,
                seg.subagent.tool_use_id,
                seg.subagent.finished.map(i64::from),
                seg.usage.model().unwrap_or(""),
                seg.usage.requested_model(),
                seg.usage.effort(),
                seg.usage.totals().input_tokens,
                seg.usage.totals().output_tokens,
                seg.usage.totals().cache_read_tokens,
                seg.usage.totals().cache_creation_tokens,
                facts.and_then(|f| f.title.as_deref()).unwrap_or(""),
                seg.hooks.runs,
                seg.hooks.errors,
                seg.hooks.prevented_continuations,
                seg.hooks.names_json(),
                seg.hooks.decisions_json(),
                seg.usage.launcher(),
            ],
        )?;

        let agentic_session_id: i64 = if was_insert {
            tx.last_insert_rowid()
        } else {
            prior.as_ref().map(|(id, _, _, _)| *id).unwrap()
        };

        let hash_changed = if prior.is_some() {
            prior_content_hash
                .map(|h| h != content_hash.as_str())
                .unwrap_or(true)
        } else {
            false
        };
        if was_insert || hash_changed {
            inserted += 1;
        } else {
            skipped += 1;
        }

        let is_empty = seg.user_prompts.is_empty()
            && seg.tool_calls.is_empty()
            && seg.assistant_texts.is_empty();

        let already_pending =
            prior.is_some() && !hash_changed && prior_queue_status == Some("pending");

        if !is_empty
            && !already_pending
            && decide_enqueue(
                was_insert,
                &content_hash,
                prior_last_enriched_hash,
                prior_queue_status,
            )
        {
            tx.execute(
                "INSERT INTO agentic_enrichment_queue
                     (session_id, status, retry_count, error_message, enqueued_at, updated_at)
                 VALUES (?1, 'pending', 0, NULL, ?2, ?2)
                 ON CONFLICT(session_id) DO UPDATE SET
                     status        = 'pending',
                     retry_count   = 0,
                     error_message = NULL,
                     updated_at    = excluded.updated_at
                 WHERE agentic_enrichment_queue.status != 'processing'",
                params![agentic_session_id, now_ms],
            )?;
        }

        if was_insert || hash_changed {
            let seg_ts = seg.end_time;
            match tx.execute(
                "UPDATE source_health
                 SET last_event_ts        = MAX(COALESCE(last_event_ts, 0), ?1),
                     last_success_ts      = ?2,
                     events_last_1h       = events_last_1h + 1,
                     events_last_24h      = events_last_24h + 1,
                     consecutive_failures = 0,
                     updated_at           = ?2
                 WHERE source = 'agentic-session-claude'",
                rusqlite::params![seg_ts, now_ms],
            ) {
                Err(e) if !crate::is_missing_source_health_table_error(&e) => {
                    warn!("source_health session update failed: {e}");
                }
                _ => {}
            }
        }
    }

    if let Some(facts) = facts
        && let Some(first) = segments.first()
    {
        upsert_session_facts(&tx, &first.session_id, facts, now_ms)?;
    }

    tx.commit()?;
    Ok((inserted, skipped))
}

fn upsert_session_facts(
    conn: &Connection,
    session_id: &str,
    facts: &SessionFacts,
    now_ms: i64,
) -> rusqlite::Result<()> {
    let pr_links_json = serde_json::to_string(&facts.pr_links).unwrap_or_else(|_| "[]".into());
    conn.execute(
        "INSERT INTO agentic_session_facts
            (session_id, harness, cost_usd, duration_ms, tool_duration_ms, lines_added,
             lines_removed, title, cli_version, pr_links_json, updated_at)
         VALUES (?1, 'claude-code', ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
         ON CONFLICT (session_id, harness) DO UPDATE SET
             cost_usd         = COALESCE(excluded.cost_usd, cost_usd),
             duration_ms      = COALESCE(excluded.duration_ms, duration_ms),
             tool_duration_ms = COALESCE(excluded.tool_duration_ms, tool_duration_ms),
             lines_added      = COALESCE(excluded.lines_added, lines_added),
             lines_removed    = COALESCE(excluded.lines_removed, lines_removed),
             title            = COALESCE(excluded.title, title),
             cli_version      = COALESCE(excluded.cli_version, cli_version),
             pr_links_json    = CASE WHEN excluded.pr_links_json <> '[]'
                                THEN excluded.pr_links_json ELSE pr_links_json END,
             updated_at       = excluded.updated_at",
        params![
            session_id,
            facts.cost_usd,
            facts.duration_ms,
            facts.tool_duration_ms,
            facts.lines_added,
            facts.lines_removed,
            facts.title,
            facts.cli_version,
            pr_links_json,
            now_ms,
        ],
    )?;
    Ok(())
}

fn try_insert_segments(
    conn: &Connection,
    segments: &[SessionSegment],
    facts: Option<&SessionFacts>,
) -> (usize, usize, usize) {
    match crate::with_busy_retry("claude_session_insert", || {
        insert_segments_with_facts(conn, segments, facts)
    }) {
        Ok((inserted, skipped)) => (inserted, skipped, 0),
        Err(e) => {
            if crate::is_sqlite_busy(&e) {
                error!(
                    %e,
                    "failed to insert session segments after SQLITE_BUSY retry"
                );
            } else {
                error!(%e, "failed to insert session segments");
            }
            (0, 0, 1)
        }
    }
}

pub(crate) fn repair_subagent_identity(conn: &Connection) -> rusqlite::Result<usize> {
    repair_subagent_identity_in_batches(conn, REPAIR_BATCH_SIZE)
}

const REPAIR_BATCH_SIZE: usize = 500;

fn repair_subagent_identity_in_batches(
    conn: &Connection,
    batch_size: usize,
) -> rusqlite::Result<usize> {
    // Read-only scan outside any transaction, so no read snapshot is later
    // upgraded to a write (which fails with SQLITE_BUSY_SNAPSHOT, ignoring
    // busy_timeout, if another writer committed in between).
    let fixes: Vec<(i64, Option<String>, String)> = conn
        .prepare(
            "SELECT id, source_file FROM agentic_sessions
             WHERE harness = 'claude-code'
               AND source_file LIKE '%/subagents/%'
               AND is_subagent = 0",
        )?
        .query_map([], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
        })?
        .filter_map(|row| match row {
            Ok((id, source_file)) => {
                let identity = SessionFile::from_path(Path::new(&source_file));
                identity
                    .is_subagent
                    .then(|| Ok((id, identity.parent_session_id, identity.project_dir)))
            }
            Err(e) => Some(Err(e)),
        })
        .collect::<rusqlite::Result<_>>()?;

    let mut repaired = 0usize;
    for batch in fixes.chunks(batch_size.max(1)) {
        // IMMEDIATE takes the write lock up front, so busy_timeout applies.
        let tx =
            rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)?;
        for (id, parent_session_id, project_dir) in batch {
            repaired += tx.execute(
                "UPDATE agentic_sessions
                 SET is_subagent = 1, parent_session_id = ?2, project_dir = ?3
                 WHERE id = ?1 AND is_subagent = 0",
                params![id, parent_session_id, project_dir],
            )?;
        }
        tx.commit()?;
    }
    Ok(repaired)
}

fn extract_segments_for_ingest(path: &Path) -> Result<(Vec<SessionSegment>, SessionFacts)> {
    let redaction = RedactionEngine::builtin();
    let ExtractedSession {
        mut segments,
        copied_indices,
        facts,
    } = extract_session(&SessionFile::from_path(path), &redaction)?;
    if !copied_indices.is_empty() {
        debug!(
            path = %path.display(),
            skipped = copied_indices.len(),
            "skipped segments copied from a forked session"
        );
    }
    let subagent = read_subagent_meta(path);
    for seg in &mut segments {
        seg.subagent = subagent.clone();
    }
    Ok((segments, facts))
}

/// Extract segments from a JSONL session file and insert them into the given
/// connection. Used by the FS watcher (per-event invocation in a `spawn_blocking`
/// task with its own connection). Returns `(inserted, skipped, errors)`.
pub fn ingest_session_file(conn: &Connection, path: &Path) -> (usize, usize, usize) {
    let (segments, facts) = match extract_segments_for_ingest(path) {
        Ok(s) => s,
        Err(e) => {
            warn!(path = %path.display(), %e, "failed to extract session segments");
            return (0, 0, 1);
        }
    };

    if segments.is_empty() {
        return (0, 0, 0);
    }

    try_insert_segments(conn, &segments, Some(&facts))
}

fn write_session_segments(db_path: &Path, path: &Path) -> (usize, usize, usize) {
    let (segments, facts) = match extract_segments_for_ingest(path) {
        Ok(s) => s,
        Err(e) => {
            warn!(path = %path.display(), %e, "failed to extract session segments");
            return (0, 0, 1);
        }
    };

    if segments.is_empty() {
        return (0, 0, 0);
    }

    let conn = match hippo_core::storage::open_db(db_path) {
        Ok(c) => c,
        Err(e) => {
            error!(db = %db_path.display(), %e, "failed to open DB for segment write");
            return (0, 0, 1);
        }
    };

    try_insert_segments(&conn, &segments, Some(&facts))
}

/// Run the importer in batch mode: read all lines, send all events, exit.
/// Returns (events_sent, errors).
pub async fn ingest_batch(
    path: &Path,
    socket_path: &Path,
    timeout_ms: u64,
    db_path: &Path,
) -> Result<(usize, usize)> {
    // nosemgrep: rust.actix.path-traversal.tainted-path.tainted-path
    let file =
        std::fs::File::open(path).with_context(|| format!("failed to open {}", path.display()))?;
    let reader = std::io::BufReader::new(file);

    let hostname = hostname::get()
        .map(|h| h.to_string_lossy().to_string())
        .unwrap_or_else(|_| "unknown".to_string());
    let mut pending: HashMap<String, PendingToolUse> = HashMap::new();
    let mut git_repo_cache: HashMap<String, Option<String>> = HashMap::new();
    let mut sent = 0usize;
    let mut errors = 0usize;
    let mut line_num = 0usize;

    for line_result in reader.lines() {
        line_num += 1;
        let line = match line_result {
            Ok(l) => l,
            Err(e) => {
                warn!(line_num, %e, "failed to read line");
                errors += 1;
                continue;
            }
        };

        let envelopes = match process_line(&line, &mut pending, &mut git_repo_cache, &hostname) {
            Ok(envs) => envs,
            Err(e) => {
                warn!(line_num, %e, "skipping line");
                errors += 1;
                continue;
            }
        };

        for envelope in envelopes {
            match send_event_fire_and_forget(socket_path, &envelope, timeout_ms).await {
                Ok(()) => {
                    sent += 1;
                    if sent.is_multiple_of(50) {
                        info!(sent, "batch progress");
                    }
                }
                Err(e) => {
                    error!(%e, "failed to send event");
                    errors += 1;
                }
            }
        }
    }

    let orphans: Vec<PendingToolUse> = pending.into_values().collect();
    for orphan in orphans {
        let envelope = build_envelope(&orphan, None, false, None, &hostname);
        match send_event_fire_and_forget(socket_path, &envelope, timeout_ms).await {
            Ok(()) => {
                sent += 1;
                if sent.is_multiple_of(50) {
                    info!(sent, "batch progress");
                }
            }
            Err(e) => {
                error!(%e, "failed to send orphan event");
                errors += 1;
            }
        }
    }

    let (segments_inserted, segments_skipped, segment_errors) =
        write_session_segments(db_path, path);
    if segments_inserted > 0 || segments_skipped > 0 || segment_errors > 0 {
        info!(
            segments_inserted,
            segments_skipped, segment_errors, "claude_sessions segments upserted"
        );
    }
    errors += segment_errors;

    Ok((sent, errors))
}

#[cfg(test)]
mod tests {
    use super::*;
    use hippo_core::events::EventPayload;

    fn process_line(
        line: &str,
        pending: &mut HashMap<String, PendingToolUse>,
        hostname: &str,
    ) -> Result<Vec<EventEnvelope>> {
        let mut cache: HashMap<String, Option<String>> = HashMap::new();
        super::process_line(line, pending, &mut cache, hostname)
    }

    #[test]
    fn latest_event_ms_matches_builtin_extraction_end_time() {
        use crate::watch_claude_sessions::make_test_jsonl_line;

        let tmp = tempfile::tempdir().unwrap();
        let session_id = "equiv-session";
        let path = tmp.path().join(format!("{session_id}.jsonl"));
        let content = [
            make_test_jsonl_line(session_id, 0, "user", "start AKIAIOSFODNN7EXAMPLE"),
            make_test_jsonl_line(session_id, 5, "assistant", "working AKIAIOSFODNN7EXAMPLE"),
            make_test_jsonl_line(session_id, 9, "user", "done"),
        ]
        .join("\n");
        std::fs::write(&path, content).unwrap();

        let builtin_segments =
            extract_segments(&SessionFile::from_path(&path), &RedactionEngine::builtin()).unwrap();
        let builtin_end = builtin_segments.iter().map(|s| s.end_time).max();

        let disabled_end = session_file_latest_event_ms(&path).unwrap();

        assert_eq!(
            disabled_end, builtin_end,
            "disabled-redaction end_time must equal builtin-redaction end_time"
        );
        assert_eq!(
            disabled_end,
            Some((1_700_000_000 + 9) * 1000),
            "newest event is the last user prompt"
        );
        assert!(
            builtin_segments.iter().any(|s| s
                .user_prompts
                .iter()
                .chain(&s.assistant_texts)
                .any(|t| t.contains("[REDACTED]"))),
            "builtin must have redacted the AWS key"
        );
    }

    #[test]
    fn test_format_tool_command_edit() {
        let input = serde_json::json!({"file_path": "/foo/bar.rs"});
        assert_eq!(format_tool_command("Edit", &input), "edit /foo/bar.rs");
    }

    #[test]
    fn test_format_tool_command_write() {
        let input = serde_json::json!({"file_path": "/foo/bar.rs"});
        assert_eq!(format_tool_command("Write", &input), "write /foo/bar.rs");
    }

    #[test]
    fn test_format_tool_command_grep() {
        let input = serde_json::json!({"pattern": "TODO", "path": "src/"});
        assert_eq!(format_tool_command("Grep", &input), "grep 'TODO' src/");
    }

    #[test]
    fn test_format_tool_command_glob() {
        let input = serde_json::json!({"pattern": "**/*.rs"});
        assert_eq!(format_tool_command("Glob", &input), "glob '**/*.rs'");
    }

    #[test]
    fn test_format_tool_command_agent() {
        let input = serde_json::json!({"description": "find all TODO comments"});
        assert_eq!(
            format_tool_command("Agent", &input),
            "agent: find all TODO comments"
        );
    }

    #[test]
    fn test_format_tool_command_task_create() {
        let input = serde_json::json!({"subject": "fix the bug"});
        assert_eq!(
            format_tool_command("TaskCreate", &input),
            "task: fix the bug"
        );
    }

    #[test]
    fn test_format_tool_command_task_update() {
        let input = serde_json::json!({"taskId": "42", "status": "completed"});
        assert_eq!(
            format_tool_command("TaskUpdate", &input),
            "task-update: 42 completed"
        );
    }

    #[test]
    fn test_format_tool_command_unknown() {
        let input = serde_json::json!({});
        assert_eq!(format_tool_command("SomeTool", &input), "SomeTool");
    }

    #[test]
    fn test_extract_result_content_null() {
        let val = serde_json::json!(null);
        assert_eq!(extract_result_content(&val), None);
    }

    #[test]
    fn test_truncate_to_bytes_multibyte() {
        let s = "\u{1F600}\u{1F601}\u{1F602}";
        let (truncated, was) = truncate_to_bytes(s, 5);
        assert_eq!(truncated, "\u{1F600}");
        assert!(was);
    }

    #[test]
    fn test_process_line_skips_empty() {
        let mut pending = HashMap::new();
        let result = process_line("", &mut pending, "test-host").unwrap();
        assert!(result.is_empty());
    }

    #[test]
    fn test_process_line_skips_system_type() {
        let mut pending = HashMap::new();
        let line = r#"{"type": "system", "message": {"role": "system", "content": "hi"}}"#;
        let result = process_line(line, &mut pending, "test-host").unwrap();
        assert!(result.is_empty());
    }

    #[test]
    fn test_process_line_tool_result_completes_pending() {
        let mut pending = HashMap::new();

        let assistant_line = r#"{
            "type": "assistant",
            "timestamp": "2026-03-28T11:33:45.000Z",
            "sessionId": "dcb2cf8e-0000-0000-0000-000000000000",
            "cwd": "/projects/hippo",
            "gitBranch": "main",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_abc123", "name": "Bash", "input": {"command": "cargo build"}}
                ]
            }
        }"#;
        process_line(assistant_line, &mut pending, "test-host").unwrap();
        assert_eq!(pending.len(), 1);

        let user_line = r#"{
            "type": "user",
            "timestamp": "2026-03-28T11:33:47.500Z",
            "sessionId": "dcb2cf8e-0000-0000-0000-000000000000",
            "cwd": "/projects/hippo",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_abc123", "content": "Compiling hippo v0.1.0\n    Finished `dev` profile"}
                ]
            }
        }"#;
        let envelopes = process_line(user_line, &mut pending, "test-host").unwrap();
        assert_eq!(envelopes.len(), 1);
        assert!(pending.is_empty());

        let env = &envelopes[0];
        match &env.payload {
            EventPayload::Shell(shell) => {
                assert_eq!(shell.command, "cargo build");
                assert_eq!(shell.exit_code, 0);
                assert_eq!(shell.duration_ms, 2500);
                assert_eq!(shell.cwd.to_str().unwrap(), "/projects/hippo");
                assert!(matches!(shell.shell, ShellKind::Unknown(ref s) if s == "claude-code"));
                let stdout = shell.stdout.as_ref().unwrap();
                assert_eq!(
                    stdout.content,
                    "Compiling hippo v0.1.0\n    Finished `dev` profile"
                );
                assert!(!stdout.truncated);
                assert_eq!(
                    shell.git_state.as_ref().unwrap().branch.as_deref(),
                    Some("main")
                );
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn test_process_line_tool_result_with_error() {
        let mut pending = HashMap::new();

        let assistant_line = r#"{
            "type": "assistant",
            "timestamp": "2026-03-28T11:00:00.000Z",
            "sessionId": "aaa-bbb",
            "cwd": "/tmp",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_err1", "name": "Bash", "input": {"command": "false"}}
                ]
            }
        }"#;
        process_line(assistant_line, &mut pending, "test-host").unwrap();

        let user_line = r#"{
            "type": "user",
            "timestamp": "2026-03-28T11:00:01.000Z",
            "sessionId": "aaa-bbb",
            "cwd": "/tmp",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_err1", "is_error": true, "content": "command failed"}
                ]
            }
        }"#;
        let envelopes = process_line(user_line, &mut pending, "test-host").unwrap();
        assert_eq!(envelopes.len(), 1);

        match &envelopes[0].payload {
            EventPayload::Shell(shell) => {
                assert_eq!(shell.exit_code, 1);
                assert_eq!(shell.duration_ms, 1000);
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn test_process_line_array_content_in_tool_result() {
        let mut pending = HashMap::new();

        let assistant_line = r#"{
            "type": "assistant",
            "timestamp": "2026-03-28T12:00:00.000Z",
            "sessionId": "sess1",
            "cwd": "/tmp",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_arr1", "name": "Read", "input": {"file_path": "/tmp/test.txt"}}
                ]
            }
        }"#;
        process_line(assistant_line, &mut pending, "test-host").unwrap();

        let user_line = r#"{
            "type": "user",
            "timestamp": "2026-03-28T12:00:00.500Z",
            "sessionId": "sess1",
            "cwd": "/tmp",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_arr1", "content": [{"type": "text", "text": "line one"}, {"type": "text", "text": "line two"}]}
                ]
            }
        }"#;
        let envelopes = process_line(user_line, &mut pending, "test-host").unwrap();
        assert_eq!(envelopes.len(), 1);

        match &envelopes[0].payload {
            EventPayload::Shell(shell) => {
                assert_eq!(shell.command, "read /tmp/test.txt");
                let stdout = shell.stdout.as_ref().unwrap();
                assert_eq!(stdout.content, "line one\nline two");
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn test_deterministic_envelope_id() {
        let mut pending1 = HashMap::new();
        let mut pending2 = HashMap::new();

        let line = r#"{
            "type": "assistant",
            "timestamp": "2026-03-28T12:00:00.000Z",
            "sessionId": "sess1",
            "cwd": "/tmp",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_deterministic", "name": "Bash", "input": {"command": "echo hi"}}
                ]
            }
        }"#;
        process_line(line, &mut pending1, "test-host").unwrap();
        process_line(line, &mut pending2, "test-host").unwrap();

        let result_line = r#"{
            "type": "user",
            "timestamp": "2026-03-28T12:00:01.000Z",
            "sessionId": "sess1",
            "cwd": "/tmp",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_deterministic", "content": "hi"}
                ]
            }
        }"#;

        let envs1 = process_line(result_line, &mut pending1, "test-host").unwrap();
        let envs2 = process_line(result_line, &mut pending2, "test-host").unwrap();

        assert_eq!(envs1[0].envelope_id, envs2[0].envelope_id);
    }

    #[test]
    fn test_process_line_malformed_json() {
        let mut pending = HashMap::new();
        let result = process_line("not valid json {{{", &mut pending, "test-host");
        assert!(result.is_err());
    }

    #[test]
    fn test_process_line_skips_no_message_field() {
        let mut pending = HashMap::new();
        let line = r#"{"type": "assistant", "timestamp": "2026-03-28T12:00:00Z"}"#;
        let result = process_line(line, &mut pending, "test-host").unwrap();
        assert!(result.is_empty());
    }

    #[test]
    fn test_build_envelope_no_result() {
        let pending = PendingToolUse {
            tool_use_id: "toolu_orphan".to_string(),
            name: "Bash".to_string(),
            input: serde_json::json!({"command": "ls"}),
            timestamp: "2026-03-28T12:00:00Z".parse().unwrap(),
            session_id: "dcb2cf8e-0000-0000-0000-000000000000".to_string(),
            cwd: "/tmp".to_string(),
            git_branch: None,
            git_repo: None,
        };

        let envelope = build_envelope(&pending, None, false, None, "test-host");
        match &envelope.payload {
            EventPayload::Shell(shell) => {
                assert_eq!(shell.command, "ls");
                assert_eq!(shell.duration_ms, 0);
                assert!(shell.stdout.is_none());
                assert!(shell.git_state.is_none());
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn test_output_truncation() {
        let long_content = "0123456789".repeat(500);
        let pending = PendingToolUse {
            tool_use_id: "toolu_trunc".to_string(),
            name: "Bash".to_string(),
            input: serde_json::json!({"command": "cat big"}),
            timestamp: "2026-03-28T12:00:00Z".parse().unwrap(),
            session_id: "dcb2cf8e-0000-0000-0000-000000000000".to_string(),
            cwd: "/tmp".to_string(),
            git_branch: None,
            git_repo: None,
        };

        let envelope = build_envelope(&pending, Some(&long_content), false, None, "test-host");
        match &envelope.payload {
            EventPayload::Shell(shell) => {
                let stdout = shell.stdout.as_ref().unwrap();
                assert!(stdout.truncated);
                assert_eq!(stdout.content, long_content[..MAX_OUTPUT_BYTES]);
                assert_eq!(stdout.original_bytes, 5000);
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn test_multiple_tool_uses_in_single_message() {
        let mut pending = HashMap::new();

        let assistant_line = r#"{
            "type": "assistant",
            "timestamp": "2026-03-28T12:00:00.000Z",
            "sessionId": "sess1",
            "cwd": "/projects/hippo",
            "gitBranch": "main",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Running tests and clippy in parallel."},
                    {"type": "tool_use", "id": "toolu_parallel1", "name": "Bash", "input": {"command": "cargo test"}},
                    {"type": "tool_use", "id": "toolu_parallel2", "name": "Bash", "input": {"command": "cargo clippy"}}
                ]
            }
        }"#;
        let result = process_line(assistant_line, &mut pending, "test-host").unwrap();
        assert!(result.is_empty(), "tool_use blocks should be pending");
        assert_eq!(pending.len(), 2);
        assert!(pending.contains_key("toolu_parallel1"));
        assert!(pending.contains_key("toolu_parallel2"));

        let user_line = r#"{
            "type": "user",
            "timestamp": "2026-03-28T12:00:03.000Z",
            "sessionId": "sess1",
            "cwd": "/projects/hippo",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_parallel1", "content": "test result: ok. 62 passed"},
                    {"type": "tool_result", "tool_use_id": "toolu_parallel2", "content": "Finished dev profile"}
                ]
            }
        }"#;
        let envelopes = process_line(user_line, &mut pending, "test-host").unwrap();
        assert_eq!(envelopes.len(), 2);
        assert!(pending.is_empty());

        let commands: Vec<&str> = envelopes
            .iter()
            .map(|e| match &e.payload {
                EventPayload::Shell(s) => s.command.as_str(),
                _ => panic!("expected Shell"),
            })
            .collect();
        assert!(commands.contains(&"cargo test"));
        assert!(commands.contains(&"cargo clippy"));
    }

    #[test]
    fn envelope_populates_git_repo_from_cwd() {
        let tmp = tempfile::tempdir().unwrap();
        let cwd = tmp.path();
        let status = std::process::Command::new("git")
            .arg("-C")
            .arg(cwd)
            .args(["init", "--quiet", "-b", "main"])
            .status()
            .unwrap();
        assert!(status.success());
        let status = std::process::Command::new("git")
            .arg("-C")
            .arg(cwd)
            .args([
                "remote",
                "add",
                "origin",
                "git@github.com:sjcarpenter/hippo.git",
            ])
            .status()
            .unwrap();
        assert!(status.success());

        let mut pending = HashMap::new();
        let assistant_line = format!(
            r#"{{
                "type": "assistant",
                "timestamp": "2026-03-28T12:00:00.000Z",
                "sessionId": "sess-git",
                "cwd": "{}",
                "gitBranch": "main",
                "message": {{
                    "role": "assistant",
                    "content": [
                        {{"type": "tool_use", "id": "toolu_git", "name": "Bash", "input": {{"command": "echo hi"}}}}
                    ]
                }}
            }}"#,
            cwd.display()
        );
        process_line(&assistant_line, &mut pending, "test-host").unwrap();

        let user_line = format!(
            r#"{{
                "type": "user",
                "timestamp": "2026-03-28T12:00:01.000Z",
                "sessionId": "sess-git",
                "cwd": "{}",
                "message": {{
                    "role": "user",
                    "content": [
                        {{"type": "tool_result", "tool_use_id": "toolu_git", "content": "hi"}}
                    ]
                }}
            }}"#,
            cwd.display()
        );
        let envelopes = process_line(&user_line, &mut pending, "test-host").unwrap();
        assert_eq!(envelopes.len(), 1);

        match &envelopes[0].payload {
            EventPayload::Shell(shell) => {
                let repo = shell.git_state.as_ref().and_then(|g| g.repo.as_deref());
                assert_eq!(repo, Some("sjcarpenter/hippo"));
            }
            other => panic!("expected Shell payload, got {:?}", other),
        }
    }

    #[test]
    fn git_repo_cache_shared_across_envelopes() {
        let tmp = tempfile::tempdir().unwrap();
        let cwd = tmp.path();
        let status = std::process::Command::new("git")
            .arg("-C")
            .arg(cwd)
            .args(["init", "--quiet", "-b", "main"])
            .status()
            .unwrap();
        assert!(status.success());

        let mut pending = HashMap::new();
        let mut cache: HashMap<String, Option<String>> = HashMap::new();
        for i in 0..3 {
            let line = format!(
                r#"{{
                    "type": "assistant",
                    "timestamp": "2026-03-28T12:00:00.000Z",
                    "sessionId": "sess-cache",
                    "cwd": "{cwd}",
                    "message": {{
                        "role": "assistant",
                        "content": [
                            {{"type": "tool_use", "id": "toolu_{i}", "name": "Bash", "input": {{"command": "echo"}}}}
                        ]
                    }}
                }}"#,
                cwd = cwd.display(),
                i = i
            );
            super::process_line(&line, &mut pending, &mut cache, "test-host").unwrap();
        }
        assert_eq!(cache.len(), 1, "cwd should be cached once across envelopes");
    }

    fn make_empty_segment() -> SessionSegment {
        SessionSegment {
            session_id: "test-session".to_string(),
            project_dir: "test-project".to_string(),
            cwd: "/test".to_string(),
            git_branch: None,
            segment_index: 0,
            start_time: 0,
            end_time: 0,
            user_prompts: vec![],
            assistant_texts: vec![],
            tool_calls: vec![],
            message_count: 0,
            usage: SegmentUsage::default(),
            hooks: HookStats::default(),
            source_file: "/test/session.jsonl".to_string(),
            is_subagent: false,
            parent_session_id: None,
            subagent: SubagentMeta::default(),
        }
    }

    #[test]
    fn test_hash_empty_segment_is_stable() {
        let seg = make_empty_segment();
        let h1 = compute_segment_content_hash(&seg);
        let h2 = compute_segment_content_hash(&seg);
        assert_eq!(h1, h2, "empty segment hash must be stable");
        assert_eq!(h1.len(), 64);
        assert!(h1.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn test_hash_changes_when_tools_change() {
        let mut seg = make_empty_segment();
        seg.user_prompts = vec!["do something".to_string()];
        let hash_no_tools = compute_segment_content_hash(&seg);

        seg.tool_calls = vec![ToolCallSummary {
            name: "Bash".to_string(),
            summary: "cargo build".to_string(),
        }];
        let hash_with_tools = compute_segment_content_hash(&seg);

        assert_ne!(
            hash_no_tools, hash_with_tools,
            "adding a tool call must change the hash"
        );

        seg.tool_calls[0].summary = "cargo test".to_string();
        let hash_different_tool = compute_segment_content_hash(&seg);
        assert_ne!(
            hash_with_tools, hash_different_tool,
            "changing tool summary must change the hash"
        );
    }

    #[test]
    fn test_hash_changes_when_prompts_change() {
        let mut seg = make_empty_segment();
        let hash_no_prompts = compute_segment_content_hash(&seg);

        seg.user_prompts = vec!["first prompt".to_string()];
        let hash_one_prompt = compute_segment_content_hash(&seg);
        assert_ne!(hash_no_prompts, hash_one_prompt);

        seg.user_prompts.push("second prompt".to_string());
        let hash_two_prompts = compute_segment_content_hash(&seg);
        assert_ne!(hash_one_prompt, hash_two_prompts);
    }

    #[test]
    fn test_hash_changes_when_assistant_text_changes() {
        let mut seg = make_empty_segment();
        let hash_no_text = compute_segment_content_hash(&seg);

        seg.assistant_texts = vec!["I will run the tests".to_string()];
        let hash_with_text = compute_segment_content_hash(&seg);
        assert_ne!(hash_no_text, hash_with_text);

        seg.assistant_texts[0] = "Running now".to_string();
        let hash_different_text = compute_segment_content_hash(&seg);
        assert_ne!(hash_with_text, hash_different_text);
    }

    #[test]
    fn test_decide_enqueue_inserts_always() {
        assert!(decide_enqueue(true, "hash1", None, None));
        assert!(decide_enqueue(true, "hash1", Some("hash1"), Some("done")));
        assert!(decide_enqueue(
            true,
            "hash1",
            Some("hash1"),
            Some("processing")
        ));
    }

    #[test]
    fn test_decide_enqueue_skip_when_processing() {
        assert!(!decide_enqueue(
            false,
            "new-hash",
            Some("old-enriched-hash"),
            Some("processing")
        ));
    }

    #[test]
    fn test_decide_enqueue_changed_content_enqueues_after_completion() {
        assert!(decide_enqueue(
            false,
            "new-hash",
            Some("old-enriched"),
            Some("done")
        ));
    }

    #[test]
    fn test_decide_enqueue_enqueue_when_no_prior_queue_row() {
        assert!(decide_enqueue(
            false,
            "new-hash",
            Some("old-enriched"),
            None
        ));
    }

    fn open_test_db() -> rusqlite::Connection {
        let tmp = tempfile::tempdir().unwrap();
        let db_path = tmp.path().join("test.db");
        let conn = hippo_core::storage::open_db(&db_path).unwrap();
        std::mem::forget(tmp);
        conn
    }

    fn usage_with_tokens(total: i64) -> SegmentUsage {
        let mut usage = SegmentUsage::default();
        usage.add(UsageTotals {
            input_tokens: total - total / 2,
            output_tokens: total / 2,
            ..UsageTotals::default()
        });
        usage
    }

    fn make_test_segment(session_id: &str, segment_index: i64) -> SessionSegment {
        SessionSegment {
            session_id: session_id.to_string(),
            project_dir: "test-project".to_string(),
            cwd: "/projects/test".to_string(),
            git_branch: Some("main".to_string()),
            segment_index,
            start_time: 1_000_000,
            end_time: 1_001_000,
            user_prompts: vec!["run the build".to_string()],
            assistant_texts: vec!["I'll run it now".to_string()],
            tool_calls: vec![ToolCallSummary {
                name: "Bash".to_string(),
                summary: "cargo build".to_string(),
            }],
            message_count: 3,
            usage: usage_with_tokens(100),
            hooks: HookStats::default(),
            source_file: "/test/session.jsonl".to_string(),
            is_subagent: false,
            parent_session_id: None,
            subagent: SubagentMeta::default(),
        }
    }

    #[test]
    fn agent_summary_prefixes_subagent_type_and_truncates_description() {
        let long = "d".repeat(150);
        let block = serde_json::json!({
            "type": "tool_use",
            "name": "Agent",
            "input": {"subagent_type": "rust-implementer", "description": long},
        });
        let summary = extract_tool_summary(&block).unwrap().summary;
        assert_eq!(summary, format!("rust-implementer: {}", "d".repeat(100)));

        let no_type = serde_json::json!({
            "name": "Agent",
            "input": {"description": "find TODOs", "subagent_type": ""},
        });
        assert_eq!(
            extract_tool_summary(&no_type).unwrap().summary,
            "find TODOs"
        );
    }

    #[derive(Clone, Default)]
    struct LogBuf(std::sync::Arc<std::sync::Mutex<Vec<u8>>>);

    impl std::io::Write for LogBuf {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for LogBuf {
        type Writer = LogBuf;
        fn make_writer(&'a self) -> LogBuf {
            self.clone()
        }
    }

    fn count_warns<T>(f: impl FnOnce() -> T) -> (T, usize) {
        let buf = LogBuf::default();
        let subscriber = tracing_subscriber::fmt()
            .with_writer(buf.clone())
            .with_ansi(false)
            .with_max_level(tracing::Level::WARN)
            .finish();
        let out = tracing::subscriber::with_default(subscriber, f);
        let logs = String::from_utf8(buf.0.lock().unwrap().clone()).unwrap();
        (out, logs.lines().filter(|l| l.contains("WARN")).count())
    }

    fn subagent_path(root: &Path) -> std::path::PathBuf {
        let dir = root.join("-proj/parent-uuid/subagents");
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("agent-a1.jsonl")
    }

    #[test]
    fn read_subagent_meta_parses_all_fields() {
        let tmp = tempfile::tempdir().unwrap();
        let path = subagent_path(tmp.path());
        std::fs::write(
            path.with_extension("meta.json"),
            r#"{"agentType":"Explore","description":"x","toolUseId":"toolu_1","spawnDepth":2,"finished":true}"#,
        )
        .unwrap();
        let (meta, warns) = count_warns(|| read_subagent_meta(&path));
        assert_eq!(
            meta,
            SubagentMeta {
                agent_type: Some("Explore".into()),
                spawn_depth: Some(2),
                tool_use_id: Some("toolu_1".into()),
                finished: Some(true),
            }
        );
        assert_eq!(warns, 0);
    }

    #[test]
    fn read_subagent_meta_optional_keys_absent_is_silent() {
        let tmp = tempfile::tempdir().unwrap();
        let path = subagent_path(tmp.path());
        std::fs::write(
            path.with_extension("meta.json"),
            r#"{"agentType":"Explore","spawnDepth":1}"#,
        )
        .unwrap();
        let (meta, warns) = count_warns(|| read_subagent_meta(&path));
        assert_eq!(meta.tool_use_id, None);
        assert_eq!(meta.finished, None);
        assert_eq!(warns, 0);
    }

    #[test]
    fn read_subagent_meta_degrades_to_null_with_one_warn() {
        let tmp = tempfile::tempdir().unwrap();
        let path = subagent_path(tmp.path());
        let meta_path = path.with_extension("meta.json");
        let cases = [
            None,
            Some("{not json"),
            Some("[1, 2]"),
            Some(r#"{"agentType":7,"spawnDepth":"deep","toolUseId":3,"finished":"yes"}"#),
        ];
        for case in cases {
            match case {
                Some(body) => std::fs::write(&meta_path, body).unwrap(),
                None => {
                    let _ = std::fs::remove_file(&meta_path);
                }
            }
            let (meta, warns) = count_warns(|| read_subagent_meta(&path));
            assert_eq!(meta, SubagentMeta::default(), "case {case:?}");
            assert_eq!(warns, 1, "exactly one warn for case {case:?}");
        }
    }

    #[test]
    fn read_subagent_meta_ignores_main_sessions_and_finds_workflow_agents() {
        let tmp = tempfile::tempdir().unwrap();
        let main = tmp.path().join("-proj/session.jsonl");
        let (meta, warns) = count_warns(|| read_subagent_meta(&main));
        assert_eq!((meta, warns), (SubagentMeta::default(), 0));

        let wf = tmp.path().join("-proj/parent/subagents/workflows/wf_1");
        std::fs::create_dir_all(&wf).unwrap();
        let path = wf.join("agent-w1.jsonl");
        std::fs::write(
            path.with_extension("meta.json"),
            r#"{"agentType":"workflow-subagent","spawnDepth":1}"#,
        )
        .unwrap();
        assert_eq!(
            read_subagent_meta(&path).agent_type.as_deref(),
            Some("workflow-subagent")
        );

        let journal = wf.join("journal.jsonl");
        let (meta, warns) = count_warns(|| read_subagent_meta(&journal));
        assert_eq!((meta, warns), (SubagentMeta::default(), 0));
    }

    #[test]
    fn from_path_derives_identity_for_every_layout() {
        let identity = |p: &str| {
            let f = SessionFile::from_path(Path::new(p));
            (
                f.session_id.clone(),
                f.is_subagent,
                f.project_dir.clone(),
                f.parent_session_id.clone(),
            )
        };
        assert_eq!(
            identity("/root/-proj/sess-1.jsonl"),
            ("sess-1".into(), false, "-proj".into(), None)
        );
        assert_eq!(
            identity("/root/-proj/parent-1/subagents/agent-a1.jsonl"),
            (
                "agent-a1".into(),
                true,
                "-proj".into(),
                Some("parent-1".into())
            )
        );
        assert_eq!(
            identity("/root/-proj/parent-1/subagents/workflows/wf_1/agent-w1.jsonl"),
            (
                "agent-w1".into(),
                true,
                "-proj".into(),
                Some("parent-1".into())
            )
        );
        assert!(
            !SessionFile::from_path(Path::new(
                "/root/-proj/parent-1/subagents/workflows/wf_1/journal.jsonl"
            ))
            .is_subagent
        );
    }

    #[test]
    fn reingest_repairs_mislabeled_workflow_subagent_row() {
        use crate::watch_claude_sessions::make_test_jsonl_line;

        let conn = open_test_db();
        let tmp = tempfile::tempdir().unwrap();
        let dir = tmp.path().join("-proj/parent-1/subagents/workflows/wf_1");
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("agent-w1.jsonl");
        std::fs::write(
            &path,
            [
                make_test_jsonl_line("agent-w1", 0, "user", "workflow step"),
                make_test_jsonl_line("agent-w1", 2, "assistant", "doing the workflow step now"),
            ]
            .join("\n"),
        )
        .unwrap();
        assert_eq!(ingest_session_file(&conn, &path).2, 0);
        conn.execute(
            "UPDATE agentic_sessions
             SET is_subagent = 0, parent_session_id = NULL, project_dir = 'wf_1'",
            [],
        )
        .unwrap();

        let (_, _, errors) = ingest_session_file(&conn, &path);
        assert_eq!(errors, 0);
        let row: (i64, Option<String>, String) = conn
            .query_row(
                "SELECT is_subagent, parent_session_id, project_dir
                 FROM agentic_sessions WHERE session_id = 'agent-w1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(row, (1, Some("parent-1".into()), "-proj".into()));
    }

    #[test]
    fn repair_subagent_identity_batches_match_single_pass() {
        let seed = |conn: &Connection| {
            for i in 0..1001 {
                conn.execute(
                    "INSERT INTO agentic_sessions
                        (session_id, harness, segment_index, project_dir, cwd, summary_text,
                         source_file, is_subagent, start_time, end_time)
                     VALUES (?1, 'claude-code', 0, 'wf_x', '/p', 's', ?2, 0, 1, 2)",
                    params![
                        format!("agent-{i}"),
                        format!("/gone/-proj/parent-{i}/subagents/workflows/wf_x/agent-{i}.jsonl")
                    ],
                )
                .unwrap();
            }
            conn.execute(
                "INSERT INTO agentic_sessions
                    (session_id, harness, segment_index, project_dir, cwd, summary_text,
                     source_file, is_subagent, start_time, end_time)
                 VALUES ('main', 'claude-code', 0, '-proj', '/p', 's', '/gone/-proj/main.jsonl',
                         0, 1, 2)",
                [],
            )
            .unwrap();
        };
        let snapshot = |conn: &Connection| -> Vec<(String, i64, Option<String>, String)> {
            conn.prepare(
                "SELECT session_id, is_subagent, parent_session_id, project_dir
                 FROM agentic_sessions ORDER BY session_id",
            )
            .unwrap()
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
        };

        let batched = open_test_db();
        seed(&batched);
        assert_eq!(
            repair_subagent_identity_in_batches(&batched, 500).unwrap(),
            1001
        );

        let single = open_test_db();
        seed(&single);
        assert_eq!(
            repair_subagent_identity_in_batches(&single, 10_000).unwrap(),
            1001
        );

        assert_eq!(snapshot(&batched), snapshot(&single));
        assert!(
            snapshot(&batched)
                .iter()
                .filter(|r| r.0 != "main")
                .all(|r| r.1 == 1 && r.3 == "-proj"),
            "every workflow row repaired"
        );
        assert_eq!(
            repair_subagent_identity_in_batches(&batched, 500).unwrap(),
            0
        );
    }

    #[test]
    fn repair_subagent_identity_fixes_rows_from_stored_source_file() {
        let conn = open_test_db();
        let insert = |session_id: &str, source_file: &str, is_subagent: i64, project: &str| {
            conn.execute(
                "INSERT INTO agentic_sessions
                    (session_id, harness, segment_index, project_dir, cwd, summary_text,
                     source_file, is_subagent, start_time, end_time)
                 VALUES (?1, 'claude-code', 0, ?4, '/p', 's', ?2, ?3, 1, 2)",
                params![session_id, source_file, is_subagent, project],
            )
            .unwrap();
        };
        insert(
            "agent-gone",
            "/deleted/-proj/parent-9/subagents/workflows/wf_9/agent-gone.jsonl",
            0,
            "wf_9",
        );
        insert("main-1", "/deleted/-proj/main-1.jsonl", 0, "-proj");
        insert(
            "agent-ok",
            "/deleted/-proj/parent-9/subagents/agent-ok.jsonl",
            1,
            "-proj",
        );

        assert_eq!(repair_subagent_identity(&conn).unwrap(), 1);
        assert_eq!(repair_subagent_identity(&conn).unwrap(), 0, "idempotent");

        let rows: Vec<(String, i64, Option<String>, String)> = conn
            .prepare(
                "SELECT session_id, is_subagent, parent_session_id, project_dir
                 FROM agentic_sessions ORDER BY session_id",
            )
            .unwrap()
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap();
        assert_eq!(
            rows,
            vec![
                (
                    "agent-gone".into(),
                    1,
                    Some("parent-9".into()),
                    "-proj".into()
                ),
                ("agent-ok".into(), 1, None, "-proj".into()),
                ("main-1".into(), 0, None, "-proj".into()),
            ]
        );
    }

    #[test]
    fn metadata_only_change_updates_row_without_requeue() {
        let conn = open_test_db();
        let seg = make_test_segment("session-meta-001", 0);
        insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        conn.execute(
            "UPDATE agentic_enrichment_queue SET status = 'done', updated_at = 1",
            [],
        )
        .unwrap();
        conn.execute(
            "UPDATE agentic_sessions SET last_enriched_content_hash = content_hash",
            [],
        )
        .unwrap();

        let with_meta = SessionSegment {
            subagent: SubagentMeta {
                agent_type: Some("Explore".into()),
                spawn_depth: Some(1),
                tool_use_id: Some("toolu_9".into()),
                finished: Some(false),
            },
            ..seg.clone()
        };
        assert_eq!(
            compute_segment_content_hash(&seg),
            compute_segment_content_hash(&with_meta)
        );
        let (inserted, skipped) = insert_segments(&conn, &[with_meta]).unwrap();
        assert_eq!((inserted, skipped), (0, 1));

        let row: (String, Option<i64>, Option<String>, Option<i64>) = conn
            .query_row(
                "SELECT agent, spawn_depth, parent_tool_use_id, subagent_finished
                 FROM agentic_sessions WHERE session_id = 'session-meta-001'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        assert_eq!(
            row,
            ("Explore".into(), Some(1), Some("toolu_9".into()), Some(0))
        );
        let queue: (String, i64) = conn
            .query_row(
                "SELECT status, updated_at FROM agentic_enrichment_queue",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(queue, ("done".into(), 1), "queue row must be untouched");
    }

    #[test]
    fn usage_dedups_by_message_id_and_picks_most_frequent_model() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(
            "tests/fixtures/claude/-projects-demo/aaaaaaaa-2222-4333-8444-555555555555.jsonl",
        );
        let redaction = RedactionEngine::builtin();
        let segments = extract_segments(&SessionFile::from_path(&path), &redaction).unwrap();
        assert_eq!(segments.len(), 1);
        let usage = &segments[0].usage;
        assert_eq!(
            usage.totals(),
            UsageTotals {
                input_tokens: 100 + 40 + 7,
                output_tokens: 50 + 20 + 9,
                cache_read_tokens: 1000 + 400,
                cache_creation_tokens: 200 + 30,
            }
        );
        assert_eq!(usage.token_count(), 147 + 79);
        assert_eq!(usage.model(), Some("claude-opus-5"));
        assert_eq!(usage.requested_model(), Some("claude-sonnet-5"));
        assert_eq!(usage.effort(), Some("high"));
    }

    #[test]
    fn launcher_follows_entrypoint_per_segment_and_backfills_without_requeue() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("-proj").join("launcher-session.jsonl");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let write = |with_entrypoint: bool| {
            let row = |kind: &str, t: &str, entrypoint: &str, message: &str| {
                let entrypoint = if with_entrypoint {
                    format!(r#","entrypoint":"{entrypoint}""#)
                } else {
                    String::new()
                };
                format!(
                    r#"{{"type":"{kind}","timestamp":"{t}","cwd":"/p"{entrypoint},"message":{message}}}"#
                )
            };
            let user = |text: &str| format!(r#"{{"role":"user","content":"{text}"}}"#);
            let asst = |id: &str| {
                format!(
                    r#"{{"id":"{id}","model":"claude-opus-5","role":"assistant","content":[{{"type":"text","text":"a reply that is long enough to keep"}}]}}"#
                )
            };
            let lines = [
                row(
                    "user",
                    "2026-10-01T10:00:00.000Z",
                    "t3-code",
                    &user("started in a wrapper"),
                ),
                row(
                    "assistant",
                    "2026-10-01T10:00:01.000Z",
                    "t3-code",
                    &asst("m1"),
                ),
                row(
                    "user",
                    "2026-10-01T10:10:00.000Z",
                    "cli",
                    &user("resumed in the terminal"),
                ),
                row("assistant", "2026-10-01T10:10:01.000Z", "cli", &asst("m2")),
            ];
            std::fs::write(&path, lines.join("\n")).unwrap();
            extract_segments(&SessionFile::from_path(&path), &RedactionEngine::builtin()).unwrap()
        };

        let before = write(false);
        let after = write(true);
        assert_eq!(before.len(), 2);
        assert_eq!(before[0].usage.launcher(), None);
        assert_eq!(after[0].usage.launcher(), Some("t3-code"));
        assert_eq!(after[1].usage.launcher(), Some("cli"));

        let conn = open_test_db();
        insert_segments(&conn, &before).unwrap();
        conn.execute_batch(
            "UPDATE agentic_enrichment_queue SET status = 'done', updated_at = 1;
             UPDATE agentic_sessions SET last_enriched_content_hash = content_hash;",
        )
        .unwrap();
        assert_eq!(insert_segments(&conn, &after).unwrap(), (0, 2));

        let launchers: Vec<Option<String>> = conn
            .prepare(
                "SELECT launcher FROM agentic_sessions
                 WHERE session_id = 'launcher-session' ORDER BY segment_index",
            )
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap();
        assert_eq!(launchers, [Some("t3-code".into()), Some("cli".into())]);
        let untouched: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM agentic_enrichment_queue
                 WHERE status = 'done' AND updated_at = 1",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(untouched, 2, "a launcher backfill must not requeue");
    }

    fn fork_row(kind: &str, minute: u32, text: &str, extra: &str) -> String {
        let content = match kind {
            "assistant" => {
                format!(r#"[{{"type":"text","text":"{text} with enough length to keep"}}]"#)
            }
            _ => format!(r#""{text}""#),
        };
        format!(
            r#"{{"type":"{kind}","timestamp":"2026-10-01T10:{minute:02}:00.000Z","cwd":"/p","entrypoint":"t3-code"{extra},"message":{{"role":"{kind}","content":{content}}}}}"#
        )
    }

    const COPIED: &str = r#","forkedFrom":{"sessionId":"source","messageUuid":"m"}"#;

    /// Segments 0 and 1 are copies, 2 starts with copies and ends with new work, 3 is new.
    fn fork_lines(marker: &str) -> Vec<String> {
        vec![
            fork_row("user", 0, "copied one", marker),
            fork_row("assistant", 1, "copied reply one", marker),
            fork_row("user", 10, "copied two", marker),
            fork_row(
                "user",
                11,
                "summary of the copies",
                r#","isCompactSummary":true"#,
            ),
            fork_row("user", 20, "copied three", marker),
            fork_row("user", 22, "new work", ""),
            fork_row("assistant", 23, "new reply", ""),
            fork_row("user", 40, "later work", ""),
        ]
    }

    fn write_transcript(root: &Path, name: &str, lines: &[String]) -> std::path::PathBuf {
        let path = root.join("-proj").join(format!("{name}.jsonl"));
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, lines.join("\n")).unwrap();
        path
    }

    #[test]
    fn forked_history_is_skipped_and_new_work_keeps_its_index() {
        let tmp = tempfile::tempdir().unwrap();
        let engine = RedactionEngine::builtin();
        let parse = |path: &Path| extract_session(&SessionFile::from_path(path), &engine).unwrap();

        let unmarked = parse(&write_transcript(tmp.path(), "plain", &fork_lines("")));
        assert_eq!(unmarked.segments.len(), 4);
        assert!(unmarked.copied_indices.is_empty());

        let forked = parse(&write_transcript(tmp.path(), "fork", &fork_lines(COPIED)));
        assert_eq!(forked.copied_indices, [0, 1]);
        let own: Vec<_> = forked
            .segments
            .iter()
            .map(|s| (s.segment_index, s.user_prompts.clone(), s.message_count))
            .collect();
        assert_eq!(
            own,
            [
                (2, vec!["new work".to_string()], 2),
                (3, vec!["later work".to_string()], 1)
            ]
        );
        let first_own = "2026-10-01T10:22:00Z".parse::<DateTime<Utc>>().unwrap();
        assert_eq!(
            forked.segments[0].start_time,
            first_own.timestamp_millis(),
            "a segment starts at its first new record, not at a copied one"
        );
    }

    #[test]
    fn a_compaction_summary_after_new_work_is_kept() {
        let tmp = tempfile::tempdir().unwrap();
        let mut lines = fork_lines(COPIED);
        lines.push(fork_row(
            "user",
            41,
            "summary of new work",
            r#","isCompactSummary":true"#,
        ));
        let path = write_transcript(tmp.path(), "fork", &lines);
        let segments =
            extract_segments(&SessionFile::from_path(&path), &RedactionEngine::builtin()).unwrap();
        assert_eq!(
            segments.last().unwrap().user_prompts,
            ["later work", "summary of new work"]
        );
    }

    #[test]
    fn a_fork_matches_the_db_with_or_without_rows_from_before_the_filter() {
        let tmp = tempfile::tempdir().unwrap();
        let conn = open_test_db();
        let path = write_transcript(tmp.path(), "fork", &fork_lines(COPIED));
        assert_eq!(ingest_session_file(&conn, &path), (2, 0, 0));
        assert!(session_file_matches_db(&conn, &path).unwrap().0);

        conn.execute(
            "INSERT INTO agentic_sessions
                 (session_id, harness, segment_index, project_dir, cwd, summary_text,
                  source_file, start_time, end_time, content_hash)
             VALUES ('fork', 'claude-code', 0, '-proj', '/p', 'copied', ?1, 1, 1, 'old')",
            [path.to_string_lossy().as_ref()],
        )
        .unwrap();
        assert!(session_file_matches_db(&conn, &path).unwrap().0);
    }

    #[test]
    fn a_fork_without_new_work_writes_nothing_and_is_not_active() {
        let tmp = tempfile::tempdir().unwrap();
        let conn = open_test_db();
        let path = write_transcript(tmp.path(), "fork", &fork_lines(COPIED)[..5]);
        assert_eq!(ingest_session_file(&conn, &path), (0, 0, 0));
        assert_eq!(session_file_latest_event_ms(&path).unwrap(), Some(0));
        let empty = write_transcript(tmp.path(), "empty", &[]);
        assert_eq!(session_file_latest_event_ms(&empty).unwrap(), None);
    }

    #[test]
    fn launcher_is_redacted() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("-proj").join("launcher-secret.jsonl");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let secret = "AKIAIOSFODNN7EXAMPLE";
        let line = format!(
            r#"{{"type":"user","timestamp":"2026-10-01T10:00:00.000Z","cwd":"/p","entrypoint":"{secret}","message":{{"role":"user","content":"a prompt for the redaction test"}}}}"#
        );
        std::fs::write(&path, line).unwrap();
        let segs =
            extract_segments(&SessionFile::from_path(&path), &RedactionEngine::builtin()).unwrap();
        let launcher = segs[0]
            .usage
            .launcher()
            .expect("a redacted launcher is still stored");
        assert!(
            !launcher.contains(secret),
            "launcher must be redacted: {launcher}"
        );
    }

    #[test]
    fn usage_for_an_id_spanning_a_segment_split_counts_once() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("-proj").join("split-session.jsonl");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let asst = |t: &str, id: &str, out: i64, text: &str| {
            format!(
                r#"{{"type":"assistant","timestamp":"{t}","cwd":"/p","message":{{"id":"{id}","model":"claude-opus-5","role":"assistant","content":[{{"type":"text","text":"{text}"}}],"usage":{{"input_tokens":10,"output_tokens":{out},"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}}}}"#
            )
        };
        let lines = [
            r#"{"type":"user","timestamp":"2026-10-01T10:00:00.000Z","cwd":"/p","message":{"role":"user","content":"first task"}}"#.to_string(),
            asst("2026-10-01T10:00:01.000Z", "msg_x", 5, "part one of the long reply"),
            r#"{"type":"user","timestamp":"2026-10-01T10:06:00.000Z","cwd":"/p","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","content":"ok"}]}}"#.to_string(),
            asst("2026-10-01T10:06:01.000Z", "msg_x", 9, "part two of the long reply"),
            asst("2026-10-01T10:06:02.000Z", "msg_y", 4, "the next turn of the reply"),
        ];
        std::fs::write(&path, lines.join("\n")).unwrap();
        let segs =
            extract_segments(&SessionFile::from_path(&path), &RedactionEngine::builtin()).unwrap();

        assert_eq!(segs.len(), 2, "the tool_result record must split");
        assert_eq!(segs[0].usage.totals().output_tokens, 9);
        assert_eq!(segs[0].usage.totals().input_tokens, 10);
        assert_eq!(segs[1].usage.totals().output_tokens, 4);
        assert_eq!(segs[1].usage.totals().input_tokens, 10);
    }

    #[test]
    fn usage_is_persisted_and_metadata_change_does_not_requeue() {
        let conn = open_test_db();
        let mut seg = make_test_segment("session-usage-001", 0);
        seg.usage = usage_with_tokens(0);
        seg.usage.observe_model("claude-opus-5");
        seg.usage.observe_requested_model("claude-opus-5");
        seg.usage.observe_effort("medium");
        seg.usage.add(UsageTotals {
            input_tokens: 11,
            output_tokens: 22,
            cache_read_tokens: 33,
            cache_creation_tokens: 44,
        });
        insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        conn.execute(
            "UPDATE agentic_enrichment_queue SET status = 'done', updated_at = 1",
            [],
        )
        .unwrap();
        conn.execute(
            "UPDATE agentic_sessions SET last_enriched_content_hash = content_hash",
            [],
        )
        .unwrap();

        let mut changed = seg.clone();
        changed.usage = SegmentUsage::default();
        changed.usage.observe_model("claude-sonnet-5");
        changed.usage.add(UsageTotals {
            input_tokens: 111,
            output_tokens: 222,
            cache_read_tokens: 333,
            cache_creation_tokens: 444,
        });
        assert_eq!(
            compute_segment_content_hash(&seg),
            compute_segment_content_hash(&changed)
        );
        assert_eq!(insert_segments(&conn, &[changed]).unwrap(), (0, 1));

        type Row = (
            String,
            Option<String>,
            Option<String>,
            i64,
            i64,
            i64,
            i64,
            i64,
        );
        let row: Row = conn
            .query_row(
                "SELECT model, requested_model, effort, input_tokens, output_tokens,
                        cache_read_tokens, cache_creation_tokens, token_count
                 FROM agentic_sessions WHERE session_id = 'session-usage-001'",
                [],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                        r.get(6)?,
                        r.get(7)?,
                    ))
                },
            )
            .unwrap();
        assert_eq!(
            row,
            (
                "claude-sonnet-5".into(),
                None,
                None,
                111,
                222,
                333,
                444,
                333
            )
        );
        let queue: (String, i64) = conn
            .query_row(
                "SELECT status, updated_at FROM agentic_enrichment_queue",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(queue, ("done".into(), 1), "queue row must be untouched");
    }

    #[test]
    fn test_collapse_adjacent_identical_trailing_segment() {
        let first = make_test_segment("session-dup-001", 0);
        let mut duplicate = first.clone();
        duplicate.segment_index = 1;
        let collapsed = collapse_adjacent_identical_segments(vec![first, duplicate]);
        assert_eq!(collapsed.len(), 1);
        assert_eq!(collapsed[0].segment_index, 0);
    }

    #[test]
    fn test_collapse_adjacent_identical_keeps_distinct_segments() {
        let mut second = make_test_segment("session-dup-002", 1);
        second.user_prompts.push("follow-up".to_string());
        let collapsed = collapse_adjacent_identical_segments(vec![
            make_test_segment("session-dup-002", 0),
            second,
        ]);
        assert_eq!(collapsed.len(), 2);
    }

    #[test]
    fn test_upsert_updates_existing_segment_on_growth() {
        let conn = open_test_db();

        let mut seg_v1 = make_test_segment("session-grow-001", 0);
        seg_v1.tool_calls.clear();
        seg_v1.message_count = 1;
        insert_segments(&conn, &[seg_v1]).unwrap();

        let v1_hash: String = conn
            .query_row(
                "SELECT content_hash FROM agentic_sessions
                 WHERE session_id = ?1 AND harness = 'claude-code' AND segment_index = 0",
                ["session-grow-001"],
                |row| row.get(0),
            )
            .unwrap();
        conn.execute(
            "UPDATE agentic_sessions SET last_enriched_content_hash = ?1
             WHERE session_id = ?2 AND harness = 'claude-code' AND segment_index = 0",
            rusqlite::params![v1_hash, "session-grow-001"],
        )
        .unwrap();

        let seg_v2 = make_test_segment("session-grow-001", 0);
        let expected_v2_hash = compute_segment_content_hash(&seg_v2);
        let (inserted, skipped) = insert_segments(&conn, &[seg_v2]).unwrap();
        assert_eq!(inserted, 1, "content grew → should count as inserted");
        assert_eq!(skipped, 0);

        let (content_hash, last_enriched, message_count, tool_calls_json): (
            String,
            Option<String>,
            i64,
            String,
        ) = conn
            .query_row(
                "SELECT content_hash, last_enriched_content_hash, message_count,
                        tool_calls_json
                 FROM agentic_sessions
                 WHERE session_id = ?1 AND harness = 'claude-code' AND segment_index = 0",
                ["session-grow-001"],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .unwrap();

        assert_eq!(
            content_hash, expected_v2_hash,
            "content_hash must reflect v2"
        );
        assert_eq!(
            last_enriched.as_deref(),
            Some(v1_hash.as_str()),
            "last_enriched_content_hash must be unchanged (only brain writes it)"
        );
        assert_eq!(message_count, 3, "message_count must be updated to v2");
        assert!(
            tool_calls_json.contains("cargo build"),
            "tool_calls_json must contain v2 tool"
        );
    }

    #[test]
    fn test_upsert_idempotent_on_same_content() {
        let conn = open_test_db();
        let seg = make_test_segment("session-idem-001", 0);
        let expected_hash = compute_segment_content_hash(&seg);

        let (ins1, skip1) = insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        assert_eq!(ins1, 1);
        assert_eq!(skip1, 0);
        let row: (String, Option<String>, i64) = conn
            .query_row(
                "SELECT content_hash, last_enriched_content_hash, message_count
                 FROM agentic_sessions WHERE session_id = ?1 AND harness = 'claude-code' AND segment_index = 0",
                ["session-idem-001"],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(row, (expected_hash.clone(), None, 3));

        let (ins2, skip2) = insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        assert_eq!(ins2, 0, "identical content second time → skipped");
        assert_eq!(skip2, 1);

        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM agentic_sessions
                 WHERE session_id = ?1 AND harness = 'claude-code'",
                ["session-idem-001"],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(count, 1);

        let stored_hash: String = conn
            .query_row(
                "SELECT content_hash FROM agentic_sessions
                 WHERE session_id = ?1 AND harness = 'claude-code' AND segment_index = 0",
                ["session-idem-001"],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(stored_hash, expected_hash);
    }

    #[test]
    fn test_upsert_counts_legacy_null_hash_as_inserted() {
        let conn = open_test_db();
        let seg = make_test_segment("session-legacy-001", 0);

        let now_ms = chrono::Utc::now().timestamp_millis();
        conn.execute(
            "INSERT INTO agentic_sessions
                 (session_id, harness, segment_index, model, agent, project_dir, cwd,
                  git_branch, slug, title, parent_session_id, is_subagent, summary_text,
                  tool_calls_json, user_prompts_json, source_file, snapshot_diffs_json,
                  commit_messages_json, message_count, token_count, start_time, end_time,
                  content_hash, created_at)
             VALUES (?1, 'claude-code', ?2, '', '', ?3, ?4, ?5, '', '', ?6, ?7, ?8,
                     ?9, ?10, ?11, 'null', '[]', ?12, ?13, ?14, ?15, NULL, ?16)",
            rusqlite::params![
                seg.session_id,
                seg.segment_index,
                seg.project_dir,
                seg.cwd,
                seg.git_branch,
                Option::<String>::None,
                0i64,
                build_summary_text(&seg),
                "[]",
                "[]",
                seg.source_file,
                seg.message_count,
                seg.usage.token_count(),
                seg.start_time,
                seg.end_time,
                now_ms,
            ],
        )
        .unwrap();

        let (inserted, skipped) = insert_segments(&conn, &[seg]).unwrap();
        assert_eq!(
            inserted, 1,
            "v11 legacy row (NULL content_hash) → first reparse must count as inserted"
        );
        assert_eq!(skipped, 0);
    }

    #[test]
    fn test_source_health_not_bumped_on_idempotent_reparse() {
        let conn = open_test_db();
        let seg = make_test_segment("session-health-001", 0);

        let now_ms = chrono::Utc::now().timestamp_millis();
        conn.execute(
            "UPDATE source_health
             SET last_event_ts        = 0,
                 last_success_ts      = 0,
                 events_last_1h       = 0,
                 events_last_24h      = 0,
                 consecutive_failures = 0,
                 updated_at           = ?1
             WHERE source = 'agentic-session-claude'",
            rusqlite::params![now_ms],
        )
        .unwrap();

        insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        let (e1h_after_insert, e24h_after_insert): (i64, i64) = conn
            .query_row(
                "SELECT events_last_1h, events_last_24h FROM source_health
                 WHERE source = 'agentic-session-claude'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(e1h_after_insert, 1);
        assert_eq!(e24h_after_insert, 1);

        insert_segments(&conn, std::slice::from_ref(&seg)).unwrap();
        let (e1h_after_reparse, e24h_after_reparse): (i64, i64) = conn
            .query_row(
                "SELECT events_last_1h, events_last_24h FROM source_health
                 WHERE source = 'agentic-session-claude'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(
            e1h_after_reparse, 1,
            "events_last_1h must not advance on idempotent reparse"
        );
        assert_eq!(
            e24h_after_reparse, 1,
            "events_last_24h must not advance on idempotent reparse"
        );
    }

    #[test]
    fn test_insert_segments_skips_enqueue_for_empty_segment() {
        let conn = open_test_db();

        let mut seg = make_test_segment("session-empty-001", 0);
        seg.user_prompts.clear();
        seg.tool_calls.clear();
        seg.assistant_texts.clear();

        insert_segments(&conn, &[seg]).unwrap();

        let queue_count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM agentic_enrichment_queue q
                 JOIN agentic_sessions s ON q.session_id = s.id
                 WHERE s.session_id = ?1 AND s.harness = 'claude-code'",
                ["session-empty-001"],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(
            queue_count, 0,
            "empty segment must not produce an agentic_enrichment_queue row"
        );
    }

    fn write_single_exchange_jsonl(path: &Path, session_id: &str) {
        use crate::watch_claude_sessions::make_test_jsonl_line;
        let content = format!(
            "{}\n{}\n{}\n",
            make_test_jsonl_line(session_id, 0, "system", "init"),
            make_test_jsonl_line(session_id, 1, "user", "hello"),
            make_test_jsonl_line(session_id, 2, "assistant", "hi"),
        );
        std::fs::write(path, content).unwrap();
    }

    #[test]
    fn test_ingest_session_file_waits_out_transient_busy() {
        use std::sync::{Arc, Barrier};
        use std::time::Duration;

        let tmp = tempfile::tempdir().unwrap();
        let db_path = tmp.path().join("test.db");
        let session_id = "busy-retry-session-001";
        let jsonl_path = tmp.path().join(format!("{session_id}.jsonl"));
        write_single_exchange_jsonl(&jsonl_path, session_id);

        let barrier = Arc::new(Barrier::new(2));
        let db_path_lock = db_path.clone();
        let barrier_holder = barrier.clone();

        let holder = std::thread::spawn(move || {
            let conn = hippo_core::storage::open_db(&db_path_lock).unwrap();
            conn.execute_batch("BEGIN IMMEDIATE").unwrap();
            barrier_holder.wait();
            std::thread::sleep(Duration::from_millis(50));
            conn.execute_batch("COMMIT").unwrap();
        });

        barrier.wait();
        let conn = hippo_core::storage::open_db(&db_path).unwrap();
        let (inserted, _skipped, errors) = ingest_session_file(&conn, &jsonl_path);
        holder.join().unwrap();

        assert_eq!(errors, 0);
        assert!(inserted > 0);
    }

    /// HIPO-58: a writer holding the lock for far longer than the 100 ms retry
    /// sleep must be waited out by `busy_timeout`, not failed at the read-to-write
    /// upgrade. Uses the default 5000 ms `busy_timeout` from `open_db`.
    #[test]
    fn insert_segments_waits_for_held_write_lock() {
        use std::sync::{Arc, Barrier};
        use std::time::{Duration, Instant};

        let conn = open_test_db();
        let db_path = std::path::PathBuf::from(conn.path().unwrap());
        let seg = make_test_segment("busy-wait-session-001", 0);

        let barrier = Arc::new(Barrier::new(2));
        let barrier_holder = barrier.clone();
        let holder = std::thread::spawn(move || {
            let locker = hippo_core::storage::open_db(&db_path).unwrap();
            locker.execute_batch("BEGIN IMMEDIATE").unwrap();
            barrier_holder.wait();
            std::thread::sleep(Duration::from_millis(1500));
            locker.execute_batch("COMMIT").unwrap();
        });

        barrier.wait();
        let start = Instant::now();
        let (inserted, _skipped, errors) =
            try_insert_segments(&conn, std::slice::from_ref(&seg), None);
        let elapsed = start.elapsed();
        holder.join().unwrap();

        assert_eq!(errors, 0);
        assert_eq!(inserted, 1);
        assert!(
            elapsed >= Duration::from_millis(1400),
            "returned after {elapsed:?}"
        );
        let rows: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM agentic_sessions WHERE session_id = 'busy-wait-session-001'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(rows, 1);
    }
}
