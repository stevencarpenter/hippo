use regex::{Regex, RegexSet};
use std::path::Path;

use crate::config::RedactConfig;

pub struct RedactionEngine {
    regex_set: RegexSet,
    patterns: Vec<(Regex, String)>,
    names: Vec<String>,
}

pub struct RedactionResult {
    pub text: String,
    pub count: u32,
    /// Matching rules in configuration order, paired with their substitution counts.
    pub hits: Vec<(String, u32)>,
}

impl RedactionEngine {
    pub fn new(config: &RedactConfig) -> Result<Self, regex::Error> {
        let raw_patterns: Vec<&str> = config.patterns.iter().map(|p| p.regex.as_str()).collect();
        let regex_set = RegexSet::new(&raw_patterns)?;
        let patterns = config
            .patterns
            .iter()
            .map(|p| Ok((Regex::new(&p.regex)?, p.replacement.clone())))
            .collect::<Result<Vec<_>, regex::Error>>()?;
        let names = config.patterns.iter().map(|p| p.name.clone()).collect();
        Ok(Self {
            regex_set,
            patterns,
            names,
        })
    }

    pub fn from_config_path(path: &Path) -> anyhow::Result<Self> {
        let content = std::fs::read_to_string(path)?;
        let config: RedactConfig = toml::from_str(&content)?;
        Ok(Self::new(&config)?)
    }

    pub fn builtin() -> Self {
        Self::new(&RedactConfig::builtin()).expect("builtin patterns must compile")
    }

    /// Returns input text unchanged. Use only for scans that discard the text. Storage, query,
    /// and output paths require redaction.
    pub fn disabled() -> Self {
        Self {
            regex_set: RegexSet::empty(),
            patterns: Vec::new(),
            names: Vec::new(),
        }
    }

    pub fn redact(&self, input: &str) -> RedactionResult {
        let mut text = input.to_string();
        let mut total = 0u32;
        let mut hits: Vec<(String, u32)> = Vec::new();
        for idx in self.regex_set.matches(input).into_iter() {
            let (regex, replacement) = &self.patterns[idx];
            let n = regex.find_iter(&text).count() as u32;
            if n == 0 {
                continue;
            }
            text = regex.replace_all(&text, replacement.as_str()).to_string();
            total += n;
            hits.push((self.names[idx].clone(), n));
        }
        RedactionResult {
            text,
            count: total,
            hits,
        }
    }

    pub fn test_string(&self, input: &str) -> Vec<String> {
        self.regex_set
            .matches(input)
            .into_iter()
            .map(|idx| self.names[idx].clone())
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn engine() -> RedactionEngine {
        RedactionEngine::builtin()
    }

    #[test]
    fn test_load_engine_from_config_path() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("redact.toml");
        std::fs::write(
            &path,
            r#"
[[patterns]]
name = "custom"
regex = "secret_\\w+"
replacement = "***"
"#,
        )
        .unwrap();

        let engine = RedactionEngine::from_config_path(&path).unwrap();
        let result = engine.redact("echo secret_token");
        assert_eq!(result.text, "echo ***");
        assert_eq!(result.count, 1);
    }

    #[test]
    fn test_redact_aws_key() {
        let result = engine().redact("export AWS_KEY=AKIAIOSFODNN7EXAMPLE");
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains("AKIAIOSFODNN7EXAMPLE"));
        assert!(result.count >= 1);
        assert!(result.hits.iter().any(|(name, _)| name == "aws_access_key"));
    }

    #[test]
    fn test_redact_github_pat() {
        let pat = format!("ghp_{}", "a".repeat(36));
        let input = format!("git clone https://{}@github.com/repo", pat);
        let result = engine().redact(&input);
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains(&pat));
    }

    #[test]
    fn test_redact_jwt() {
        let jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U";
        let input = format!("curl -H 'Authorization: Bearer {}'", jwt);
        let result = engine().redact(&input);
        assert!(!result.text.contains("eyJhbGciOiJIUzI1NiJ9"));
        assert!(result.count >= 1);
    }

    #[test]
    fn test_redact_generic_secret() {
        let result = engine().redact("export API_KEY=sk-1234567890abcdef");
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains("sk-1234567890abcdef"));
    }

    #[test]
    fn test_redact_bearer_header() {
        let result = engine().redact("Authorization: Bearer mytoken123456");
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains("mytoken123456"));
    }

    #[test]
    fn test_redact_private_key() {
        let result = engine().redact("-----BEGIN RSA PRIVATE KEY-----");
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains("BEGIN RSA PRIVATE KEY"));
    }

    #[test]
    fn test_redact_private_key_body_and_legacy_marker() {
        for opening in [
            "-----BEGIN RSA PRIVATE KEY-----",
            "private_key=-----BEGIN RSA PRIVATE KEY-----",
            "[REDACTED]",
            "[REDACTED] RSA PRIVATE KEY-----",
        ] {
            let input = format!(
                "before\n{opening}\r\nZmFrZXNlY3JldA==\r\n-----END RSA PRIVATE KEY-----\nafter"
            );
            assert_eq!(engine().redact(&input).text, "before\n[REDACTED]\nafter");
        }
        assert_eq!(
            engine()
                .redact("-----BEGIN PRIVATE KEY-----\ntruncated")
                .text,
            "[REDACTED]"
        );
    }

    #[test]
    fn test_default_template_redacts_legacy_encrypted_private_key() {
        let config: RedactConfig =
            toml::from_str(include_str!("../../../config/redact.default.toml")).unwrap();
        let template = RedactionEngine::new(&config).unwrap();
        for engine in [engine(), template] {
            let input = "[REDACTED]\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,0123456789ABCDEF\n\nZmFrZXNlY3JldA==\n-----END RSA PRIVATE KEY-----\nafter";
            assert_eq!(engine.redact(input).text, "[REDACTED]\nafter");
            let input = "private_key=-----BEGIN PRIVATE KEY-----\nZmFrZXNlY3JldA==\n-----END PRIVATE KEY-----";
            assert_eq!(engine.redact(input).text, "[REDACTED]");
        }
    }

    #[test]
    fn quoted_credentials_match_default_template_and_preserve_adjacent_fields() {
        let config: RedactConfig =
            toml::from_str(include_str!("../../../config/redact.default.toml")).unwrap();
        for engine in [engine(), RedactionEngine::new(&config).unwrap()] {
            for (input, expected) in [
                (
                    r#"{"password":"two word secret","public":"keep"}"#,
                    r#"{[REDACTED],"public":"keep"}"#,
                ),
                ("API_KEY='short'", "[REDACTED]"),
                (r#"password="escaped \" quote""#, "[REDACTED]"),
                ("password=\"line one\nline two\"", "[REDACTED]"),
                ("password=\"unterminated secret", "[REDACTED]"),
                ("password='x' public=keep", "[REDACTED] public=keep"),
                ("CACHE_KEY='keep'", "CACHE_KEY='keep'"),
                (
                    "{\"private_key\":\"-----BEGIN PRIVATE KEY-----\nZmFrZXNlY3JldA==\n-----END PRIVATE KEY-----\",\"public\":\"keep\"}",
                    "{[REDACTED],\"public\":\"keep\"}",
                ),
            ] {
                assert_eq!(engine.redact(input).text, expected, "{input}");
            }
        }
    }

    #[test]
    fn test_test_string_returns_pattern_names() {
        let names = engine().test_string("AKIAIOSFODNN7EXAMPLE");
        assert!(names.contains(&"aws_access_key".to_string()));
    }

    #[test]
    fn test_multiple_redactions() {
        let input = "AWS=AKIAIOSFODNN7EXAMPLE and API_KEY=supersecretvalue123";
        let result = engine().redact(input);
        assert!(!result.text.contains("AKIAIOSFODNN7EXAMPLE"));
        assert!(!result.text.contains("supersecretvalue123"));
        assert!(result.count >= 2);
        assert_eq!(
            result.hits.iter().map(|(_, n)| n).sum::<u32>(),
            result.count
        );
    }

    #[test]
    fn test_disabled_engine_performs_no_substitution() {
        let engine = RedactionEngine::disabled();
        let secret = "export AWS_KEY=AKIAIOSFODNN7EXAMPLE token=supersecretvalue123";
        let result = engine.redact(secret);
        assert_eq!(result.text, secret, "disabled() must not alter input");
        assert_eq!(result.count, 0);
        assert!(result.hits.is_empty());
        assert!(
            engine.test_string(secret).is_empty(),
            "disabled() matches no patterns"
        );
        let empty = engine.redact("");
        assert_eq!(empty.text, "");
        assert_eq!(empty.count, 0);
        assert!(RedactionEngine::builtin().redact(secret).count >= 1);
    }

    #[test]
    fn hits_carry_per_rule_count() {
        let input = "AWS_A=AKIAIOSFODNN7EXAMPLE AWS_B=AKIAIOSFODNN7ANOTHER";
        let result = engine().redact(input);
        let aws_hits: Vec<&(String, u32)> = result
            .hits
            .iter()
            .filter(|(n, _)| n == "aws_access_key")
            .collect();
        assert_eq!(aws_hits.len(), 1, "expected single entry per rule");
        assert!(
            aws_hits[0].1 >= 2,
            "expected hit count ≥ 2 for duplicate pattern, got {}",
            aws_hits[0].1
        );
    }

    #[test]
    fn redact_preserves_non_secret_text() {
        let engine = engine();
        for input in [
            "ls -la /tmp",
            "CACHE_KEY=foo",
            "session_id=550e8400-e29b-41d4-a716-446655440000",
            "commit=abc1234",
            "HEAD is at 5f3a9c2e1b8d7f6a4c3e2d1b9a8f7e6d5c4b3a2e",
            "checksum = \"3a4b5c6d7e8f9012a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f80912\"",
            "data: dGhpc2lzbm90YWp3dGp1c3RhYmFzZTY0c3RyaW5n",
            "variable_name = AKIAlowercase_suffix",
            "the token prefix is ghp_ for personal access tokens",
            "echo ghp_HIPCANARY_927483",
            "we need to set the api_key before running",
            "this function returns a bearer record from the state",
            "ssh -i ~/.ssh/id_ed25519 user@host",
            "-----BEGIN PUBLIC KEY-----",
            "https://example.com/blob/1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9012/file.txt",
            "docker pull nginx@sha256:abc123def456789012345678901234567890abcdef123456789012345678901234",
            "the Authorization: header carries the credential",
            "abc1234 fix(install): configure Claude session hook\n\
             def5678 feat: add source_health table\n\
             0a1b2c3 docs: update capture reliability overview\n",
        ] {
            let result = engine.redact(input);
            assert_eq!(result.text, input);
            assert_eq!(result.count, 0, "{input}");
            assert!(result.hits.is_empty(), "{input}");
        }
    }
}
