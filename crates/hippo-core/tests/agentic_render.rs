use hippo_core::agentic::render::render_command;
use serde_json::json;

#[test]
fn bash_renders_command_verbatim() {
    let input = json!({"command": "cargo test -p hippo-core"});
    assert_eq!(render_command("Bash", &input), "cargo test -p hippo-core");
}

#[test]
fn file_tools_render_paths_for_both_harnesses() {
    for (tool, input, expected) in [
        ("Read", json!({"file_path": "/f"}), "read /f"),
        ("read", json!({"filePath": "/f"}), "read /f"),
        ("Edit", json!({"file_path": "/f"}), "edit /f"),
        ("edit", json!({"filePath": "/f"}), "edit /f"),
        ("Write", json!({"file_path": "/f"}), "write /f"),
        ("write", json!({"filePath": "/f"}), "write /f"),
        ("read", json!({"other": "val"}), "read <unknown>"),
    ] {
        assert_eq!(render_command(tool, &input), expected, "{tool} {input}");
    }
}

#[test]
fn grep_renders_pattern_and_path() {
    assert_eq!(
        render_command("Grep", &json!({"pattern": "TODO", "path": "src/"})),
        "grep 'TODO' src/"
    );
}

#[test]
fn glob_renders_pattern() {
    assert_eq!(
        render_command("Glob", &json!({"pattern": "**/*.rs"})),
        "glob '**/*.rs'"
    );
}

#[test]
fn agent_renders_description() {
    assert_eq!(
        render_command("Agent", &json!({"description": "find TODOs"})),
        "agent: find TODOs"
    );
}

#[test]
fn task_create_renders_subject() {
    assert_eq!(
        render_command("TaskCreate", &json!({"subject": "fix bug"})),
        "task: fix bug"
    );
}

#[test]
fn task_update_renders_id_and_status() {
    assert_eq!(
        render_command(
            "TaskUpdate",
            &json!({"taskId": "42", "status": "completed"})
        ),
        "task-update: 42 completed"
    );
}

#[test]
fn exec_command_renders_cmd() {
    assert_eq!(
        render_command(
            "exec_command",
            &json!({"cmd": "ls /tmp", "workdir": "/tmp"})
        ),
        "ls /tmp"
    );
}

#[test]
fn skill_renders_name() {
    assert_eq!(
        render_command("skill", &json!({"name": "brainstorming"})),
        "skill: brainstorming"
    );
}

#[test]
fn claude_skill_renders_skill_field() {
    assert_eq!(
        render_command("Skill", &json!({"skill": "superpowers:brainstorming"})),
        "skill: superpowers:brainstorming"
    );
}

#[test]
fn web_fetch_renders_url() {
    assert_eq!(
        render_command(
            "WebFetch",
            &json!({"url": "https://example.com/foo", "prompt": "..."})
        ),
        "fetch https://example.com/foo"
    );
}

#[test]
fn web_search_renders_query() {
    assert_eq!(
        render_command(
            "WebSearch",
            &json!({"query": "actions/upload-artifact latest version", "allowed_domains": ["github.com"]})
        ),
        "search 'actions/upload-artifact latest version'"
    );
}

#[test]
fn unknown_tool_returns_name() {
    assert_eq!(render_command("MadeUp", &json!({})), "MadeUp");
}
