//! Display commands for tool calls across coding harnesses.

use serde_json::Value;

pub fn render_command(tool_name: &str, input: &Value) -> String {
    match tool_name {
        "Bash" | "bash" => input
            .get("command")
            .and_then(Value::as_str)
            .unwrap_or("bash")
            .to_string(),
        "exec_command" => input
            .get("cmd")
            .and_then(Value::as_str)
            .unwrap_or("exec")
            .to_string(),
        "Read" | "read" => format!("read {}", file_path_field(input)),
        "Edit" | "edit" => format!("edit {}", file_path_field(input)),
        "Write" | "write" => format!("write {}", file_path_field(input)),
        "Grep" | "grep" => format!(
            "grep '{}' {}",
            str_field(input, "pattern", "*"),
            str_field(input, "path", ".")
        ),
        "Glob" | "glob" => format!("glob '{}'", str_field(input, "pattern", "*")),
        "Agent" | "agent" => format!("agent: {}", str_field(input, "description", "agent task")),
        "TaskCreate" => format!("task: {}", str_field(input, "subject", "task")),
        "TaskUpdate" => format!(
            "task-update: {} {}",
            str_field(input, "taskId", "?"),
            str_field(input, "status", "?")
        ),
        // Claude Code and opencode use different field names and casing for skill calls.
        "Skill" => format!("skill: {}", str_field(input, "skill", "?")),
        "skill" => format!("skill: {}", str_field(input, "name", "?")),
        "WebFetch" => format!("fetch {}", str_field(input, "url", "<url>")),
        "WebSearch" => format!("search '{}'", str_field(input, "query", "")),
        other => other.to_string(),
    }
}

fn str_field<'a>(input: &'a Value, key: &str, default: &'a str) -> &'a str {
    input.get(key).and_then(Value::as_str).unwrap_or(default)
}

/// opencode sends `filePath`. Claude Code sends `file_path`.
fn file_path_field(input: &Value) -> &str {
    input
        .get("filePath")
        .and_then(Value::as_str)
        .or_else(|| input.get("file_path").and_then(Value::as_str))
        .unwrap_or("<unknown>")
}
