"""Native KDE/Qt6 desktop UI with System Tray (taskbar) icon for FuryRGB.

Uses Bazzite's preinstalled system `python3-pyside6` (Qt 6) — zero pip installs
or external third-party packages. Provides:
- Native KDE Plasma taskbar system tray icon (left-click opens/toggles UI,
  right-click offers quick Match Motherboard / Turn Off / Quit actions).
- Single-instance activation via user-private local socket.
- Live RAM RGB preview, color picker, presets, brightness & RGB sliders,
  Match Motherboard sync, Login Restore, and Start-in-Tray toggles.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from .config import (
    LightingState,
    disable_autostart,
    disable_tray_autostart,
    enable_autostart,
    enable_tray_autostart,
    is_autostart_enabled,
    is_tray_autostart_enabled,
    load_config,
    save_config,
)
from .controller import FuryController, HardwareState
from .detect import FuryDeviceGroup, detect_fury_devices
from .motherboard import (
    MotherboardColor,
    MotherboardReadError,
    read_motherboard_color,
    set_motherboard_static,
    turn_off_motherboard,
)
from .protocol import format_hex_color, parse_hex_color

PRESET_SWATCHES: tuple[tuple[str, int, int, int], ...] = (
    ("Warm White", 255, 210, 150),
    ("Cool White", 255, 255, 255),
    ("Amber", 126, 46, 18),
    ("Orange", 255, 110, 0),
    ("Red", 255, 24, 24),
    ("Emerald", 0, 220, 95),
    ("Cyan", 0, 200, 255),
    ("Violet", 155, 48, 255),
)


def _socket_name() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_dir() and not Path(runtime).is_symlink():
        return str(Path(runtime) / f"furyrgb-ui-{os.getuid()}.sock")
    return f"furyrgb-ui-{os.getuid()}"


def main(argv: Sequence[str] | None = None) -> int:
    from PySide6.QtCore import QRectF, QSize, Qt, QThread, Signal
    from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QColorDialog,
        QComboBox,
        QFrame,
        QGridLayout,
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMenu,
        QPushButton,
        QSlider,
        QSystemTrayIcon,
        QVBoxLayout,
        QWidget,
    )

    args_list = list(sys.argv[1:] if argv is None else argv)
    start_in_tray = "--tray" in args_list

    app = QApplication([sys.argv[0]])
    app.setApplicationName("FuryRGB")
    app.setDesktopFileName("furyrgb")
    app.setQuitOnLastWindowClosed(False)

    # Single-instance check: if already running, tell the existing instance to show its window.
    sock_name = _socket_name()
    probe = QLocalSocket()
    probe.connectToServer(sock_name)
    if probe.waitForConnected(250):
        probe.write(b"SHOW\n" if not start_in_tray else b"PING\n")
        probe.flush()
        probe.waitForBytesWritten(250)
        probe.disconnectFromServer()
        return 0

    # Clean stale socket file if previous process crashed
    if sock_name.startswith("/") and os.path.exists(sock_name) and not os.path.islink(sock_name):
        try:
            os.unlink(sock_name)
        except OSError:
            pass

    def make_ram_icon(r: int, g: int, b: int, lit: bool) -> QIcon:
        pm = QPixmap(64, 64)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Dark rounded badge
        p.setBrush(QColor(22, 24, 30))
        p.setPen(QPen(QColor(70, 76, 90), 2))
        p.drawRoundedRect(QRectF(4, 4, 56, 56), 12, 12)

        # Top RGB diffuser bar
        bar_col = QColor(r, g, b) if lit else QColor(68, 72, 82)
        if lit:
            glow = QColor(r, g, b, 75)
            p.setBrush(glow)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(9, 13, 46, 14), 6, 6)
        p.setBrush(bar_col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(11, 16, 42, 8), 4, 4)

        # Heatsink body
        p.setBrush(QColor(42, 46, 56))
        p.setPen(QPen(QColor(82, 90, 108), 1.5))
        p.drawRoundedRect(QRectF(11, 26, 42, 20), 4, 4)

        # Gold DIMM pins
        p.setBrush(QColor(216, 169, 62))
        p.setPen(Qt.PenStyle.NoPen)
        for x in (14, 20, 26, 35, 41, 47):
            p.drawRect(QRectF(x, 46, 3.5, 5))

        p.end()
        return QIcon(pm)

    class RamPreviewWidget(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setMinimumHeight(94)
            self.stick_count = 2
            self.red = 126
            self.green = 46
            self.blue = 18
            self.brightness = 80
            self.power_on = True
            self.sync_mobo = False

        def update_state(
            self,
            *,
            stick_count: int,
            r: int,
            g: int,
            b: int,
            brightness: int,
            power_on: bool,
            sync_mobo: bool,
        ) -> None:
            self.stick_count = min(max(stick_count, 1), 4)
            self.red, self.green, self.blue = r, g, b
            self.brightness = brightness
            self.power_on = power_on
            self.sync_mobo = sync_mobo
            self.update()

        def paintEvent(self, _event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = self.width(), self.height()

            # Dark card background
            p.setBrush(QColor(26, 29, 36))
            p.setPen(QPen(QColor(60, 66, 78), 1))
            p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), 12, 12)

            pad_x = 22
            bar_w = max(40, w - 2 * pad_x)
            bar_h = 14 if self.stick_count <= 2 else 10
            gap = 10 if self.stick_count <= 2 else 6
            total_h = self.stick_count * bar_h + (self.stick_count - 1) * gap
            start_y = (h - 14 - total_h) / 2.0 + 4

            effective_on = self.power_on and self.brightness > 0 and bool(self.red or self.green or self.blue)
            scale = (self.brightness / 100.0) if effective_on else 0.0
            factor = 0.25 + 0.75 * scale
            dr = min(255, int(self.red * factor))
            dg = min(255, int(self.green * factor))
            db = min(255, int(self.blue * factor))

            for i in range(self.stick_count):
                y = start_y + i * (bar_h + gap)
                if effective_on:
                    p.setBrush(QColor(dr, dg, db, int(65 * scale)))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawRoundedRect(QRectF(pad_x - 3, y - 3, bar_w + 6, bar_h + 6), 8, 8)
                    p.setBrush(QColor(dr, dg, db))
                else:
                    p.setBrush(QColor(54, 58, 66))
                p.setPen(QPen(QColor(255, 255, 255, 36), 1))
                p.drawRoundedRect(QRectF(pad_x, y, bar_w, bar_h), 6, 6)

            prefix = "MOBO SYNC  •  " if (self.sync_mobo and self.power_on) else ""
            text = (
                "OFF"
                if not effective_on
                else f"{prefix}{format_hex_color(self.red, self.green, self.blue)}  •  {self.brightness}%"
            )
            p.setPen(QColor(225, 230, 240, 195))
            font = p.font()
            font.setPointSize(9)
            font.setBold(True)
            p.setFont(font)
            p.drawText(QRectF(12, h - 22, w - 24, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
            p.end()

    class DetectWorker(QThread):
        finished_signal = Signal(object, object, object, object)

        def run(self) -> None:
            mobo: MotherboardColor | None = None
            try:
                mobo = read_motherboard_color(zone="all")
            except MotherboardReadError:
                mobo = None

            try:
                groups = detect_fury_devices()
                hw = FuryController(groups[0]).read_state() if groups else None
                self.finished_signal.emit(groups, hw, mobo, None)
            except Exception as exc:
                self.finished_signal.emit([], None, mobo, str(exc))

    class ApplyWorker(QThread):
        finished_signal = Signal(object, object, str, object)

        def __init__(
            self,
            groups: list[FuryDeviceGroup],
            state: LightingState | None,
            *,
            read_mobo_fresh: bool = False,
            toast_msg: str = "",
        ) -> None:
            super().__init__()
            self._groups = groups
            self._state = state
            self._read_mobo_fresh = read_mobo_fresh
            self._toast_msg = toast_msg

        def run(self) -> None:
            try:
                mobo: MotherboardColor | None = None
                state = self._state
                msg = self._toast_msg
                if self._read_mobo_fresh:
                    mobo = read_motherboard_color(zone="all")
                    chosen_brightness = (
                        0
                        if mobo.is_off
                        else (self._state.brightness if self._state is not None and self._state.brightness > 0 else mobo.brightness_percent)
                    )
                    state = LightingState(
                        mode="sync-mobo",
                        red=mobo.red,
                        green=mobo.green,
                        blue=mobo.blue,
                        brightness=chosen_brightness,
                        mobo_zone="all",
                    )
                    msg = (
                        "Matched motherboard: OFF"
                        if mobo.is_off
                        else f"Matched motherboard: {mobo.hex_color} @ {chosen_brightness}%"
                    )

                assert state is not None
                for group in self._groups:
                    FuryController(group).apply_state(state)
                save_config(state)
                hw = FuryController(self._groups[0]).read_state()
                self.finished_signal.emit(mobo, hw, msg, None)
            except Exception as exc:
                self.finished_signal.emit(None, None, "", str(exc))

    class MoboApplyWorker(QThread):
        finished_signal = Signal(object, object, str, object)

        def __init__(
            self,
            *,
            turn_off: bool,
            red: int,
            green: int,
            blue: int,
            level: int,
            save_flash: bool,
            sync_ram_groups: list[FuryDeviceGroup],
            ram_brightness: int,
        ) -> None:
            super().__init__()
            self._turn_off = turn_off
            self._red, self._green, self._blue = red, green, blue
            self._level = level
            self._save_flash = save_flash
            self._sync_ram_groups = sync_ram_groups
            self._ram_brightness = ram_brightness

        def run(self) -> None:
            try:
                if self._turn_off:
                    mobo = turn_off_motherboard(save_flash=self._save_flash)
                    mode_desc = "OFF"
                else:
                    mobo = set_motherboard_static(
                        self._red,
                        self._green,
                        self._blue,
                        self._level,
                        save_flash=self._save_flash,
                    )
                    mode_desc = f"{mobo.hex_color} @ {mobo.brightness_level}/5"

                hw: HardwareState | None = None
                if self._sync_ram_groups:
                    ram_br = 0 if mobo.is_off else (self._ram_brightness if self._ram_brightness > 0 else mobo.brightness_percent)
                    ram_state = LightingState(
                        mode="sync-mobo",
                        red=mobo.red,
                        green=mobo.green,
                        blue=mobo.blue,
                        brightness=ram_br,
                        mobo_zone="all",
                    )
                    for group in self._sync_ram_groups:
                        FuryController(group).apply_state(ram_state)
                    save_config(ram_state)
                    hw = FuryController(self._sync_ram_groups[0]).read_state()

                persist_tag = "saved to flash" if self._save_flash else "volatile preview"
                sync_tag = " + RAM synced" if self._sync_ram_groups else ""
                msg = f"Motherboard: {mode_desc} ({persist_tag}){sync_tag}"
                self.finished_signal.emit(mobo, hw, msg, None)
            except Exception as exc:
                self.finished_signal.emit(None, None, "", str(exc))

    class FuryMainWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("FuryRGB")
            self.setMinimumWidth(430)
            self.resize(460, 740)

            self._groups: list[FuryDeviceGroup] = []
            self._mobo_color: MotherboardColor | None = None
            self._busy = False
            self._syncing_ui = False
            self._active_worker: QThread | None = None

            saved = load_config()
            self._power_on = True if saved is None else (saved.mode != "off")
            self._sync_mobo = bool(saved is not None and saved.mode == "sync-mobo")
            self._red = saved.red if saved else 126
            self._green = saved.green if saved else 46
            self._blue = saved.blue if saved else 18
            self._brightness = saved.brightness if saved else 80

            self._mobo_red = 126
            self._mobo_green = 46
            self._mobo_blue = 18
            self._mobo_level = 4

            self._build_ui()
            self._build_tray()
            self._sync_controls_from_state()
            self._detect_async()

        def _build_ui(self) -> None:
            central = QWidget()
            self.setCentralWidget(central)
            root = QVBoxLayout(central)
            root.setContentsMargins(16, 12, 16, 14)
            root.setSpacing(10)

            # Clear system & hardware compatibility header
            compat_lbl = QLabel(
                "For Bazzite & Linux  •  Kingston FURY Beast / Renegade DDR4 & DDR5 RGB  •  MSI 0db0:0076 (Report 0x50) Motherboard"
            )
            compat_lbl.setWordWrap(True)
            compat_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            compat_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            root.addWidget(compat_lbl)

            # Live RAM preview
            self._preview = RamPreviewWidget()
            root.addWidget(self._preview)

            # Hardware status + Refresh row
            status_row = QHBoxLayout()
            self._hw_label = QLabel("Detecting Kingston FURY RAM & Motherboard…")
            self._hw_label.setWordWrap(True)
            self._hw_label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            status_row.addWidget(self._hw_label, 1)

            self._refresh_btn = QPushButton("Refresh")
            self._refresh_btn.setFixedWidth(74)
            self._refresh_btn.clicked.connect(self._detect_async)
            status_row.addWidget(self._refresh_btn)
            root.addLayout(status_row)

            # Lighting group
            light_box = QGroupBox("Lighting")
            light_lay = QVBoxLayout(light_box)
            light_lay.setSpacing(10)

            self._power_chk = QCheckBox("RAM Lighting Enabled")
            self._power_chk.toggled.connect(self._on_power_toggled)
            light_lay.addWidget(self._power_chk)

            self._mobo_chk = QCheckBox("Match Motherboard (MSI Mystic Light)")
            self._mobo_chk.toggled.connect(self._on_sync_mobo_toggled)
            light_lay.addWidget(self._mobo_chk)

            self._mobo_info_lbl = QLabel("Reading MSI Mystic Light…")
            self._mobo_info_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px; margin-left: 22px;")
            light_lay.addWidget(self._mobo_info_lbl)

            # Color picker + Hex
            color_row = QHBoxLayout()
            color_row.addWidget(QLabel("Color:"))
            self._hex_edit = QLineEdit()
            self._hex_edit.setMaxLength(7)
            self._hex_edit.setFixedWidth(92)
            self._hex_edit.setPlaceholderText("#RRGGBB")
            self._hex_edit.editingFinished.connect(self._on_hex_committed)
            color_row.addWidget(self._hex_edit)

            self._pick_btn = QPushButton("Pick Color…")
            self._pick_btn.clicked.connect(self._on_pick_color)
            color_row.addWidget(self._pick_btn)
            color_row.addStretch(1)
            light_lay.addLayout(color_row)

            # Presets row
            preset_row = QHBoxLayout()
            preset_row.setSpacing(6)
            preset_row.addWidget(QLabel("Presets:"))
            self._preset_buttons: list[QPushButton] = []
            for name, pr, pg, pb in PRESET_SWATCHES:
                btn = QPushButton()
                btn.setToolTip(f"{name} ({format_hex_color(pr, pg, pb)})")
                btn.setFixedSize(QSize(24, 24))
                pm = QPixmap(18, 18)
                pm.fill(Qt.GlobalColor.transparent)
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.setBrush(QColor(pr, pg, pb))
                p.setPen(QPen(QColor(255, 255, 255, 90), 1))
                p.drawEllipse(1, 1, 16, 16)
                p.end()
                btn.setIcon(QIcon(pm))
                btn.setIconSize(QSize(18, 18))
                btn.setFlat(True)
                btn.clicked.connect(self._make_preset_handler(pr, pg, pb))
                preset_row.addWidget(btn)
                self._preset_buttons.append(btn)
            preset_row.addStretch(1)
            light_lay.addLayout(preset_row)

            # Sliders grid: Brightness, R, G, B
            grid = QGridLayout()
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(6)
            self._br_slider, self._br_lbl = self._add_slider(grid, 0, "Brightness", 0, 100, "%", self._on_brightness_changed)
            self._r_slider, self._r_lbl = self._add_slider(grid, 1, "Red", 0, 255, "", self._on_rgb_slider_changed)
            self._g_slider, self._g_lbl = self._add_slider(grid, 2, "Green", 0, 255, "", self._on_rgb_slider_changed)
            self._b_slider, self._b_lbl = self._add_slider(grid, 3, "Blue", 0, 255, "", self._on_rgb_slider_changed)
            light_lay.addLayout(grid)

            root.addWidget(light_box)

            # Flash-safe Motherboard Control Group (MSI 0db0:0076 Report 0x50 only; no RGB sliders)
            self._mobo_box = QGroupBox("Motherboard (MSI 800-Series • Flash-Safe)")
            mobo_lay = QVBoxLayout(self._mobo_box)
            mobo_lay.setSpacing(8)

            mobo_color_row = QHBoxLayout()
            mobo_color_row.addWidget(QLabel("Color:"))
            self._mobo_swatch = QLabel()
            self._mobo_swatch.setFixedSize(22, 22)
            mobo_color_row.addWidget(self._mobo_swatch)

            self._mobo_hex_edit = QLineEdit()
            self._mobo_hex_edit.setMaxLength(7)
            self._mobo_hex_edit.setFixedWidth(92)
            self._mobo_hex_edit.setPlaceholderText("#RRGGBB")
            self._mobo_hex_edit.editingFinished.connect(self._on_mobo_hex_committed)
            mobo_color_row.addWidget(self._mobo_hex_edit)

            self._mobo_pick_btn = QPushButton("Pick Color…")
            self._mobo_pick_btn.clicked.connect(self._on_mobo_pick_color)
            mobo_color_row.addWidget(self._mobo_pick_btn)

            mobo_color_row.addSpacing(8)
            mobo_color_row.addWidget(QLabel("Level:"))
            self._mobo_level_combo = QComboBox()
            for lv in range(1, 6):
                self._mobo_level_combo.addItem(f"{lv}/5 ({lv * 20}%)", lv)
            self._mobo_level_combo.setCurrentIndex(3)
            self._mobo_level_combo.currentIndexChanged.connect(self._on_mobo_level_changed)
            mobo_color_row.addWidget(self._mobo_level_combo)
            mobo_color_row.addStretch(1)
            mobo_lay.addLayout(mobo_color_row)

            mobo_footer_row = QHBoxLayout()
            self._mobo_flash_chk = QCheckBox("Save to Motherboard Flash")
            self._mobo_flash_chk.setChecked(False)
            self._mobo_flash_chk.setToolTip(
                "Unchecked = temporary preview until power-off (zero flash wear).\n"
                "Check only when ready to persist permanently to motherboard NVRAM."
            )
            mobo_footer_row.addWidget(self._mobo_flash_chk)
            mobo_footer_row.addStretch(1)

            self._mobo_off_btn = QPushButton("Mobo Off")
            self._mobo_off_btn.clicked.connect(self._on_mobo_off_clicked)
            mobo_footer_row.addWidget(self._mobo_off_btn)

            self._mobo_apply_btn = QPushButton("Apply to Mobo")
            self._mobo_apply_btn.clicked.connect(self._on_mobo_apply_clicked)
            mobo_footer_row.addWidget(self._mobo_apply_btn)
            mobo_lay.addLayout(mobo_footer_row)

            root.addWidget(self._mobo_box)

            # Startup / Persistence group
            startup_box = QGroupBox("Startup & Taskbar")
            startup_lay = QVBoxLayout(startup_box)
            self._autostart_chk = QCheckBox("Restore saved color / Motherboard sync on login")
            self._autostart_chk.setChecked(is_autostart_enabled())
            self._autostart_chk.toggled.connect(self._on_autostart_toggled)
            startup_lay.addWidget(self._autostart_chk)

            self._tray_autostart_chk = QCheckBox("Start FuryRGB icon in taskbar tray on login")
            self._tray_autostart_chk.setChecked(is_tray_autostart_enabled())
            self._tray_autostart_chk.toggled.connect(self._on_tray_autostart_toggled)
            startup_lay.addWidget(self._tray_autostart_chk)
            root.addWidget(startup_box)

            # Divider + feedback status
            line = QFrame()
            line.setFrameShape(QFrame.Shape.HLine)
            line.setFrameShadow(QFrame.Shadow.Sunken)
            root.addWidget(line)

            self._feedback_lbl = QLabel("")
            self._feedback_lbl.setStyleSheet("font-size: 11px;")
            root.addWidget(self._feedback_lbl)

            # Action buttons
            btn_row = QHBoxLayout()
            self._off_btn = QPushButton("Turn Off")
            self._off_btn.clicked.connect(self._on_turn_off_clicked)
            btn_row.addWidget(self._off_btn)

            self._sync_now_btn = QPushButton("Match Motherboard")
            self._sync_now_btn.clicked.connect(self._on_match_mobo_now_clicked)
            btn_row.addWidget(self._sync_now_btn)

            btn_row.addStretch(1)

            self._apply_btn = QPushButton("Apply & Save")
            self._apply_btn.setDefault(True)
            self._apply_btn.clicked.connect(self._on_apply_clicked)
            btn_row.addWidget(self._apply_btn)
            root.addLayout(btn_row)

        def _add_slider(self, grid: QGridLayout, row: int, label: str, lo: int, hi: int, suffix: str, cb):
            grid.addWidget(QLabel(label), row, 0)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(lo, hi)
            slider.valueChanged.connect(cb)
            grid.addWidget(slider, row, 1)
            val_lbl = QLabel(f"0{suffix}")
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val_lbl.setFixedWidth(40)
            grid.addWidget(val_lbl, row, 2)
            return slider, val_lbl

        def _build_tray(self) -> None:
            self._tray = QSystemTrayIcon(self)
            self._tray.activated.connect(self._on_tray_activated)

            menu = QMenu()
            self._act_show = QAction("Open FuryRGB", self)
            self._act_show.triggered.connect(self.bring_to_front)
            menu.addAction(self._act_show)

            menu.addSeparator()

            self._act_mobo = QAction("Match Motherboard", self)
            self._act_mobo.triggered.connect(self._on_match_mobo_now_clicked)
            menu.addAction(self._act_mobo)

            self._act_off = QAction("Turn Off RAM LEDs", self)
            self._act_off.triggered.connect(self._on_turn_off_clicked)
            menu.addAction(self._act_off)

            menu.addSeparator()

            act_quit = QAction("Quit FuryRGB", self)
            act_quit.triggered.connect(self._quit_app)
            menu.addAction(act_quit)

            self._tray.setContextMenu(menu)
            lit = self._power_on and self._brightness > 0 and bool(self._red or self._green or self._blue)
            self._tray.setIcon(make_ram_icon(self._red, self._green, self._blue, lit))
            if QSystemTrayIcon.isSystemTrayAvailable():
                self._tray.show()

        def _quit_app(self) -> None:
            self._tray.hide()
            QApplication.quit()

        def bring_to_front(self) -> None:
            self.showNormal()
            self.raise_()
            self.activateWindow()

        def closeEvent(self, event) -> None:
            # Close button hides into the taskbar tray so user can reopen anytime
            if QSystemTrayIcon.isSystemTrayAvailable() and self._tray.isVisible():
                event.ignore()
                self.hide()
            else:
                event.accept()
                QApplication.quit()

        def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
            if reason in (
                QSystemTrayIcon.ActivationReason.Trigger,
                QSystemTrayIcon.ActivationReason.DoubleClick,
            ):
                if self.isVisible() and not self.isMinimized():
                    self.hide()
                else:
                    self.bring_to_front()

        def _make_preset_handler(self, r: int, g: int, b: int):
            def _clicked() -> None:
                self._power_on = True
                self._sync_mobo = False
                self._red, self._green, self._blue = r, g, b
                if self._brightness == 0:
                    self._brightness = 70
                self._sync_controls_from_state()

            return _clicked

        def _sync_controls_from_state(self) -> None:
            self._syncing_ui = True
            try:
                self._power_chk.setChecked(self._power_on)
                self._mobo_chk.setChecked(self._sync_mobo and self._power_on)
                self._r_slider.setValue(self._red)
                self._g_slider.setValue(self._green)
                self._b_slider.setValue(self._blue)
                self._br_slider.setValue(self._brightness)

                self._r_lbl.setText(str(self._red))
                self._g_lbl.setText(str(self._green))
                self._b_lbl.setText(str(self._blue))
                self._br_lbl.setText(f"{self._brightness}%")
                self._hex_edit.setText(format_hex_color(self._red, self._green, self._blue))

                manual_color_ok = self._power_on and not self._sync_mobo and not self._busy
                for w in (
                    self._hex_edit,
                    self._pick_btn,
                    self._r_slider,
                    self._g_slider,
                    self._b_slider,
                    *self._preset_buttons,
                ):
                    w.setEnabled(manual_color_ok)
                # Brightness stays controllable even while matching motherboard color
                self._br_slider.setEnabled(self._power_on and not self._busy)

                has_mobo = self._mobo_color is not None
                mobo_writable = bool(self._mobo_color is not None and self._mobo_color.writable)
                has_ram = bool(self._groups)
                self._mobo_chk.setEnabled(has_mobo and not self._busy)
                self._sync_now_btn.setEnabled(has_ram and has_mobo and not self._busy)
                self._act_mobo.setEnabled(has_ram and has_mobo and not self._busy)
                self._apply_btn.setEnabled(has_ram and not self._busy)
                self._off_btn.setEnabled(has_ram and not self._busy)
                self._act_off.setEnabled(has_ram and not self._busy)
                self._refresh_btn.setEnabled(not self._busy)

                self._mobo_hex_edit.setText(format_hex_color(self._mobo_red, self._mobo_green, self._mobo_blue))
                self._mobo_level_combo.setCurrentIndex(max(0, min(4, self._mobo_level - 1)))
                pm = QPixmap(20, 20)
                pm.fill(Qt.GlobalColor.transparent)
                sp = QPainter(pm)
                sp.setRenderHint(QPainter.RenderHint.Antialiasing)
                sp.setBrush(QColor(self._mobo_red, self._mobo_green, self._mobo_blue))
                sp.setPen(QPen(QColor(255, 255, 255, 95), 1))
                sp.drawRoundedRect(QRectF(1, 1, 18, 18), 4, 4)
                sp.end()
                self._mobo_swatch.setPixmap(pm)

                self._mobo_box.setVisible(has_mobo)
                for mw in (
                    self._mobo_hex_edit,
                    self._mobo_pick_btn,
                    self._mobo_level_combo,
                    self._mobo_flash_chk,
                    self._mobo_off_btn,
                    self._mobo_apply_btn,
                ):
                    mw.setEnabled(mobo_writable and not self._busy)
            finally:
                self._syncing_ui = False

            stick_count = sum(len(g.sticks) for g in self._groups) or 2
            self._preview.update_state(
                stick_count=stick_count,
                r=self._red,
                g=self._green,
                b=self._blue,
                brightness=self._brightness,
                power_on=self._power_on,
                sync_mobo=self._sync_mobo,
            )
            lit = self._power_on and self._brightness > 0 and bool(self._red or self._green or self._blue)
            icon = make_ram_icon(self._red, self._green, self._blue, lit)
            self.setWindowIcon(icon)
            self._tray.setIcon(icon)
            tooltip_state = "OFF" if not lit else f"{format_hex_color(self._red, self._green, self._blue)} @ {self._brightness}%"
            self._tray.setToolTip(f"FuryRGB — {tooltip_state}")

        def _set_busy(self, busy: bool) -> None:
            self._busy = busy
            self._sync_controls_from_state()

        def _on_power_toggled(self, checked: bool) -> None:
            if self._syncing_ui:
                return
            self._power_on = checked
            if not checked:
                self._sync_mobo = False
            elif self._brightness == 0:
                self._brightness = 70
            self._sync_controls_from_state()

        def _on_sync_mobo_toggled(self, checked: bool) -> None:
            if self._syncing_ui:
                return
            self._sync_mobo = checked
            if checked and self._mobo_color is not None:
                self._power_on = not self._mobo_color.is_off
                self._red = self._mobo_color.red
                self._green = self._mobo_color.green
                self._blue = self._mobo_color.blue
                if self._brightness == 0:
                    self._brightness = self._mobo_color.brightness_percent
            self._sync_controls_from_state()

        def _on_pick_color(self) -> None:
            col = QColorDialog.getColor(QColor(self._red, self._green, self._blue), self, "Choose RAM RGB Color")
            if col.isValid():
                self._red, self._green, self._blue = col.red(), col.green(), col.blue()
                self._sync_controls_from_state()

        def _on_hex_committed(self) -> None:
            if self._syncing_ui:
                return
            try:
                r, g, b = parse_hex_color(self._hex_edit.text())
            except ValueError:
                self._sync_controls_from_state()
                self._feedback_lbl.setText("Invalid hex color — expected #RRGGBB")
                return
            self._red, self._green, self._blue = r, g, b
            self._sync_controls_from_state()

        def _on_rgb_slider_changed(self) -> None:
            if self._syncing_ui:
                return
            self._red = self._r_slider.value()
            self._green = self._g_slider.value()
            self._blue = self._b_slider.value()
            self._sync_controls_from_state()

        def _on_brightness_changed(self) -> None:
            if self._syncing_ui:
                return
            self._brightness = self._br_slider.value()
            self._sync_controls_from_state()

        def _on_autostart_toggled(self, checked: bool) -> None:
            try:
                if checked:
                    enable_autostart()
                    self._feedback_lbl.setText("Login restore enabled (furyrgb-restore.service)")
                else:
                    disable_autostart()
                    self._feedback_lbl.setText("Login restore disabled")
            except Exception as exc:
                self._autostart_chk.blockSignals(True)
                self._autostart_chk.setChecked(not checked)
                self._autostart_chk.blockSignals(False)
                self._feedback_lbl.setText(f"Autostart error: {exc}")

        def _on_tray_autostart_toggled(self, checked: bool) -> None:
            try:
                if checked:
                    enable_tray_autostart()
                    self._feedback_lbl.setText("Taskbar tray icon will start automatically on login")
                else:
                    disable_tray_autostart()
                    self._feedback_lbl.setText("Taskbar tray autostart disabled")
            except Exception as exc:
                self._tray_autostart_chk.blockSignals(True)
                self._tray_autostart_chk.setChecked(not checked)
                self._tray_autostart_chk.blockSignals(False)
                self._feedback_lbl.setText(f"Tray autostart error: {exc}")

        def _detect_async(self) -> None:
            if self._busy:
                return
            self._set_busy(True)
            self._hw_label.setText("Detecting Kingston FURY RAM & Motherboard…")
            worker = DetectWorker()
            self._active_worker = worker
            worker.finished_signal.connect(self._on_detect_done)
            worker.start()

        def _on_detect_done(self, groups, hw_state, mobo_color, error) -> None:
            self._groups = groups
            self._mobo_color = mobo_color

            if mobo_color is not None:
                desc = (
                    "OFF"
                    if mobo_color.is_off
                    else f"{mobo_color.mode_name} {mobo_color.hex_color} @ {mobo_color.brightness_level}/5 ({mobo_color.brightness_percent}%)"
                )
                self._mobo_info_lbl.setText(f"{mobo_color.device_name} • Global: {desc}")
                if not mobo_color.is_off:
                    self._mobo_red, self._mobo_green, self._mobo_blue = mobo_color.red, mobo_color.green, mobo_color.blue
                    if 1 <= mobo_color.brightness_level <= 5:
                        self._mobo_level = mobo_color.brightness_level
                if self._sync_mobo:
                    self._red = mobo_color.red
                    self._green = mobo_color.green
                    self._blue = mobo_color.blue
                    if self._brightness == 0:
                        self._brightness = mobo_color.brightness_percent
            else:
                self._mobo_info_lbl.setText("No supported MSI Mystic Light controller found")

            if error:
                self._hw_label.setText(f"Detection failed: {error}")
            elif not groups:
                self._hw_label.setText("No supported Kingston FURY RGB sticks found on SMBus")
            else:
                summary = " | ".join(g.summary() for g in groups)
                if hw_state is not None:
                    hw_desc = (
                        "OFF"
                        if hw_state.is_off
                        else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                    )
                    self._hw_label.setText(f"{summary}\nCurrent hardware: {hw_desc}")
                else:
                    self._hw_label.setText(summary)

            self._set_busy(False)

        def _start_apply(self, state: LightingState | None, *, read_mobo_fresh: bool = False, msg: str = "") -> None:
            if self._busy or not self._groups:
                return
            self._set_busy(True)
            self._feedback_lbl.setText("Applying to RAM…")
            worker = ApplyWorker(list(self._groups), state, read_mobo_fresh=read_mobo_fresh, toast_msg=msg)
            self._active_worker = worker
            worker.finished_signal.connect(self._on_apply_done)
            worker.start()

        def _on_apply_done(self, mobo, hw_state, msg: str, error) -> None:
            if error:
                self._set_busy(False)
                self._feedback_lbl.setText(f"Failed: {error}")
                return

            if mobo is not None:
                self._mobo_color = mobo
                self._power_on = not mobo.is_off
                self._sync_mobo = True
                self._red, self._green, self._blue = mobo.red, mobo.green, mobo.blue
                if mobo.is_off:
                    self._brightness = 0
                elif self._brightness == 0:
                    self._brightness = mobo.brightness_percent
                desc = "OFF" if mobo.is_off else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_percent}%"
                self._mobo_info_lbl.setText(f"{mobo.device_name} • Global: {desc}")

            if hw_state is not None and self._groups:
                summary = " | ".join(g.summary() for g in self._groups)
                hw_desc = (
                    "OFF"
                    if hw_state.is_off
                    else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                )
                self._hw_label.setText(f"{summary}\nCurrent hardware: {hw_desc}")

            self._set_busy(False)
            self._feedback_lbl.setText(msg)

        def _on_apply_clicked(self) -> None:
            if not self._power_on:
                mode = "off"
            elif self._sync_mobo:
                mode = "sync-mobo"
            else:
                mode = "static"
            state = LightingState(
                mode=mode,
                red=self._red,
                green=self._green,
                blue=self._blue,
                brightness=self._brightness,
                mobo_zone="all",
            )
            if mode == "off":
                msg = "RAM RGB turned off & saved"
            elif mode == "sync-mobo":
                msg = f"Matched motherboard {state.hex_color} @ {state.brightness}% & saved"
            else:
                msg = f"Applied {state.hex_color} at {state.brightness}% & saved"
            self._start_apply(state, msg=msg)

        def _on_turn_off_clicked(self) -> None:
            self._power_on = False
            self._sync_mobo = False
            self._sync_controls_from_state()
            state = LightingState(
                mode="off",
                red=self._red,
                green=self._green,
                blue=self._blue,
                brightness=self._brightness,
            )
            self._start_apply(state, msg="RAM RGB turned off & saved")

        def _on_match_mobo_now_clicked(self) -> None:
            hint = LightingState(
                mode="sync-mobo",
                red=self._red,
                green=self._green,
                blue=self._blue,
                brightness=self._brightness,
                mobo_zone="all",
            )
            self._start_apply(hint, read_mobo_fresh=True)

        def _on_mobo_pick_color(self) -> None:
            col = QColorDialog.getColor(
                QColor(self._mobo_red, self._mobo_green, self._mobo_blue),
                self,
                "Choose Motherboard RGB Color",
            )
            if col.isValid():
                self._mobo_red, self._mobo_green, self._mobo_blue = col.red(), col.green(), col.blue()
                self._sync_controls_from_state()

        def _on_mobo_hex_committed(self) -> None:
            if self._syncing_ui:
                return
            try:
                r, g, b = parse_hex_color(self._mobo_hex_edit.text())
            except ValueError:
                self._sync_controls_from_state()
                self._feedback_lbl.setText("Invalid motherboard hex color — expected #RRGGBB")
                return
            self._mobo_red, self._mobo_green, self._mobo_blue = r, g, b
            self._sync_controls_from_state()

        def _on_mobo_level_changed(self, _idx: int) -> None:
            if self._syncing_ui:
                return
            lv = self._mobo_level_combo.currentData()
            if isinstance(lv, int) and 1 <= lv <= 5:
                self._mobo_level = lv

        def _start_mobo_apply(self, *, turn_off: bool) -> None:
            if self._busy or self._mobo_color is None or not self._mobo_color.writable:
                return
            save_flash = self._mobo_flash_chk.isChecked()
            sync_groups = list(self._groups) if (self._sync_mobo and self._groups) else []
            self._set_busy(True)
            self._feedback_lbl.setText(
                "Writing to motherboard flash…" if save_flash else "Applying volatile preview to motherboard…"
            )
            worker = MoboApplyWorker(
                turn_off=turn_off,
                red=self._mobo_red,
                green=self._mobo_green,
                blue=self._mobo_blue,
                level=self._mobo_level,
                save_flash=save_flash,
                sync_ram_groups=sync_groups,
                ram_brightness=self._brightness,
            )
            self._active_worker = worker
            worker.finished_signal.connect(self._on_mobo_apply_done)
            worker.start()

        def _on_mobo_apply_done(self, mobo, hw_state, msg: str, error) -> None:
            # Always uncheck flash save after an apply to prevent accidental extra flash writes
            self._mobo_flash_chk.setChecked(False)
            if error:
                self._set_busy(False)
                self._feedback_lbl.setText(f"Motherboard write failed: {error}")
                return

            if mobo is not None:
                self._mobo_color = mobo
                desc = (
                    "OFF"
                    if mobo.is_off
                    else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_level}/5 ({mobo.brightness_percent}%)"
                )
                self._mobo_info_lbl.setText(f"{mobo.device_name} • Global: {desc}")
                if not mobo.is_off:
                    self._mobo_red, self._mobo_green, self._mobo_blue = mobo.red, mobo.green, mobo.blue
                    if 1 <= mobo.brightness_level <= 5:
                        self._mobo_level = mobo.brightness_level
                if self._sync_mobo:
                    self._power_on = not mobo.is_off
                    self._red, self._green, self._blue = mobo.red, mobo.green, mobo.blue

            if hw_state is not None and self._groups:
                summary = " | ".join(g.summary() for g in self._groups)
                hw_desc = (
                    "OFF"
                    if hw_state.is_off
                    else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                )
                self._hw_label.setText(f"{summary}\nCurrent hardware: {hw_desc}")

            self._set_busy(False)
            self._feedback_lbl.setText(msg)

        def _on_mobo_apply_clicked(self) -> None:
            self._start_mobo_apply(turn_off=False)

        def _on_mobo_off_clicked(self) -> None:
            self._start_mobo_apply(turn_off=True)

    win = FuryMainWindow()

    # Start local single-instance activation server
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if server.listen(sock_name):
        def _on_new_conn() -> None:
            conn = server.nextPendingConnection()
            if conn is None:
                return
            if conn.waitForReadyRead(200):
                payload = bytes(conn.readAll())
                if b"SHOW" in payload:
                    win.bring_to_front()
            conn.close()
            conn.deleteLater()

        server.newConnection.connect(_on_new_conn)

    if not start_in_tray or not QSystemTrayIcon.isSystemTrayAvailable():
        win.show()

    rc = int(app.exec())
    server.close()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
