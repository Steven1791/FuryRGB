#!/usr/bin/env bash
set -euo pipefail

# User-local installer for FuryRGB on Bazzite / Fedora / Linux (no root required).
REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${ICON_DIR}"

cat > "${BIN_DIR}/furyrgb" <<EOF
#!/usr/bin/env python3
import sys
sys.path.insert(0, ${REPO_DIR@Q})
from furyrgb.cli import main
raise SystemExit(main())
EOF
chmod 0755 "${BIN_DIR}/furyrgb"

cat > "${BIN_DIR}/furyrgb-gui" <<EOF
#!/usr/bin/env python3
import sys
sys.path.insert(0, ${REPO_DIR@Q})
from furyrgb.gui import main
raise SystemExit(main())
EOF
chmod 0755 "${BIN_DIR}/furyrgb-gui"

install -m 0644 "${REPO_DIR}/packaging/furyrgb.svg" "${ICON_DIR}/furyrgb.svg"
sed "s|%h|${HOME}|g" "${REPO_DIR}/packaging/furyrgb.desktop" > "${APP_DIR}/furyrgb.desktop"
chmod 0644 "${APP_DIR}/furyrgb.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" 2>/dev/null || true
fi
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 --noincremental 2>/dev/null || true
fi

echo "Installed FuryRGB launchers:"
echo "  CLI : ${BIN_DIR}/furyrgb"
echo "  GUI : ${BIN_DIR}/furyrgb-gui"
echo "  App : ${APP_DIR}/furyrgb.desktop"
echo ""
echo "Try: furyrgb status"
echo "Or launch 'FuryRGB' from your application menu."
