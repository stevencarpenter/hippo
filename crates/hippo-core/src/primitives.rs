//! Capture types shared by shell events and agentic tool calls. Also available from
//! `hippo_core::events`.

use serde::{Deserialize, Serialize};

/// Captured process or tool output. If `truncated` is true, `original_bytes` gives the size
/// before truncation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CapturedOutput {
    pub content: String,
    pub truncated: bool,
    pub original_bytes: usize,
}

/// Git working-state snapshot at the time an event was captured.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GitState {
    pub repo: Option<String>,
    pub branch: Option<String>,
    pub commit: Option<String>,
    pub is_dirty: bool,
}
