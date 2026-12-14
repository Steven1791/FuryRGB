"""Qt6 (PySide6) Mini 2D LED Layout Editor & Animation Studio widget for FuryRGB.

Lets users:
- Inspect all Kingston FURY RAM LEDs and MSI Mystic Light ARGB header LEDs on a 2D canvas.
- Click any light (or step Prev/Next) and Pulse it live on hardware to see where it physically is.
- Move individual lights (or whole channels) Up / Down / Left / Right via buttons, arrow keys / WASD, or drag-and-drop.
- Arrange channels quickly (Column, Row, Ring, Flip Order) and resize motherboard ARGB header LED counts.
- Run 2D spatial XMAS and Matrix Digital Rain animations synchronized across RAM + Motherboard ARGB.
"""

from __future__ import annotations

import math
import threading
from typing import Callable

from .animations import ANIMATION_LABELS, ANIMATION_NAMES, ANIMATION_SHORT_LABELS, RGB
from .animator import AnimationRunner
from .detect import FuryDeviceGroup
from .layout import (
    LedLayout,
    LightNode,
    MOBO_ZONE_LABELS,
    build_default_layout,
    load_layout,
    merge_layout_with_hardware,
    save_layout,
)
from .motherboard import MAX_DIRECT_LEDS_PER_ZONE, MotherboardColor

# Distinct visual accent colors per channel when idle (not animating)
_CHANNEL_ACCENTS: tuple[tuple[int, int, int], ...] = (
    (255, 160, 48),   # Amber
    (255, 96, 56),    # Coral
    (48, 210, 255),   # Cyan
    (168, 110, 255),  # Violet
    (46, 224, 130),   # Emerald
    (255, 105, 180),  # Pink
    (255, 220, 72),   # Gold
)


def _channel_display_name(channel_key: str) -> str:
    if channel_key.startswith("ram:"):
        return f"RAM {channel_key.split(':', 1)[1]}"
    if channel_key.startswith("mobo:"):
        zone = channel_key.split(":", 1)[1]
        return f"Mobo {MOBO_ZONE_LABELS.get(zone, zone.upper())}"
    return channel_key


def build_qt_animation_editor_tab(
    *,
    on_feedback: Callable[[str], None],
    on_restore_static: Callable[[], None],
    on_animation_started: Callable[[str], None] | None = None,
):
    """Create and return the QWidget tab implementing the 2D LED Editor & Animation Studio.

    Imports PySide6 lazily inside this factory so non-Qt environments (CLI, GTK4, unit tests)
    never require PySide6 at import time.
    """
    from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
    from PySide6.QtGui import QColor, QPainter, QPen, QRadialGradient
    from PySide6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QGridLayout,
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QPushButton,
        QSlider,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )

    class Led2DCanvasWidget(QWidget):
        """Interactive 2D PC-case grid showing LED positions, live animation colors, drag & keyboard move."""

        node_selected = Signal(str)
        node_moved = Signal(str, int, int)
        nudge_requested = Signal(int, int, bool)  # dx, dy, whole_channel (when grabbed)
        navigate_requested = Signal(int, int)     # dx, dy (when browsing / not grabbed)
        grab_toggle_requested = Signal()          # Space: grab / release LED
        grab_release_requested = Signal()         # Esc: release LED
        pulse_toggle_requested = Signal()         # P: toggle pulse
        step_requested = Signal(int)              # [ / ]: prev / next LED by index

        def __init__(self) -> None:
            super().__init__()
            self.setMinimumSize(480, 360)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.setMouseTracking(True)

            self._layout_model: LedLayout = LedLayout()
            self._selected_id: str | None = None
            self._grabbed: bool = False
            self._live_frame: dict[str, RGB] | None = None
            self._dragging: bool = False
            self._drag_last_cell: tuple[int, int] | None = None
            self._whole_channel_mode: bool = False

        def set_layout_model(self, layout: LedLayout) -> None:
            self._layout_model = layout
            self.update()

        def set_selected_id(self, node_id: str | None) -> None:
            self._selected_id = node_id
            self.update()

        def set_grabbed(self, grabbed: bool) -> None:
            self._grabbed = bool(grabbed)
            self.update()

        def set_live_frame(self, frame: dict[str, RGB] | None) -> None:
            self._live_frame = frame
            self.update()

        def set_whole_channel_mode(self, enabled: bool) -> None:
            self._whole_channel_mode = enabled

        def _grid_geometry(self) -> tuple[float, float, float, float, float]:
            pad_left = 26.0
            pad_right = 18.0
            pad_top = 24.0
            pad_bottom = 32.0
            avail_w = max(80.0, self.width() - pad_left - pad_right)
            avail_h = max(80.0, self.height() - pad_top - pad_bottom)
            gw = max(1, self._layout_model.grid_width)
            gh = max(1, self._layout_model.grid_height)
            cell = min(avail_w / gw, avail_h / gh)
            total_w = cell * gw
            total_h = cell * gh
            origin_x = pad_left + (avail_w - total_w) / 2.0
            origin_y = pad_top + (avail_h - total_h) / 2.0
            return origin_x, origin_y, cell, total_w, total_h

        def _cell_center(self, gx: int, gy: int) -> QPointF:
            ox, oy, cell, _tw, _th = self._grid_geometry()
            return QPointF(ox + (gx + 0.5) * cell, oy + (gy + 0.5) * cell)

        def _pos_to_cell(self, px: float, py: float) -> tuple[int, int]:
            ox, oy, cell, _tw, _th = self._grid_geometry()
            gx = int(math.floor((px - ox) / max(1.0, cell)))
            gy = int(math.floor((py - oy) / max(1.0, cell)))
            gx = max(0, min(self._layout_model.grid_width - 1, gx))
            gy = max(0, min(self._layout_model.grid_height - 1, gy))
            return gx, gy

        def _hit_test(self, px: float, py: float) -> LightNode | None:
            _ox, _oy, cell, _tw, _th = self._grid_geometry()
            max_dist = max(10.0, cell * 0.72)
            best: LightNode | None = None
            best_d2 = max_dist * max_dist
            for node in self._layout_model.nodes:
                c = self._cell_center(node.x, node.y)
                d2 = (c.x() - px) ** 2 + (c.y() - py) ** 2
                if d2 <= best_d2:
                    best_d2 = d2
                    best = node
            return best

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self.setFocus()
                pos = event.position()
                hit = self._hit_test(pos.x(), pos.y())
                if hit is not None:
                    self._selected_id = hit.id
                    self._dragging = True
                    self._drag_last_cell = (hit.x, hit.y)
                    self.node_selected.emit(hit.id)
                    self.update()
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event) -> None:
            if self._dragging and self._selected_id is not None:
                pos = event.position()
                gx, gy = self._pos_to_cell(pos.x(), pos.y())
                if self._drag_last_cell != (gx, gy):
                    if self._whole_channel_mode and self._drag_last_cell is not None:
                        dx = gx - self._drag_last_cell[0]
                        dy = gy - self._drag_last_cell[1]
                        self._drag_last_cell = (gx, gy)
                        self.nudge_requested.emit(dx, dy, True)
                    else:
                        self._drag_last_cell = (gx, gy)
                        self.node_moved.emit(self._selected_id, gx, gy)
            super().mouseMoveEvent(event)

        def mouseReleaseEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._dragging = False
                self._drag_last_cell = None
            super().mouseReleaseEvent(event)

        def keyPressEvent(self, event) -> None:
            key = event.key()
            whole = self._whole_channel_mode or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            dir_map = {
                Qt.Key.Key_Up: (0, -1),
                Qt.Key.Key_W: (0, -1),
                Qt.Key.Key_Down: (0, 1),
                Qt.Key.Key_S: (0, 1),
                Qt.Key.Key_Left: (-1, 0),
                Qt.Key.Key_A: (-1, 0),
                Qt.Key.Key_Right: (1, 0),
                Qt.Key.Key_D: (1, 0),
            }
            if key in dir_map:
                dx, dy = dir_map[key]
                if self._grabbed:
                    self.nudge_requested.emit(dx, dy, whole)
                else:
                    self.navigate_requested.emit(dx, dy)
                event.accept()
                return
            if key == Qt.Key.Key_Space:
                self.grab_toggle_requested.emit()
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                self.grab_release_requested.emit()
                event.accept()
                return
            if key == Qt.Key.Key_P:
                self.pulse_toggle_requested.emit()
                event.accept()
                return
            if key == Qt.Key.Key_BracketLeft:
                self.step_requested.emit(-1)
                event.accept()
                return
            if key == Qt.Key.Key_BracketRight:
                self.step_requested.emit(1)
                event.accept()
                return
            super().keyPressEvent(event)

        def paintEvent(self, _event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = self.width(), self.height()

            # Dark PC case backdrop
            p.setBrush(QColor(20, 23, 30))
            p.setPen(QPen(QColor(64, 72, 88), 1.2))
            p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), 10, 10)

            ox, oy, cell, tw, th = self._grid_geometry()
            gw = self._layout_model.grid_width
            gh = self._layout_model.grid_height

            # Grid interior
            p.setBrush(QColor(14, 16, 22))
            p.setPen(QPen(QColor(46, 52, 66), 1))
            p.drawRect(QRectF(ox, oy, tw, th))

            # Subtle grid lines
            grid_pen = QPen(QColor(34, 40, 52), 1)
            p.setPen(grid_pen)
            for gx in range(1, gw):
                x = ox + gx * cell
                p.drawLine(QPointF(x, oy), QPointF(x, oy + th))
            for gy in range(1, gh):
                y = oy + gy * cell
                p.drawLine(QPointF(ox, y), QPointF(ox + tw, y))

            # Edge labels
            p.setPen(QColor(150, 160, 180, 160))
            font = p.font()
            font.setPointSize(8)
            font.setBold(True)
            p.setFont(font)
            p.drawText(QRectF(ox, 4, tw, 18), Qt.AlignmentFlag.AlignCenter, "TOP (PC Case View)")

            # Assign accent color per channel
            channels = self._layout_model.channels()
            ch_accent: dict[str, tuple[int, int, int]] = {
                ck: _CHANNEL_ACCENTS[i % len(_CHANNEL_ACCENTS)]
                for i, ck in enumerate(channels)
            }

            # Draw faint chain connectors between consecutive LEDs of each channel
            for ck in channels:
                members = self._layout_model.nodes_in_channel(ck)
                if len(members) < 2:
                    continue
                ar, ag, ab = ch_accent[ck]
                p.setPen(QPen(QColor(ar, ag, ab, 60), 1.4))
                for a, b in zip(members, members[1:]):
                    p.drawLine(self._cell_center(a.x, a.y), self._cell_center(b.x, b.y))

            # Draw crosshair guides for selected light
            selected_node = (
                self._layout_model.node_by_id(self._selected_id)
                if self._selected_id is not None
                else None
            )
            if selected_node is not None:
                sc = self._cell_center(selected_node.x, selected_node.y)
                if self._grabbed:
                    guide_pen = QPen(QColor(255, 212, 64, 95), 1.2)
                else:
                    guide_pen = QPen(QColor(80, 215, 255, 65), 1, Qt.PenStyle.DashLine)
                p.setPen(guide_pen)
                p.drawLine(QPointF(sc.x(), oy), QPointF(sc.x(), oy + th))
                p.drawLine(QPointF(ox, sc.y()), QPointF(ox + tw, sc.y()))

            # Draw LED nodes
            radius = max(4.5, min(11.0, cell * 0.36))
            for node in self._layout_model.nodes:
                center = self._cell_center(node.x, node.y)
                ar, ag, ab = ch_accent.get(node.channel_key, (180, 190, 210))

                if self._live_frame is not None:
                    r, g, b = self._live_frame.get(node.id, (0, 0, 0))
                    is_lit = (r + g + b) > 12
                else:
                    r, g, b = (ar, ag, ab) if node.enabled else (55, 60, 72)
                    is_lit = node.enabled

                if is_lit:
                    glow_r = radius * 2.1
                    grad = QRadialGradient(center, glow_r)
                    grad.setColorAt(0.0, QColor(r, g, b, 150))
                    grad.setColorAt(1.0, QColor(r, g, b, 0))
                    p.setBrush(grad)
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawEllipse(center, glow_r, glow_r)

                if node.enabled:
                    fill_col = QColor(r, g, b) if (self._live_frame is None or is_lit) else QColor(28, 32, 40)
                    p.setBrush(fill_col)
                    border_col = QColor(ar, ag, ab, 190) if self._live_frame is None else QColor(255, 255, 255, 70)
                    p.setPen(QPen(border_col, 1.2))
                else:
                    p.setBrush(QColor(24, 27, 34))
                    p.setPen(QPen(QColor(110, 118, 134, 120), 1.0, Qt.PenStyle.DashLine))
                p.drawEllipse(center, radius, radius)

                if selected_node is not None and node.id == selected_node.id:
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    if self._grabbed:
                        p.setPen(QPen(QColor(255, 255, 255, 245), 2.0))
                        p.drawEllipse(center, radius + 2.6, radius + 2.6)
                        p.setPen(QPen(QColor(255, 210, 50, 245), 2.4))
                        p.drawEllipse(center, radius + 5.2, radius + 5.2)
                    else:
                        p.setPen(QPen(QColor(90, 225, 255, 235), 2.0, Qt.PenStyle.DashLine))
                        p.drawEllipse(center, radius + 3.6, radius + 3.6)

            # Footer status inside canvas
            if selected_node is not None:
                if self._grabbed:
                    status_text = (
                        f"GRABBED: {selected_node.label} ({selected_node.x}, {selected_node.y})"
                        f"  •  Arrows/WASD: move LED  •  Space: drop  •  P: pulse"
                    )
                else:
                    status_text = (
                        f"Focus: {selected_node.label} ({selected_node.x}, {selected_node.y})"
                        f"  •  Space: select & move  •  Arrows/WASD: next LED  •  P: pulse"
                    )
            else:
                status_text = "Click canvas, use Arrows to pick LED, Space to select/move, P to pulse"
            p.setPen(QColor(255, 225, 110, 235) if self._grabbed else QColor(215, 224, 240, 210))
            font.setPointSize(8)
            font.setBold(False)
            p.setFont(font)
            p.drawText(
                QRectF(12, h - 24, w - 24, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                status_text,
            )
            p.end()

    class AnimationEditorTab(QWidget):
        """Complete 2D LED Editor & Spatial Animation Studio tab."""

        def __init__(self) -> None:
            super().__init__()
            self._groups: list[FuryDeviceGroup] = []
            self._mobo_color: MotherboardColor | None = None
            self._layout: LedLayout = LedLayout()
            self._selected_id: str | None = None
            self._grabbed: bool = False
            self._syncing = False

            self._runner: AnimationRunner | None = None
            self._active_mode: str | None = None  # None | <effect> | "pulse"
            self._frame_lock = threading.Lock()
            self._latest_frame: dict[str, RGB] | None = None
            self._pending_error: str | None = None

            self._build_ui()

            # 25 FPS UI timer pulling latest rendered frame safely onto Qt main thread
            self._ui_timer = QTimer(self)
            self._ui_timer.setInterval(40)
            self._ui_timer.timeout.connect(self._on_ui_tick)
            self._ui_timer.start()

        def _build_ui(self) -> None:
            root = QVBoxLayout(self)
            root.setContentsMargins(10, 10, 10, 10)
            root.setSpacing(10)

            # 1. Animation Playback Controls
            anim_box = QGroupBox("2D Spatial Animations")
            anim_lay = QVBoxLayout(anim_box)
            anim_lay.setSpacing(8)

            row1 = QHBoxLayout()
            row1.setSpacing(8)
            btn_grid = QGridLayout()
            btn_grid.setSpacing(6)
            self._anim_buttons: dict[str, QPushButton] = {}
            for idx, effect_key in enumerate(ANIMATION_NAMES):
                btn = QPushButton(ANIMATION_SHORT_LABELS.get(effect_key, effect_key.title()))
                btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                btn.setCheckable(True)
                btn.setMinimumWidth(82)
                btn.setToolTip(ANIMATION_LABELS.get(effect_key, effect_key))
                btn.clicked.connect(self._make_anim_handler(effect_key))
                btn_grid.addWidget(btn, idx // 4, idx % 4)
                self._anim_buttons[effect_key] = btn
            row1.addLayout(btn_grid, 1)

            self._stop_btn = QPushButton("Stop && Restore")
            self._stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._stop_btn.setMinimumWidth(116)
            self._stop_btn.clicked.connect(self._on_stop_clicked)
            row1.addWidget(self._stop_btn)
            anim_lay.addLayout(row1)

            row2 = QHBoxLayout()
            row2.setSpacing(8)
            self._use_ram_chk = QCheckBox("RAM")
            self._use_ram_chk.setChecked(True)
            self._use_ram_chk.toggled.connect(self._on_target_toggled)
            row2.addWidget(self._use_ram_chk)

            self._use_mobo_chk = QCheckBox("Motherboard ARGB")
            self._use_mobo_chk.setChecked(True)
            self._use_mobo_chk.toggled.connect(self._on_target_toggled)
            row2.addWidget(self._use_mobo_chk)

            row2.addSpacing(10)
            row2.addWidget(QLabel("Speed:"))
            self._speed_slider = QSlider(Qt.Orientation.Horizontal)
            self._speed_slider.setRange(20, 300)
            self._speed_slider.setValue(100)
            self._speed_slider.valueChanged.connect(self._on_params_changed)
            row2.addWidget(self._speed_slider, 1)
            self._speed_lbl = QLabel("1.0x")
            self._speed_lbl.setFixedWidth(38)
            row2.addWidget(self._speed_lbl)

            row2.addSpacing(10)
            row2.addWidget(QLabel("Master:"))
            self._br_slider = QSlider(Qt.Orientation.Horizontal)
            self._br_slider.setRange(5, 100)
            self._br_slider.setValue(80)
            self._br_slider.setToolTip("Master brightness multiplier across all RGB units")
            self._br_slider.valueChanged.connect(self._on_params_changed)
            row2.addWidget(self._br_slider, 1)
            self._br_lbl = QLabel("80%")
            self._br_lbl.setFixedWidth(38)
            row2.addWidget(self._br_lbl)
            anim_lay.addLayout(row2)

            root.addWidget(anim_box)

            # 2. Mini 2D LED Layout Editor (Canvas + Controls)
            editor_box = QGroupBox("Mini 2D Light Map Editor (Pulse to Locate, Move Up / Down / Left / Right)")
            editor_lay = QHBoxLayout(editor_box)
            editor_lay.setSpacing(12)

            self._canvas = Led2DCanvasWidget()
            self._canvas.node_selected.connect(self._on_canvas_node_selected)
            self._canvas.node_moved.connect(self._on_canvas_node_moved)
            self._canvas.nudge_requested.connect(self._on_nudge)
            self._canvas.navigate_requested.connect(self._on_navigate)
            self._canvas.grab_toggle_requested.connect(self._on_grab_toggle)
            self._canvas.grab_release_requested.connect(lambda: self._set_grabbed(False))
            self._canvas.pulse_toggle_requested.connect(self._on_toggle_pulse)
            self._canvas.step_requested.connect(self._step_selection)
            editor_lay.addWidget(self._canvas, 3)

            # Right control column
            ctrl_col = QVBoxLayout()
            ctrl_col.setSpacing(8)

            # Channel & Light selection
            sel_grid = QGridLayout()
            sel_grid.setSpacing(6)
            sel_grid.addWidget(QLabel("Channel:"), 0, 0)
            self._channel_combo = QComboBox()
            self._channel_combo.currentIndexChanged.connect(self._on_channel_filter_changed)
            sel_grid.addWidget(self._channel_combo, 0, 1)

            sel_grid.addWidget(QLabel("Light:"), 1, 0)
            self._light_combo = QComboBox()
            self._light_combo.currentIndexChanged.connect(self._on_light_combo_changed)
            sel_grid.addWidget(self._light_combo, 1, 1)
            ctrl_col.addLayout(sel_grid)

            nav_row = QHBoxLayout()
            nav_row.setSpacing(6)
            self._prev_btn = QPushButton("◀ Prev")
            self._prev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._prev_btn.clicked.connect(lambda: self._step_selection(-1))
            nav_row.addWidget(self._prev_btn)

            self._next_btn = QPushButton("Next ▶")
            self._next_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._next_btn.clicked.connect(lambda: self._step_selection(1))
            nav_row.addWidget(self._next_btn)

            self._enabled_chk = QCheckBox("Enabled")
            self._enabled_chk.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._enabled_chk.setChecked(True)
            self._enabled_chk.toggled.connect(self._on_enabled_toggled)
            nav_row.addWidget(self._enabled_chk)
            ctrl_col.addLayout(nav_row)

            # Pulse test controls
            self._pulse_btn = QPushButton("Pulse Selected Light")
            self._pulse_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._pulse_btn.setCheckable(True)
            self._pulse_btn.setToolTip("Pulse this physical light on your PC hardware so you can locate it (shortcut: P)")
            self._pulse_btn.clicked.connect(self._on_toggle_pulse)
            ctrl_col.addWidget(self._pulse_btn)

            self._auto_pulse_chk = QCheckBox("Auto-pulse when selecting / stepping")
            self._auto_pulse_chk.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._auto_pulse_chk.setChecked(False)
            ctrl_col.addWidget(self._auto_pulse_chk)

            # Up / Down / Left / Right D-Pad
            dpad = QGridLayout()
            dpad.setSpacing(5)
            self._up_btn = QPushButton("▲ Up")
            self._down_btn = QPushButton("▼ Down")
            self._left_btn = QPushButton("◀ Left")
            self._right_btn = QPushButton("▶ Right")
            for b in (self._up_btn, self._down_btn, self._left_btn, self._right_btn):
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._coord_lbl = QLabel("(0, 0)")
            self._coord_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._coord_lbl.setStyleSheet("font-weight: bold;")

            self._up_btn.clicked.connect(lambda: self._on_nudge(0, -1, self._whole_ch_chk.isChecked()))
            self._down_btn.clicked.connect(lambda: self._on_nudge(0, 1, self._whole_ch_chk.isChecked()))
            self._left_btn.clicked.connect(lambda: self._on_nudge(-1, 0, self._whole_ch_chk.isChecked()))
            self._right_btn.clicked.connect(lambda: self._on_nudge(1, 0, self._whole_ch_chk.isChecked()))

            dpad.addWidget(self._up_btn, 0, 1)
            dpad.addWidget(self._left_btn, 1, 0)
            dpad.addWidget(self._coord_lbl, 1, 1)
            dpad.addWidget(self._right_btn, 1, 2)
            dpad.addWidget(self._down_btn, 2, 1)
            ctrl_col.addLayout(dpad)

            self._whole_ch_chk = QCheckBox("Move / Pulse whole channel")
            self._whole_ch_chk.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._whole_ch_chk.toggled.connect(self._on_whole_channel_toggled)
            ctrl_col.addWidget(self._whole_ch_chk)

            # Quick arrange helpers for the current channel
            shape_row = QHBoxLayout()
            shape_row.setSpacing(4)
            btn_col = QPushButton("Col ↓")
            btn_col.setToolTip("Arrange selected channel vertically top-to-bottom")
            btn_col.clicked.connect(lambda: self._arrange_current_channel("col"))
            btn_row = QPushButton("Row →")
            btn_row.setToolTip("Arrange selected channel horizontally left-to-right")
            btn_row.clicked.connect(lambda: self._arrange_current_channel("row"))
            btn_ring = QPushButton("Ring ○")
            btn_ring.setToolTip("Arrange selected channel in a circular fan ring")
            btn_ring.clicked.connect(lambda: self._arrange_current_channel("ring"))
            btn_flip = QPushButton("Flip ⇅")
            btn_flip.setToolTip("Reverse LED order end-to-end for selected channel")
            btn_flip.clicked.connect(lambda: self._arrange_current_channel("flip"))
            for b in (btn_col, btn_row, btn_ring, btn_flip):
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                shape_row.addWidget(b)
            ctrl_col.addLayout(shape_row)

            # Motherboard ARGB header LED count adjuster
            mobo_cnt_row = QHBoxLayout()
            mobo_cnt_row.setSpacing(6)
            self._mobo_cnt_lbl = QLabel("Header LEDs:")
            mobo_cnt_row.addWidget(self._mobo_cnt_lbl)
            self._mobo_cnt_spin = QSpinBox()
            self._mobo_cnt_spin.setRange(0, MAX_DIRECT_LEDS_PER_ZONE)
            self._mobo_cnt_spin.setValue(12)
            self._mobo_cnt_spin.setToolTip("Set physical LED count for the selected MSI ARGB header (0 = unused)")
            self._mobo_cnt_spin.valueChanged.connect(self._on_mobo_count_changed)
            mobo_cnt_row.addWidget(self._mobo_cnt_spin, 1)
            ctrl_col.addLayout(mobo_cnt_row)

            ctrl_col.addStretch(1)

            # Save / Reset buttons
            save_row = QHBoxLayout()
            save_row.setSpacing(6)
            self._reset_btn = QPushButton("Reset Default")
            self._reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._reset_btn.clicked.connect(self._on_reset_layout)
            save_row.addWidget(self._reset_btn)

            self._save_btn = QPushButton("Save Layout")
            self._save_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._save_btn.clicked.connect(self._on_save_layout)
            save_row.addWidget(self._save_btn)
            ctrl_col.addLayout(save_row)

            ctrl_wrapper = QWidget()
            ctrl_wrapper.setLayout(ctrl_col)
            ctrl_wrapper.setFixedWidth(268)
            editor_lay.addWidget(ctrl_wrapper)

            root.addWidget(editor_box, 1)

            # 3. Per-RGB-Unit Brightness Controls (one live slider per RAM stick / ARGB header)
            self._unit_br_box = QGroupBox("Brightness per RGB Unit")
            self._unit_br_grid = QGridLayout(self._unit_br_box)
            self._unit_br_grid.setContentsMargins(10, 6, 10, 8)
            self._unit_br_grid.setHorizontalSpacing(14)
            self._unit_br_grid.setVerticalSpacing(4)
            self._unit_br_sliders: dict[str, tuple[QSlider, QLabel]] = {}
            root.addWidget(self._unit_br_box)

        # ----- External lifecycle hooks called by FuryMainWindow -----

        def set_hardware(self, groups: list[FuryDeviceGroup], mobo: MotherboardColor | None) -> None:
            self._groups = list(groups)
            self._mobo_color = mobo
            try:
                saved = load_layout()
            except ValueError:
                saved = None
            self._layout = merge_layout_with_hardware(saved, self._groups, self._mobo_color)

            self._syncing = True
            try:
                self._speed_slider.setValue(int(round(self._layout.animation_speed * 100)))
                self._speed_lbl.setText(f"{self._layout.animation_speed:.1f}x")
                self._br_slider.setValue(self._layout.animation_brightness)
                self._br_lbl.setText(f"{self._layout.animation_brightness}%")

                has_ram = bool(self._groups)
                has_mobo_direct = bool(self._mobo_color is not None and self._mobo_color.direct_writable)
                self._use_ram_chk.setEnabled(has_ram)
                self._use_ram_chk.setChecked(has_ram and self._layout.use_ram)
                self._use_mobo_chk.setEnabled(has_mobo_direct)
                self._use_mobo_chk.setChecked(has_mobo_direct and self._layout.use_mobo)
            finally:
                self._syncing = False

            self._canvas.set_layout_model(self._layout)
            self._rebuild_channel_combo()
            self._rebuild_unit_brightness_controls()
            if self._layout.nodes and (
                self._selected_id is None or self._layout.node_by_id(self._selected_id) is None
            ):
                self._selected_id = self._layout.nodes[0].id
            self._sync_selection_ui()
            self._sync_playback_buttons()

        def is_animating(self) -> bool:
            return self._runner is not None and self._runner.is_running

        def stop_animation(self, *, restore_mobo: bool = True, restore_static: bool = False) -> None:
            runner = self._runner
            self._runner = None
            self._active_mode = None
            if runner is not None:
                runner.stop(restore_mobo=restore_mobo)
            with self._frame_lock:
                self._latest_frame = None
            self._canvas.set_live_frame(None)
            self._sync_playback_buttons()
            if restore_static:
                on_restore_static()

        def _make_anim_handler(self, effect: str):
            def _clicked() -> None:
                self.start_animation(effect)

            return _clicked

        def start_animation(self, effect: str) -> None:
            if effect not in ANIMATION_NAMES:
                return
            self._start_runner(effect)

        # ----- Internal helpers -----

        def _filtered_nodes(self) -> list[LightNode]:
            ch = self._channel_combo.currentData()
            if not ch:
                return list(self._layout.nodes)
            return self._layout.nodes_in_channel(ch)

        def _make_unit_brightness_handler(self, channel_key: str, val_lbl: QLabel):
            def _changed(value: int) -> None:
                if self._syncing:
                    return
                self._layout.set_channel_brightness(channel_key, int(value))
                val_lbl.setText(f"{int(value)}%")
                if self._runner is not None and self._runner.is_running:
                    self._runner.update_layout(self._layout)

            return _changed

        def _rebuild_unit_brightness_controls(self) -> None:
            while self._unit_br_grid.count():
                item = self._unit_br_grid.takeAt(0)
                if item is not None:
                    w = item.widget()
                    if w is not None:
                        w.deleteLater()
            self._unit_br_sliders.clear()

            channels = self._layout.channels()
            self._unit_br_box.setVisible(bool(channels))
            for idx, ck in enumerate(channels):
                row = idx // 2
                col_base = (idx % 2) * 3
                br_val = self._layout.get_channel_brightness(ck)

                name_lbl = QLabel(f"{_channel_display_name(ck)}:")
                name_lbl.setMinimumWidth(86)
                slider = QSlider(Qt.Orientation.Horizontal)
                slider.setRange(0, 100)
                slider.setValue(br_val)
                slider.setToolTip(f"Independent brightness for {_channel_display_name(ck)} (0% = off, 100% = full)")
                val_lbl = QLabel(f"{br_val}%")
                val_lbl.setFixedWidth(36)
                val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                slider.valueChanged.connect(self._make_unit_brightness_handler(ck, val_lbl))

                self._unit_br_grid.addWidget(name_lbl, row, col_base)
                self._unit_br_grid.addWidget(slider, row, col_base + 1)
                self._unit_br_grid.addWidget(val_lbl, row, col_base + 2)
                self._unit_br_sliders[ck] = (slider, val_lbl)

        def _rebuild_channel_combo(self) -> None:
            prev_ch = self._channel_combo.currentData()
            self._syncing = True
            try:
                self._channel_combo.clear()
                self._channel_combo.addItem("All Channels", "")
                channels = self._layout.channels()
                # Also allow selecting empty motherboard zones so user can bump LED count from 0!
                if self._mobo_color is not None and self._mobo_color.direct_writable:
                    for z in ("jargb1", "jargb2", "jargb3", "jaf"):
                        ck = f"mobo:{z}"
                        if ck not in channels:
                            channels.append(ck)
                for ck in channels:
                    self._channel_combo.addItem(_channel_display_name(ck), ck)
                idx = self._channel_combo.findData(prev_ch)
                self._channel_combo.setCurrentIndex(idx if idx >= 0 else 0)
            finally:
                self._syncing = False
            self._rebuild_light_combo()

        def _rebuild_light_combo(self) -> None:
            nodes = self._filtered_nodes()
            self._syncing = True
            try:
                self._light_combo.clear()
                for n in nodes:
                    self._light_combo.addItem(f"{n.label} ({n.x},{n.y})", n.id)
                if self._selected_id is not None:
                    idx = self._light_combo.findData(self._selected_id)
                    if idx >= 0:
                        self._light_combo.setCurrentIndex(idx)
                    elif nodes:
                        self._selected_id = nodes[0].id
                        self._light_combo.setCurrentIndex(0)
                elif nodes:
                    self._selected_id = nodes[0].id
                    self._light_combo.setCurrentIndex(0)
            finally:
                self._syncing = False

        def _current_channel_key(self) -> str | None:
            ch = self._channel_combo.currentData()
            if isinstance(ch, str) and ch:
                return ch
            node = self._layout.node_by_id(self._selected_id) if self._selected_id else None
            return node.channel_key if node is not None else None

        def _sync_selection_ui(self) -> None:
            node = self._layout.node_by_id(self._selected_id) if self._selected_id else None
            self._canvas.set_selected_id(node.id if node else None)
            self._syncing = True
            try:
                if node is not None:
                    idx = self._light_combo.findData(node.id)
                    if idx >= 0:
                        self._light_combo.setCurrentIndex(idx)
                        self._light_combo.setItemText(idx, f"{node.label} ({node.x},{node.y})")
                    self._coord_lbl.setText(f"({node.x}, {node.y})")
                    self._enabled_chk.setEnabled(True)
                    self._enabled_chk.setChecked(node.enabled)
                else:
                    self._coord_lbl.setText("(-, -)")
                    self._enabled_chk.setEnabled(False)

                ck = self._current_channel_key()
                is_mobo_ch = bool(
                    ck is not None
                    and ck.startswith("mobo:")
                    and self._mobo_color is not None
                    and self._mobo_color.direct_writable
                )
                self._mobo_cnt_lbl.setEnabled(is_mobo_ch)
                self._mobo_cnt_spin.setEnabled(is_mobo_ch)
                if is_mobo_ch and ck is not None:
                    zone = ck.split(":", 1)[1]
                    self._mobo_cnt_spin.setValue(self._layout.mobo_zone_counts.get(zone, 0))
            finally:
                self._syncing = False

            if self._active_mode == "pulse" and self._runner is not None:
                self._runner.set_pulse_targets(self._current_pulse_targets())
                use_ram = self._use_ram_chk.isChecked() and bool(self._groups)
                use_mobo = self._use_mobo_chk.isChecked() and bool(
                    self._mobo_color is not None and self._mobo_color.direct_writable
                )
                self._report_mode_feedback("pulse", use_ram, use_mobo)

        def _sync_playback_buttons(self) -> None:
            has_any_hw = bool(self._groups) or bool(
                self._mobo_color is not None and self._mobo_color.direct_writable
            )
            can_play = has_any_hw or bool(self._layout.nodes)
            for effect_key, btn in self._anim_buttons.items():
                btn.setChecked(self._active_mode == effect_key)
                btn.setEnabled(can_play)
            self._pulse_btn.setChecked(self._active_mode == "pulse")
            self._pulse_btn.setText("Stop Pulsing" if self._active_mode == "pulse" else "Pulse Selected Light")
            self._stop_btn.setEnabled(self._active_mode is not None)

        def _current_pulse_targets(self) -> list[str]:
            node = self._layout.node_by_id(self._selected_id) if self._selected_id else None
            if node is None:
                return []
            if self._whole_ch_chk.isChecked():
                return [n.id for n in self._layout.nodes_in_channel(node.channel_key)]
            return [node.id]

        def _on_runner_frame(self, frame: dict[str, RGB]) -> None:
            with self._frame_lock:
                self._latest_frame = frame

        def _on_runner_error(self, msg: str) -> None:
            with self._frame_lock:
                self._pending_error = msg

        def _on_ui_tick(self) -> None:
            frame: dict[str, RGB] | None = None
            err: str | None = None
            with self._frame_lock:
                if self._latest_frame is not None:
                    frame = self._latest_frame
                if self._pending_error is not None:
                    err = self._pending_error
                    self._pending_error = None
            if frame is not None and self._active_mode is not None:
                self._canvas.set_live_frame(frame)
            if err is not None:
                on_feedback(err)

        def _start_runner(self, mode: str) -> None:
            use_ram = self._use_ram_chk.isChecked() and bool(self._groups)
            use_mobo = self._use_mobo_chk.isChecked() and bool(
                self._mobo_color is not None and self._mobo_color.direct_writable
            )
            speed = self._speed_slider.value() / 100.0
            brightness = self._br_slider.value()
            pulse_targets = self._current_pulse_targets() if mode == "pulse" else None

            self._layout.animation_speed = speed
            self._layout.animation_brightness = brightness
            self._layout.use_ram = self._use_ram_chk.isChecked()
            self._layout.use_mobo = self._use_mobo_chk.isChecked()
            if mode in ANIMATION_NAMES:
                self._layout.animation_name = mode

            # If already running with same target flags, switch mode seamlessly in-place!
            if self._runner is not None and self._runner.is_running:
                self._runner.update_layout(self._layout)
                self._runner.set_params(speed=speed, brightness=brightness)
                self._runner.set_mode(mode, pulse_targets=pulse_targets)
                self._active_mode = mode
                self._sync_playback_buttons()
                self._report_mode_feedback(mode, use_ram, use_mobo)
                if mode in ANIMATION_NAMES and on_animation_started is not None:
                    on_animation_started(mode)
                return

            runner = AnimationRunner(
                layout=self._layout,
                groups=self._groups,
                use_ram=use_ram,
                use_mobo=use_mobo,
                fps=25.0,
                on_frame=self._on_runner_frame,
                on_error=self._on_runner_error,
            )
            self._runner = runner
            self._active_mode = mode
            runner.start(mode, pulse_targets=pulse_targets, speed=speed, brightness=brightness)
            self._sync_playback_buttons()
            self._report_mode_feedback(mode, use_ram, use_mobo)
            if mode in ANIMATION_NAMES and on_animation_started is not None:
                on_animation_started(mode)

        def _report_mode_feedback(self, mode: str, use_ram: bool, use_mobo: bool) -> None:
            hw_parts = []
            if use_ram:
                hw_parts.append("RAM")
            if use_mobo:
                hw_parts.append("Motherboard ARGB")
            hw_str = " + ".join(hw_parts) if hw_parts else "2D preview only"
            if mode == "pulse":
                node = self._layout.node_by_id(self._selected_id) if self._selected_id else None
                tgt = (
                    _channel_display_name(node.channel_key)
                    if (node is not None and self._whole_ch_chk.isChecked())
                    else (node.label if node is not None else "none")
                )
                on_feedback(f"Pulsing {tgt} on {hw_str} — move with Up/Down/Left/Right or drag")
            elif mode in ANIMATION_LABELS:
                on_feedback(f"Running {ANIMATION_LABELS[mode]} on {hw_str}")

        # ----- Slots -----

        def _on_stop_clicked(self) -> None:
            self.stop_animation(restore_mobo=True, restore_static=True)
            on_feedback("Stopped animation and restored static lighting")

        def _on_target_toggled(self) -> None:
            if self._syncing:
                return
            self._layout.use_ram = self._use_ram_chk.isChecked()
            self._layout.use_mobo = self._use_mobo_chk.isChecked()
            if self._active_mode is not None:
                mode = self._active_mode
                self.stop_animation(restore_mobo=True, restore_static=False)
                self._start_runner(mode)

        def _on_params_changed(self) -> None:
            if self._syncing:
                return
            speed = self._speed_slider.value() / 100.0
            brightness = self._br_slider.value()
            self._speed_lbl.setText(f"{speed:.1f}x")
            self._br_lbl.setText(f"{brightness}%")
            self._layout.animation_speed = speed
            self._layout.animation_brightness = brightness
            if self._runner is not None and self._runner.is_running:
                self._runner.set_params(speed=speed, brightness=brightness)

        def _set_grabbed(self, grabbed: bool) -> None:
            self._grabbed = bool(grabbed)
            self._canvas.set_grabbed(self._grabbed)
            node = self._layout.node_by_id(self._selected_id) if self._selected_id else None
            if node is not None:
                if self._grabbed:
                    on_feedback(f"Grabbed {node.label} — move with Arrow keys, press Space to deselect")
                else:
                    on_feedback(f"Deselected {node.label} — use Arrow keys to move to next LED, Space to select")

        def _on_grab_toggle(self) -> None:
            if self._selected_id is None:
                nodes = self._filtered_nodes()
                if not nodes:
                    return
                self._selected_id = nodes[0].id
                self._sync_selection_ui()
                self._set_grabbed(True)
                if self._auto_pulse_chk.isChecked():
                    self._start_runner("pulse")
                return
            self._set_grabbed(not self._grabbed)
            if self._grabbed and self._auto_pulse_chk.isChecked():
                self._start_runner("pulse")

        def _on_navigate(self, dx: int, dy: int) -> None:
            nxt = self._layout.find_next_node_in_direction(
                self._selected_id,
                dx,
                dy,
                candidates=self._filtered_nodes(),
            )
            if nxt is None:
                return
            self._selected_id = nxt.id
            self._sync_selection_ui()
            if self._auto_pulse_chk.isChecked():
                self._start_runner("pulse")

        def _on_channel_filter_changed(self) -> None:
            if self._syncing:
                return
            self._set_grabbed(False)
            self._rebuild_light_combo()
            self._sync_selection_ui()
            self._canvas.setFocus()

        def _on_light_combo_changed(self) -> None:
            if self._syncing:
                return
            nid = self._light_combo.currentData()
            if isinstance(nid, str):
                self._selected_id = nid
                self._sync_selection_ui()
                self._canvas.setFocus()
                if self._auto_pulse_chk.isChecked() and self._active_mode != "pulse":
                    self._start_runner("pulse")

        def _on_canvas_node_selected(self, node_id: str) -> None:
            self._selected_id = node_id
            self._sync_selection_ui()
            if self._auto_pulse_chk.isChecked():
                self._start_runner("pulse")

        def _on_canvas_node_moved(self, node_id: str, gx: int, gy: int) -> None:
            if self._layout.set_node_position(node_id, gx, gy):
                self._sync_selection_ui()
                self._canvas.update()

        def _on_nudge(self, dx: int, dy: int, whole_channel: bool) -> None:
            if self._selected_id is None:
                return
            node = self._layout.node_by_id(self._selected_id)
            if node is None:
                return
            if whole_channel:
                changed = self._layout.move_channel(node.channel_key, dx, dy)
            else:
                changed = self._layout.move_node(node.id, dx, dy)
            if changed:
                self._sync_selection_ui()
                self._canvas.update()

        def _step_selection(self, delta: int) -> None:
            nodes = self._filtered_nodes()
            if not nodes:
                return
            if self._grabbed:
                self._set_grabbed(False)
            cur_idx = 0
            for i, n in enumerate(nodes):
                if n.id == self._selected_id:
                    cur_idx = i
                    break
            next_idx = (cur_idx + delta) % len(nodes)
            self._selected_id = nodes[next_idx].id
            self._sync_selection_ui()
            if self._auto_pulse_chk.isChecked():
                self._start_runner("pulse")

        def _on_enabled_toggled(self, checked: bool) -> None:
            if self._syncing or self._selected_id is None:
                return
            node = self._layout.node_by_id(self._selected_id)
            if node is not None:
                node.enabled = checked
                self._canvas.update()

        def _on_whole_channel_toggled(self, checked: bool) -> None:
            self._canvas.set_whole_channel_mode(checked)
            if self._active_mode == "pulse" and self._runner is not None:
                self._runner.set_pulse_targets(self._current_pulse_targets())
                use_ram = self._use_ram_chk.isChecked() and bool(self._groups)
                use_mobo = self._use_mobo_chk.isChecked() and bool(
                    self._mobo_color is not None and self._mobo_color.direct_writable
                )
                self._report_mode_feedback("pulse", use_ram, use_mobo)

        def _on_toggle_pulse(self) -> None:
            if self._active_mode == "pulse":
                self.stop_animation(restore_mobo=True, restore_static=False)
                on_feedback("Stopped pulsing")
            else:
                if self._selected_id is None and self._layout.nodes:
                    self._selected_id = self._layout.nodes[0].id
                    self._sync_selection_ui()
                self._start_runner("pulse")

        def _arrange_current_channel(self, kind: str) -> None:
            ck = self._current_channel_key()
            if ck is None:
                return
            if kind == "col":
                self._layout.arrange_channel_column(ck)
            elif kind == "row":
                self._layout.arrange_channel_row(ck)
            elif kind == "ring":
                self._layout.arrange_channel_ring(ck)
            elif kind == "flip":
                self._layout.reverse_channel_order(ck)
            self._rebuild_light_combo()
            self._sync_selection_ui()
            self._canvas.update()
            on_feedback(f"Updated {_channel_display_name(ck)} arrangement")

        def _on_mobo_count_changed(self, value: int) -> None:
            if self._syncing:
                return
            ck = self._current_channel_key()
            if ck is None or not ck.startswith("mobo:"):
                return
            zone = ck.split(":", 1)[1]
            self._layout.set_mobo_zone_count(zone, value)
            self._rebuild_light_combo()
            self._rebuild_unit_brightness_controls()
            self._sync_selection_ui()
            self._canvas.update()
            if self._runner is not None and self._runner.is_running:
                self._runner.update_layout(self._layout)

        def _on_save_layout(self) -> None:
            try:
                path = save_layout(self._layout)
                on_feedback(f"Saved 2D LED layout ({len(self._layout.nodes)} lights) to {path}")
            except Exception as exc:
                on_feedback(f"Failed saving layout: {exc}")

        def _on_reset_layout(self) -> None:
            self._set_grabbed(False)
            self._layout = build_default_layout(self._groups, self._mobo_color)
            self._canvas.set_layout_model(self._layout)
            self._rebuild_channel_combo()
            self._rebuild_unit_brightness_controls()
            self._selected_id = self._layout.nodes[0].id if self._layout.nodes else None
            self._sync_selection_ui()
            if self._runner is not None and self._runner.is_running:
                self._runner.update_layout(self._layout)
            on_feedback("Reset 2D LED layout to default positions (click Save Layout to persist)")

    return AnimationEditorTab()
