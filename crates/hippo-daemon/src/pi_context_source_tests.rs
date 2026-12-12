use super::*;
use serde_json::{Value, json};

fn message(id: &str, role: &str, text: &str) -> Value {
    json!({"type": "message", "id": id, "parentId": null,
        "message": {"role": role, "timestamp": 1000,
            "content": [{"type": "text", "text": text}]}})
}

fn chain(mut messages: Vec<Value>) -> Vec<Value> {
    for index in 1..messages.len() {
        messages[index]["parentId"] = messages[index - 1]["id"].clone();
    }
    messages
}

fn capture(path: &Path, messages: &[Value]) -> PiSegment {
    let header = json!({"type": "session", "version": 3, "id": "authored-session",
        "timestamp": "1970-01-01T00:00:01Z", "cwd": "/authored/project"});
    let raw = std::iter::once(&header)
        .chain(messages)
        .map(|value| serde_json::to_string(value).unwrap())
        .collect::<Vec<_>>()
        .join("\n");
    std::fs::write(path, raw).unwrap();
    let mut segments = extract_segments(path, 1000, &RedactionEngine::builtin()).unwrap();
    assert_eq!(segments.len(), 1);
    segments.remove(0)
}

fn legacy_fields(segment: &PiSegment) -> Value {
    json!({
        "session_id": segment.session_id,
        "project_dir": segment.project_dir,
        "cwd": segment.cwd,
        "segment_index": segment.segment_index,
        "start_time": segment.start_time,
        "end_time": segment.end_time,
        "user_prompts": segment.user_prompts,
        "assistant_texts": segment.assistant_texts,
        "tool_calls": segment.tool_calls,
        "message_count": segment.message_count,
        "token_count": segment.token_count,
        "source_file": segment.source_file,
        "is_subagent": segment.is_subagent,
        "parent_session_id": segment.parent_session_id,
        "summary_text": build_summary_text(segment),
        "content_hash": compute_content_hash(segment),
    })
}

fn assert_legacy_collision(first: &[Value], second: &[Value]) {
    assert_ne!(first, second);
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("authored.jsonl");
    let first = capture(&path, first);
    let second = capture(&path, second);
    assert!(!first.user_prompts.is_empty());
    assert_eq!(legacy_fields(&first), legacy_fields(&second));
}

#[test]
fn legacy_fields_do_not_establish_cross_role_order() {
    let request = message("r", "user", "Back up these changes.");
    let action = message("a", "assistant", "I will revert the working tree.");
    let correction = message(
        "c",
        "user",
        "Save a copy instead. Do not revert the changes.",
    );
    let response = message("u", "assistant", "Understood: create a copy.");
    assert_legacy_collision(
        &chain(vec![
            request.clone(),
            action.clone(),
            correction.clone(),
            response.clone(),
        ]),
        &chain(vec![request, action, response, correction]),
    );
}

#[test]
fn legacy_fields_do_not_establish_native_parentage() {
    let request = message("r", "user", "Back up these changes.");
    let mut correction = message("c", "user", "Save a copy instead.");
    correction["parentId"] = json!("r");
    let mut other = correction.clone();
    other["parentId"] = json!("missing-parent");
    assert_legacy_collision(&[request.clone(), correction], &[request, other]);
}

#[test]
fn legacy_fields_omit_scope_after_user_text_limit() {
    let common = "x".repeat(500);
    assert_legacy_collision(
        &[message(
            "r",
            "user",
            &format!("{common} Save a copy; do not revert."),
        )],
        &[message(
            "r",
            "user",
            &format!("{common} Revert; do not save a copy."),
        )],
    );
}

#[test]
fn legacy_fields_do_not_establish_tool_outcome() {
    let request = message("r", "user", "Save a copy of the changes.");
    let call = json!({"type": "message", "id": "a", "parentId": "r",
        "message": {"role": "assistant", "timestamp": 1000, "content": [
            {"type": "toolCall", "id": "call-1", "name": "bash",
                "arguments": {"command": "authored fixture command, not executed"}}]}});
    let mut success = message("t", "toolResult", "Copy created.");
    success["message"]["toolCallId"] = json!("call-1");
    success["message"]["isError"] = json!(false);
    let mut failure = message("t", "toolResult", "Copy failed.");
    failure["message"]["toolCallId"] = json!("call-1");
    failure["message"]["isError"] = json!(true);
    assert_legacy_collision(
        &[request.clone(), call.clone(), success],
        &[request, call, failure],
    );
}

#[test]
fn legacy_fields_distinguish_retained_user_text_control() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("authored.jsonl");
    let first = capture(&path, &[message("r", "user", "Save a copy.")]);
    let second = capture(&path, &[message("r", "user", "Revert the changes.")]);
    assert_ne!(legacy_fields(&first), legacy_fields(&second));
}

fn encoded(segment: &PiSegment) -> Value {
    let raw = segment
        .capture_context
        .as_ref()
        .unwrap()
        .encode(
            1000,
            &compute_content_hash(segment),
            1,
            &segment.session_id,
            segment.segment_index,
        )
        .unwrap();
    serde_json::from_str(&raw).unwrap()
}

fn enabled(path: &Path, messages: &[Value]) -> (PiSegment, Value) {
    let legacy = capture(path, messages);
    assert!(legacy.capture_context.is_none());
    let mut segments =
        extract_segments_with_context(path, 1000, &RedactionEngine::builtin(), true).unwrap();
    assert_eq!(segments.len(), 1);
    let segment = segments.remove(0);
    assert_eq!(legacy_fields(&legacy), legacy_fields(&segment));
    let raw = segment
        .capture_context
        .as_ref()
        .unwrap()
        .encode(
            1000,
            &compute_content_hash(&segment),
            1,
            &segment.session_id,
            segment.segment_index,
        )
        .unwrap();
    assert!(raw.len() <= context::MAX_BYTES);
    let value: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(
        value["source_sha256"],
        context::hash(&std::fs::read(path).unwrap())
    );
    (segment, value)
}

#[test]
fn optional_context_preserves_interleaving_without_changing_legacy_fields() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let request = message("r", "user", "Back up the changes.");
    let action = message("a", "assistant", "I will revert them.");
    let correction = message("c", "user", "Save a copy instead.");
    let response = message("u", "assistant", "Understood: save a copy.");
    let (_, first) = enabled(
        &path,
        &chain(vec![
            request.clone(),
            action.clone(),
            correction.clone(),
            response.clone(),
        ]),
    );
    let (_, second) = enabled(&path, &chain(vec![request, action, response, correction]));
    assert_eq!(first["events"][2]["id"], "c");
    assert_eq!(first["events"][2]["role"], "user");
    assert_eq!(first["events"][2]["parent_id"], "a");
    assert_eq!(second["events"][2]["id"], "u");
    assert_ne!(first, second);
    assert_eq!(first["completeness"], "partial");
    assert_eq!(first["human_authorship_verified"], false);
    assert_eq!(first["correction_application_verified"], false);
}

#[test]
fn optional_context_preserves_result_metadata_but_not_result_body() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut result = message("t", "toolResult", "PRIVATE_RESULT_BODY");
    result["message"]["toolCallId"] = json!("call-1");
    result["message"]["isError"] = json!(true);
    let (_, value) = enabled(
        &path,
        &chain(vec![message("r", "user", "Save a copy."), result]),
    );
    assert_eq!(value["events"][1]["tool_call_id"], "call-1");
    assert_eq!(value["events"][1]["reported_is_error"], true);
    assert_eq!(value["events"][1]["blocks"], json!([]));
    assert!(!value.to_string().contains("PRIVATE_RESULT_BODY"));
    assert_eq!(value["correction_application_verified"], false);
}

#[test]
fn optional_context_retains_only_existing_assistant_excerpt_limit() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut rows = vec![message("r", "user", "Report your interpretation.")];
    rows.extend((0..7).map(|n| message(&format!("a{n}"), "assistant", &format!("statement-{n}"))));
    let (_, value) = enabled(&path, &chain(rows));
    let encoded = value.to_string();
    assert!(encoded.contains("statement-4"));
    assert!(!encoded.contains("statement-5"));
    assert!(!encoded.contains("statement-6"));
    assert!(encoded.contains("legacy_assistant_excerpt_limit"));
}

#[test]
fn optional_context_records_truncation_without_recovering_omitted_scope() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let (_, value) = enabled(
        &path,
        &[message(
            "r",
            "user",
            &format!("{}PRIVATE_OMITTED_SCOPE", "x".repeat(500)),
        )],
    );
    assert_eq!(value["events"][0]["blocks"][0]["truncated"], true);
    assert!(!value.to_string().contains("PRIVATE_OMITTED_SCOPE"));
    assert!(value.to_string().contains("text_truncated"));
}

#[test]
fn optional_context_keeps_quoted_and_automated_text_as_unclassified_data() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    for text in [
        "Quoted: 'never revert anything'.",
        "<background-task-notification>done</background-task-notification>",
    ] {
        let (_, value) = enabled(&path, &[message("r", "user", text)]);
        assert_eq!(value["events"][0]["blocks"][0]["text"], text);
        assert_eq!(value["human_authorship_verified"], false);
        assert_eq!(value["correction_application_verified"], false);
    }
}

#[test]
fn optional_context_does_not_retain_thinking_or_invalid_identifiers() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let row = json!({"type": "message", "id": "PRIVATE INVALID ID", "parentId": "r", "message": {
        "role": "assistant", "timestamp": 1000,
        "content": [{"type": "thinking", "thinking": "PRIVATE_THINKING"}, {"type": "text", "text": "Public response."}]}});
    let (_, value) = enabled(&path, &[message("r", "user", "Explain."), row]);
    assert!(value["events"][1]["id"].is_null());
    assert!(!value.to_string().contains("PRIVATE_"));
    assert_eq!(value["events"][1]["blocks"][0]["index"], 1);
}

#[test]
fn optional_context_exposes_duplicate_and_missing_native_identity() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut row = message("r", "assistant", "An interpretation.");
    row.as_object_mut().unwrap().remove("parentId");
    let (_, value) = enabled(&path, &[message("r", "user", "Save a copy."), row]);
    let gaps = value["gaps"].to_string();
    assert!(gaps.contains("duplicate_native_id"));
    assert!(gaps.contains("native_identity_or_parent_unavailable"));
}

#[test]
fn optional_context_omits_duplicate_key_json_without_echoing_it() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    capture(&path, &[message("r", "user", "Save a copy.")]);
    let mut raw = std::fs::read_to_string(&path).unwrap();
    raw.push_str("\n{\"type\":\"message\",\"id\":\"first\",\"id\":\"second\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"PRIVATE_DUPLICATE_BODY\"}]}}");
    std::fs::write(&path, raw).unwrap();
    let engine = RedactionEngine::builtin();
    let legacy = extract_segments(&path, 1000, &engine).unwrap();
    let mut segments = extract_segments_with_context(&path, 1000, &engine, true).unwrap();
    assert_eq!(segments.len(), 1);
    // Legacy parsing of the line does not depend on the option.
    assert_eq!(legacy_fields(&legacy[0]), legacy_fields(&segments[0]));
    assert!(
        legacy_fields(&legacy[0])["assistant_texts"]
            .to_string()
            .contains("PRIVATE_DUPLICATE_BODY")
    );
    let value = encoded(&segments.remove(0));
    assert_eq!(value["events"].as_array().unwrap().len(), 1);
    assert_eq!(value["omitted_events"], 1);
    assert_eq!(
        value["gaps"],
        json!([
            "context_outside_segment_unknown",
            "invalid_or_duplicate_json"
        ])
    );
    assert!(!value.to_string().contains("PRIVATE_DUPLICATE_BODY"));
}

#[test]
fn optional_context_event_budget_is_explicit() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let rows: Vec<_> = (0..40)
        .map(|n| message(&format!("u{n}"), "user", "Request."))
        .collect();
    let (_, value) = enabled(&path, &chain(rows));
    assert_eq!(value["events"].as_array().unwrap().len(), 32);
    assert_eq!(value["omitted_events"], 8);
    assert!(value["gaps"].to_string().contains("event_budget_exceeded"));
}

#[test]
fn optional_context_byte_budget_omits_whole_records() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut row = message("r", "user", "unused");
    row["message"]["content"] = json!(
        (0..8)
            .map(|_| json!({"type":"text", "text":"界".repeat(500)}))
            .collect::<Vec<_>>()
    );
    let mut next = row.clone();
    next["id"] = json!("next");
    let (_, value) = enabled(&path, &chain(vec![row, next]));
    assert_eq!(value["events"].as_array().unwrap().len(), 1);
    assert_eq!(value["omitted_events"], 1);
    assert!(
        value["gaps"]
            .to_string()
            .contains("context_byte_budget_exceeded")
    );
}

#[test]
fn optional_context_is_default_off_and_replaced_on_ingest() {
    assert!(!HippoConfig::default().pi.capture_context);
    let configured: HippoConfig = toml::from_str("[pi]\ncapture_context = true\n").unwrap();
    assert!(configured.pi.capture_context);
    assert!(toml::from_str::<HippoConfig>("[pi]\ncapture_context = 1\n").is_err());
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let (segment, _) = enabled(&path, &[message("r", "user", "Save a copy.")]);
    let mut db = hippo_core::storage::open_db(&dir.path().join("test.db")).unwrap();
    db.execute_batch("INSERT INTO agentic_sessions(id,session_id,harness,project_dir,cwd,summary_text,start_time,end_time) VALUES(42,'other','pi','example','/example','fixture',1,2);").unwrap();
    let tx = db.transaction().unwrap();
    upsert_segment_tx(&tx, &segment).unwrap();
    tx.commit().unwrap();
    let saved: String = db
        .query_row(
            "SELECT capture_context_json FROM agentic_sessions WHERE id=43",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let saved: Value = serde_json::from_str(&saved).unwrap();
    assert_eq!(
        saved["legacy_content_sha256"],
        compute_content_hash(&segment)
    );
    assert!(saved["captured_at_ms"].as_i64().unwrap() > 0);
    assert_eq!(saved["source_ref"], "pi-43");
    assert_eq!(
        saved["container_sha256"],
        context::hash(
            json!(["pi", segment.session_id, segment.segment_index])
                .to_string()
                .as_bytes()
        )
    );
    let legacy = capture(&path, &[message("r", "user", "Save a copy.")]);
    let tx = db.transaction().unwrap();
    upsert_segment_tx(&tx, &legacy).unwrap();
    tx.commit().unwrap();
    let saved: Option<String> = db
        .query_row(
            "SELECT capture_context_json FROM agentic_sessions WHERE id=43",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(saved.is_none());
}

#[test]
fn native_context_shared_fixture_contract() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    std::fs::write(&path, include_str!("../tests/fixtures/pi/context-v1.jsonl")).unwrap();
    let db = hippo_core::storage::open_db(&dir.path().join("test.db")).unwrap();
    ingest_file(&db, &path, 1000, &RedactionEngine::builtin(), true).unwrap();
    let raw: String = db
        .query_row(
            "SELECT capture_context_json FROM agentic_sessions WHERE id=1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let mut actual: Value = serde_json::from_str(&raw).unwrap();
    let expected: Value = serde_json::from_str(include_str!(
        "../tests/fixtures/pi/context-v1.expected.json"
    ))
    .unwrap();
    assert!(actual["captured_at_ms"].as_i64().unwrap() > 0);
    actual["captured_at_ms"] = json!(1000);
    assert_eq!(actual, expected);
    // The explicit nocapture check feeds these actual stored bytes to Python.
    println!("PI_CONTEXT_CONTRACT={raw}");
}

#[test]
fn native_context_write_failure_rolls_back_the_whole_ingestion() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    capture(&path, &[message("r", "user", "Original request.")]);
    let db = hippo_core::storage::open_db(&dir.path().join("test.db")).unwrap();
    let engine = RedactionEngine::builtin();
    ingest_file(&db, &path, 1000, &engine, true).unwrap();
    let saved = || {
        db.query_row("SELECT summary_text,content_hash,capture_context_json FROM agentic_sessions WHERE id=1", [], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))).unwrap()
    };
    let before = saved();
    db.execute_batch("CREATE TRIGGER reject_context BEFORE UPDATE OF capture_context_json ON agentic_sessions WHEN NEW.capture_context_json IS NOT NULL BEGIN SELECT RAISE(ABORT, 'authored context write failure'); END;").unwrap();
    capture(&path, &[message("r", "user", "Changed request.")]);
    assert!(ingest_file(&db, &path, 1001, &engine, true).is_err());
    assert_eq!(saved(), before);
}

#[test]
fn native_context_unsupported_records_do_not_claim_result_metadata() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut unknown = message("u", "toolResult", "PRIVATE_UNKNOWN_BODY");
    unknown["type"] = json!("unsupported");
    unknown["message"]["toolCallId"] = json!("call-1");
    unknown["message"]["isError"] = json!(true);
    let (_, value) = enabled(&path, &[message("r", "user", "Save a copy."), unknown]);
    let event = &value["events"][1];
    assert!(event["role"].is_null());
    assert!(event["tool_call_id"].is_null());
    assert!(event["reported_is_error"].is_null());
    assert!(!value.to_string().contains("PRIVATE_UNKNOWN_BODY"));
    println!("PI_CONTEXT_UNKNOWN_RECORD={value}");
    assert!(
        value["gaps"]
            .to_string()
            .contains("unprojected_native_record")
    );
}

#[test]
fn native_context_conflicting_reviewer_roles_omit_the_record() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut conflicting = message("a", "assistant", "PRIVATE_CONFLICT_BODY");
    conflicting["recordType"] = json!("message");
    conflicting["role"] = json!("user");
    let (_, value) = enabled(&path, &[message("r", "user", "Save a copy."), conflicting]);
    assert_eq!(value["events"].as_array().unwrap().len(), 1);
    assert_eq!(value["omitted_events"], 1);
    assert!(
        value["gaps"]
            .to_string()
            .contains("conflicting_native_roles")
    );
    assert!(!value.to_string().contains("PRIVATE_CONFLICT_BODY"));
}

#[test]
fn native_context_redacts_known_secrets_and_omits_secret_identifiers() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let secret = format!("ghp_{}", "a".repeat(36));
    let (_, value) = enabled(
        &path,
        &[message(&secret, "user", &format!("Token: {secret}"))],
    );
    assert!(!value.to_string().contains(&secret));
    assert!(value["events"][0]["id"].is_null());
    assert_eq!(value["events"][0]["blocks"][0]["redacted"], true);
    assert!(value["gaps"].to_string().contains("text_redacted"));
}

#[test]
fn native_context_block_budget_omits_excess_text() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let mut row = message("r", "user", "unused");
    let mut blocks: Vec<_> = (0..8)
        .map(|_| json!({"type":"text", "text":"Retained."}))
        .collect();
    blocks.push(json!({"type":"text", "text":"PRIVATE_NINTH_BLOCK"}));
    row["message"]["content"] = json!(blocks);
    let (_, value) = enabled(&path, &[row]);
    assert_eq!(value["events"][0]["blocks"].as_array().unwrap().len(), 8);
    assert!(value["gaps"].to_string().contains("block_budget_exceeded"));
    assert!(!value.to_string().contains("PRIVATE_NINTH_BLOCK"));
}

#[test]
fn native_context_omits_malformed_json_without_echoing_source_text() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    capture(&path, &[message("r", "user", "Save a copy.")]);
    let mut raw = std::fs::read_to_string(&path).unwrap();
    raw.push_str("\nPRIVATE_INVALID_JSON");
    std::fs::write(&path, raw).unwrap();
    let engine = RedactionEngine::builtin();
    let legacy = extract_segments(&path, 1000, &engine).unwrap();
    let mut segments = extract_segments_with_context(&path, 1000, &engine, true).unwrap();
    assert_eq!(segments.len(), 1);
    assert_eq!(legacy_fields(&legacy[0]), legacy_fields(&segments[0]));
    let value = encoded(&segments.remove(0));
    assert_eq!(value["events"].as_array().unwrap().len(), 1);
    assert_eq!(value["omitted_events"], 1);
    assert!(
        value["gaps"]
            .to_string()
            .contains("invalid_or_duplicate_json")
    );
    assert!(!value.to_string().contains("PRIVATE_INVALID_JSON"));
}

#[test]
fn native_context_segment_boundaries_preserve_only_local_events() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let first = message("first", "user", "Earlier request.");
    let mut second = message("second", "user", "Later request.");
    second["message"]["timestamp"] = json!(1001 + TASK_GAP_MS);
    let rows = chain(vec![first, second]);
    let header = json!({"type":"session", "id":"authored-session", "cwd":"/authored/project"});
    let raw = std::iter::once(&header)
        .chain(&rows)
        .map(|row| serde_json::to_string(row).unwrap())
        .collect::<Vec<_>>()
        .join("\n");
    std::fs::write(&path, raw).unwrap();
    let segments =
        extract_segments_with_context(&path, 1000, &RedactionEngine::builtin(), true).unwrap();
    assert_eq!(segments.len(), 2);
    for (index, segment) in segments.iter().enumerate() {
        let raw = segment
            .capture_context
            .as_ref()
            .unwrap()
            .encode(
                1000,
                &compute_content_hash(segment),
                index as i64 + 1,
                &segment.session_id,
                segment.segment_index,
            )
            .unwrap();
        let value: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(value["events"].as_array().unwrap().len(), 1);
        assert_eq!(value["events"][0]["line"], index + 2);
        assert_eq!(value["source_ref"], format!("pi-{}", index + 1));
        assert!(
            value["gaps"]
                .to_string()
                .contains("context_outside_segment_unknown")
        );
    }
}

#[test]
fn native_context_reports_a_non_strict_source_in_every_segment() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let header = json!({"type": "session", "version": 3, "id": "authored-session",
        "timestamp": "1970-01-01T00:00:01Z", "cwd": "/authored/project"});
    let mut later = message("s", "user", "Second request.");
    later["message"]["timestamp"] = json!(1000 + TASK_GAP_MS + 1);
    // The invalid line precedes the first segment, so no segment counts it as omitted.
    let raw = [
        header.to_string(),
        "PRIVATE_INVALID_JSON".to_owned(),
        message("r", "user", "First request.").to_string(),
        later.to_string(),
    ]
    .join("\n");
    std::fs::write(&path, raw).unwrap();
    let engine = RedactionEngine::builtin();
    let segments = extract_segments_with_context(&path, 1000, &engine, true).unwrap();
    assert_eq!(segments.len(), 2);
    for segment in &segments {
        let value = encoded(segment);
        assert_eq!(value["events"].as_array().unwrap().len(), 1);
        assert_eq!(value["omitted_events"], 0);
        assert!(
            value["gaps"]
                .to_string()
                .contains("invalid_or_duplicate_json")
        );
        assert!(!value.to_string().contains("PRIVATE_INVALID_JSON"));
    }
}

#[test]
fn native_context_strict_source_reports_no_invalid_json_gap() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let (_, value) = enabled(&path, &[message("r", "user", "Save a copy.")]);
    assert_eq!(value["omitted_events"], 0);
    assert_eq!(value["gaps"], json!(["context_outside_segment_unknown"]));
}

#[test]
fn native_context_labels_every_reviewer_shaped_record() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let tool_start = json!({"recordType": "tool_start", "id": "t", "parentId": "r"});
    let (_, value) = enabled(&path, &[message("r", "user", "Save a copy."), tool_start]);
    assert_eq!(value["events"][0]["format"], "main");
    assert_eq!(value["events"][1]["format"], "reviewer");
    assert!(value["events"][1]["role"].is_null());
}

#[test]
fn native_context_redacts_tool_call_summaries() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("authored.jsonl");
    let secret = format!("ghp_{}", "a".repeat(36));
    let mut call = message("a", "assistant", "unused");
    call["message"]["content"] = json!([{"type": "toolCall", "id": "call-1", "name": "bash",
        "arguments": {"command": format!("curl -H 'Authorization: token {secret}' example.invalid")}}]);
    let (_, value) = enabled(&path, &[message("r", "user", "Fetch it."), call]);
    let block = &value["events"][1]["blocks"][0];
    assert_eq!(block["kind"], "tool_call");
    assert!(block["summary"].as_str().unwrap().starts_with("curl"));
    assert!(!value.to_string().contains(&secret));
}

fn option_config(dir: &Path, capture_context: bool) -> HippoConfig {
    let mut config = HippoConfig::default();
    config.storage.data_dir = dir.join("data");
    config.storage.config_dir = dir.join("config");
    config.pi.enabled = true;
    config.pi.session_roots = vec![dir.join("sessions")];
    config.pi.min_idle_secs = 0;
    config.pi.capture_context = capture_context;
    std::fs::create_dir_all(&config.storage.data_dir).unwrap();
    std::fs::create_dir_all(dir.join("sessions")).unwrap();
    config
}

fn stored_context(config: &HippoConfig) -> Option<String> {
    hippo_core::storage::open_db(&config.db_path())
        .unwrap()
        .query_row(
            "SELECT capture_context_json FROM agentic_sessions",
            [],
            |row| row.get(0),
        )
        .unwrap()
}

#[test]
fn corrected_source_replaces_the_stored_gap() {
    let dir = tempfile::tempdir().unwrap();
    let config = option_config(dir.path(), true);
    let path = dir.path().join("sessions/authored.jsonl");
    capture(&path, &[message("r", "user", "Save a copy.")]);
    let valid = std::fs::read_to_string(&path).unwrap();
    std::fs::write(&path, format!("{valid}\nPRIVATE_INVALID_JSON")).unwrap();
    assert_eq!(ingest_one(&config, &path).unwrap(), 1);
    let stored = stored_context(&config).unwrap();
    assert!(stored.contains("invalid_or_duplicate_json"));
    assert!(!stored.contains("PRIVATE_INVALID_JSON"));

    // The writer of the transcript completes the line. The next ingest replaces the envelope.
    let reply = serde_json::to_string(&message("a", "assistant", "Saved.")).unwrap();
    std::fs::write(&path, format!("{valid}\n{reply}")).unwrap();
    ingest_one(&config, &path).unwrap();
    let stored = stored_context(&config).unwrap();
    assert!(!stored.contains("invalid_or_duplicate_json"));
    assert_eq!(
        serde_json::from_str::<Value>(&stored).unwrap()["events"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
}

#[test]
fn poll_and_manual_ingest_follow_the_configured_option() {
    for capture_context in [false, true] {
        let dir = tempfile::tempdir().unwrap();
        let config = option_config(dir.path(), capture_context);
        let path = dir.path().join("sessions/authored.jsonl");
        capture(&path, &[message("r", "user", "Save a copy.")]);
        assert_eq!(poll_tick(&config).unwrap(), 1);
        assert_eq!(stored_context(&config).is_some(), capture_context);

        let dir = tempfile::tempdir().unwrap();
        let config = option_config(dir.path(), capture_context);
        let path = dir.path().join("sessions/authored.jsonl");
        capture(&path, &[message("r", "user", "Save a copy.")]);
        assert_eq!(ingest_one(&config, &path).unwrap(), 1);
        assert_eq!(stored_context(&config).is_some(), capture_context);
    }
}
