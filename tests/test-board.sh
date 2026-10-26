#!/bin/sh
# All offline tests of the board, the dispatcher, the job ledger and board events.
# Nothing external is touched: queues live in temporary directories, models are
# replaced by finishing jobs through the ledger or by the fake codex CLI.
#   scripts/test-board.sh            every suite, a line per suite, exit 1 on a failure
#   scripts/test-board.sh -v NAME    one suite (test-NAME.py) with unittest output
cd "$(dirname "$0")" || exit 2
if [ "$1" = "-v" ]; then
    exec python3 "test-$2.py" -v
fi
failed=0
for suite in test-board*.py test-agent*.py test-check-orders.py test-disk-space.py test-package-checkout.py; do
    output=$(timeout 900 python3 "$suite" 2>&1)
    code=$?
    summary=$(printf '%s\n' "$output" | grep -E '^(OK|FAILED)' | tail -1)
    printf '%-40s %s\n' "$suite" "${summary:-exit $code}"
    if [ $code -ne 0 ]; then
        failed=1
        printf '%s\n' "$output" | grep -E -A12 '^(ERROR|FAIL):' | head -60
    fi
done
exit $failed
