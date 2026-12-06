// The rule excludes tests/. In a temporary Git repository with .semgrep.yml,
// stage this fixture as crates/hippo-core/src/storage.rs and run `semgrep --config .semgrep.yml crates/`.
// Expect one finding at each marked line.

#![allow(dead_code, unused)]

use std::fs;

fn silently_drop_file_errors(dir: &std::path::Path) -> Vec<std::path::PathBuf> {
    fs::read_dir(dir)
        .unwrap()
        .filter_map(|r| r.ok()) // <-- EXPECTED: semgrep flag
        .map(|e| e.path())
        .collect()
}

fn silently_drop_via_method_ref(dir: &std::path::Path) -> Vec<std::path::PathBuf> {
    fs::read_dir(dir)
        .unwrap()
        .filter_map(Result::ok) // <-- EXPECTED: semgrep flag
        .map(|e| e.path())
        .collect()
}

fn silently_drop_via_arbitrary_name(dir: &std::path::Path) -> Vec<std::path::PathBuf> {
    fs::read_dir(dir)
        .unwrap()
        .filter_map(|entry| entry.ok()) // <-- EXPECTED: semgrep flag
        .map(|e| e.path())
        .collect()
}

fn explicit_error_handling(dir: &std::path::Path) -> Vec<std::path::PathBuf> {
    fs::read_dir(dir)
        .unwrap()
        .filter_map(|r| match r {
            Ok(e) => Some(e.path()),
            Err(e) => {
                eprintln!("skipping entry: {e}");
                None
            }
        })
        .collect()
}

fn bubble_errors(dir: &std::path::Path) -> std::io::Result<Vec<std::path::PathBuf>> {
    fs::read_dir(dir)?
        .map(|r| r.map(|e| e.path()))
        .collect::<std::io::Result<Vec<_>>>()
}
