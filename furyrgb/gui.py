"""Minimal, native GTK4 + Libadwaita GUI for FuryRGB.

Uses Bazzite's preinstalled system `python3-gobject`, `gtk4`, and `libadwaita`
bindings — zero pip installs or third-party packages required.
"""

from __future__ import annotations

import math
import sys
import threading

from .config import (
    LightingState,
    disable_autostart,
    enable_autostart,
    is_autostart_enabled,
    load_config,
    save_config,
)
from .controller import FuryController, HardwareState
from .detect import FuryDeviceGroup, detect_fury_devices
from .motherboard import MotherboardColor, MotherboardReadError, read_motherboard_color
from .protocol import format_hex_color, parse_hex_color

PRESET_SWATCHES: tuple[tuple[str, int, int, int], ...] = (
    ("Warm White", 255, 210, 150),
    ("Cool White", 255, 255, 255),
    ("Red", 255, 24, 24),
    ("Amber", 255, 110, 0),
    ("Emerald", 0, 220, 95),
    ("Cyan", 0, 200, 255),
    ("Blue", 36, 96, 255),
    ("Violet", 155, 48, 255),
)


def _import_gtk():
    try:
        import gi  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "PyGObject (gi) is not available in this Python environment. "
            "On Bazzite, run `furyrgb-gui` with the system /usr/bin/python3."
        ) from exc

    try:
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk, GLib, Gtk  # type: ignore[import-not-found]
    except (ImportError, ValueError) as exc:
        raise RuntimeError(
            "GTK 4 and Libadwaita (Adw 1) are required for the GUI. "
            "On Bazzite, run with the host /usr/bin/python3, or use the `furyrgb` CLI."
        ) from exc
    return Adw, Gdk, GLib, Gtk


def _draw_rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    radius = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
    cr.close_path()


def main() -> int:
    # Prefer native Qt6 + System Tray UI on KDE/Bazzite when PySide6 is installed.
    if "--gtk" not in sys.argv[1:]:
        try:
            import PySide6.QtWidgets  # type: ignore[import-not-found]  # noqa: F401
        except ImportError:
            pass
        else:
            from .qt_gui import main as qt_main

            return qt_main(sys.argv[1:])

    try:
        Adw, Gdk, GLib, Gtk = _import_gtk()
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    class FuryWindow(Adw.ApplicationWindow):
        def __init__(self, app: Adw.Application) -> None:
            super().__init__(application=app, title="FuryRGB")
            self.set_default_size(661, 1035)
            self.set_size_request(475, 725)

            self._groups: list[FuryDeviceGroup] = []
            self._mobo_color: MotherboardColor | None = None
            self._busy = False
            self._syncing_ui = False

            saved = load_config()
            self._power_on = True if saved is None else (saved.mode != "off")
            self._sync_mobo = bool(saved is not None and saved.mode == "sync-mobo")
            self._red = saved.red if saved else 255
            self._green = saved.green if saved else 110
            self._blue = saved.blue if saved else 0
            self._brightness = saved.brightness if saved else 70

            self._toast_overlay = Adw.ToastOverlay()
            self.set_content(self._toast_overlay)

            toolbar_view = Adw.ToolbarView()
            self._toast_overlay.set_child(toolbar_view)

            # Header bar
            header = Adw.HeaderBar()
            self._refresh_btn = Gtk.Button(
                icon_name="view-refresh-symbolic",
                tooltip_text="Re-detect RAM, motherboard color & hardware state",
            )
            self._refresh_btn.connect("clicked", lambda _btn: self._detect_async())
            header.pack_start(self._refresh_btn)
            toolbar_view.add_top_bar(header)

            # Scrollable body
            scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            toolbar_view.set_content(scrolled)

            clamp = Adw.Clamp(maximum_size=748, margin_top=14, margin_bottom=18, margin_start=16, margin_end=16)
            scrolled.set_child(clamp)

            root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            clamp.set_child(root_box)

            # Clear system & hardware compatibility header
            compat_lbl = Gtk.Label(
                label="For Bazzite & Linux  •  Kingston FURY Beast / Renegade DDR4 & DDR5 RGB  •  Optional MSI Mystic Light sync",
                xalign=0.5,
                justify=Gtk.Justification.CENTER,
                wrap=True,
                css_classes=["dim-label", "caption"],
            )
            root_box.append(compat_lbl)

            # Live RAM preview canvas
            self._preview = Gtk.DrawingArea(content_height=92)
            self._preview.set_draw_func(self._on_draw_preview)
            root_box.append(self._preview)

            # Hardware status label
            self._hw_label = Gtk.Label(
                label="Detecting Kingston FURY RAM…",
                xalign=0.5,
                wrap=True,
                css_classes=["dim-label", "caption"],
            )
            root_box.append(self._hw_label)

            # Lighting Controls Group
            lighting_group = Adw.PreferencesGroup(title="Lighting")
            root_box.append(lighting_group)

            # Power switch
            self._power_row = Adw.SwitchRow(
                title="RAM Lighting",
                subtitle="Turn off to completely disable RAM LEDs",
                active=self._power_on,
            )
            self._power_row.connect("notify::active", self._on_power_toggled)
            lighting_group.add(self._power_row)

            # Match Motherboard switch (read-only MSI Mystic Light Global color)
            self._mobo_row = Adw.SwitchRow(
                title="Match Motherboard",
                subtitle="Reading MSI Mystic Light…",
                active=self._sync_mobo,
            )
            self._mobo_row.connect("notify::active", self._on_sync_mobo_toggled)
            lighting_group.add(self._mobo_row)

            # Color picker + Hex input row
            color_row = Adw.ActionRow(title="Color", subtitle="Pick a color or enter a hex code")
            color_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)

            self._hex_entry = Gtk.Entry(
                width_chars=8,
                max_length=7,
                text=format_hex_color(self._red, self._green, self._blue),
                tooltip_text="Hex RGB color (#RRGGBB)",
            )
            self._hex_entry.connect("activate", self._on_hex_committed)
            focus_ctrl = Gtk.EventControllerFocus()
            focus_ctrl.connect("leave", lambda _c: self._on_hex_committed(self._hex_entry))
            self._hex_entry.add_controller(focus_ctrl)
            color_controls.append(self._hex_entry)

            color_dialog = Gtk.ColorDialog(with_alpha=False, title="Choose RAM RGB Color")
            self._color_btn = Gtk.ColorDialogButton(dialog=color_dialog)
            self._color_btn.connect("notify::rgba", self._on_color_dialog_changed)
            color_controls.append(self._color_btn)

            color_row.add_suffix(color_controls)
            lighting_group.add(color_row)

            # Quick presets row
            preset_row = Adw.ActionRow(title="Presets")
            swatch_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            self._preset_buttons: list[Gtk.Button] = []
            for name, pr, pg, pb in PRESET_SWATCHES:
                btn = Gtk.Button(tooltip_text=name, css_classes=["flat", "circular"])
                btn.set_size_request(28, 28)
                swatch = Gtk.DrawingArea(content_width=20, content_height=20)
                swatch.set_draw_func(self._make_swatch_drawer(pr, pg, pb))
                btn.set_child(swatch)
                btn.connect("clicked", self._make_preset_handler(pr, pg, pb))
                swatch_box.append(btn)
                self._preset_buttons.append(btn)
            preset_row.add_suffix(swatch_box)
            lighting_group.add(preset_row)

            # Brightness slider
            self._brightness_scale, self._brightness_val_lbl, bright_row = self._build_slider_row(
                title="Brightness",
                min_val=0,
                max_val=100,
                initial=self._brightness,
                suffix="%",
                callback=self._on_brightness_changed,
            )
            lighting_group.add(bright_row)

            # Fine RGB Sliders Group
            rgb_group = Adw.PreferencesGroup(title="RGB Channels")
            root_box.append(rgb_group)

            self._r_scale, self._r_val_lbl, r_row = self._build_slider_row(
                title="Red", min_val=0, max_val=255, initial=self._red, suffix="", callback=self._on_rgb_slider_changed
            )
            self._g_scale, self._g_val_lbl, g_row = self._build_slider_row(
                title="Green", min_val=0, max_val=255, initial=self._green, suffix="", callback=self._on_rgb_slider_changed
            )
            self._b_scale, self._b_val_lbl, b_row = self._build_slider_row(
                title="Blue", min_val=0, max_val=255, initial=self._blue, suffix="", callback=self._on_rgb_slider_changed
            )
            rgb_group.add(r_row)
            rgb_group.add(g_row)
            rgb_group.add(b_row)

            # Persistence / Systemd Login Restore Group
            startup_group = Adw.PreferencesGroup(title="Persistence")
            root_box.append(startup_group)

            self._autostart_row = Adw.SwitchRow(
                title="Restore on Login",
                subtitle="Re-apply your saved color, Off state, or Motherboard sync after reboot",
                active=is_autostart_enabled(),
            )
            self._autostart_row.connect("notify::active", self._on_autostart_toggled)
            startup_group.add(self._autostart_row)

            # Bottom action bar
            action_bar = Gtk.ActionBar()
            self._off_btn = Gtk.Button(label="Turn Off")
            self._off_btn.connect("clicked", self._on_turn_off_clicked)
            action_bar.pack_start(self._off_btn)

            self._sync_now_btn = Gtk.Button(label="Match Motherboard")
            self._sync_now_btn.connect("clicked", self._on_match_mobo_now_clicked)
            action_bar.pack_start(self._sync_now_btn)

            self._apply_btn = Gtk.Button(label="Apply & Save", css_classes=["suggested-action"])
            self._apply_btn.connect("clicked", self._on_apply_clicked)
            action_bar.pack_end(self._apply_btn)
            toolbar_view.add_bottom_bar(action_bar)

            self._sync_controls_from_state()
            self._detect_async()

        def _build_slider_row(self, *, title: str, min_val: int, max_val: int, initial: int, suffix: str, callback):
            row = Adw.ActionRow(title=title)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, min_val, max_val, 1)
            scale.set_draw_value(False)
            scale.set_size_request(185, -1)
            scale.set_value(initial)
            scale.connect("value-changed", callback)

            val_lbl = Gtk.Label(label=f"{initial}{suffix}", width_chars=4, xalign=1.0, css_classes=["numeric"])
            box.append(scale)
            box.append(val_lbl)
            row.add_suffix(box)
            return scale, val_lbl, row

        def _make_swatch_drawer(self, r: int, g: int, b: int):
            def _draw(_area, cr, width, height):
                _draw_rounded_rect(cr, 1.5, 1.5, width - 3, height - 3, (width - 3) / 2.0)
                cr.set_source_rgb(r / 255.0, g / 255.0, b / 255.0)
                cr.fill_preserve()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.25)
                cr.set_line_width(1.2)
                cr.stroke()

            return _draw

        def _make_preset_handler(self, r: int, g: int, b: int):
            def _clicked(_btn):
                self._power_on = True
                self._sync_mobo = False
                self._red, self._green, self._blue = r, g, b
                if self._brightness == 0:
                    self._brightness = 70
                self._sync_controls_from_state()

            return _clicked

        def _on_draw_preview(self, _area, cr, width: int, height: int) -> None:
            _draw_rounded_rect(cr, 0, 0, width, height, 14)
            cr.set_source_rgb(0.11, 0.12, 0.14)
            cr.fill()

            stick_count = sum(len(g.sticks) for g in self._groups) or 2
            stick_count = min(max(stick_count, 1), 4)

            pad_x = 22
            bar_w = width - 2 * pad_x
            bar_h = 14 if stick_count <= 2 else 10
            gap = 10 if stick_count <= 2 else 6
            total_h = stick_count * bar_h + (stick_count - 1) * gap
            start_y = (height - total_h) / 2.0

            effective_on = self._power_on and self._brightness > 0 and (self._red or self._green or self._blue)
            scale = (self._brightness / 100.0) if effective_on else 0.0
            r = (self._red / 255.0) * (0.25 + 0.75 * scale)
            g = (self._green / 255.0) * (0.25 + 0.75 * scale)
            b = (self._blue / 255.0) * (0.25 + 0.75 * scale)

            for i in range(stick_count):
                y = start_y + i * (bar_h + gap)
                if effective_on:
                    _draw_rounded_rect(cr, pad_x - 3, y - 3, bar_w + 6, bar_h + 6, 8)
                    cr.set_source_rgba(r, g, b, 0.22 * scale)
                    cr.fill()

                _draw_rounded_rect(cr, pad_x, y, bar_w, bar_h, 6)
                if effective_on:
                    cr.set_source_rgb(r, g, b)
                else:
                    cr.set_source_rgb(0.20, 0.21, 0.24)
                cr.fill_preserve()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.14)
                cr.set_line_width(1.0)
                cr.stroke()

            mode_prefix = "MOBO SYNC  •  " if (self._sync_mobo and self._power_on) else ""
            label = (
                "OFF"
                if not effective_on
                else f"{mode_prefix}{format_hex_color(self._red, self._green, self._blue)}  •  {self._brightness}%"
            )
            cr.select_font_face("Sans", 0, 1)
            cr.set_font_size(11)
            ext = cr.text_extents(label)
            cr.set_source_rgba(0.92, 0.94, 0.97, 0.75)
            cr.move_to(width - ext.width - 14, height - 10)
            cr.show_text(label)

        def _sync_controls_from_state(self) -> None:
            self._syncing_ui = True
            try:
                self._power_row.set_active(self._power_on)
                self._mobo_row.set_active(self._sync_mobo and self._power_on)
                self._r_scale.set_value(self._red)
                self._g_scale.set_value(self._green)
                self._b_scale.set_value(self._blue)
                self._brightness_scale.set_value(self._brightness)

                self._r_val_lbl.set_label(str(self._red))
                self._g_val_lbl.set_label(str(self._green))
                self._b_val_lbl.set_label(str(self._blue))
                self._brightness_val_lbl.set_label(f"{self._brightness}%")
                self._hex_entry.set_text(format_hex_color(self._red, self._green, self._blue))

                rgba = Gdk.RGBA()
                rgba.red = self._red / 255.0
                rgba.green = self._green / 255.0
                rgba.blue = self._blue / 255.0
                rgba.alpha = 1.0
                self._color_btn.set_rgba(rgba)

                manual_color_enabled = self._power_on and not self._sync_mobo and not self._busy
                for w in (
                    self._hex_entry,
                    self._color_btn,
                    self._r_scale,
                    self._g_scale,
                    self._b_scale,
                    *self._preset_buttons,
                ):
                    w.set_sensitive(manual_color_enabled)
                self._brightness_scale.set_sensitive(self._power_on and not self._busy)

                has_mobo = self._mobo_color is not None
                self._mobo_row.set_sensitive(has_mobo and not self._busy)
                self._sync_now_btn.set_sensitive(bool(self._groups) and has_mobo and not self._busy)
                self._apply_btn.set_sensitive(bool(self._groups) and not self._busy)
                self._off_btn.set_sensitive(bool(self._groups) and not self._busy)
                self._refresh_btn.set_sensitive(not self._busy)
            finally:
                self._syncing_ui = False
            self._preview.queue_draw()

        def _set_busy(self, busy: bool) -> None:
            self._busy = busy
            self._sync_controls_from_state()

        def _show_toast(self, message: str) -> None:
            toast = Adw.Toast.new(message)
            toast.set_timeout(3)
            self._toast_overlay.add_toast(toast)

        def _apply_mobo_preview(self) -> None:
            if self._mobo_color is None:
                return
            self._red = self._mobo_color.red
            self._green = self._mobo_color.green
            self._blue = self._mobo_color.blue
            if self._brightness == 0:
                self._brightness = self._mobo_color.brightness_percent

        def _on_power_toggled(self, row, _pspec) -> None:
            if self._syncing_ui:
                return
            self._power_on = bool(row.get_active())
            if not self._power_on:
                self._sync_mobo = False
            elif self._brightness == 0:
                self._brightness = 70
            self._sync_controls_from_state()

        def _on_sync_mobo_toggled(self, row, _pspec) -> None:
            if self._syncing_ui:
                return
            want_sync = bool(row.get_active())
            self._sync_mobo = want_sync
            if want_sync and self._mobo_color is not None:
                self._power_on = True
                self._apply_mobo_preview()
            self._sync_controls_from_state()

        def _on_color_dialog_changed(self, btn, _pspec) -> None:
            if self._syncing_ui:
                return
            rgba = btn.get_rgba()
            self._red = max(0, min(255, round(rgba.red * 255)))
            self._green = max(0, min(255, round(rgba.green * 255)))
            self._blue = max(0, min(255, round(rgba.blue * 255)))
            self._sync_controls_from_state()

        def _on_hex_committed(self, entry) -> None:
            if self._syncing_ui:
                return
            try:
                r, g, b = parse_hex_color(entry.get_text())
            except ValueError:
                self._sync_controls_from_state()
                self._show_toast("Invalid hex color — use #RRGGBB")
                return
            self._red, self._green, self._blue = r, g, b
            self._sync_controls_from_state()

        def _on_rgb_slider_changed(self, _scale) -> None:
            if self._syncing_ui:
                return
            self._red = int(round(self._r_scale.get_value()))
            self._green = int(round(self._g_scale.get_value()))
            self._blue = int(round(self._b_scale.get_value()))
            self._sync_controls_from_state()

        def _on_brightness_changed(self, _scale) -> None:
            if self._syncing_ui:
                return
            self._brightness = int(round(self._brightness_scale.get_value()))
            self._sync_controls_from_state()

        def _on_autostart_toggled(self, row, _pspec) -> None:
            if self._syncing_ui:
                return
            want = bool(row.get_active())
            try:
                if want:
                    enable_autostart()
                    self._show_toast("Login restore enabled")
                else:
                    disable_autostart()
                    self._show_toast("Login restore disabled")
            except Exception as exc:
                self._syncing_ui = True
                row.set_active(not want)
                self._syncing_ui = False
                self._show_toast(f"Autostart error: {exc}")

        def _detect_async(self) -> None:
            if self._busy:
                return
            self._set_busy(True)
            self._hw_label.set_label("Detecting Kingston FURY RAM & Motherboard…")

            def _worker() -> None:
                mobo_color: MotherboardColor | None = None
                try:
                    mobo_color = read_motherboard_color(zone="all")
                except MotherboardReadError:
                    mobo_color = None

                try:
                    groups = detect_fury_devices()
                    hw_state: HardwareState | None = None
                    if groups:
                        hw_state = FuryController(groups[0]).read_state()
                    GLib.idle_add(self._on_detect_done, groups, hw_state, mobo_color, None)
                except Exception as exc:
                    GLib.idle_add(self._on_detect_done, [], None, mobo_color, str(exc))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_detect_done(
            self,
            groups: list[FuryDeviceGroup],
            hw_state: HardwareState | None,
            mobo_color: MotherboardColor | None,
            error: str | None,
        ) -> bool:
            self._groups = groups
            self._mobo_color = mobo_color

            if mobo_color is not None:
                desc = (
                    "OFF"
                    if mobo_color.is_off
                    else f"{mobo_color.mode_name} {mobo_color.hex_color} @ {mobo_color.brightness_percent}%"
                )
                self._mobo_row.set_subtitle(f"{mobo_color.device_name} • Global: {desc}")
                if self._sync_mobo:
                    self._apply_mobo_preview()
            else:
                self._mobo_row.set_subtitle("No supported MSI Mystic Light controller found")

            if error:
                self._hw_label.set_label(f"Detection failed: {error}")
            elif not groups:
                self._hw_label.set_label("No supported Kingston FURY RGB sticks found on SMBus")
            else:
                summary = " | ".join(g.summary() for g in groups)
                if hw_state is not None:
                    hw_desc = (
                        "OFF"
                        if hw_state.is_off
                        else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                    )
                    self._hw_label.set_label(f"{summary}\nCurrent hardware: {hw_desc}")
                    if load_config() is None and hw_state.mode_code == 0:
                        self._power_on = not hw_state.is_off
                        if not hw_state.is_off:
                            self._red, self._green, self._blue = hw_state.red, hw_state.green, hw_state.blue
                            self._brightness = hw_state.brightness
                else:
                    self._hw_label.set_label(summary)

            self._set_busy(False)
            return False

        def _apply_state_async(self, state: LightingState, toast_msg: str) -> None:
            if self._busy or not self._groups:
                return
            self._set_busy(True)
            groups_snapshot = list(self._groups)

            def _worker() -> None:
                try:
                    for group in groups_snapshot:
                        FuryController(group).apply_state(state)
                    save_config(state)
                    hw_state = FuryController(groups_snapshot[0]).read_state()
                    GLib.idle_add(self._on_apply_done, hw_state, toast_msg, None)
                except Exception as exc:
                    GLib.idle_add(self._on_apply_done, None, "", str(exc))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_apply_done(self, hw_state: HardwareState | None, toast_msg: str, error: str | None) -> bool:
            self._set_busy(False)
            if error:
                self._show_toast(f"Failed: {error}")
            else:
                if hw_state is not None and self._groups:
                    summary = " | ".join(g.summary() for g in self._groups)
                    hw_desc = (
                        "OFF"
                        if hw_state.is_off
                        else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                    )
                    self._hw_label.set_label(f"{summary}\nCurrent hardware: {hw_desc}")
                self._show_toast(toast_msg)
            return False

        def _on_match_mobo_now_clicked(self, _btn) -> None:
            if self._busy or not self._groups:
                return
            self._set_busy(True)
            groups_snapshot = list(self._groups)
            brightness_snapshot = self._brightness

            def _worker() -> None:
                try:
                    mobo = read_motherboard_color(zone="all")
                    chosen_br = 0 if mobo.is_off else (brightness_snapshot if brightness_snapshot > 0 else mobo.brightness_percent)
                    state = LightingState(
                        mode="sync-mobo",
                        red=mobo.red,
                        green=mobo.green,
                        blue=mobo.blue,
                        brightness=chosen_br,
                        mobo_zone="all",
                    )
                    for group in groups_snapshot:
                        FuryController(group).apply_state(state)
                    save_config(state)
                    hw_state = FuryController(groups_snapshot[0]).read_state()
                    GLib.idle_add(self._on_match_mobo_done, mobo, hw_state, chosen_br, None)
                except Exception as exc:
                    GLib.idle_add(self._on_match_mobo_done, None, None, 0, str(exc))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_match_mobo_done(
            self,
            mobo: MotherboardColor | None,
            hw_state: HardwareState | None,
            applied_brightness: int,
            error: str | None,
        ) -> bool:
            if error or mobo is None:
                self._set_busy(False)
                self._show_toast(f"Motherboard sync failed: {error}")
                return False

            self._mobo_color = mobo
            self._power_on = not mobo.is_off
            self._sync_mobo = True
            self._brightness = applied_brightness
            self._apply_mobo_preview()
            desc = "OFF" if mobo.is_off else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_percent}%"
            self._mobo_row.set_subtitle(f"{mobo.device_name} • Global: {desc}")

            if hw_state is not None and self._groups:
                summary = " | ".join(g.summary() for g in self._groups)
                hw_desc = (
                    "OFF"
                    if hw_state.is_off
                    else f"{hw_state.mode_name} {format_hex_color(hw_state.red, hw_state.green, hw_state.blue)} @ {hw_state.brightness}%"
                )
                self._hw_label.set_label(f"{summary}\nCurrent hardware: {hw_desc}")

            self._set_busy(False)
            toast = (
                "Matched motherboard: OFF"
                if mobo.is_off
                else f"Matched motherboard: {mobo.hex_color} @ {applied_brightness}%"
            )
            self._show_toast(toast)
            return False

        def _on_apply_clicked(self, _btn) -> None:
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
                msg = f"Applied {state.hex_color} at {state.brightness}%"
            self._apply_state_async(state, msg)

        def _on_turn_off_clicked(self, _btn) -> None:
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
            self._apply_state_async(state, "RAM RGB turned off & saved")

    class FuryApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(application_id="io.github.furyrgb.App")

        def do_activate(self) -> None:
            win = self.props.active_window
            if win is None:
                win = FuryWindow(self)
            win.present()

    app = FuryApp()
    return int(app.run(sys.argv[:1]))


if __name__ == "__main__":
    raise SystemExit(main())
