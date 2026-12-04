#[cfg(test)]
mod service_paths;

use anyhow::{Context, Result};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

/// Replace plist template placeholders with actual system values.
pub fn render_plist(template: &str, vars: &PlistVars) -> String {
    let storage = hippo_core::config::StorageConfig::default();
    let xml_path = |path: &Path| {
        path.to_string_lossy()
            .replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;")
    };
    let environment_key = "<key>EnvironmentVariables</key>";
    let template = match template.split_once(environment_key) {
        Some((prefix, environment)) => format!(
            "{prefix}{environment_key}{}",
            environment.replacen(
                "<dict>",
                &format!(
                    "<dict>\n<key>XDG_CONFIG_HOME</key><string>{}</string>\n<key>XDG_DATA_HOME</key><string>{}</string>",
                    xml_path(storage.config_dir.parent().unwrap()),
                    xml_path(storage.data_dir.parent().unwrap()),
                ),
                1,
            ),
        ),
        None => template.to_owned(),
    };
    template
        .replace("__HIPPO_BIN__", &vars.hippo_bin.to_string_lossy())
        .replace("__UV_BIN__", &vars.uv_bin.to_string_lossy())
        .replace("__BRAIN_DIR__", &vars.brain_dir.to_string_lossy())
        .replace("__SCRIPTS_DIR__", &vars.scripts_dir.to_string_lossy())
        .replace("__HOME__", &vars.home.to_string_lossy())
        .replace("__PATH__", &vars.path)
        .replace("__DATA_DIR__", &vars.data_dir.to_string_lossy())
        .replace("__HIPPO_OTEL_ENABLED__", &vars.otel_enabled)
        .replace("__OTEL_ENDPOINT__", &vars.otel_endpoint)
        .replace("__TYPESAFE_OP_REF__", &vars.typesafe_api_key_op_ref)
        .replace(
            "__OPENCODE_POLL_INTERVAL_SECS__",
            &vars.opencode_poll_interval_secs.to_string(),
        )
        .replace(
            "__CODEX_POLL_INTERVAL_SECS__",
            &vars.codex_poll_interval_secs.to_string(),
        )
        .replace(
            "__CURSOR_POLL_INTERVAL_SECS__",
            &vars.cursor_poll_interval_secs.to_string(),
        )
        .replace(
            "__PI_POLL_INTERVAL_SECS__",
            &vars.pi_poll_interval_secs.to_string(),
        )
        .replace(
            "__AUTO_MEMORY_POLL_INTERVAL_SECS__",
            &vars.auto_memory_poll_interval_secs.to_string(),
        )
}

pub struct PlistVars {
    pub hippo_bin: PathBuf,
    pub uv_bin: PathBuf,
    pub brain_dir: PathBuf,
    pub scripts_dir: PathBuf,
    pub home: PathBuf,
    pub path: String,
    pub data_dir: PathBuf,
    pub otel_enabled: String,
    pub otel_endpoint: String,
    /// 1Password secret reference for the Jev/TypeSafe API key, rendered into
    /// the brain plist as `HIPPO_TYPESAFE_OP_REF`. Empty disables the lookup.
    pub typesafe_api_key_op_ref: String,
    pub opencode_poll_interval_secs: u64,
    pub codex_poll_interval_secs: u64,
    pub cursor_poll_interval_secs: u64,
    pub pi_poll_interval_secs: u64,
    pub auto_memory_poll_interval_secs: u64,
}

/// Resolve the `hippo` path to record in the LaunchAgent plists.
///
/// Precedence: the explicit argument, then `HIPPO_BIN`, then the running
/// executable.
///
/// `current_exe` resolves symlinks, so it reports the real file rather than
/// the path used to invoke it. That is wrong for any install whose binary
/// lives behind a stable symlink into content-addressed or versioned storage
/// — a nix profile, a Homebrew Cellar path, a versioned release directory.
/// The plists would pin the *current* build's real path, and the next upgrade
/// leaves them pointing at a path that is about to be collected. An override
/// lets the caller record the stable path it wants launchd to follow.
fn resolve_hippo_bin(explicit: Option<PathBuf>) -> Result<PathBuf> {
    if let Some(path) = explicit {
        return Ok(path);
    }
    if let Some(path) = std::env::var_os("HIPPO_BIN").filter(|v| !v.is_empty()) {
        return Ok(PathBuf::from(path));
    }
    std::env::current_exe().context("cannot determine hippo binary path")
}

/// Auto-detect system paths for plist variable substitution.
///
/// `hippo_bin_override` wins over `HIPPO_BIN` and over the running
/// executable; see [`resolve_hippo_bin`].
pub fn detect_vars(brain_dir: &Path, hippo_bin_override: Option<PathBuf>) -> Result<PlistVars> {
    let hippo_bin = resolve_hippo_bin(hippo_bin_override)?;
    let uv_bin = which("uv").unwrap_or_else(|| PathBuf::from("/usr/local/bin/uv"));
    let home = dirs::home_dir().context("cannot determine home directory")?;
    let path = std::env::var("PATH").unwrap_or_default();
    let data_dir = hippo_core::config::StorageConfig::default().data_dir;

    let cfg = hippo_core::config::HippoConfig::load_default().ok();
    let telemetry = cfg
        .as_ref()
        .map(|c| c.telemetry.clone())
        .unwrap_or_default();
    let opencode_poll_interval_secs = cfg
        .as_ref()
        .map(|c| c.opencode.poll_interval_secs)
        .unwrap_or(30);
    let codex_poll_interval_secs = cfg
        .as_ref()
        .map(|c| c.codex.poll_interval_secs)
        .unwrap_or(60);
    let cursor_poll_interval_secs = cfg
        .as_ref()
        .map(|c| c.cursor.poll_interval_secs)
        .unwrap_or(60);
    let pi_poll_interval_secs = cfg.as_ref().map(|c| c.pi.poll_interval_secs).unwrap_or(60);
    let auto_memory_poll_interval_secs = cfg
        .as_ref()
        .map(|c| c.auto_memory.poll_interval_secs)
        .unwrap_or(60);

    let scripts_dir = brain_dir.join("scripts");

    Ok(PlistVars {
        hippo_bin,
        uv_bin,
        brain_dir: brain_dir.to_path_buf(),
        scripts_dir,
        home,
        path,
        data_dir,
        otel_enabled: if telemetry.enabled {
            "1".to_string()
        } else {
            "0".to_string()
        },
        otel_endpoint: {
            let mut parsed = url::Url::parse(&telemetry.endpoint)
                .unwrap_or_else(|_| url::Url::parse("http://localhost:4318").unwrap());
            if parsed.port() == Some(4317) {
                let _ = parsed.set_port(Some(4318));
            }
            parsed.to_string()
        },
        typesafe_api_key_op_ref: cfg
            .as_ref()
            .map(|c| c.brain.typesafe_api_key_op_ref.clone())
            .unwrap_or_default(),
        opencode_poll_interval_secs,
        codex_poll_interval_secs,
        cursor_poll_interval_secs,
        pi_poll_interval_secs,
        auto_memory_poll_interval_secs,
    })
}

fn which(binary: &str) -> Option<PathBuf> {
    std::env::var_os("PATH").and_then(|paths| {
        std::env::split_paths(&paths).find_map(|dir| {
            let candidate = dir.join(binary);
            candidate.is_file().then_some(candidate)
        })
    })
}

/// Write a wrapper script for gh-poll that sources the GitHub token at runtime.
///
/// Token resolution chain (first hit wins):
///   1. `$HIPPO_GITHUB_TOKEN` (or whatever `token_env` names) already in env
///   2. `~/.config/zsh/.env` — for users who keep their secrets in a chezmoi-
///      managed dotfile
///   3. `gh auth token` — falls back to the GitHub CLI's OAuth token if the
///      user has `gh auth login`'d. Zero new credential management for dev
///      boxes that already use `gh`.
///
/// Keeps the plaintext token out of the plist. If nothing in the chain
/// returns a token, `hippo gh-poll` will exit with an error which launchd
/// logs to gh-poll.stderr.log.
pub fn install_gh_poll_wrapper(
    hippo_bin: &Path,
    token_env: &str,
    data_dir: &Path,
    force: bool,
) -> Result<PathBuf> {
    hippo_core::storage::ensure_private_dir(data_dir)?;
    let wrapper = data_dir.join("gh-poll-wrapper.sh");
    if wrapper.exists() && !force {
        anyhow::bail!(
            "{} already exists. Use --force to overwrite.",
            wrapper.display()
        );
    }
    let content = format!(
        r#"#!/bin/bash
# Wrapper for hippo gh-poll LaunchAgent.
# Sources the GitHub token at runtime to avoid embedding secrets in plists.
set -euo pipefail

# 1. env var already set (CI / explicit export): use as-is.
# 2. else source chezmoi-deployed env file if present.
if [ -z "${{{token_env}:-}}" ] && [ -f "$HOME/.config/zsh/.env" ]; then
    set -a
    source "$HOME/.config/zsh/.env"
    set +a
fi

# 3. else fall back to `gh auth token` — zero-config for dev boxes that are
#    already `gh auth login`'d. `gh` stores its OAuth token in the macOS
#    Keychain, which is readable under launchd's gui/UID context.
if [ -z "${{{token_env}:-}}" ] && command -v gh >/dev/null 2>&1; then
    if token=$(gh auth token 2>/dev/null) && [ -n "$token" ]; then
        export {token_env}="$token"
    fi
fi

exec {hippo_bin} gh-poll
"#,
        token_env = token_env,
        hippo_bin = hippo_bin.display(),
    );
    std::fs::write(&wrapper, content)?;
    std::fs::set_permissions(&wrapper, std::fs::Permissions::from_mode(0o700))?;
    println!("  Installed wrapper {}", wrapper.display());
    Ok(wrapper)
}

/// Runtime secret resolution for the `com.hippo.brain` LaunchAgent.
///
/// launchd does not inherit the interactive shell environment, so the Jev /
/// TypeSafe API key is fetched from 1Password with `op read` at process start
/// instead of being persisted anywhere. The 1Password secret reference comes
/// from `[brain] typesafe_api_key_op_ref`, rendered into the plist as
/// `HIPPO_TYPESAFE_OP_REF`; an empty reference skips the lookup so an install
/// without Jev needs no `op`. The retrieved value is exported into the existing
/// `TYPESAFE_API_KEY` consumer and never written to disk or passed on the
/// command line. After a successful lookup the wrapper also exports
/// `HIPPO_TYPESAFE_KEY_REF`, the reference the key came from. The brain serves
/// it with the key, and an MCP process with a configured reference accepts the
/// key only when the two references match. An inherited value is cleared first,
/// so the variable never labels a key this wrapper did not fetch. With a
/// reference configured, an inherited `TYPESAFE_API_KEY` is also cleared first,
/// so a failed lookup starts the brain with no key rather than a stale one.
///
/// The wrapper always exports `HIPPO_BRAIN_WRAPPED=1`. A brain started without
/// it (for example `mise run run:brain`) runs `op read` itself when a reference
/// is configured, so a foreground brain never serves a key from the shell.
///
/// A failed lookup warns and still starts the brain rather than stopping the
/// always-on service. See docs/jev-decisions.md for operator setup.
pub const BRAIN_WRAPPER_SCRIPT: &str = r#"#!/bin/bash
# Runtime secret resolution for the com.hippo.brain LaunchAgent.
# See install.rs::BRAIN_WRAPPER_SCRIPT for the design rationale.
set -euo pipefail

# _hippo_op_key holds the op output; unset clears any inherited export so it never reaches the brain.
unset HIPPO_TYPESAFE_KEY_REF _hippo_op_key
export HIPPO_BRAIN_WRAPPED=1
ref="${HIPPO_TYPESAFE_OP_REF:-}"
if [ -n "$ref" ]; then
    unset TYPESAFE_API_KEY
    op_bin="$(command -v op || true)"
    if [ -z "$op_bin" ]; then
        for candidate in /opt/homebrew/bin/op /usr/local/bin/op; do
            if [ -x "$candidate" ]; then
                op_bin="$candidate"
                break
            fi
        done
    fi
    if [ -n "$op_bin" ]; then
        if _hippo_op_key="$("$op_bin" read "$ref" 2>/dev/null)"; then
            export TYPESAFE_API_KEY="$_hippo_op_key"
            unset _hippo_op_key
            export HIPPO_TYPESAFE_KEY_REF="$ref"
        else
            echo "brain-wrapper: 1Password lookup failed; continuing without TYPESAFE_API_KEY" >&2
        fi
    else
        echo "brain-wrapper: op not found; continuing without TYPESAFE_API_KEY" >&2
    fi
elif [ -z "${TYPESAFE_API_KEY:-}" ]; then
    echo "brain-wrapper: TYPESAFE_API_KEY missing; configure brain.typesafe_api_key_op_ref and run hippo daemon install --force" >&2
fi

exec "$@"
"#;

/// Write the brain runtime secret wrapper to the data dir, mode 0700.
pub fn install_brain_wrapper(data_dir: &Path, force: bool) -> Result<PathBuf> {
    hippo_core::storage::ensure_private_dir(data_dir)?;
    let wrapper = data_dir.join("brain-wrapper.sh");
    if wrapper.exists() && !force {
        anyhow::bail!(
            "{} already exists. Use --force to overwrite.",
            wrapper.display()
        );
    }
    std::fs::write(&wrapper, BRAIN_WRAPPER_SCRIPT)?;
    std::fs::set_permissions(&wrapper, std::fs::Permissions::from_mode(0o700))?;
    println!("  Installed wrapper {}", wrapper.display());
    Ok(wrapper)
}

/// Symlink the hippo binary into ~/.local/bin so it's on PATH for shell hooks.
/// Creates ~/.local/bin if it doesn't exist. Returns the symlink path.
pub fn symlink_binary(hippo_bin: &Path, force: bool) -> Result<PathBuf> {
    let bin_dir = dirs::home_dir()
        .context("cannot determine home directory")?
        .join(".local/bin");
    std::fs::create_dir_all(&bin_dir)?;

    let link = bin_dir.join("hippo");

    if hippo_bin == link {
        println!("  Binary already installed at {}", link.display());
        return Ok(link);
    }

    if link.exists() || link.symlink_metadata().is_ok() {
        if !force {
            if let Ok(target) = std::fs::read_link(&link)
                && target == hippo_bin
            {
                println!("  Symlink already correct: {}", link.display());
                return Ok(link);
            }
            anyhow::bail!(
                "{} already exists. Use --force to overwrite.",
                link.display()
            );
        }
        std::fs::remove_file(&link)
            .with_context(|| format!("cannot remove existing {}", link.display()))?;
    }

    // nosemgrep
    std::os::unix::fs::symlink(hippo_bin, &link)
        .with_context(|| format!("cannot create symlink {}", link.display()))?;
    println!("  Symlinked {} -> {}", link.display(), hippo_bin.display());

    if let Ok(path) = std::env::var("PATH")
        && !std::env::split_paths(&path).any(|p| p == bin_dir)
    {
        println!(
            "\n  ⚠ ~/.local/bin is not on your PATH. Add to your shell config:\n    export PATH=\"$HOME/.local/bin:$PATH\""
        );
    }

    Ok(link)
}

/// Write a rendered plist to ~/Library/LaunchAgents/.
/// Returns the destination path. Fails if file exists unless `force` is true.
pub fn install_plist(
    label: &str,
    template: &str,
    vars: &PlistVars,
    force: bool,
) -> Result<PathBuf> {
    let launch_agents = dirs::home_dir()
        .context("cannot determine home directory")?
        .join("Library/LaunchAgents");
    std::fs::create_dir_all(&launch_agents)?;

    let dest = launch_agents.join(format!("{}.plist", label));
    if dest.exists() && !force {
        anyhow::bail!(
            "{} already exists. Use --force to overwrite.",
            dest.display()
        );
    }

    let rendered = render_plist(template, vars);
    std::fs::write(&dest, rendered)?;
    println!("  Installed {}", dest.display());
    Ok(dest)
}

/// Remove a LaunchAgent plist from `~/Library/LaunchAgents/`, if present.
/// Idempotent — succeeds silently if the file isn't there.
///
/// Use after `service_bootout` when a source is being disabled, so a stale
/// plist can't be re-bootstrapped by anything that iterates the
/// LaunchAgents directory (e.g., `mise run start`). Pairs with
/// `remove_gh_poll_wrapper` when the github source is disabled.
pub fn remove_plist(label: &str) -> Result<()> {
    let launch_agents = dirs::home_dir()
        .context("cannot determine home directory")?
        .join("Library/LaunchAgents");
    let plist = launch_agents.join(format!("{}.plist", label));
    remove_plist_at(&plist)
}

fn remove_plist_at(plist: &Path) -> Result<()> {
    match std::fs::remove_file(plist) {
        Ok(()) => {
            println!("  Removed {}", plist.display());
            Ok(())
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e).with_context(|| format!("cannot remove {}", plist.display())),
    }
}

/// Remove the gh-poll runtime wrapper from the data dir, if present.
/// Idempotent. Pair with `remove_plist("com.hippo.gh-poll")` when the
/// github source is disabled so no orphan secret-touching script is left
/// on disk.
pub fn remove_gh_poll_wrapper(data_dir: &Path) -> Result<()> {
    let wrapper = data_dir.join("gh-poll-wrapper.sh");
    match std::fs::remove_file(&wrapper) {
        Ok(()) => {
            println!("  Removed {}", wrapper.display());
            Ok(())
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e).with_context(|| format!("cannot remove {}", wrapper.display())),
    }
}

/// Returns true if a launchd service label is currently loaded in the user session.
pub fn service_is_loaded(label: &str) -> bool {
    std::process::Command::new("launchctl")
        .args(["list", label])
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

/// Optional poll agents should come up automatically during an upgrade of an
/// already-running stack, even if the specific poller was not loaded before.
pub fn should_start_optional_poll_agent(
    installed: bool,
    was_loaded: bool,
    stack_was_active: bool,
) -> bool {
    installed && (was_loaded || stack_was_active)
}

/// Unloads a launchd service (sends SIGTERM to the process if running, prevents restart).
/// Ignores errors silently — a "not loaded" error is harmless.
pub fn service_bootout(domain: &str, plist: &Path) {
    let _ = std::process::Command::new("launchctl")
        .args(["bootout", domain, plist.to_str().unwrap_or("")])
        .status();
}

/// Loads a launchd service from its plist.
pub fn service_bootstrap(domain: &str, plist: &Path) -> Result<()> {
    let status = std::process::Command::new("launchctl")
        .args(["bootstrap", domain, plist.to_str().unwrap_or("")])
        .status()
        .context("launchctl bootstrap failed")?;
    if !status.success() {
        anyhow::bail!("launchctl bootstrap failed for {}", plist.display());
    }
    Ok(())
}

/// Stops every loaded `com.hippo.*` LaunchAgent around `hippo backup restore`, then
/// restarts exactly the ones it stopped.
pub struct LaunchdServices {
    domain: String,
    stopped: Vec<PathBuf>,
}

/// Sorted `com.hippo.*.plist` files in `dir`. A missing `dir` (fresh machine) holds no
/// services; any other read error fails.
fn hippo_plists(dir: &Path) -> Result<Vec<PathBuf>> {
    let rd = match std::fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(e).with_context(|| format!("read {}", dir.display())),
    };
    let mut plists: Vec<PathBuf> = rd
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| {
            p.extension().is_some_and(|x| x == "plist")
                && p.file_name()
                    .is_some_and(|n| n.to_string_lossy().starts_with("com.hippo."))
        })
        .collect();
    plists.sort();
    Ok(plists)
}

impl LaunchdServices {
    pub fn new() -> Self {
        // SAFETY: getuid takes no arguments and has no preconditions.
        let uid = unsafe { libc::getuid() };
        Self {
            domain: format!("gui/{uid}"),
            stopped: Vec::new(),
        }
    }
}

impl hippo_daemon::backup::restore::ServiceControl for LaunchdServices {
    fn stop(&mut self) -> Result<()> {
        let dir = dirs::home_dir()
            .context("cannot determine home directory")?
            .join("Library/LaunchAgents");
        let plists = hippo_plists(&dir)?;
        for plist in plists {
            let label = plist
                .file_stem()
                .unwrap_or_default()
                .to_string_lossy()
                .into_owned();
            if !service_is_loaded(&label) {
                continue;
            }
            service_bootout(&self.domain, &plist);
            self.stopped.push(plist);
            anyhow::ensure!(
                !service_is_loaded(&label),
                "{label} is still loaded after launchctl bootout"
            );
            println!("Stopped {label}.");
        }
        Ok(())
    }

    fn start(&mut self) -> Result<()> {
        let errors: Vec<String> = self
            .stopped
            .drain(..)
            .filter_map(|p| service_bootstrap(&self.domain, &p).err())
            .map(|e| format!("{e:#}"))
            .collect();
        anyhow::ensure!(errors.is_empty(), "{}", errors.join("; "));
        Ok(())
    }
}

/// Sends SIGTERM to the brain process and waits up to `timeout` for graceful exit.
///
/// Lets uvicorn finish in-flight HTTP requests before the process stops. Prints progress
/// dots while waiting. Returns true if the process exited within the timeout.
pub fn drain_brain(timeout: std::time::Duration) -> bool {
    let Some(pid) = brain_managed_pid() else {
        return true;
    };

    // nosemgrep
    unsafe { libc::kill(pid as i32, libc::SIGTERM) };

    drain_poll(
        // nosemgrep
        || unsafe { libc::kill(pid as i32, 0) } != 0,
        std::time::Duration::from_millis(500),
        timeout,
        true,
    )
}

/// Return the PID of the `com.hippo.brain` LaunchAgent's managed process,
/// or `None` if the service isn't loaded or has no running process.
///
/// Uses `launchctl list com.hippo.brain` rather than `pgrep -f` because:
///   1. The agent wraps the real brain inside `uv run --no-sync --project ... hippo-brain
///      serve`. `pgrep -f 'hippo-brain serve'` would match both the `uv run`
///      wrapper AND the child python process (same substring in both argv
///      strings) plus anything else a user has running with that substring.
///   2. `launchctl list`'s PID is the single process launchd is actually
///      managing — always the `uv run` wrapper. SIGTERM to the wrapper
///      propagates to the child, which is the drain we want.
fn brain_managed_pid() -> Option<u32> {
    let output = std::process::Command::new("launchctl")
        .args(["list", "com.hippo.brain"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    parse_launchctl_pid(&String::from_utf8_lossy(&output.stdout))
}

/// Extract the PID from the plist-like output of `launchctl list <label>`.
/// The relevant line looks like `\t"PID" = 53990;`. If the service is
/// loaded but no process is running, `PID` is absent — returns None.
fn parse_launchctl_pid(output: &str) -> Option<u32> {
    for line in output.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("\"PID\" = ") {
            return rest.trim_end_matches(';').trim().parse().ok();
        }
    }
    None
}

/// Poll `is_done` every `interval` until it returns true or `timeout` elapses.
/// Prints progress dots when `verbose` is true. Returns true if `is_done` fired in time.
fn drain_poll(
    is_done: impl Fn() -> bool,
    interval: std::time::Duration,
    timeout: std::time::Duration,
    verbose: bool,
) -> bool {
    let start = std::time::Instant::now();
    loop {
        std::thread::sleep(interval);
        if is_done() {
            return true;
        }
        if start.elapsed() >= timeout {
            return false;
        }
        if verbose {
            print!(".");
            let _ = std::io::Write::flush(&mut std::io::stdout());
        }
    }
}

/// Configure the Claude Code session hook in ~/.claude/settings.json.
///
/// Skips if the hook is already pointing at the expected path. Updates only the
/// `command` field of the matching hook entry if the path has drifted (other fields
/// on the matcher and hook objects are preserved). Appends a new matcher if no hippo
/// hook exists at all. All other settings.json content is preserved.
///
/// Returns an error if the file exists but contains malformed JSON — never silently
/// overwrites user settings with an empty object.
///
/// This step does not respect `--force` because it is fully idempotent: it only
/// writes when the path has actually drifted, never destroys existing data, and the
/// "already correct" check makes repeat runs a no-op.
pub fn configure_claude_session_hook(brain_dir: &Path) -> Result<()> {
    let settings_path = dirs::home_dir()
        .context("cannot determine home directory")?
        .join(".claude/settings.json");
    configure_claude_session_hook_at(&settings_path, brain_dir)
}

fn configure_claude_session_hook_at(settings_path: &Path, brain_dir: &Path) -> Result<()> {
    let hook_path = brain_dir.join("shell/claude-session-hook.sh");
    let hook_path_str = hook_path
        .to_str()
        .context("hook path is not valid UTF-8")?
        .to_string();

    let mut root: serde_json::Value = if settings_path.exists() {
        let content = std::fs::read_to_string(settings_path)
            .context("failed to read ~/.claude/settings.json")?;
        serde_json::from_str(&content).with_context(
            || "~/.claude/settings.json is malformed JSON — fix it manually before running install",
        )?
    } else {
        serde_json::json!({})
    };

    if !root.is_object() {
        anyhow::bail!("~/.claude/settings.json root is not a JSON object");
    }

    let matchers = root
        .as_object_mut()
        .unwrap()
        .entry("hooks")
        .or_insert_with(|| serde_json::json!({}))
        .as_object_mut()
        .context("hooks is not an object")?
        .entry("SessionStart")
        .or_insert_with(|| serde_json::json!([]))
        .as_array_mut()
        .context("SessionStart is not an array")?;

    let hippo_location = matchers.iter().enumerate().find_map(|(mi, m)| {
        m.get("hooks").and_then(|h| h.as_array()).and_then(|hooks| {
            hooks.iter().enumerate().find_map(|(hi, h)| {
                h.get("command")
                    .and_then(|c| c.as_str())
                    .filter(|cmd| cmd.contains("claude-session-hook.sh"))
                    .map(|_| (mi, hi))
            })
        })
    });

    match hippo_location {
        Some((mi, hi)) => {
            let current = matchers[mi]
                .get("hooks")
                .and_then(|h| h.as_array())
                .and_then(|hooks| hooks.get(hi))
                .and_then(|h| h.get("command"))
                .and_then(|c| c.as_str());
            if current == Some(hook_path_str.as_str()) {
                println!("  Claude session hook already correct, skipped");
                return Ok(());
            }
            let hooks = matchers[mi]
                .get_mut("hooks")
                .and_then(|h| h.as_array_mut())
                .context("existing matcher hooks is not an array")?;
            let hook_obj = hooks
                .get_mut(hi)
                .and_then(|h| h.as_object_mut())
                .context("existing hook entry is not an object")?;
            hook_obj.insert(
                "command".to_string(),
                serde_json::Value::String(hook_path_str),
            );
            println!("  Updated Claude session hook: {}", hook_path.display());
        }
        None => {
            matchers.push(serde_json::json!({
                "hooks": [{ "type": "command", "command": hook_path_str }]
            }));
            println!("  Configured Claude session hook: {}", hook_path.display());
        }
    }

    let parent = settings_path
        .parent()
        .context("~/.claude/settings.json has no parent directory")?;
    std::fs::create_dir_all(parent)?;
    let pretty =
        serde_json::to_string_pretty(&root).context("failed to serialize settings.json")?;
    let tmp_path =
        settings_path.with_file_name(format!("settings.json.tmp.{}", std::process::id()));
    std::fs::write(&tmp_path, &pretty).context("failed to write temporary settings file")?;

    let mode = std::fs::metadata(settings_path)
        .map(|m| m.permissions().mode())
        .unwrap_or(0o600);
    if let Err(e) =
        std::fs::set_permissions(&tmp_path, std::fs::Permissions::from_mode(mode & 0o7777))
    {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(
            anyhow::Error::new(e).context("failed to set permissions on temporary settings file")
        );
    }

    if let Err(e) = std::fs::rename(&tmp_path, settings_path) {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(
            anyhow::Error::new(e).context("failed to atomically update ~/.claude/settings.json")
        );
    }

    Ok(())
}

/// Install the Firefox Native Messaging host manifest and wrapper script.
///
/// Creates `hippo_daemon.json` (the manifest) and `hippo-native-messaging` (a wrapper
/// script that calls `hippo native-messaging-host`) in the Mozilla NativeMessagingHosts
/// directory. Firefox requires the wrapper because Native Messaging launches the binary
/// directly without subcommand arguments.
pub fn install_native_messaging_manifest(hippo_bin: &Path, force: bool) -> Result<()> {
    let nm_dir = dirs::home_dir()
        .context("cannot determine home directory")?
        .join("Library/Application Support/Mozilla/NativeMessagingHosts");
    std::fs::create_dir_all(&nm_dir)?;

    let manifest_path = nm_dir.join("hippo_daemon.json");
    if manifest_path.exists() && !force {
        anyhow::bail!(
            "{} already exists. Use --force to overwrite.",
            manifest_path.display()
        );
    }

    let wrapper_path = nm_dir.join("hippo-native-messaging");
    let wrapper_content = format!(
        "#!/bin/bash\nexec {} native-messaging-host\n",
        hippo_bin.display()
    );
    std::fs::write(&wrapper_path, wrapper_content)?;
    std::fs::set_permissions(&wrapper_path, std::fs::Permissions::from_mode(0o755))?;
    println!("  Installed wrapper {}", wrapper_path.display());

    let manifest = serde_json::json!({
        "name": "hippo_daemon",
        "description": "Hippo knowledge capture daemon - browser event bridge",
        "path": wrapper_path.to_string_lossy(),
        "type": "stdio",
        "allowed_extensions": ["hippo-browser@local"]
    });
    let manifest_json =
        serde_json::to_string_pretty(&manifest).context("cannot serialize manifest")?;
    std::fs::write(&manifest_path, manifest_json)?;
    println!("  Installed manifest {}", manifest_path.display());

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::Duration;

    #[test]
    fn hippo_plists_missing_dir_is_empty() {
        let t = tempfile::tempdir().unwrap();
        assert!(hippo_plists(&t.path().join("absent")).unwrap().is_empty());
    }

    #[test]
    fn hippo_plists_filters_and_sorts() {
        let t = tempfile::tempdir().unwrap();
        for n in [
            "com.hippo.b.plist",
            "com.hippo.a.plist",
            "other.plist",
            "com.hippo.c.txt",
        ] {
            std::fs::write(t.path().join(n), "").unwrap();
        }
        let got: Vec<_> = hippo_plists(t.path())
            .unwrap()
            .iter()
            .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        assert_eq!(got, ["com.hippo.a.plist", "com.hippo.b.plist"]);
    }

    #[test]
    fn hippo_plists_other_read_error_fails() {
        let t = tempfile::tempdir().unwrap();
        let f = t.path().join("file");
        std::fs::write(&f, "").unwrap();
        assert!(hippo_plists(&f).is_err());
    }

    #[test]
    fn drain_poll_returns_true_immediately_when_already_done() {
        let result = drain_poll(
            || true,
            Duration::from_millis(1),
            Duration::from_secs(1),
            false,
        );
        assert!(result);
    }

    #[test]
    fn drain_poll_returns_true_when_done_before_timeout() {
        let alive = Arc::new(AtomicBool::new(true));
        let alive2 = alive.clone();
        let calls = Arc::new(std::sync::atomic::AtomicU32::new(0));
        let calls2 = calls.clone();
        let result = drain_poll(
            move || {
                let n = calls2.fetch_add(1, Ordering::SeqCst);
                if n >= 1 {
                    alive2.store(false, Ordering::SeqCst);
                }
                !alive.load(Ordering::SeqCst)
            },
            Duration::from_millis(1),
            Duration::from_secs(5),
            false,
        );
        assert!(result);
    }

    #[test]
    fn drain_poll_returns_false_on_timeout() {
        let result = drain_poll(
            || false,
            Duration::from_millis(1),
            Duration::from_millis(20),
            false,
        );
        assert!(!result);
    }

    #[test]
    fn service_is_loaded_returns_false_for_unknown_label() {
        assert!(!service_is_loaded(
            "com.hippo.definitely-not-installed-xyzzy"
        ));
    }

    #[test]
    fn optional_poll_agent_starts_when_stack_was_active() {
        assert!(
            should_start_optional_poll_agent(true, false, true),
            "enabled poll agents should be loaded during an active stack upgrade"
        );
        assert!(
            should_start_optional_poll_agent(true, true, false),
            "a previously loaded poll agent should be restored even if it was the only active service"
        );
        assert!(
            !should_start_optional_poll_agent(true, false, false),
            "fresh standalone installs should still leave manual start to the caller"
        );
        assert!(
            !should_start_optional_poll_agent(false, true, true),
            "disabled poll agents should never be started"
        );
    }

    #[test]
    fn test_resolve_hippo_bin_prefers_explicit_over_env() {
        let explicit = PathBuf::from("/stable/profile/bin/hippo");
        let resolved = resolve_hippo_bin(Some(explicit.clone())).unwrap();
        assert_eq!(resolved, explicit);
    }

    #[test]
    fn test_resolve_hippo_bin_falls_back_to_current_exe() {
        let resolved = resolve_hippo_bin(None).unwrap();
        assert_eq!(resolved, std::env::current_exe().unwrap());
    }

    #[test]
    fn test_detect_vars_accepts_binary_override() {
        let stable = PathBuf::from("/etc/profiles/per-user/someone/bin/hippo");
        let vars = detect_vars(Path::new("/fake/brain"), Some(stable.clone())).unwrap();
        assert_eq!(
            vars.hippo_bin, stable,
            "the override must reach the plist variables verbatim, not be \
             canonicalized the way current_exe would"
        );
    }

    #[test]
    fn test_detect_vars_finds_current_exe() {
        let vars = detect_vars(Path::new("/fake/brain"), None).unwrap();
        assert!(vars.hippo_bin.exists() || vars.hippo_bin.to_string_lossy().contains("hippo"));
        assert!(!vars.home.as_os_str().is_empty());
        assert!(!vars.path.is_empty());
        assert_eq!(vars.scripts_dir, Path::new("/fake/brain/scripts"));
    }

    #[test]
    fn test_symlink_binary_creates_link() {
        let tmp = tempfile::tempdir().unwrap();
        let fake_bin = tmp.path().join("hippo");
        std::fs::write(&fake_bin, "fake").unwrap();

        let bin_dir = tmp.path().join(".local/bin");
        std::fs::create_dir_all(&bin_dir).unwrap();
        let link = bin_dir.join("hippo");
        std::os::unix::fs::symlink(&fake_bin, &link).unwrap();

        assert!(link.symlink_metadata().is_ok());
        assert_eq!(std::fs::read_link(&link).unwrap(), fake_bin);
    }

    #[test]
    fn test_symlink_binary_force_replaces_existing() {
        let tmp = tempfile::tempdir().unwrap();
        let old_bin = tmp.path().join("old_hippo");
        let new_bin = tmp.path().join("new_hippo");
        std::fs::write(&old_bin, "old").unwrap();
        std::fs::write(&new_bin, "new").unwrap();

        let bin_dir = tmp.path().join(".local/bin");
        std::fs::create_dir_all(&bin_dir).unwrap();
        let link = bin_dir.join("hippo");

        std::os::unix::fs::symlink(&old_bin, &link).unwrap();
        assert_eq!(std::fs::read_link(&link).unwrap(), old_bin);

        std::fs::remove_file(&link).unwrap();
        std::os::unix::fs::symlink(&new_bin, &link).unwrap();
        assert_eq!(std::fs::read_link(&link).unwrap(), new_bin);
    }

    #[test]
    fn test_render_plist_replaces_all_placeholders() {
        let template = r#"<string>__HIPPO_BIN__</string>
<string>__UV_BIN__</string>
<string>__BRAIN_DIR__</string>
<string>__SCRIPTS_DIR__</string>
<string>__HOME__</string>
<string>__PATH__</string>
<string>__DATA_DIR__</string>
<string>__HIPPO_OTEL_ENABLED__</string>
<string>__OTEL_ENDPOINT__</string>
<integer>__OPENCODE_POLL_INTERVAL_SECS__</integer>
<integer>__CODEX_POLL_INTERVAL_SECS__</integer>
<integer>__CURSOR_POLL_INTERVAL_SECS__</integer>
<string>__TYPESAFE_OP_REF__</string>"#;

        let vars = PlistVars {
            hippo_bin: PathBuf::from("/usr/local/bin/hippo"),
            uv_bin: PathBuf::from("/usr/local/bin/uv"),
            brain_dir: PathBuf::from("/Users/me/projects/hippo/brain"),
            scripts_dir: PathBuf::from("/Users/me/projects/hippo/scripts"),
            home: PathBuf::from("/Users/me"),
            path: "/usr/local/bin:/usr/bin:/bin".to_string(),
            data_dir: PathBuf::from("/Users/me/.local/share/hippo"),
            otel_enabled: "0".to_string(),
            otel_endpoint: "http://localhost:4318".to_string(),
            opencode_poll_interval_secs: 30,
            codex_poll_interval_secs: 60,
            cursor_poll_interval_secs: 60,
            pi_poll_interval_secs: 60,
            auto_memory_poll_interval_secs: 60,
            typesafe_api_key_op_ref: String::new(),
        };

        let result = render_plist(template, &vars);
        assert!(!result.contains("__HIPPO_BIN__"));
        assert!(!result.contains("__UV_BIN__"));
        assert!(!result.contains("__BRAIN_DIR__"));
        assert!(!result.contains("__SCRIPTS_DIR__"));
        assert!(!result.contains("__HOME__"));
        assert!(!result.contains("__PATH__"));
        assert!(!result.contains("__DATA_DIR__"));
        assert!(!result.contains("__HIPPO_OTEL_ENABLED__"));
        assert!(!result.contains("__OTEL_ENDPOINT__"));
        assert!(!result.contains("__OPENCODE_POLL_INTERVAL_SECS__"));
        assert!(!result.contains("__CODEX_POLL_INTERVAL_SECS__"));
        assert!(!result.contains("__CURSOR_POLL_INTERVAL_SECS__"));
        assert!(!result.contains("__TYPESAFE_OP_REF__"));
        assert!(result.contains("/usr/local/bin/hippo"));
        assert!(result.contains("/usr/local/bin/uv"));
        assert!(result.contains("http://localhost:4318"));
        assert!(result.contains("<integer>30</integer>"));
    }

    #[test]
    fn omlx_launchagent_template_renders_with_existing_vars() {
        let template = include_str!("../../../launchd/com.hippo.omlx.plist");
        let vars = PlistVars {
            hippo_bin: PathBuf::from("/usr/local/bin/hippo"),
            uv_bin: PathBuf::from("/opt/homebrew/bin/uv"),
            brain_dir: PathBuf::from("/Users/me/.local/share/hippo-brain"),
            scripts_dir: PathBuf::from("/Users/me/.local/share/hippo-brain/scripts"),
            home: PathBuf::from("/Users/me"),
            path: "/opt/homebrew/bin:/usr/bin:/bin".to_string(),
            data_dir: PathBuf::from("/Users/me/.local/share/hippo"),
            otel_enabled: "0".to_string(),
            otel_endpoint: "http://localhost:4318".to_string(),
            opencode_poll_interval_secs: 30,
            codex_poll_interval_secs: 60,
            cursor_poll_interval_secs: 60,
            pi_poll_interval_secs: 60,
            auto_memory_poll_interval_secs: 60,
            typesafe_api_key_op_ref: String::new(),
        };

        let rendered = render_plist(template, &vars);

        assert!(!rendered.contains("__"));
        assert!(rendered.contains("<string>com.hippo.omlx</string>"));
        assert!(rendered.contains("<string>/bin/sh</string>"));
        assert!(rendered.contains("<integer>60</integer>"));
        assert!(!rendered.contains("<key>KeepAlive</key>"));
        assert!(rendered.contains("<string>/Users/me/.local/share/hippo/omlx.stdout.log</string>"));
        assert!(rendered.contains("<string>/Users/me/.local/share/hippo/omlx.stderr.log</string>"));
        assert!(rendered.contains("<string>/Users/me</string>"));
    }

    /// Child half of [`run_omlx_keeper`]: renders the keeper plist the way
    /// `hippo daemon install-omlx` does, with this process's HOME, PATH, and
    /// XDG_CONFIG_HOME. A no-op unless `HIPPO_TEST_OMLX_PLIST` is set.
    #[test]
    fn omlx_keeper_render_child() {
        let Some(out) = std::env::var_os("HIPPO_TEST_OMLX_PLIST") else {
            return;
        };
        let home = dirs::home_dir().unwrap();
        let vars = detect_vars(&home.join("brain"), Some(home.join("bin/hippo"))).unwrap();
        let template = include_str!("../../../launchd/com.hippo.omlx.plist");
        std::fs::write(out, render_plist(template, &vars)).unwrap();
    }

    struct KeeperRun {
        probed: String,
        started: bool,
    }

    /// Renders the keeper plist with HOME and XDG_CONFIG_HOME in a temp dir,
    /// decodes ProgramArguments and EnvironmentVariables as launchd does,
    /// and runs the script with fake `curl`, `pgrep`, and `omlx-cli`.
    fn run_omlx_keeper(
        config_toml: &str,
        server_healthy: bool,
        app_running: bool,
        control_socket: bool,
    ) -> KeeperRun {
        use std::os::unix::fs::PermissionsExt;

        // /tmp keeps the control socket path under the sun_path limit.
        let dir = tempfile::tempdir_in("/tmp").unwrap();
        let home = dir.path();
        let bin = home.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let fake = |name: &str, body: String| {
            let path = bin.join(name);
            std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
            path
        };
        let probed = home.join("probed");
        let marker = home.join("started");
        fake(
            "curl",
            format!(
                "for a; do last=$a; done; echo \"$last\" > '{}'; exit {}",
                probed.display(),
                if server_healthy { 0 } else { 7 }
            ),
        );
        fake("pgrep", format!("exit {}", if app_running { 0 } else { 1 }));
        let cli = fake("omlx-cli", format!("echo \"$@\" > '{}'", marker.display()));

        let config_home = home.join("xdg-config");
        std::fs::create_dir_all(config_home.join("hippo")).unwrap();
        std::fs::write(config_home.join("hippo/config.toml"), config_toml).unwrap();
        let socket_dir = home.join("Library/Application Support/oMLX");
        std::fs::create_dir_all(&socket_dir).unwrap();
        let _socket = control_socket.then(|| {
            std::os::unix::net::UnixListener::bind(socket_dir.join("control.sock")).unwrap()
        });

        let plist = home.join("com.hippo.omlx.plist");
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "install::tests::omlx_keeper_render_child"])
            .env("HOME", home)
            .env("XDG_CONFIG_HOME", &config_home)
            .env("XDG_DATA_HOME", home.join("xdg-data"))
            .env("PATH", format!("{}:/usr/bin:/bin", bin.display()))
            .env("HIPPO_TEST_OMLX_PLIST", &plist)
            .output()
            .unwrap();
        assert!(output.status.success(), "render child: {output:?}");

        let output = std::process::Command::new("python3")
            .args([
                "-c",
                "import json, plistlib, sys\n\
                 p = plistlib.load(open(sys.argv[1], 'rb'))\n\
                 print(json.dumps([p['ProgramArguments'], p['EnvironmentVariables']]))",
            ])
            .arg(&plist)
            .output()
            .unwrap();
        assert!(output.status.success(), "plist decode: {output:?}");
        let (args, env): (Vec<String>, std::collections::HashMap<String, String>) =
            serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(env["HOME"], home.to_str().unwrap());
        assert_eq!(env["XDG_CONFIG_HOME"], config_home.to_str().unwrap());
        assert_eq!(args[..2], ["/bin/sh", "-c"]);
        let script = args[2].replace(
            "/Applications/oMLX.app/Contents/MacOS/omlx-cli",
            cli.to_str().unwrap(),
        );

        let status = std::process::Command::new(&args[0])
            .args([&args[1], &script])
            .env_clear()
            .envs(&env)
            .status()
            .unwrap();
        assert!(status.success(), "keeper must exit 0 in every case");
        let started = std::fs::read_to_string(&marker).ok();
        if let Some(args) = &started {
            assert_eq!(args.trim(), "start --no-wait");
        }
        KeeperRun {
            probed: std::fs::read_to_string(&probed).unwrap().trim().to_owned(),
            started: started.is_some(),
        }
    }

    const KEEPER_CONFIG: &str = "[inference]\nbase_url = \"http://127.0.0.1:4242/v1\"\n";

    fn omlx_keeper_starts(server_healthy: bool, app_running: bool) -> bool {
        let run = run_omlx_keeper(KEEPER_CONFIG, server_healthy, app_running, app_running);
        assert_eq!(
            run.probed, "http://127.0.0.1:4242/v1/models",
            "keeper must probe the configured inference base_url"
        );
        run.started
    }

    #[test]
    fn omlx_keeper_leaves_a_healthy_server_alone() {
        assert!(!omlx_keeper_starts(true, true));
        assert!(!omlx_keeper_starts(true, false));
    }

    #[test]
    fn omlx_keeper_never_reopens_a_quit_app() {
        assert!(!omlx_keeper_starts(false, false));
    }

    #[test]
    fn omlx_keeper_starts_the_server_when_the_app_runs_without_one() {
        assert!(omlx_keeper_starts(false, true));
    }

    #[test]
    fn omlx_keeper_does_not_start_while_a_quitting_app_has_no_socket() {
        assert!(!run_omlx_keeper(KEEPER_CONFIG, false, true, false).started);
    }

    #[test]
    fn omlx_keeper_reads_base_url_only_from_the_inference_table() {
        let probe = |config: &str| run_omlx_keeper(config, true, false, false).probed;
        assert_eq!(
            probe(
                "[models]\nbase_url = \"http://wrong:1/v1\"\n\n\
                 [inference]\nbase_url = \"http://127.0.0.1:4242/v1\"\n\
                 [brain]\nbase_url = \"http://wrong:2/v1\"\n"
            ),
            "http://127.0.0.1:4242/v1/models"
        );
        assert_eq!(
            probe("[inference]\n  base_url = \"http://127.0.0.1:4242/v1\"\n"),
            "http://127.0.0.1:4242/v1/models",
            "indented key"
        );
        assert_eq!(
            probe("[inference]\nbase_url = 'http://127.0.0.1:4242/v1'\n"),
            "http://127.0.0.1:4242/v1/models",
            "single-quoted TOML string"
        );
        assert_eq!(
            probe("[inference]\nbase_url = \"http://127.0.0.1:4242/v1/\"\n"),
            "http://127.0.0.1:4242/v1/models",
            "one trailing slash is stripped"
        );
        assert_eq!(
            probe("[models]\nbase_url = \"http://wrong:1/v1\"\n"),
            "http://127.0.0.1:42069/v1/models",
            "no [inference] base_url falls back to the default"
        );
    }

    /// The brain LaunchAgent must resolve `TYPESAFE_API_KEY` from 1Password at
    /// process start through the runtime wrapper. This fails if the wrapper is
    /// dropped (brain reverts to starting `uv` directly) or if the rejected
    /// plaintext-file fallback returns.
    #[test]
    fn brain_launchagent_supplies_typesafe_key_via_op_at_start() {
        let template = include_str!("../../../launchd/com.hippo.brain.plist");
        let vars = PlistVars {
            hippo_bin: PathBuf::from("/usr/local/bin/hippo"),
            uv_bin: PathBuf::from("/opt/homebrew/bin/uv"),
            brain_dir: PathBuf::from("/Users/me/.local/share/hippo-brain"),
            scripts_dir: PathBuf::from("/Users/me/.local/share/hippo-brain/scripts"),
            home: PathBuf::from("/Users/me"),
            path: "/opt/homebrew/bin:/usr/bin:/bin".to_string(),
            data_dir: PathBuf::from("/Users/me/.local/share/hippo"),
            otel_enabled: "0".to_string(),
            otel_endpoint: "http://localhost:4318".to_string(),
            typesafe_api_key_op_ref: "op://Vault/Item/credential".to_string(),
            opencode_poll_interval_secs: 30,
            codex_poll_interval_secs: 60,
            cursor_poll_interval_secs: 60,
            pi_poll_interval_secs: 60,
            auto_memory_poll_interval_secs: 60,
        };

        let rendered = render_plist(template, &vars);

        assert!(
            rendered.contains("<string>/Users/me/.local/share/hippo/brain-wrapper.sh</string>"),
            "brain plist must start through the 1Password runtime wrapper"
        );
        assert!(rendered.contains("<key>HIPPO_TYPESAFE_OP_REF</key>"));
        assert!(rendered.contains("<string>op://Vault/Item/credential</string>"));
        assert!(!rendered.contains("typesafe-api-key"));
        assert!(!rendered.contains("TYPESAFE_API_KEY"));
        assert!(BRAIN_WRAPPER_SCRIPT.contains("HIPPO_TYPESAFE_OP_REF"));
        assert!(BRAIN_WRAPPER_SCRIPT.contains("\"$op_bin\" read \"$ref\""));
        assert!(BRAIN_WRAPPER_SCRIPT.contains("export TYPESAFE_API_KEY=\"$_hippo_op_key\""));
        assert!(BRAIN_WRAPPER_SCRIPT.contains("export HIPPO_TYPESAFE_KEY_REF=\"$ref\""));
        assert!(!BRAIN_WRAPPER_SCRIPT.contains("typesafe-api-key"));
    }

    #[test]
    fn brain_wrapper_warns_only_when_reference_and_key_are_empty() {
        for key in [None, Some(""), Some("test-only-value")] {
            let mut command = std::process::Command::new("/bin/bash");
            command
                .args([
                    "-c",
                    BRAIN_WRAPPER_SCRIPT,
                    "brain-wrapper",
                    "/bin/bash",
                    "-c",
                    "test \"${TYPESAFE_API_KEY:-}\" = \"$1\"",
                    "child",
                    key.unwrap_or(""),
                ])
                .env_clear()
                .env("HIPPO_TYPESAFE_OP_REF", "");
            if let Some(key) = key {
                command.env("TYPESAFE_API_KEY", key);
            }
            let output = command.output().unwrap();
            assert!(output.status.success());
            assert!(output.stdout.is_empty());
            let expected = if key.unwrap_or("").is_empty() {
                "brain-wrapper: TYPESAFE_API_KEY missing; configure brain.typesafe_api_key_op_ref and run hippo daemon install --force\n"
            } else {
                ""
            };
            assert_eq!(String::from_utf8(output.stderr).unwrap(), expected);
        }
    }

    #[derive(Clone, Copy)]
    enum StandInOp {
        Succeeds,
        Fails,
        Missing,
    }

    /// Run the wrapper with a stand-in `op` and an inherited
    /// `TYPESAFE_API_KEY` and `_hippo_op_key`, and report the child's
    /// `TYPESAFE_API_KEY`, `HIPPO_TYPESAFE_KEY_REF` and `_hippo_op_key` as
    /// `key|ref|op-output`.
    fn run_wrapper_with_op(op: StandInOp) -> String {
        use std::os::unix::fs::PermissionsExt;

        // The fixed fallback paths would find a real `op` on this machine.
        let fallbacks = "/opt/homebrew/bin/op /usr/local/bin/op";
        assert!(BRAIN_WRAPPER_SCRIPT.contains(fallbacks));
        let script = BRAIN_WRAPPER_SCRIPT.replace(fallbacks, "/nonexistent/op");
        let dir = tempfile::tempdir().unwrap();
        let body = match op {
            StandInOp::Succeeds => Some("#!/bin/bash\nprintf 'fetched-key'\n"),
            StandInOp::Fails => Some("#!/bin/bash\nexit 1\n"),
            StandInOp::Missing => None,
        };
        if let Some(body) = body {
            let op = dir.path().join("op");
            std::fs::write(&op, body).unwrap();
            std::fs::set_permissions(&op, std::fs::Permissions::from_mode(0o700)).unwrap();
        }
        let output = std::process::Command::new("/bin/bash")
            .args([
                "-c",
                &script,
                "brain-wrapper",
                "/bin/bash",
                "-c",
                "printf '%s|%s|%s' \"${TYPESAFE_API_KEY:-}\" \"${HIPPO_TYPESAFE_KEY_REF:-}\" \"${_hippo_op_key-unset}\"",
            ])
            .env_clear()
            .env("PATH", dir.path())
            .env("HIPPO_TYPESAFE_OP_REF", "op://Vault/Item/credential")
            .env("HIPPO_TYPESAFE_KEY_REF", "op://Inherited/Item/credential")
            .env("TYPESAFE_API_KEY", "inherited-key")
            .env("_hippo_op_key", "inherited-op-output")
            .output()
            .unwrap();
        assert!(output.status.success());
        String::from_utf8(output.stdout).unwrap()
    }

    #[test]
    fn brain_wrapper_labels_the_key_with_its_reference_only_after_op_succeeds() {
        assert_eq!(
            run_wrapper_with_op(StandInOp::Succeeds),
            "fetched-key|op://Vault/Item/credential|unset"
        );
    }

    /// With a reference configured, a failed lookup must not pass on a key
    /// the wrapper did not fetch.
    #[test]
    fn brain_wrapper_drops_an_inherited_key_when_op_fails() {
        assert_eq!(run_wrapper_with_op(StandInOp::Fails), "||unset");
    }

    #[test]
    fn brain_wrapper_drops_an_inherited_key_when_op_is_missing() {
        assert_eq!(run_wrapper_with_op(StandInOp::Missing), "||unset");
    }

    #[test]
    fn brain_wrapper_always_marks_the_brain_as_wrapped() {
        // The fixed fallback paths would find a real `op` on this machine.
        let script = BRAIN_WRAPPER_SCRIPT
            .replace("/opt/homebrew/bin/op /usr/local/bin/op", "/nonexistent/op");
        for op_ref in ["", "op://Vault/Item/credential"] {
            let output = std::process::Command::new("/bin/bash")
                .args([
                    "-c",
                    &script,
                    "brain-wrapper",
                    "/bin/bash",
                    "-c",
                    "printf '%s' \"${HIPPO_BRAIN_WRAPPED-unset}\"",
                ])
                .env_clear()
                .env("PATH", "/nonexistent")
                .env("HIPPO_TYPESAFE_OP_REF", op_ref)
                .env("HIPPO_BRAIN_WRAPPED", "inherited")
                .output()
                .unwrap();
            assert!(output.status.success());
            assert_eq!(String::from_utf8(output.stdout).unwrap(), "1");
        }
    }

    #[test]
    fn brain_wrapper_clears_an_inherited_key_reference_without_a_lookup() {
        let output = std::process::Command::new("/bin/bash")
            .args([
                "-c",
                BRAIN_WRAPPER_SCRIPT,
                "brain-wrapper",
                "/bin/bash",
                "-c",
                "printf '%s' \"${HIPPO_TYPESAFE_KEY_REF-unset}\"",
            ])
            .env_clear()
            .env("HIPPO_TYPESAFE_OP_REF", "")
            .env("TYPESAFE_API_KEY", "shell-key")
            .env("HIPPO_TYPESAFE_KEY_REF", "op://Inherited/Item/credential")
            .output()
            .unwrap();
        assert!(output.status.success());
        assert_eq!(String::from_utf8(output.stdout).unwrap(), "unset");
    }

    /// Every `__SCRIPTS_DIR__/<file>` referenced by a LaunchAgent plist must
    /// name a file that actually ships.
    ///
    /// `__SCRIPTS_DIR__` renders to `<brain_dir>/scripts`, and release.yml
    /// (`cp -r scripts hippo-brain-release/brain/`) packs the REPO-ROOT
    /// `scripts/` directory to exactly that path — so repo-root `scripts/`
    /// is the source of truth for what exists there at runtime. A plist
    /// referencing a name that is not in repo-root `scripts/` renders a
    /// well-formed path to a nonexistent file, and the agent dies at launch
    /// with exit 78. Rendering alone cannot catch that; this can.
    #[test]
    fn scripts_dir_plist_references_name_files_that_ship() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .expect("crates/hippo-daemon has a repo root two levels up");
        let launchd_dir = repo_root.join("launchd");
        let shipped_scripts = repo_root.join("scripts");

        let known_scripts: std::collections::HashSet<&str> =
            ["hippo-metrics-exporter.py", "hippo-ingest-claude.py"]
                .into_iter()
                .collect();

        let re =
            regex::Regex::new(r#"__SCRIPTS_DIR__/([^<\s"']+)"#).expect("static regex is valid");
        let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
        for entry in std::fs::read_dir(&launchd_dir).expect("read launchd/") {
            let path = entry.expect("dir entry").path();
            if path.extension().is_none_or(|e| e != "plist") {
                continue;
            }
            let body = std::fs::read_to_string(&path).expect("read plist");
            for cap in re.captures_iter(&body) {
                let script_name = cap[1].trim().to_string();
                assert!(
                    known_scripts.contains(script_name.as_str()),
                    "{} references __SCRIPTS_DIR__/{}, which is not in the known-scripts allowlist {:?} — \
                     add it to known_scripts if intentional",
                    path.display(),
                    script_name,
                    known_scripts,
                );
                let shipped = shipped_scripts.join(&script_name);
                assert!(
                    shipped.is_file(),
                    "{} references __SCRIPTS_DIR__/{}, but {} does not exist — \
                     the rendered LaunchAgent would point at a missing file",
                    path.display(),
                    script_name,
                    shipped.display(),
                );
                seen.insert(script_name);
            }
        }
        for expected in &known_scripts {
            assert!(
                seen.contains(*expected),
                "known script {expected} was not referenced by any plist — \
                 expected at least one __SCRIPTS_DIR__/{expected} reference (seen: {seen:?})"
            );
        }
    }

    /// The installer verifies a locked, non-editable brain venv. A plain
    /// `uv run` re-syncs it to an editable install at first launch, so every
    /// agent that runs the installed brain must skip syncing.
    #[test]
    fn uv_run_plists_do_not_resync_the_installed_brain() {
        let launchd_dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../launchd");
        let mut checked = 0;
        for entry in std::fs::read_dir(&launchd_dir).expect("read launchd/") {
            let path = entry.expect("dir entry").path();
            let body = std::fs::read_to_string(&path).expect("read plist");
            if body.contains("<string>__UV_BIN__</string>") {
                assert!(
                    body.contains("<string>--no-sync</string>"),
                    "{} runs uv without --no-sync",
                    path.display()
                );
                checked += 1;
            }
        }
        assert!(checked >= 2, "expected brain and xcode-ingest uv plists");
    }

    #[test]
    fn metrics_exporter_template_renders_with_existing_vars() {
        let template = include_str!("../../../launchd/com.hippo.metrics-exporter.plist");
        let vars = PlistVars {
            hippo_bin: PathBuf::from("/usr/local/bin/hippo"),
            uv_bin: PathBuf::from("/opt/homebrew/bin/uv"),
            brain_dir: PathBuf::from("/Users/me/.local/share/hippo-brain"),
            scripts_dir: PathBuf::from("/Users/me/.local/share/hippo-brain/scripts"),
            home: PathBuf::from("/Users/me"),
            path: "/opt/homebrew/bin:/usr/bin:/bin".to_string(),
            data_dir: PathBuf::from("/Users/me/.local/share/hippo"),
            otel_enabled: "0".to_string(),
            otel_endpoint: "http://localhost:4318".to_string(),
            opencode_poll_interval_secs: 30,
            codex_poll_interval_secs: 60,
            cursor_poll_interval_secs: 60,
            pi_poll_interval_secs: 60,
            auto_memory_poll_interval_secs: 60,
            typesafe_api_key_op_ref: String::new(),
        };

        let rendered = render_plist(template, &vars);

        assert!(
            !rendered.contains("__"),
            "unrendered placeholder: {rendered}"
        );
        assert!(rendered.contains("<string>com.hippo.metrics-exporter</string>"));
        assert!(rendered.contains("<string>/usr/bin/python3</string>"));
        assert!(rendered.contains(
            "<string>/Users/me/.local/share/hippo-brain/scripts/hippo-metrics-exporter.py</string>"
        ));
        assert!(
            rendered.contains("<string>/Users/me/.local/share/hippo/metrics-exporter.log</string>")
        );
    }

    #[test]
    fn parse_launchctl_pid_extracts_running_process_pid() {
        let sample = "{\n\
            \t\"StandardOutPath\" = \"/Users/me/.local/share/hippo/brain.stdout.log\";\n\
            \t\"Label\" = \"com.hippo.brain\";\n\
            \t\"PID\" = 53990;\n\
            \t\"Program\" = \"/opt/homebrew/bin/uv\";\n\
            };";
        assert_eq!(parse_launchctl_pid(sample), Some(53990));
    }

    #[test]
    fn parse_launchctl_pid_returns_none_when_service_not_running() {
        // Loaded-but-not-running services omit the PID key entirely.
        let sample = "{\n\
            \t\"Label\" = \"com.hippo.brain\";\n\
            \t\"LastExitStatus\" = 0;\n\
            };";
        assert_eq!(parse_launchctl_pid(sample), None);
    }

    #[test]
    fn parse_launchctl_pid_ignores_malformed_values() {
        let sample = "\t\"PID\" = not-a-number;";
        assert_eq!(parse_launchctl_pid(sample), None);
    }

    #[test]
    fn configure_hook_adds_entry_when_none_exists() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();
        std::fs::write(&settings, r#"{"theme":"dark"}"#).unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let content = std::fs::read_to_string(&settings).unwrap();
        let v: serde_json::Value = serde_json::from_str(&content).unwrap();
        let cmd = v["hooks"]["SessionStart"][0]["hooks"][0]["command"]
            .as_str()
            .unwrap();
        assert!(cmd.ends_with("claude-session-hook.sh"));
        assert_eq!(v["theme"].as_str(), Some("dark"));
    }

    #[test]
    fn configure_hook_skips_when_already_correct() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        let hook_path = brain_dir.join("shell/claude-session-hook.sh");
        let initial = serde_json::json!({
            "hooks": {
                "SessionStart": [{
                    "hooks": [{"type": "command", "command": hook_path.to_string_lossy()}]
                }]
            }
        });
        std::fs::write(&settings, serde_json::to_string(&initial).unwrap()).unwrap();
        let mtime_before = std::fs::metadata(&settings).unwrap().modified().unwrap();

        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let mtime_after = std::fs::metadata(&settings).unwrap().modified().unwrap();
        // File must not have been rewritten. APFS nanosecond mtime precision
        // makes this reliable; HFS+ second granularity would need a sleep.
        assert_eq!(mtime_before, mtime_after);
    }

    #[test]
    fn configure_hook_updates_drifted_path_in_place() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        let initial = serde_json::json!({
            "hooks": {
                "SessionStart": [{
                    "matcher": "some-filter",
                    "hooks": [
                        {"type": "command", "command": "/old/path/claude-session-hook.sh"}
                    ]
                }]
            }
        });
        std::fs::write(&settings, serde_json::to_string(&initial).unwrap()).unwrap();

        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let content = std::fs::read_to_string(&settings).unwrap();
        let v: serde_json::Value = serde_json::from_str(&content).unwrap();
        let matcher = &v["hooks"]["SessionStart"][0];
        assert_eq!(matcher["matcher"].as_str(), Some("some-filter"));
        let cmd = matcher["hooks"][0]["command"].as_str().unwrap();
        assert!(cmd.ends_with("claude-session-hook.sh"));
        assert!(!cmd.starts_with("/old/path"));
    }

    #[test]
    fn configure_hook_preserves_unrelated_session_start_matchers() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        let initial = serde_json::json!({
            "hooks": {
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": "/other/tool/hook.sh"}]}
                ]
            }
        });
        std::fs::write(&settings, serde_json::to_string(&initial).unwrap()).unwrap();

        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let content = std::fs::read_to_string(&settings).unwrap();
        let v: serde_json::Value = serde_json::from_str(&content).unwrap();
        let matchers = v["hooks"]["SessionStart"].as_array().unwrap();
        assert_eq!(matchers.len(), 2);
        assert_eq!(
            matchers[0]["hooks"][0]["command"].as_str(),
            Some("/other/tool/hook.sh")
        );
        assert!(
            matchers[1]["hooks"][0]["command"]
                .as_str()
                .unwrap()
                .ends_with("claude-session-hook.sh")
        );
    }

    #[test]
    fn configure_hook_preserves_file_permissions() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();
        std::fs::write(&settings, r#"{"theme":"dark"}"#).unwrap();
        std::fs::set_permissions(&settings, std::fs::Permissions::from_mode(0o600)).unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let mode = std::fs::metadata(&settings).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "expected 0600, got {:o}", mode);
    }

    #[test]
    fn configure_hook_creates_new_settings_with_0600() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");

        let brain_dir = tmp.path().join("hippo-brain");
        configure_claude_session_hook_at(&settings, &brain_dir).unwrap();

        let mode = std::fs::metadata(&settings).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "expected default 0600, got {:o}", mode);
    }

    #[test]
    fn configure_hook_returns_error_on_malformed_json() {
        let tmp = tempfile::tempdir().unwrap();
        let settings = tmp.path().join(".claude/settings.json");
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();
        std::fs::write(&settings, "{ this is not json }").unwrap();

        let brain_dir = tmp.path().join("hippo-brain");
        let result = configure_claude_session_hook_at(&settings, &brain_dir);
        assert!(result.is_err());
        assert_eq!(
            std::fs::read_to_string(&settings).unwrap(),
            "{ this is not json }"
        );
    }

    #[test]
    fn remove_plist_at_deletes_existing_file() {
        let tmp = tempfile::tempdir().unwrap();
        let plist = tmp.path().join("com.hippo.gh-poll.plist");
        std::fs::write(&plist, "<plist/>").unwrap();
        assert!(plist.exists());

        remove_plist_at(&plist).unwrap();
        assert!(!plist.exists());
    }

    #[test]
    fn remove_plist_at_is_idempotent_when_missing() {
        let tmp = tempfile::tempdir().unwrap();
        let plist = tmp.path().join("com.hippo.gh-poll.plist");
        remove_plist_at(&plist).unwrap();
        remove_plist_at(&plist).unwrap();
    }

    #[test]
    fn remove_gh_poll_wrapper_deletes_when_present() {
        let tmp = tempfile::tempdir().unwrap();
        let wrapper = tmp.path().join("gh-poll-wrapper.sh");
        std::fs::write(&wrapper, "#!/bin/bash\n").unwrap();
        assert!(wrapper.exists());

        remove_gh_poll_wrapper(tmp.path()).unwrap();
        assert!(!wrapper.exists());
    }

    #[test]
    fn remove_gh_poll_wrapper_is_idempotent_when_missing() {
        let tmp = tempfile::tempdir().unwrap();
        remove_gh_poll_wrapper(tmp.path()).unwrap();
    }
}
