"""Unit and security tests for read-only MSI Mystic Light motherboard sync."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from furyrgb.config import LightingState, load_config, save_config
from furyrgb.motherboard import (
    REPORT_ID_CONFIG,
    REPORT_LEN_CONFIG,
    MotherboardReadError,
    find_msi_mystic_light_hidraw,
    parse_msi_report_0x50,
    read_motherboard_color,
)


def _make_msi_0x50_report(
    *,
    global_mode: int = 0x02,
    global_rgb: tuple[int, int, int] = (0x7E, 0x2E, 0x12),
    global_param: int = 0xB1,  # brightness level 4 (80%)
    jargb1_rgb: tuple[int, int, int] = (0xFF, 0x10, 0x15),
) -> bytes:
    buf = bytearray(REPORT_LEN_CONFIG)
    buf[0] = REPORT_ID_CONFIG

    # Slot 0: JARGB_1
    buf[1] = 0x02
    buf[2], buf[3], buf[4] = jargb1_rgb
    buf[15] = 0xB1

    # Slot 17 (offset 273): Global / Sync-All
    off = 1 + 17 * 16
    buf[off] = global_mode
    buf[off + 1], buf[off + 2], buf[off + 3] = global_rgb
    buf[off + 14] = global_param
    return bytes(buf)


class TestMotherboardSync(unittest.TestCase):
    def test_parse_global_amber_report(self) -> None:
        report = _make_msi_0x50_report()
        color = parse_msi_report_0x50(report, zone="all")
        self.assertEqual(color.mode_code, 0x02)
        self.assertEqual(color.mode_name, "Static")
        self.assertEqual((color.red, color.green, color.blue), (0x7E, 0x2E, 0x12))
        self.assertEqual(color.hex_color, "#7E2E12")
        self.assertEqual(color.brightness_level, 4)
        self.assertEqual(color.brightness_percent, 80)
        self.assertFalse(color.is_off)

    def test_parse_specific_zone_and_off_mode(self) -> None:
        report = _make_msi_0x50_report(global_mode=0x00, global_rgb=(0, 0, 0), global_param=0x00)
        off_color = parse_msi_report_0x50(report, zone="all")
        self.assertTrue(off_color.is_off)
        self.assertEqual(off_color.brightness_percent, 0)

        j1 = parse_msi_report_0x50(report, zone="jargb1")
        self.assertEqual(j1.hex_color, "#FF1015")
        self.assertEqual(j1.brightness_percent, 80)

    def test_parse_rejects_malformed_reports_and_zones(self) -> None:
        with self.assertRaises(MotherboardReadError):
            parse_msi_report_0x50(b"\x50" * 100)
        bad_id = bytearray(REPORT_LEN_CONFIG)
        bad_id[0] = 0x52
        with self.assertRaises(MotherboardReadError):
            parse_msi_report_0x50(bytes(bad_id))
        with self.assertRaises(ValueError):
            parse_msi_report_0x50(_make_msi_0x50_report(), zone="nonexistent")

    def test_sysfs_hidraw_discovery_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-MSI HID device
            (root / "hidraw0" / "device").mkdir(parents=True)
            (root / "hidraw0" / "device" / "uevent").write_text(
                "HID_ID=0003:0000046D:0000C52B\nHID_NAME=Logitech Receiver\n"
            )
            # MSI Mystic Light device
            (root / "hidraw12" / "device").mkdir(parents=True)
            (root / "hidraw12" / "device" / "uevent").write_text(
                "HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n"
            )

            found = find_msi_mystic_light_hidraw(sysfs_hidraw_root=root)
            self.assertEqual(found, ("/dev/hidraw12", "MSI MYSTIC LIGHT"))

            mobo = read_motherboard_color(
                zone="all",
                sysfs_hidraw_root=root,
                report_reader=lambda _path: _make_msi_0x50_report(),
            )
            self.assertEqual(mobo.hex_color, "#7E2E12")
            self.assertEqual(mobo.hidraw_path, "/dev/hidraw12")

    def test_sync_mobo_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "furyrgb" / "config.json"
            state = LightingState(mode="sync-mobo", red=0x7E, green=0x2E, blue=0x12, brightness=35, mobo_zone="all")
            save_config(state, cfg)
            loaded = load_config(cfg)
            self.assertEqual(loaded, state)
            self.assertEqual(loaded.brightness, 35)

    def test_restore_sync_mobo_preserves_custom_brightness(self) -> None:
        from unittest import mock

        from furyrgb import cli
        from furyrgb.detect import DetectedStick, FuryDeviceGroup

        saved = LightingState(mode="sync-mobo", red=0x10, green=0x20, blue=0x30, brightness=35, mobo_zone="all")
        live_mobo = parse_msi_report_0x50(_make_msi_0x50_report(global_rgb=(0x7E, 0x2E, 0x12), global_param=0xB1))
        fake_group = FuryDeviceGroup(
            bus_number=9,
            adapter_name="SMBus PIIX4",
            generation="DDR5",
            base_address=0x60,
            sticks=(DetectedStick(9, 0, 0x60, "DDR5", 0x10, "Kingston FURY Beast DDR5", "KF560C40-16"),),
        )
        applied_states: list[LightingState] = []

        class _DummyCtrl:
            def __init__(self, _group) -> None:
                pass

            def apply_state(self, st: LightingState) -> None:
                applied_states.append(st)

        with (
            mock.patch.object(cli, "load_config", return_value=saved),
            mock.patch.object(cli, "_require_devices", return_value=[fake_group]),
            mock.patch.object(cli, "read_motherboard_color", return_value=live_mobo),
            mock.patch.object(cli, "FuryController", _DummyCtrl),
        ):
            rc = cli.cmd_restore(mock.MagicMock())
        self.assertEqual(rc, 0)
        self.assertEqual(len(applied_states), 1)
        self.assertEqual((applied_states[0].red, applied_states[0].green, applied_states[0].blue), (0x7E, 0x2E, 0x12))
        self.assertEqual(applied_states[0].brightness, 35)


if __name__ == "__main__":
    unittest.main()
