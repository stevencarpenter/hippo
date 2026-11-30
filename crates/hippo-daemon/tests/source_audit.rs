//! One file per source, glued together as sub-modules (integration tests
//! only compile when declared from a file directly under `tests/`).

#[path = "common/mod.rs"]
mod common;

#[path = "source_audit/shell_events.rs"]
mod shell_events;

#[path = "source_audit/claude_tool_events.rs"]
mod claude_tool_events;

#[path = "source_audit/claude_session_batch.rs"]
mod claude_session_batch;

#[path = "source_audit/browser_events.rs"]
mod browser_events;

#[path = "source_audit/workflow_runs.rs"]
mod workflow_runs;

#[path = "source_audit/claude_subagent.rs"]
mod claude_subagent;

#[path = "source_audit/xcode_codingassistant.rs"]
mod xcode_codingassistant;

#[path = "source_audit/cursor_agent.rs"]
mod cursor_agent;

#[path = "source_audit/doctor_freshness.rs"]
mod doctor_freshness;
