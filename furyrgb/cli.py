"""Command-line interface for FuryRGB (100% Python stdlib)."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from . import __version__
from .config import (
    LightingState,
    default_config_path,
    disable_autostart,
    enable_autostart,
    is_autostart_enabled,
    load_config,
    save_config,
)
from .controller import FuryController
from .detect import FuryDeviceGroup, detect_fury_devices
from .motherboard import (
    ZONE_SLOTS,
    MotherboardReadError,
    MotherboardWriteError,
    read_motherboard_color,
    set_motherboard_static,
    turn_off_motherboard,
    validate_mobo_level,
)
from .protocol import format_hex_color, parse_hex_color, validate_brightness, validate_rgb
from .smbus import SMBusError


def _parse_color_arg(raw: str) -> tuple[int, int, int]:
    """Parse '#RRGGBB', 'RRGGBB', or 'R,G,B' color specification."""
    if "," in raw:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 3:
            raise ValueError(f"Expected R,G,B with 3 values, got {raw!r}")
        try:
            r, g, b = (int(p, 10) for p in parts)
        except ValueError as exc:
            raise ValueError(f"Invalid RGB integer in {raw!r}") from exc
        return validate_rgb(r, g, b)
    return parse_hex_color(raw)


def _require_devices() -> list[FuryDeviceGroup]:
    groups = detect_fury_devices()
    if not groups:
        raise RuntimeError(
            "No supported Kingston FURY RGB RAM sticks detected. "
            "Check that `i2c-dev` and your SMBus driver are loaded and `/dev/i2c-*` is accessible."
        )
    return groups


def cmd_status(_args: argparse.Namespace) -> int:
    groups = detect_fury_devices()
    if not groups:
        print("No supported Kingston FURY RGB RAM sticks detected.")
        return 1

    for group in groups:
        print(f"Detected: {group.summary()}")
        print(f"  Adapter : {group.adapter_name}")
        controller = FuryController(group)
        hw = controller.read_state()
        hex_col = format_hex_color(hw.red, hw.green, hw.blue)
        state_desc = "OFF" if hw.is_off else f"{hw.mode_name} {hex_col} @ {hw.brightness}%"
        print(f"  Hardware: {state_desc}")

    try:
        mobo = read_motherboard_color(zone="all")
        mobo_desc = "OFF" if mobo.is_off else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_level}/5 ({mobo.brightness_percent}%)"
        rw_note = "R/W verified (0x50/290B)" if mobo.writable else "read-only"
        print(f"Motherboard  : {mobo.device_name} ({mobo.hidraw_path}, {rw_note}) Global = {mobo_desc}")
    except MotherboardReadError:
        print("Motherboard  : not detected")

    saved = load_config()
    if saved is None:
        print(f"Saved config : none ({default_config_path()})")
    elif saved.mode == "off":
        print(f"Saved config : OFF ({default_config_path()})")
    elif saved.mode == "sync-mobo":
        print(
            f"Saved config : Match Motherboard (zone={saved.mobo_zone}, "
            f"last {saved.hex_color} @ {saved.brightness}%) ({default_config_path()})"
        )
    else:
        print(f"Saved config : Static {saved.hex_color} @ {saved.brightness}% ({default_config_path()})")

    print(f"Login restore: {'enabled' if is_autostart_enabled() else 'disabled'}")
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    r, g, b = _parse_color_arg(args.color)
    brightness = validate_brightness(args.brightness)
    groups = _require_devices()

    for group in groups:
        FuryController(group).apply_static(r, g, b, brightness, force_preamble=args.force_preamble)

    state = LightingState(mode="static", red=r, green=g, blue=b, brightness=brightness)
    if not args.no_save:
        save_config(state)

    total_sticks = sum(len(g.sticks) for g in groups)
    print(f"Applied Static {state.hex_color} at {brightness}% brightness to {total_sticks} stick(s).")
    return 0


def cmd_off(args: argparse.Namespace) -> int:
    groups = _require_devices()
    for group in groups:
        FuryController(group).turn_off(force_preamble=args.force_preamble)

    if not args.no_save:
        prev = load_config()
        state = LightingState(
            mode="off",
            red=prev.red if prev else 255,
            green=prev.green if prev else 120,
            blue=prev.blue if prev else 0,
            brightness=prev.brightness if prev else 60,
        )
        save_config(state)

    total_sticks = sum(len(g.sticks) for g in groups)
    print(f"Turned OFF RGB lighting on {total_sticks} stick(s).")
    return 0


def cmd_sync_mobo(args: argparse.Namespace) -> int:
    mobo = read_motherboard_color(zone=args.zone)
    brightness = (
        validate_brightness(args.brightness)
        if args.brightness is not None
        else mobo.brightness_percent
    )
    groups = _require_devices()

    if mobo.is_off or brightness == 0:
        for group in groups:
            FuryController(group).turn_off(force_preamble=args.force_preamble)
        applied_desc = "OFF"
    else:
        for group in groups:
            FuryController(group).apply_static(
                mobo.red,
                mobo.green,
                mobo.blue,
                brightness,
                force_preamble=args.force_preamble,
            )
        applied_desc = f"{mobo.hex_color} @ {brightness}%"

    if not args.no_save:
        state = LightingState(
            mode="static" if args.static else "sync-mobo",
            red=mobo.red,
            green=mobo.green,
            blue=mobo.blue,
            brightness=brightness,
            mobo_zone=args.zone,
        )
        save_config(state)

    total_sticks = sum(len(g.sticks) for g in groups)
    print(
        f"Matched motherboard ({mobo.device_name}, zone={mobo.zone}): "
        f"applied {applied_desc} to {total_sticks} stick(s)."
    )
    return 0


def cmd_restore(_args: argparse.Namespace) -> int:
    saved = load_config()
    if saved is None:
        print("No saved configuration found; nothing to restore.")
        return 0
    groups = _require_devices()

    if saved.mode == "sync-mobo":
        try:
            mobo = read_motherboard_color(zone=saved.mobo_zone)
            chosen_brightness = 0 if mobo.is_off else saved.brightness
            effective = LightingState(
                mode="off" if (mobo.is_off or chosen_brightness == 0) else "static",
                red=mobo.red,
                green=mobo.green,
                blue=mobo.blue,
                brightness=chosen_brightness,
                mobo_zone=saved.mobo_zone,
            )
            source = f"motherboard ({mobo.zone})"
        except MotherboardReadError:
            effective = saved
            source = "saved fallback"

        for group in groups:
            FuryController(group).apply_state(effective)
        if effective.mode == "off" or effective.brightness == 0:
            print(f"Restored via {source}: OFF.")
        else:
            print(f"Restored via {source}: Static {effective.hex_color} @ {effective.brightness}%.")
        return 0

    for group in groups:
        FuryController(group).apply_state(saved)
    if saved.mode == "off":
        print("Restored saved state: OFF.")
    else:
        print(f"Restored saved state: Static {saved.hex_color} @ {saved.brightness}%.")
    return 0


def cmd_mobo(args: argparse.Namespace) -> int:
    if args.mobo_cmd == "status":
        mobo = read_motherboard_color(zone="all")
        desc = "OFF" if mobo.is_off else f"{mobo.mode_name} {mobo.hex_color} @ {mobo.brightness_level}/5 ({mobo.brightness_percent}%)"
        rw_note = "verified writable (0x50/290B)" if mobo.writable else "read-only (descriptor not 0x50/290B)"
        print(f"Motherboard: {mobo.device_name} ({mobo.hidraw_path})")
        print(f"  Write guard: {rw_note}")
        print(f"  Global     : {desc}")
        return 0

    if args.mobo_cmd == "set":
        r, g, b = _parse_color_arg(args.color)
        level = validate_mobo_level(args.level)
        result = set_motherboard_static(r, g, b, level, save_flash=args.save_flash)
        persist_str = "saved to flash" if args.save_flash else "volatile preview (no flash write)"
        print(
            f"Motherboard Global set to {result.hex_color} @ {result.brightness_level}/5 "
            f"({result.brightness_percent}%) [{persist_str}]."
        )
    elif args.mobo_cmd == "off":
        turn_off_motherboard(save_flash=args.save_flash)
        persist_str = "saved to flash" if args.save_flash else "volatile preview (no flash write)"
        print(f"Motherboard Global turned OFF [{persist_str}].")
    else:
        raise ValueError(f"Unknown mobo command: {args.mobo_cmd}")

    if args.sync_ram:
        saved = load_config()
        groups = _require_devices()
        mobo_now = read_motherboard_color(zone="all")
        ram_brightness = (
            0
            if mobo_now.is_off
            else (saved.brightness if (saved is not None and saved.brightness > 0) else mobo_now.brightness_percent)
        )
        ram_state = LightingState(
            mode="sync-mobo",
            red=mobo_now.red,
            green=mobo_now.green,
            blue=mobo_now.blue,
            brightness=ram_brightness,
            mobo_zone="all",
        )
        for group in groups:
            FuryController(group).apply_state(ram_state)
        save_config(ram_state)
        print(
            f"Synced RAM: {'OFF' if (mobo_now.is_off or ram_brightness == 0) else f'{mobo_now.hex_color} @ {ram_brightness}%'}."
        )
    return 0


def cmd_autostart(args: argparse.Namespace) -> int:
    if args.action == "status":
        print("enabled" if is_autostart_enabled() else "disabled")
        return 0
    if args.action == "enable":
        unit = enable_autostart()
        print(f"Enabled login restore service: {unit}")
        return 0
    if args.action == "disable":
        disable_autostart()
        print("Disabled login restore service.")
        return 0
    raise ValueError(f"Unknown autostart action: {args.action}")


def cmd_gui(args: argparse.Namespace) -> int:
    from .gui import main as gui_main

    if getattr(args, "tray", False) and "--tray" not in sys.argv:
        sys.argv.append("--tray")
    return gui_main()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="furyrgb",
        description="Minimal, secure controller for Kingston FURY DDR4/DDR5 RGB RAM.",
    )
    parser.add_argument("--version", action="version", version=f"furyrgb {__version__}")

    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Detect Fury RAM and show current hardware/saved state")
    p_status.set_defaults(func=cmd_status)

    p_set = sub.add_parser("set", help="Set a static RGB color and brightness")
    p_set.add_argument("color", help="Color as #RRGGBB, RRGGBB, or R,G,B (e.g. #FF8800 or 255,136,0)")
    p_set.add_argument(
        "-b",
        "--brightness",
        type=int,
        default=80,
        help="Brightness percentage 0..100 (default: 80)",
    )
    p_set.add_argument("--no-save", action="store_true", help="Do not persist this setting as default")
    p_set.add_argument("--force-preamble", action="store_true", help="Force mode-switch preamble")
    p_set.set_defaults(func=cmd_set)

    p_off = sub.add_parser("off", help="Turn RAM RGB LEDs completely off")
    p_off.add_argument("--no-save", action="store_true", help="Do not persist OFF as default")
    p_off.add_argument("--force-preamble", action="store_true", help="Force mode-switch preamble")
    p_off.set_defaults(func=cmd_off)

    p_sync = sub.add_parser(
        "sync-mobo",
        help="Read MSI Mystic Light motherboard color (read-only) and mirror it to Fury RAM",
    )
    p_sync.add_argument(
        "--zone",
        choices=tuple(sorted(ZONE_SLOTS)),
        default="all",
        help="Motherboard zone to read (default: all / Global)",
    )
    p_sync.add_argument(
        "-b",
        "--brightness",
        type=int,
        default=None,
        help="Override brightness 0..100 (default: match motherboard brightness)",
    )
    p_sync.add_argument(
        "--static",
        action="store_true",
        help="Save as a fixed static color instead of re-reading motherboard on login",
    )
    p_sync.add_argument("--no-save", action="store_true", help="Do not persist this setting as default")
    p_sync.add_argument("--force-preamble", action="store_true", help="Force mode-switch preamble")
    p_sync.set_defaults(func=cmd_sync_mobo)

    p_restore = sub.add_parser("restore", help="Re-apply the last saved RGB/OFF/Match-Motherboard setting")
    p_restore.set_defaults(func=cmd_restore)

    p_mobo = sub.add_parser(
        "mobo",
        help="Control MSI Mystic Light (0db0:0076, Report 0x50) Global RGB (volatile by default)",
    )
    mobo_sub = p_mobo.add_subparsers(dest="mobo_cmd", required=True)

    p_mobo_status = mobo_sub.add_parser("status", help="Show MSI Mystic Light Global state and write-guard status")
    p_mobo_status.set_defaults(func=cmd_mobo)

    p_mobo_set = mobo_sub.add_parser("set", help="Set MSI Mystic Light Global static color")
    p_mobo_set.add_argument("color", help="Color as #RRGGBB, RRGGBB, or R,G,B")
    p_mobo_set.add_argument(
        "-l",
        "--level",
        type=int,
        default=4,
        choices=(1, 2, 3, 4, 5),
        help="Hardware brightness step 1..5 (20%%..100%%, default: 4)",
    )
    p_mobo_set.add_argument(
        "--save-flash",
        action="store_true",
        help="Commit to motherboard NVRAM flash (persists across power-off; omit for volatile preview)",
    )
    p_mobo_set.add_argument(
        "--sync-ram",
        action="store_true",
        help="Also mirror the new motherboard color to your Fury RAM sticks",
    )
    p_mobo_set.set_defaults(func=cmd_mobo)

    p_mobo_off = mobo_sub.add_parser("off", help="Turn MSI Mystic Light Global LEDs off")
    p_mobo_off.add_argument(
        "--save-flash",
        action="store_true",
        help="Commit OFF to motherboard NVRAM flash (omit for volatile preview)",
    )
    p_mobo_off.add_argument(
        "--sync-ram",
        action="store_true",
        help="Also turn Fury RAM LEDs off in sync-mobo mode",
    )
    p_mobo_off.set_defaults(func=cmd_mobo)

    p_auto = sub.add_parser("autostart", help="Manage systemd user service to restore color on login")
    p_auto.add_argument("action", choices=("enable", "disable", "status"))
    p_auto.set_defaults(func=cmd_autostart)

    p_gui = sub.add_parser("gui", help="Launch the desktop graphical interface")
    p_gui.add_argument("--tray", action="store_true", help="Start minimized in the taskbar system tray")
    p_gui.set_defaults(func=cmd_gui)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except (ValueError, RuntimeError, SMBusError, MotherboardReadError, MotherboardWriteError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
