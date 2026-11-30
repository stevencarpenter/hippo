use std::process::Command;

fn main() {
    let base = std::env::var("CARGO_PKG_VERSION").unwrap();

    let version = match std::env::var("HIPPO_VERSION_FULL") {
        Ok(explicit) if !explicit.trim().is_empty() => explicit,
        _ => git_describe_version(&base),
    };
    println!("cargo:rustc-env=HIPPO_VERSION_FULL={version}");

    println!("cargo:rerun-if-env-changed=HIPPO_VERSION_FULL");
    println!("cargo:rerun-if-changed=../../.git/HEAD");
    println!("cargo:rerun-if-changed=../../.git/refs/");
}

fn git_describe_version(base: &str) -> String {
    let describe = Command::new("git")
        .args(["describe", "--tags", "--always", "--dirty", "--match", "v*"])
        .output();

    let Ok(output) = describe else {
        return format!("{base}-dev+unknown");
    };

    if !output.status.success() {
        return format!("{base}-dev+unknown");
    }

    let raw = String::from_utf8_lossy(&output.stdout).trim().to_string();

    if raw == format!("v{base}") {
        return base.to_string();
    }
    if raw == format!("v{base}-dirty") {
        return format!("{base}+dirty");
    }

    if raw.starts_with('v') {
        let dirty = raw.ends_with("-dirty");
        let clean = if dirty {
            raw.trim_end_matches("-dirty")
        } else {
            &raw
        };
        let parts: Vec<&str> = clean.splitn(4, '-').collect();
        if parts.len() >= 3 {
            let count = parts[1];
            let sha = parts[2];
            let dirty_suffix = if dirty { ".dirty" } else { "" };
            return format!("{base}-dev.{count}+{sha}{dirty_suffix}");
        }
    }

    let dirty = raw.ends_with("-dirty");
    let sha = if dirty {
        raw.trim_end_matches("-dirty")
    } else {
        &raw
    };
    let dirty_suffix = if dirty { ".dirty" } else { "" };
    format!("{base}-dev+g{sha}{dirty_suffix}")
}
