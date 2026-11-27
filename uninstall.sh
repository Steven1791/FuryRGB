#!/usr/bin/env bash
set -euo pipefail

# Clean user-local uninstaller for FuryRGB (no root required).
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
AUTOSTART_FILE="${HOME}/.config/autostart/furyrgb-tray.desktop"
SYSTEMD_UNIT="${HOME}/.config/systemd/user/furyrgb-restore.service"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user stop furyrgb-ui.service 2>/dev/null || true
    systemctl --user disable furyrgb-restore.service 2>/dev/null || true
fi

rm -f "${BIN_DIR}/furyrgb" \
      "${BIN_DIR}/furyrgb-gui" \
      "${APP_DIR}/furyrgb.desktop" \
      "${ICON_DIR}/furyrgb.svg" \
      "${AUTOSTART_FILE}" \
      "${SYSTEMD_UNIT}"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" 2>/dev/null || true
fi
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 --noincremental 2>/dev/null || true
fi

echo "Uninstalled FuryRGB launchers, tray autostart, and login restore service."
echo "Note: Your saved config (if any) remains at ${HOME}/.config/furyrgb/config.json"
