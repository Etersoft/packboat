#!/bin/sh
# All offline tests of Packboat: the board, the dispatcher, the job ledger, board events, the queue and the
# ALT helpers. Nothing external is touched: queues live in temporary directories, models are replaced by
# finishing jobs through the ledger or by the fake codex CLI.
#   tests/test-board.sh            every suite, a line per suite, exit 1 on a failure
#   tests/test-board.sh -v NAME    one suite (test-NAME.py) with unittest output
#
# Packboat is tested alone: no other repository is on sys.path, PACKAGING_AGENTS_DIR points at a
# throwaway directory that holds only the role files the dispatcher contracts name (their text is data
# given to the workers), STAPEL_DIR at a missing directory, PACKBOAT_CONFIG at a config whose STATE_DIR
# is a fresh temporary directory.
cd "$(dirname "$0")" || exit 2
base=${TMPDIR:?TMPDIR is not set}/packboat-tests.$$
mkdir -p "$base/agents/.claude/agents" "$base/agents/docs/instructions" || exit 2
trap 'rm -rf "$base"' EXIT
# the board's own roles (board-*.md) are the real files of roles/ in this checkout
for role in branch-bug-reply build check coordinator queue-worker review security-branches soname update; do
    printf '# %s (test role)\n' "$role" > "$base/agents/.claude/agents/$role.md"
done
# a config of its own: STATE_DIR is a fresh directory, nothing of the user's state is read or written
mkdir -p "$base/state/manifests" "$base/state/history"
printf 'STATE_DIR: %s\nGPG_SIGN_CHECK: no\n' "$base/state" > "$base/config.local.md"
PACKBOAT_CONFIG=$base/config.local.md
PACKAGING_AGENTS_DIR=$base/agents
STAPEL_DIR=$base/no-stapel
PYTHONPATH=
export PACKBOAT_CONFIG PACKAGING_AGENTS_DIR STAPEL_DIR PYTHONPATH
unset PACKBOAT_DIR
if [ "$1" = "-v" ]; then
    python3 "test-$2.py" -v
    exit $?
fi
failed=0
for suite in test-*.py; do
    output=$(timeout 900 python3 "$suite" 2>&1)
    code=$?
    summary=$(printf '%s\n' "$output" | grep -E '^(OK|FAILED)' | tail -1)
    printf '%-40s %s\n' "$suite" "${summary:-exit $code}"
    if [ $code -ne 0 ]; then
        failed=1
        printf '%s\n' "$output" | grep -E -A12 '^(ERROR|FAIL):' | head -60
    fi
done
if command -v node > /dev/null; then
    for suite in test-*.js; do
        output=$(timeout 300 node "$suite" 2>&1)
        code=$?
        printf '%-40s %s\n' "$suite" "$([ $code -eq 0 ] && echo OK || echo "exit $code")"
        [ $code -eq 0 ] || { failed=1; printf '%s\n' "$output" | tail -20; }
    done
fi
exit $failed
