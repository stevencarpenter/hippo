//! Operator enrichment pause and pacing mode, shared by the daemon CLI and the brain.
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

pub const STATE_FILE: &str = "enrichment-state.json";

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum EnrichmentMode {
    #[default]
    Everyday,
    CatchUp,
}

impl EnrichmentMode {
    fn is_default(&self) -> bool {
        *self == Self::default()
    }
}

impl std::fmt::Display for EnrichmentMode {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Everyday => "everyday",
            Self::CatchUp => "catch-up",
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct EnrichmentState {
    pub paused: bool,
    /// Time of the last pause or resume. A mode change does not move it.
    pub changed_at_ms: i64,
    #[serde(default, skip_serializing_if = "EnrichmentMode::is_default")]
    pub mode: EnrichmentMode,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StateRead {
    Missing,
    Valid(EnrichmentState),
    Invalid(String),
}

impl StateRead {
    /// An unreadable or malformed state file fails closed: enrichment stays paused.
    pub fn is_paused(&self) -> bool {
        match self {
            StateRead::Missing => false,
            StateRead::Valid(s) => s.paused,
            StateRead::Invalid(_) => true,
        }
    }

    pub fn mode(&self) -> EnrichmentMode {
        match self {
            StateRead::Valid(s) => s.mode,
            _ => EnrichmentMode::default(),
        }
    }

    pub fn changed_at_ms(&self) -> Option<i64> {
        match self {
            StateRead::Valid(s) => Some(s.changed_at_ms),
            _ => None,
        }
    }
}

pub fn state_path(data_dir: &Path) -> PathBuf {
    data_dir.join(STATE_FILE)
}

pub fn read_state(data_dir: &Path) -> StateRead {
    match std::fs::read_to_string(state_path(data_dir)) {
        Ok(text) => match serde_json::from_str::<EnrichmentState>(&text) {
            Ok(s) => StateRead::Valid(s),
            Err(e) => StateRead::Invalid(e.to_string()),
        },
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => StateRead::Missing,
        Err(e) => StateRead::Invalid(e.to_string()),
    }
}

/// Idempotent: a valid state that already has `paused` is returned unchanged.
pub fn write_state(data_dir: &Path, paused: bool, now_ms: i64) -> anyhow::Result<EnrichmentState> {
    let current = read_state(data_dir);
    if let StateRead::Valid(s) = current
        && s.paused == paused
    {
        return Ok(s);
    }
    replace_state(
        data_dir,
        EnrichmentState {
            paused,
            changed_at_ms: now_ms,
            mode: current.mode(),
        },
    )
}

/// Set the pacing mode. The pause state is kept, so an invalid file stays paused.
pub fn write_mode(
    data_dir: &Path,
    mode: EnrichmentMode,
    now_ms: i64,
) -> anyhow::Result<EnrichmentState> {
    let current = read_state(data_dir);
    replace_state(
        data_dir,
        EnrichmentState {
            paused: current.is_paused(),
            changed_at_ms: current.changed_at_ms().unwrap_or(now_ms),
            mode,
        },
    )
}

fn replace_state(data_dir: &Path, state: EnrichmentState) -> anyhow::Result<EnrichmentState> {
    std::fs::create_dir_all(data_dir)?;
    // Same-directory temp file so the rename is atomic.
    let tmp = data_dir.join(format!(".{STATE_FILE}.{}.tmp", std::process::id()));
    std::fs::write(&tmp, serde_json::to_string(&state)?)?;
    std::fs::rename(&tmp, state_path(data_dir))?;
    Ok(state)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn put(dir: &Path, text: &str) {
        std::fs::write(state_path(dir), text).unwrap();
    }

    #[test]
    fn missing_file_reads_as_running() {
        let t = tempfile::tempdir().unwrap();
        let r = read_state(t.path());
        assert_eq!(r, StateRead::Missing);
        assert!(!r.is_paused());
    }

    #[test]
    fn repeat_pause_keeps_original_timestamp() {
        let t = tempfile::tempdir().unwrap();
        write_state(t.path(), true, 1000).unwrap();
        assert_eq!(
            read_state(t.path()),
            StateRead::Valid(EnrichmentState {
                paused: true,
                changed_at_ms: 1000,
                mode: EnrichmentMode::Everyday
            })
        );
        let s = write_state(t.path(), true, 2000).unwrap();
        assert_eq!(s.changed_at_ms, 1000);
        assert_eq!(read_state(t.path()).changed_at_ms(), Some(1000));
    }

    #[test]
    fn resume_changes_timestamp() {
        let t = tempfile::tempdir().unwrap();
        write_state(t.path(), true, 1000).unwrap();
        write_state(t.path(), false, 3000).unwrap();
        assert_eq!(
            read_state(t.path()),
            StateRead::Valid(EnrichmentState {
                paused: false,
                changed_at_ms: 3000,
                mode: EnrichmentMode::Everyday
            })
        );
    }

    #[test]
    fn invalid_contents_read_as_paused() {
        for bad in [
            "",
            "{",
            r#"{"paused":"yes"}"#,
            r#"{"changed_at_ms":1}"#,
            r#"{"paused":false,"changed_at_ms":1,"mode":"turbo"}"#,
            r#"{"paused": true, "paused": false, "changed_at_ms": 1}"#,
        ] {
            let t = tempfile::tempdir().unwrap();
            put(t.path(), bad);
            let r = read_state(t.path());
            assert!(matches!(r, StateRead::Invalid(_)), "{bad:?}");
            assert!(r.is_paused());
        }
    }

    #[test]
    fn writer_output_matches_shared_fixture() {
        let t = tempfile::tempdir().unwrap();
        write_state(t.path(), true, 1792500000000).unwrap();
        let written: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(state_path(t.path())).unwrap()).unwrap();
        let fixture_path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../tests/fixtures/enrichment-state-paused.json"
        );
        let fixture: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(fixture_path).unwrap()).unwrap();
        assert_eq!(written, fixture);
    }

    #[test]
    fn resume_overwrites_invalid_file() {
        let t = tempfile::tempdir().unwrap();
        put(t.path(), "{");
        write_state(t.path(), false, 5).unwrap();
        assert_eq!(
            read_state(t.path()),
            StateRead::Valid(EnrichmentState {
                paused: false,
                changed_at_ms: 5,
                mode: EnrichmentMode::Everyday
            })
        );
    }

    #[test]
    fn mode_and_pause_do_not_change_each_other() {
        let t = tempfile::tempdir().unwrap();
        write_state(t.path(), true, 1000).unwrap();
        write_mode(t.path(), EnrichmentMode::CatchUp, 2000).unwrap();
        let expected = EnrichmentState {
            paused: true,
            changed_at_ms: 1000,
            mode: EnrichmentMode::CatchUp,
        };
        assert_eq!(read_state(t.path()), StateRead::Valid(expected));
        write_state(t.path(), false, 3000).unwrap();
        assert_eq!(read_state(t.path()).mode(), EnrichmentMode::CatchUp);
        assert!(!read_state(t.path()).is_paused());
    }

    #[test]
    fn setting_the_mode_keeps_an_invalid_file_paused() {
        let t = tempfile::tempdir().unwrap();
        put(t.path(), "{");
        write_mode(t.path(), EnrichmentMode::CatchUp, 1).unwrap();
        assert!(read_state(t.path()).is_paused());
    }

    #[test]
    fn mode_is_written_with_the_name_the_brain_reads() {
        let t = tempfile::tempdir().unwrap();
        write_mode(t.path(), EnrichmentMode::CatchUp, 1).unwrap();
        let written = std::fs::read_to_string(state_path(t.path())).unwrap();
        assert!(written.contains(r#""mode":"catch-up""#), "{written}");
    }
}
