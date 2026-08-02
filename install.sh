#!/usr/bin/env bash
# Install the XMG Oasis watercooler daemon + GUI for the current user:
# creates a venv, installs deps, copies the icon, launcher, and systemd user unit
# (paths substituted to this checkout), and enables the service.
set -euo pipefail

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
venv="$repo/.venv"
conf="${WATERCOOLER_CONF_DIR:-$HOME/.config/watercooler}"
icondir="$HOME/.local/share/icons"
appdir="$HOME/.local/share/applications"
unitdir="$HOME/.config/systemd/user"
icon="$icondir/watercooler-oasis.svg"

echo "==> venv + deps"
[ -d "$venv" ] || python3 -m venv "$venv"
"$venv/bin/pip" install --quiet --upgrade pip
"$venv/bin/pip" install --quiet -r "$repo/requirements.txt"

echo "==> icon"
install -Dm644 "$repo/icon.svg" "$icon"

subst() {
	sed -e "s|@REPO@|$repo|g" -e "s|@VENV@|$venv|g" \
		-e "s|@CONF@|$conf|g" -e "s|@ICON@|$icon|g" "$1"
}

echo "==> launcher"
mkdir -p "$appdir"
subst "$repo/watercooler-gui.desktop.in" >"$appdir/watercooler-gui.desktop"
# refresh the KDE app-menu cache so the launcher points at this checkout (best effort)
command -v kbuildsycoca6 >/dev/null 2>&1 && kbuildsycoca6 >/dev/null 2>&1 || true

echo "==> systemd user unit"
mkdir -p "$unitdir"
subst "$repo/watercooler.service.in" >"$unitdir/watercooler.service"

echo "==> enable service"
mkdir -p "$conf"
systemctl --user daemon-reload
systemctl --user enable --now watercooler.service

echo
echo "done."
echo "  control: systemctl --user {start,stop,restart} watercooler"
echo "  logs:    journalctl --user -u watercooler -f"
echo "  editor:  'Watercooler Curve' in the app menu"
