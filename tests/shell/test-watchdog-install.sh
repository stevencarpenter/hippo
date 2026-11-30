#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

if [ -f "$HOME/.local/bin/hippo" ]; then
    HIPPO_BIN="$HOME/.local/bin/hippo"
elif command -v hippo >/dev/null 2>&1; then
    HIPPO_BIN="$(command -v hippo)"
elif [ -f "$REPO_ROOT/target/release/hippo" ]; then
    HIPPO_BIN="$REPO_ROOT/target/release/hippo"
else
    echo "FAIL: hippo binary not found. Build with: cargo build --release" >&2
    exit 1
fi

PLIST_PATH="$HOME/Library/LaunchAgents/com.hippo.watchdog.plist"
WATCHDOG_LABEL="com.hippo.watchdog"
WATCHDOG_DOMAIN="gui/$(id -u)"
DB_PATH="${XDG_DATA_HOME:-$HOME/.local/share}/hippo/hippo.db"

PASS=0
FAIL=0
TEST_ALARM_ID=""

cleanup() {
    if [ -f "$DB_PATH" ]; then
        sqlite3 "$DB_PATH" \
            "DELETE FROM capture_alarms WHERE invariant_id = 'I-TEST';" \
            2>/dev/null || true
    fi
}
trap cleanup EXIT

if [ -f "$DB_PATH" ]; then
    sqlite3 "$DB_PATH" \
        "DELETE FROM capture_alarms WHERE invariant_id = 'I-TEST';" \
        2>/dev/null || true
fi

assert() {
    local desc="$1"
    local cond="$2"
    if eval "$cond"; then
        echo "  [PASS] $desc"
        PASS=$((PASS + 1))
    else
        echo "  [FAIL] $desc" >&2
        echo "         condition: $cond" >&2
        FAIL=$((FAIL + 1))
    fi
}

echo "=== T-2 watchdog install test ==="
echo "  hippo: $HIPPO_BIN"
echo "  plist: $PLIST_PATH"
echo "  db:    $DB_PATH"
echo

echo "-- 1. Plist installation --"
assert "com.hippo.watchdog.plist exists in ~/Library/LaunchAgents" \
    "[ -f '$PLIST_PATH' ]"

assert "plist contains StartInterval=60" \
    "grep -q 'StartInterval' '$PLIST_PATH' && grep -A1 'StartInterval' '$PLIST_PATH' | grep -q '60'"

assert "plist does NOT contain KeepAlive key" \
    "! grep -q 'KeepAlive' '$PLIST_PATH'"

assert "plist RunAtLoad is false" \
    "grep -A1 'RunAtLoad' '$PLIST_PATH' | grep -q '<false/>'"

assert "plist ProgramArguments includes 'watchdog' and 'run'" \
    "grep -q 'watchdog' '$PLIST_PATH' && grep -q '<string>run</string>' '$PLIST_PATH'"

assert "plist log paths reference watchdog" \
    "grep -q 'watchdog.stdout.log' '$PLIST_PATH' && grep -q 'watchdog.stderr.log' '$PLIST_PATH'"

echo
echo "-- 2. launchd service loaded --"

if ! launchctl print "$WATCHDOG_DOMAIN/$WATCHDOG_LABEL" >/dev/null 2>&1; then
    echo "  [INFO] bootstrapping $WATCHDOG_LABEL into $WATCHDOG_DOMAIN"
    launchctl bootstrap "$WATCHDOG_DOMAIN" "$PLIST_PATH" >/dev/null 2>&1 || true
fi

LAUNCHCTL_OUT=$(launchctl print "$WATCHDOG_DOMAIN/$WATCHDOG_LABEL" 2>&1 || true)

assert "launchctl print gui/\$(id -u)/com.hippo.watchdog exits 0 (service loaded)" \
    "launchctl print '$WATCHDOG_DOMAIN/$WATCHDOG_LABEL' >/dev/null 2>&1"

assert "launchctl output contains the label" \
    "echo '$LAUNCHCTL_OUT' | grep -q '$WATCHDOG_LABEL'"

echo
echo "-- 3. Alarm round-trip (list / ack) --"

if [ ! -f "$DB_PATH" ]; then
    echo "  [FAIL] DB not found at $DB_PATH — daemon not installed or never run" >&2
    FAIL=$((FAIL + 1))
else
    NOW_MS=$(date +%s)000

    # Insert a test alarm row and capture the rowid in one connection so
    # last_insert_rowid() is reliable.
    TEST_ALARM_ID=$(sqlite3 "$DB_PATH" \
        "INSERT INTO capture_alarms (invariant_id, raised_at, details_json)
         VALUES ('I-TEST', $NOW_MS, '{\"source\":\"test\",\"since_ms\":1000}');
         SELECT last_insert_rowid();")

    assert "test alarm row was inserted (id=$TEST_ALARM_ID)" \
        "[ -n '$TEST_ALARM_ID' ] && [ '$TEST_ALARM_ID' -gt 0 ]"

    LIST_OUTPUT=$("$HIPPO_BIN" alarms list 2>&1 || true)

    assert "hippo alarms list prints the test invariant" \
        "echo '$LIST_OUTPUT' | grep -q 'I-TEST'"

    assert "hippo alarms list exits 1 when active alarms present" \
        "! '$HIPPO_BIN' alarms list >/dev/null 2>&1"

    "$HIPPO_BIN" alarms ack "$TEST_ALARM_ID" --note "hippo-test-watchdog-install"

    FINAL_LIST=$("$HIPPO_BIN" alarms list 2>&1 || true)
    assert "I-TEST no longer in alarms list after ack" \
        "! echo '$FINAL_LIST' | grep -q 'I-TEST'"

    "$HIPPO_BIN" alarms ack "$TEST_ALARM_ID" --note "second-ack" 2>/dev/null
    assert "re-ack is idempotent (exits 0)" \
        "'$HIPPO_BIN' alarms ack '$TEST_ALARM_ID' >/dev/null 2>&1"
fi

echo
echo "=== Results: $PASS passed, $FAIL failed ==="

if [ "$FAIL" -gt 0 ]; then
    exit 1
fi
