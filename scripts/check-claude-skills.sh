#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

skill_root="extension/claude-skill"
status=0

fail() {
    echo "FAIL: $*" >&2
    status=1
}

shopt -s nullglob
skill_dirs=("$skill_root"/*/)
if [ ${#skill_dirs[@]} -eq 0 ]; then
    fail "no skills found under $skill_root/"
fi

for dir in "${skill_dirs[@]}"; do
    name="$(basename "$dir")"
    manifest="$dir/SKILL.md"
    if [ ! -f "$manifest" ]; then
        fail "$name: missing SKILL.md"
        continue
    fi
    declared="$(awk '/^---$/{n++; next} n==1 && /^name:/{sub(/^name:[[:space:]]*/, ""); print; exit}' "$manifest")"
    if [ -z "$declared" ]; then
        fail "$name: SKILL.md has no frontmatter 'name:' field"
    elif [ "$declared" != "$name" ]; then
        fail "$name: SKILL.md declares name '$declared', expected '$name'"
    fi
done

required_skills=(
    monitoring-hippo
    using-hippo-brain
)

for name in "${required_skills[@]}"; do
    if [ ! -d "$skill_root/$name" ]; then
        fail "required skill '$name' is missing from $skill_root/ (remove it from required_skills here if that is intended)"
    fi
done

if ! grep -q "$skill_root" mise.toml; then
    fail "mise.toml no longer references $skill_root/ — the install task was removed or repointed"
fi

while IFS= read -r path; do
    [ -d "$path" ] || fail "mise.toml references $path, which does not exist"
done < <(grep -oE "$skill_root/[A-Za-z0-9_-]+" mise.toml | sort -u)

if [ "$status" -eq 0 ]; then
    echo "OK: ${#skill_dirs[@]} skill(s) well-formed, ${#required_skills[@]} required skill(s) present"
fi

exit "$status"
