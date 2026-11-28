#!/bin/sh
# Install the Packboat web board and dispatcher as systemd user services, so they run
# without any Claude Code or Codex session (and, with linger, without a login).
#
#   install-services.sh [--no-start]
#
# PATH of the services is the PATH of the caller (etersoft-build-utils, giter, codex).
# The units run only on this host (ConditionHost): $HOME may be shared by other hosts.
# ssh-agent: the services find a live agent with keys themselves (bin/host_env.py).
# REPO is this Packboat checkout: the services run its bin/ and read its config.md + config.local.md.
set -eu
REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
UNITS=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
SERVICE_PATH=$(printf '%s' "$PATH" | tr ':' '\n' | awk 'length && !seen[$0]++' | paste -sd:)
mkdir -p "$UNITS"
for unit in packboat.service packboat-dispatcher.service; do
	sed -e "s|@REPO@|$REPO|g" -e "s|@PATH@|$SERVICE_PATH|g" -e "s|@HOST@|$(hostname)|g" "$REPO/systemd/$unit" > "$UNITS/$unit"
	echo "$UNITS/$unit"
done
systemctl --user daemon-reload
[ "${1:-}" = "--no-start" ] && exit 0
systemctl --user enable --now packboat.service packboat-dispatcher.service
loginctl show-user "$(id -un)" -p Linger | grep -q '=yes' ||
	echo "Linger is off: the services stop at logout (loginctl enable-linger $(id -un) as root)" >&2
