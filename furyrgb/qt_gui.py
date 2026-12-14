"""Native KDE/Qt6 desktop UI with System Tray (taskbar) icon for FuryRGB.

Uses Bazzite's preinstalled system `python3-pyside6` (Qt 6) — zero pip installs
or external third-party packages. Provides:
- Native KDE Plasma taskbar system tray icon (left-click opens/toggles UI,
  right-click offers quick Match Motherboard / Turn Off / Quit actions).
- Single-instance activation via user-private local socket.
- Simplified, spacious UI: clickable color swatches (click swatch to open the
  full color picker), flash-safe MSI 800-series motherboard controls (no RGB
  sliders), independent RAM brightness control, Login Restore & Tray toggles.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from .animations import ANIMATION_NAMES, ANIMATION_SHORT_LABELS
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
from .qt_editor import build_qt_animation_editor_tab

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
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMenu,
        QPushButton,
        QSlider,
        QSystemTrayIcon,
        QTabWidget,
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

        p.setBrush(QColor(22, 24, 30))
        p.setPen(QPen(QColor(70, 76, 90), 2))
        p.drawRoundedRect(QRectF(4, 4, 56, 56), 12, 12)

        bar_col = QColor(r, g, b) if lit else QColor(68, 72, 82)
        if lit:
            p.setBrush(QColor(r, g, b, 75))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(9, 13, 46, 14), 6, 6)
        p.setBrush(bar_col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(11, 16, 42, 8), 4, 4)

        p.setBrush(QColor(42, 46, 56))
        p.setPen(QPen(QColor(82, 90, 108), 1.5))
        p.drawRoundedRect(QRectF(11, 26, 42, 20), 4, 4)

        p.setBrush(QColor(216, 169, 62))
        p.setPen(Qt.PenStyle.NoPen)
        for x in (14, 20, 26, 35, 41, 47):
            p.drawRect(QRectF(x, 46, 3.5, 5))

        p.end()
        return QIcon(pm)

    class ColorSwatchButton(QPushButton):
        """Clickable rounded color swatch that opens the color picker directly."""

        def __init__(self, tooltip: str) -> None:
            super().__init__()
            self._color = QColor(126, 46, 18)
            self.setFixedSize(56, 28)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(tooltip)

        def set_rgb(self, r: int, g: int, b: int) -> None:
            self._color = QColor(r, g, b)
            self.update()

        def paintEvent(self, _event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            col = QColor(self._color)
            if not self.isEnabled():
                col.setAlpha(95)
            p.setBrush(col)
            border = QColor(255, 255, 255, 160 if self.underMouse() and self.isEnabled() else 85)
            p.setPen(QPen(border, 1.5))
            p.drawRoundedRect(QRectF(1.5, 1.5, self.width() - 3, self.height() - 3), 6, 6)
            p.end()

    class RamPreviewWidget(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setMinimumHeight(88)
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

            p.setBrush(QColor(26, 29, 36))
            p.setPen(QPen(QColor(60, 66, 78), 1))
            p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), 12, 12)

            pad_x = 24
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
            self.setMinimumSize(820, 780)
            self.resize(1058, 1012)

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
            self._pending_startup_animation: str | None = (
                saved.animation_name
                if (saved is not None and saved.mode == "animate" and saved.animation_name in ANIMATION_NAMES)
                else None
            )
            self._active_animation: str | None = None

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
            root.setContentsMargins(18, 14, 18, 14)
            root.setSpacing(12)

            # System & hardware compatibility header
            compat_lbl = QLabel(
                "For Bazzite & Linux  •  Kingston FURY Beast / Renegade DDR4 & DDR5 RGB  •  MSI 0db0:0076 (Report 0x50/0x51) Motherboard"
            )
            compat_lbl.setWordWrap(True)
            compat_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            compat_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            root.addWidget(compat_lbl)

            # Hardware status + Refresh row (shared across tabs)
            status_row = QHBoxLayout()
            self._hw_label = QLabel("Detecting Kingston FURY RAM & Motherboard…")
            self._hw_label.setWordWrap(True)
            self._hw_label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            status_row.addWidget(self._hw_label, 1)

            self._refresh_btn = QPushButton("Refresh")
            self._refresh_btn.setMinimumWidth(82)
            self._refresh_btn.clicked.connect(self._detect_async)
            status_row.addWidget(self._refresh_btn)
            root.addLayout(status_row)

            # Main tab container: Static & Sync | Animations & 2D Editor
            self._tabs = QTabWidget()
            root.addWidget(self._tabs, 1)

            static_tab = QWidget()
            static_root = QVBoxLayout(static_tab)
            static_root.setContentsMargins(10, 10, 10, 10)
            static_root.setSpacing(12)

            # Live RAM preview
            self._preview = RamPreviewWidget()
            static_root.addWidget(self._preview)

            # 1. Motherboard section (MSI 0db0:0076 Report 0x50 — flash-safe, no RGB sliders)
            self._mobo_box = QGroupBox("Motherboard (MSI 800-Series • Flash-Safe)")
            mobo_lay = QVBoxLayout(self._mobo_box)
            mobo_lay.setSpacing(10)

            self._mobo_info_lbl = QLabel("Reading MSI Mystic Light…")
            self._mobo_info_lbl.setWordWrap(True)
            self._mobo_info_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            mobo_lay.addWidget(self._mobo_info_lbl)

            mobo_row1 = QHBoxLayout()
            mobo_row1.setSpacing(10)
            mobo_row1.addWidget(QLabel("Color:"))

            self._mobo_swatch_btn = ColorSwatchButton("Click to pick motherboard RGB color")
            self._mobo_swatch_btn.clicked.connect(self._on_mobo_pick_color)
            mobo_row1.addWidget(self._mobo_swatch_btn)

            self._mobo_hex_edit = QLineEdit()
            self._mobo_hex_edit.setMaxLength(7)
            self._mobo_hex_edit.setFixedWidth(92)
            self._mobo_hex_edit.setPlaceholderText("#RRGGBB")
            self._mobo_hex_edit.editingFinished.connect(self._on_mobo_hex_committed)
            mobo_row1.addWidget(self._mobo_hex_edit)

            mobo_row1.addSpacing(8)
            mobo_row1.addWidget(QLabel("Brightness:"))
            self._mobo_level_combo = QComboBox()
            self._mobo_level_combo.setMinimumWidth(115)
            for lv in range(1, 6):
                self._mobo_level_combo.addItem(f"{lv}/5 ({lv * 20}%)", lv)
            self._mobo_level_combo.setCurrentIndex(3)
            self._mobo_level_combo.currentIndexChanged.connect(self._on_mobo_level_changed)
            mobo_row1.addWidget(self._mobo_level_combo)
            mobo_row1.addStretch(1)
            mobo_lay.addLayout(mobo_row1)

            mobo_row2 = QHBoxLayout()
            mobo_row2.setSpacing(10)
            self._mobo_flash_chk = QCheckBox("Save to Motherboard Flash (unchecked = temporary)")
            self._mobo_flash_chk.setChecked(False)
            self._mobo_flash_chk.setToolTip(
                "Unchecked = temporary preview until power-off (zero flash wear).\n"
                "Check only when ready to persist permanently to motherboard NVRAM."
            )
            mobo_row2.addWidget(self._mobo_flash_chk, 1)

            self._mobo_off_btn = QPushButton("Off")
            self._mobo_off_btn.setMinimumWidth(64)
            self._mobo_off_btn.clicked.connect(self._on_mobo_off_clicked)
            mobo_row2.addWidget(self._mobo_off_btn)

            self._mobo_apply_btn = QPushButton("Apply")
            self._mobo_apply_btn.setMinimumWidth(82)
            self._mobo_apply_btn.clicked.connect(self._on_mobo_apply_clicked)
            mobo_row2.addWidget(self._mobo_apply_btn)
            mobo_lay.addLayout(mobo_row2)

            static_root.addWidget(self._mobo_box)

            # 2. Kingston FURY RAM section (simplified: click swatch for picker + presets + brightness)
            ram_box = QGroupBox("Kingston FURY RAM")
            ram_lay = QVBoxLayout(ram_box)
            ram_lay.setSpacing(10)

            self._mobo_chk = QCheckBox("Match Motherboard Color")
            self._mobo_chk.toggled.connect(self._on_sync_mobo_toggled)
            ram_lay.addWidget(self._mobo_chk)

            ram_color_row = QHBoxLayout()
            ram_color_row.setSpacing(8)
            ram_color_row.addWidget(QLabel("Color:"))

            self._ram_swatch_btn = ColorSwatchButton("Click to pick RAM RGB color")
            self._ram_swatch_btn.clicked.connect(self._on_pick_color)
            ram_color_row.addWidget(self._ram_swatch_btn)

            self._hex_edit = QLineEdit()
            self._hex_edit.setMaxLength(7)
            self._hex_edit.setFixedWidth(92)
            self._hex_edit.setPlaceholderText("#RRGGBB")
            self._hex_edit.editingFinished.connect(self._on_hex_committed)
            ram_color_row.addWidget(self._hex_edit)

            ram_color_row.addSpacing(8)
            self._preset_buttons: list[QPushButton] = []
            for name, pr, pg, pb in PRESET_SWATCHES:
                btn = QPushButton()
                btn.setToolTip(f"{name} ({format_hex_color(pr, pg, pb)})")
                btn.setFixedSize(QSize(24, 24))
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                pm = QPixmap(18, 18)
                pm.fill(Qt.GlobalColor.transparent)
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.setBrush(QColor(pr, pg, pb))
                p.setPen(QPen(QColor(255, 255, 255, 95), 1))
                p.drawEllipse(1, 1, 16, 16)
                p.end()
                btn.setIcon(QIcon(pm))
                btn.setIconSize(QSize(18, 18))
                btn.setFlat(True)
                btn.clicked.connect(self._make_preset_handler(pr, pg, pb))
                ram_color_row.addWidget(btn)
                self._preset_buttons.append(btn)
            ram_color_row.addStretch(1)
            ram_lay.addLayout(ram_color_row)

            # Brightness slider (stays controllable even while Match Motherboard is checked)
            br_row = QHBoxLayout()
            br_row.setSpacing(10)
            br_row.addWidget(QLabel("Brightness:"))
            self._br_slider = QSlider(Qt.Orientation.Horizontal)
            self._br_slider.setRange(0, 100)
            self._br_slider.valueChanged.connect(self._on_brightness_changed)
            br_row.addWidget(self._br_slider, 1)
            self._br_lbl = QLabel("80%")
            self._br_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self._br_lbl.setFixedWidth(44)
            br_row.addWidget(self._br_lbl)
            ram_lay.addLayout(br_row)

            ram_btn_row = QHBoxLayout()
            ram_btn_row.setSpacing(10)
            self._off_btn = QPushButton("RAM Off")
            self._off_btn.setMinimumWidth(86)
            self._off_btn.clicked.connect(self._on_turn_off_clicked)
            ram_btn_row.addWidget(self._off_btn)
            ram_btn_row.addStretch(1)

            self._apply_btn = QPushButton("Apply && Save RAM")
            self._apply_btn.setDefault(True)
            self._apply_btn.setMinimumWidth(140)
            self._apply_btn.clicked.connect(self._on_apply_clicked)
            ram_btn_row.addWidget(self._apply_btn)
            ram_lay.addLayout(ram_btn_row)

            static_root.addWidget(ram_box)

            # 3. Startup & Taskbar group (escaped && so Qt displays literal &)
            startup_box = QGroupBox("Startup && Taskbar")
            startup_lay = QVBoxLayout(startup_box)
            startup_lay.setSpacing(6)
            self._autostart_chk = QCheckBox("Restore saved RAM setting / Motherboard sync on login")
            self._autostart_chk.setChecked(is_autostart_enabled())
            self._autostart_chk.toggled.connect(self._on_autostart_toggled)
            startup_lay.addWidget(self._autostart_chk)

            self._tray_autostart_chk = QCheckBox("Start FuryRGB icon in taskbar tray on login")
            self._tray_autostart_chk.setChecked(is_tray_autostart_enabled())
            self._tray_autostart_chk.toggled.connect(self._on_tray_autostart_toggled)
            startup_lay.addWidget(self._tray_autostart_chk)
            static_root.addWidget(startup_box)
            static_root.addStretch(1)

            self._tabs.addTab(static_tab, "Static && Sync")

            # Tab 2: Animations & Mini 2D LED Layout Editor
            self._anim_tab = build_qt_animation_editor_tab(
                on_feedback=self._set_feedback_text,
                on_restore_static=self._restore_ram_after_animation,
                on_animation_started=self._on_animation_started,
            )
            self._tabs.addTab(self._anim_tab, "Animations && 2D Map")

            # Feedback footer + Quit button
            line = QFrame()
            line.setFrameShape(QFrame.Shape.HLine)
            line.setFrameShadow(QFrame.Shadow.Sunken)
            root.addWidget(line)

            footer_row = QHBoxLayout()
            self._feedback_lbl = QLabel("")
            self._feedback_lbl.setWordWrap(True)
            self._feedback_lbl.setStyleSheet("font-size: 11px;")
            footer_row.addWidget(self._feedback_lbl, 1)

            self._quit_btn = QPushButton("Quit")
            self._quit_btn.setMinimumWidth(68)
            self._quit_btn.setToolTip("Quit FuryRGB completely (including system tray)")
            self._quit_btn.clicked.connect(self._quit_app)
            footer_row.addWidget(self._quit_btn)
            root.addLayout(footer_row)

        def _set_feedback_text(self, text: str) -> None:
            self._feedback_lbl.setText(text)

        def _on_animation_started(self, effect: str) -> None:
            self._active_animation = effect
            state = LightingState(
                mode="animate",
                red=self._red,
                green=self._green,
                blue=self._blue,
                brightness=self._brightness,
                mobo_zone="all",
                animation_name=effect,
            )
            try:
                save_config(state)
            except (OSError, ValueError):
                pass
            label = ANIMATION_SHORT_LABELS.get(effect, effect)
            self._tray.setToolTip(f"FuryRGB — {label}")

        def _restore_ram_after_animation(self) -> None:
            self._active_animation = None
            mode = "off" if (not self._power_on or self._brightness == 0) else ("sync-mobo" if self._sync_mobo else "static")
            state = LightingState(
                mode=mode,
                red=self._red,
                green=self._green,
                blue=self._blue,
                brightness=self._brightness,
                mobo_zone="all",
            )
            if not self._groups or self._busy:
                try:
                    save_config(state)
                except (OSError, ValueError):
                    pass
                self._sync_controls_from_state()
                return
            self._start_apply(state, msg="Stopped animation and restored saved lighting")

        def _build_tray(self) -> None:
            self._tray = QSystemTrayIcon(self)
            self._tray.activated.connect(self._on_tray_activated)

            self._tray_menu = QMenu(self)
            menu = self._tray_menu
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

            anim_menu = menu.addMenu("Animations")
            self._anim_tray_actions: list[QAction] = []
            for effect_key in ANIMATION_NAMES:
                label = ANIMATION_SHORT_LABELS.get(effect_key, effect_key.title())
                act = QAction(label, self)
                act.triggered.connect(lambda _checked=False, k=effect_key: self._anim_tab.start_animation(k))
                anim_menu.addAction(act)
                self._anim_tray_actions.append(act)

            anim_menu.addSeparator()
            self._act_stop_anim = QAction("Stop Animation", self)
            self._act_stop_anim.triggered.connect(
                lambda: self._anim_tab.stop_animation(restore_mobo=True, restore_static=True)
            )
            anim_menu.addAction(self._act_stop_anim)

            menu.addSeparator()

            self._act_tray_stop = QAction("Stop Animation", self)
            self._act_tray_stop.triggered.connect(
                lambda: self._anim_tab.stop_animation(restore_mobo=True, restore_static=True)
            )
            menu.addAction(self._act_tray_stop)

            act_quit = QAction("Exit / Quit FuryRGB", self)
            act_quit.triggered.connect(self._quit_app)
            menu.addAction(act_quit)

            self._tray.setContextMenu(menu)
            lit = self._power_on and self._brightness > 0 and bool(self._red or self._green or self._blue)
            self._tray.setIcon(make_ram_icon(self._red, self._green, self._blue, lit))
            if QSystemTrayIcon.isSystemTrayAvailable():
                self._tray.show()

        def contextMenuEvent(self, event) -> None:
            menu = QMenu(self)

            act_stop = QAction("Stop Animation", self)
            act_stop.setEnabled(self._anim_tab.is_animating())
            act_stop.triggered.connect(
                lambda: self._anim_tab.stop_animation(restore_mobo=True, restore_static=True)
            )
            menu.addAction(act_stop)

            if QSystemTrayIcon.isSystemTrayAvailable() and self._tray.isVisible():
                act_hide = QAction("Hide to Tray", self)
                act_hide.triggered.connect(self.hide)
                menu.addAction(act_hide)

            menu.addSeparator()

            act_exit = QAction("Exit / Quit FuryRGB", self)
            act_exit.triggered.connect(self._quit_app)
            menu.addAction(act_exit)

            menu.exec(event.globalPos())

        def _quit_app(self) -> None:
            self._anim_tab.stop_animation(restore_mobo=True, restore_static=False)
            self._tray.hide()
            QApplication.quit()

        def bring_to_front(self) -> None:
            self.showNormal()
            self.raise_()
            self.activateWindow()

        def closeEvent(self, event) -> None:
            if QSystemTrayIcon.isSystemTrayAvailable() and self._tray.isVisible():
                event.ignore()
                self.hide()
            else:
                self._anim_tab.stop_animation(restore_mobo=True, restore_static=False)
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
                self._mobo_chk.setChecked(self._sync_mobo and self._power_on)
                self._br_slider.setValue(self._brightness)
                self._br_lbl.setText(f"{self._brightness}%")
                self._hex_edit.setText(format_hex_color(self._red, self._green, self._blue))
                self._ram_swatch_btn.set_rgb(self._red, self._green, self._blue)

                manual_color_ok = not self._sync_mobo and not self._busy
                for w in (self._hex_edit, self._ram_swatch_btn, *self._preset_buttons):
                    w.setEnabled(manual_color_ok)
                self._br_slider.setEnabled(not self._busy)

                has_mobo = self._mobo_color is not None
                mobo_writable = bool(self._mobo_color is not None and self._mobo_color.writable)
                has_ram = bool(self._groups)
                self._mobo_chk.setEnabled(has_mobo and not self._busy)
                self._act_mobo.setEnabled(has_ram and has_mobo and not self._busy)
                self._apply_btn.setEnabled(has_ram and not self._busy)
                self._off_btn.setEnabled(has_ram and not self._busy)
                self._act_off.setEnabled(has_ram and not self._busy)
                self._refresh_btn.setEnabled(not self._busy)

                self._mobo_hex_edit.setText(format_hex_color(self._mobo_red, self._mobo_green, self._mobo_blue))
                self._mobo_swatch_btn.set_rgb(self._mobo_red, self._mobo_green, self._mobo_blue)
                self._mobo_level_combo.setCurrentIndex(max(0, min(4, self._mobo_level - 1)))

                self._mobo_box.setVisible(has_mobo)
                for mw in (
                    self._mobo_hex_edit,
                    self._mobo_swatch_btn,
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
            if self._active_animation is not None:
                tooltip_state = ANIMATION_SHORT_LABELS.get(self._active_animation, self._active_animation)
            else:
                tooltip_state = "OFF" if not lit else f"{format_hex_color(self._red, self._green, self._blue)} @ {self._brightness}%"
            self._tray.setToolTip(f"FuryRGB — {tooltip_state}")

        def _set_busy(self, busy: bool) -> None:
            self._busy = busy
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
                if self._brightness == 0 and not self._mobo_color.is_off:
                    self._brightness = self._mobo_color.brightness_percent
            self._sync_controls_from_state()

        def _on_pick_color(self) -> None:
            col = QColorDialog.getColor(QColor(self._red, self._green, self._blue), self, "Choose RAM RGB Color")
            if col.isValid():
                self._power_on = True
                self._sync_mobo = False
                self._red, self._green, self._blue = col.red(), col.green(), col.blue()
                if self._brightness == 0:
                    self._brightness = 70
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
            self._power_on = True
            self._red, self._green, self._blue = r, g, b
            self._sync_controls_from_state()

        def _on_brightness_changed(self) -> None:
            if self._syncing_ui:
                return
            self._brightness = self._br_slider.value()
            if self._brightness > 0:
                self._power_on = True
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
            self._anim_tab.stop_animation(restore_mobo=True, restore_static=False)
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
                    self._power_on = not mobo_color.is_off
                    self._red = mobo_color.red
                    self._green = mobo_color.green
                    self._blue = mobo_color.blue
                    if self._brightness == 0 and not mobo_color.is_off:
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
                    self._hw_label.setText(f"{summary}\nCurrent RAM hardware: {hw_desc}")
                else:
                    self._hw_label.setText(summary)

            self._anim_tab.set_hardware(self._groups, self._mobo_color)
            self._set_busy(False)

            if self._pending_startup_animation is not None:
                startup_anim = self._pending_startup_animation
                self._pending_startup_animation = None
                has_any_hw = bool(self._groups) or bool(
                    self._mobo_color is not None and self._mobo_color.direct_writable
                )
                if has_any_hw:
                    self._anim_tab.start_animation(startup_anim)

        def _start_apply(self, state: LightingState | None, *, read_mobo_fresh: bool = False, msg: str = "") -> None:
            if self._busy or not self._groups:
                return
            self._active_animation = None
            self._anim_tab.stop_animation(restore_mobo=read_mobo_fresh, restore_static=False)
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
                desc = (
                    "OFF"
                    if mobo.is_off
                    else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_level}/5 ({mobo.brightness_percent}%)"
                )
                self._mobo_info_lbl.setText(f"{mobo.device_name} • Global: {desc}")

            if hw_state is not None and self._groups:
                summary = " | ".join(g.summary() for g in self._groups)
                hw_desc = (
                    "OFF"
                    if hw_state.is_off
                    else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                )
                self._hw_label.setText(f"{summary}\nCurrent RAM hardware: {hw_desc}")

            self._set_busy(False)
            self._feedback_lbl.setText(msg)

        def _on_apply_clicked(self) -> None:
            if not self._power_on or self._brightness == 0:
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
                msg = f"Applied RAM {state.hex_color} @ {state.brightness}% & saved"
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
            self._anim_tab.stop_animation(restore_mobo=False, restore_static=False)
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
                self._hw_label.setText(f"{summary}\nCurrent RAM hardware: {hw_desc}")

            self._set_busy(False)
            self._feedback_lbl.setText(msg)

        def _on_mobo_apply_clicked(self) -> None:
            self._start_mobo_apply(turn_off=False)

        def _on_mobo_off_clicked(self) -> None:
            self._start_mobo_apply(turn_off=True)

    win = FuryMainWindow()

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
