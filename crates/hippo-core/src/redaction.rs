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
    /// Per-rule hit breakdown: `(rule_name, hits)`. Vec (not HashMap) because
    /// the rule set is small (O(10)) and we want deterministic iteration order
    /// for metric emission. Empty when no rules fired.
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

    /// A no-op engine that performs no substitutions.
    ///
    /// Use ONLY where the redacted *text* is irrelevant and the raw content is
    /// never persisted or emitted — e.g. a timestamp/segmentation scan that
    /// reads a transcript purely to find its newest event. It offers no secret
    /// protection, so it must never sit on a storage or query path.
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
    fn test_no_redaction_needed() {
        let result = engine().redact("ls -la /tmp");
        assert_eq!(result.text, "ls -la /tmp");
        assert_eq!(result.count, 0);
    }

    #[test]
    fn test_redact_aws_key() {
        let result = engine().redact("export AWS_KEY=AKIAIOSFODNN7EXAMPLE");
        assert!(result.text.contains("[REDACTED]"));
        assert!(!result.text.contains("AKIAIOSFODNN7EXAMPLE"));
        assert!(result.count >= 1);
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
    fn test_no_false_positive_on_cache_key() {
        let result = engine().redact("CACHE_KEY=foo");
        assert_eq!(result.text, "CACHE_KEY=foo");
        assert_eq!(result.count, 0);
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
        assert!(RedactionEngine::builtin().redact(secret).count >= 1);
    }

    #[test]
    fn test_disabled_engine_handles_empty_input() {
        let result = RedactionEngine::disabled().redact("");
        assert_eq!(result.text, "");
        assert_eq!(result.count, 0);
    }

    #[test]
    fn hits_empty_when_no_redaction() {
        let result = engine().redact("ls -la /tmp");
        assert!(result.hits.is_empty());
        assert_eq!(result.count, 0);
    }

    #[test]
    fn hits_names_the_firing_rule() {
        let result = engine().redact("AWS_KEY=AKIAIOSFODNN7EXAMPLE");
        assert!(!result.hits.is_empty(), "expected at least one hit");
        let names: Vec<&str> = result.hits.iter().map(|(n, _)| n.as_str()).collect();
        assert!(
            names.contains(&"aws_access_key"),
            "expected aws_access_key in hits, got {names:?}"
        );
    }

    #[test]
    fn hits_total_matches_count() {
        let input = "AWS=AKIAIOSFODNN7EXAMPLE and API_KEY=supersecretvalue123";
        let result = engine().redact(input);
        let hits_sum: u32 = result.hits.iter().map(|(_, n)| *n).sum();
        assert_eq!(
            hits_sum, result.count,
            "sum of per-rule hits must equal aggregate count"
        );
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

    fn assert_not_redacted(input: &str) {
        let result = engine().redact(input);
        assert_eq!(
            result.text, input,
            "false-positive redaction on {input:?}: became {:?}",
            result.text
        );
        assert_eq!(
            result.count,
            0,
            "false-positive count > 0 on {input:?}: names={:?}",
            engine().test_string(input)
        );
    }

    #[test]
    fn redact_preserves_uuid_v4() {
        assert_not_redacted("session_id=550e8400-e29b-41d4-a716-446655440000");
    }

    #[test]
    fn redact_preserves_git_short_sha() {
        assert_not_redacted("commit=abc1234");
    }

    #[test]
    fn redact_preserves_git_full_sha() {
        assert_not_redacted("HEAD is at 5f3a9c2e1b8d7f6a4c3e2d1b9a8f7e6d5c4b3a2e");
    }

    #[test]
    fn redact_preserves_cargo_lockfile_checksum() {
        assert_not_redacted(
            "checksum = \"3a4b5c6d7e8f9012a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f80912\"",
        );
    }

    #[test]
    fn redact_preserves_jwt_lookalike_base64() {
        assert_not_redacted("data: dGhpc2lzbm90YWp3dGp1c3RhYmFzZTY0c3RyaW5n");
    }

    #[test]
    fn redact_preserves_partial_aws_prefix() {
        assert_not_redacted("variable_name = AKIAlowercase_suffix");
    }

    #[test]
    fn redact_preserves_ghp_short_prefix() {
        assert_not_redacted("the token prefix is ghp_ for personal access tokens");
        assert_not_redacted("echo ghp_HIPCANARY_927483");
    }

    #[test]
    fn redact_preserves_harmless_api_mention() {
        assert_not_redacted("we need to set the api_key before running");
    }

    #[test]
    fn redact_preserves_bearer_token_word_in_prose() {
        assert_not_redacted("this function returns a bearer record from the state");
    }

    #[test]
    fn redact_preserves_private_key_path_reference() {
        assert_not_redacted("ssh -i ~/.ssh/id_ed25519 user@host");
    }

    #[test]
    fn redact_preserves_public_key_pem_header() {
        assert_not_redacted("-----BEGIN PUBLIC KEY-----");
    }

    #[test]
    fn redact_preserves_hexadecimal_hash_in_url() {
        assert_not_redacted(
            "https://example.com/blob/1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9012/file.txt",
        );
    }

    #[test]
    fn redact_preserves_docker_image_digest() {
        assert_not_redacted(
            "docker pull nginx@sha256:abc123def456789012345678901234567890abcdef123456789012345678901234",
        );
    }

    #[test]
    fn redact_preserves_auth_header_prose() {
        assert_not_redacted("the Authorization: header carries the credential");
    }

    #[test]
    fn redact_count_stays_zero_on_plain_git_output() {
        let sample = "abc1234 fix(install): configure Claude session hook\n\
             def5678 feat: add source_health table\n\
             0a1b2c3 docs: update capture reliability overview\n";
        let result = engine().redact(sample);
        assert_eq!(
            result.count,
            0,
            "false positives on git output: names={:?}",
            engine().test_string(sample)
        );
        assert_eq!(result.text, sample);
    }
}
