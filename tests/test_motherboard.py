"""Unit and security tests for MSI Mystic Light reader & flash-safe RMW writer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from furyrgb import cli
from furyrgb.config import LightingState, load_config, save_config
from furyrgb.detect import DetectedStick, FuryDeviceGroup
from furyrgb.motherboard import (
    GLOBAL_BLUE_IDX,
    GLOBAL_GREEN_IDX,
    GLOBAL_MODE_IDX,
    GLOBAL_PARAM_IDX,
    GLOBAL_RED_IDX,
    GLOBAL_SUB_IDX,
    MSI_MODE_OFF,
    MSI_MODE_STATIC,
    REPORT_ID_CONFIG,
    REPORT_LEN_CONFIG,
    SAVE_FLASH_IDX,
    MotherboardReadError,
    MotherboardWriteError,
    build_msi_rmw_report_0x50,
    find_msi_mystic_light_hidraw,
    has_feature_report_0x50_290,
    pack_msi_static_param,
    parse_msi_report_0x50,
    read_motherboard_color,
    set_motherboard_static,
    turn_off_motherboard,
    validate_mobo_level,
)

# Real 221-byte HID report descriptor from MSI PRO B850M-P WIFI (0db0:0076)
REAL_MSI_0X50_DESCRIPTOR = bytes.fromhex(
    "0600ff0901a10185010901150026ff007508953f810209019102"
    "85500901150026ff007508962101b102"
    "85510901150026ff00750896d602b102"
    "85900901150026ff007508962d01b102"
    "85910901150026ff007508962d01b102"
    "85920901150026ff007508962d01b102"
    "85930901150026ff007508962d01b102"
    "85b00901150026ff00750896f802b102"
    "85b10901150026ff00750896f802b102"
    "85b20901150026ff00750896f802b102"
    "85b30901150026ff00750896f802b102"
    "85f00901150026ff007508953fb102"
    "85fa0901150026ff007508953f810209019102c0"
)

# Simulated older 185-byte MSI board sharing PID 0x0076 (Report ID 0x52, count 184)
OLDER_MSI_0X52_DESCRIPTOR = bytes.fromhex(
    "0600ff0901a10185520901150026ff00750895b8b102c0"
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

    # Slot 0: JARGB_1 (must remain untouched by Global RMW!)
    buf[1] = 0x02
    buf[2], buf[3], buf[4] = jargb1_rgb
    buf[15] = 0xB1
    buf[16] = 0x1E

    # Slot 17 (offset 273): Global / Sync-All
    off = 1 + 17 * 16
    buf[off] = global_mode
    buf[off + 1], buf[off + 2], buf[off + 3] = global_rgb
    # Palette colors 2..4 (must remain untouched by Global RMW!)
    buf[off + 4 : off + 13] = bytes([0x00, 0xFF, 0x00, 0x00, 0x00, 0xFF, 0xFF, 0xFF, 0xFF])
    buf[off + 14] = global_param
    return bytes(buf)


class TestMotherboardSyncAndSafety(unittest.TestCase):
    def test_hid_descriptor_parser_accepts_290b_0x50_and_rejects_older_boards(self) -> None:
        self.assertTrue(has_feature_report_0x50_290(REAL_MSI_0X50_DESCRIPTOR))
        self.assertFalse(has_feature_report_0x50_290(OLDER_MSI_0X52_DESCRIPTOR))
        self.assertFalse(has_feature_report_0x50_290(b""))
        # Wrong length for Report 0x50 (200 bytes instead of 289)
        wrong_len = bytes.fromhex("0600ff0901a10185500901150026ff00750895c8b102c0")
        self.assertFalse(has_feature_report_0x50_290(wrong_len))

    def test_pack_param_matches_live_hardware_bytes(self) -> None:
        # Matches live MSI B850M-P bytes: level 4 -> 0xB1, level 5 -> 0xB5
        self.assertEqual(pack_msi_static_param(4), 0xB1)
        self.assertEqual(pack_msi_static_param(5), 0xB5)
        self.assertEqual(pack_msi_static_param(1), 0xA5)
        for bad in (0, 6, -1, True, False, "4"):
            with self.assertRaises(ValueError):
                validate_mobo_level(bad)  # type: ignore[arg-type]

    def test_rmw_mutates_only_global_bytes_and_preserves_all_others(self) -> None:
        orig = _make_msi_0x50_report()
        updated = build_msi_rmw_report_0x50(
            orig,
            mode=MSI_MODE_STATIC,
            red=0xD0,
            green=0xD8,
            blue=0xE0,
            level=3,
            save_flash=False,
        )
        self.assertEqual(len(updated), REPORT_LEN_CONFIG)
        # Verify mutated bytes
        self.assertEqual(updated[GLOBAL_MODE_IDX], MSI_MODE_STATIC)
        self.assertEqual((updated[GLOBAL_RED_IDX], updated[GLOBAL_GREEN_IDX], updated[GLOBAL_BLUE_IDX]), (0xD0, 0xD8, 0xE0))
        self.assertEqual(updated[GLOBAL_SUB_IDX], 0x00)
        self.assertEqual(updated[GLOBAL_PARAM_IDX], pack_msi_static_param(3))
        self.assertEqual(updated[SAVE_FLASH_IDX], 0x00)

        # Verify ALL other 283 bytes are preserved verbatim!
        allowed_diff = {
            GLOBAL_MODE_IDX,
            GLOBAL_RED_IDX,
            GLOBAL_GREEN_IDX,
            GLOBAL_BLUE_IDX,
            GLOBAL_SUB_IDX,
            GLOBAL_PARAM_IDX,
            SAVE_FLASH_IDX,
        }
        for i in range(REPORT_LEN_CONFIG):
            if i not in allowed_diff:
                self.assertEqual(updated[i], orig[i], f"Unexpected modification at byte {i}")

        # Explicit save_flash=True with MSI_MODE_OFF keeps Global Sync active in Static #000000
        flashed = build_msi_rmw_report_0x50(orig, mode=MSI_MODE_OFF, save_flash=True)
        self.assertEqual(flashed[GLOBAL_MODE_IDX], MSI_MODE_STATIC)
        self.assertEqual((flashed[GLOBAL_RED_IDX], flashed[GLOBAL_GREEN_IDX], flashed[GLOBAL_BLUE_IDX]), (0, 0, 0))
        self.assertEqual(flashed[GLOBAL_PARAM_IDX], pack_msi_static_param(1))
        self.assertEqual(flashed[SAVE_FLASH_IDX], 0x01)
        parsed_off = parse_msi_report_0x50(flashed)
        self.assertTrue(parsed_off.is_off)
        self.assertEqual(parsed_off.brightness_level, 0)

    def test_write_refused_when_descriptor_not_0x50_290b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(OLDER_MSI_0X52_DESCRIPTOR)

            with self.assertRaises(MotherboardWriteError):
                set_motherboard_static(255, 255, 255, 3, sysfs_hidraw_root=root, use_lock=False)

    def test_write_rmw_flow_succeeds_with_verified_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(REAL_MSI_0X50_DESCRIPTOR)

            state = {"buf": _make_msi_0x50_report()}
            writes: list[bytes] = []

            def fake_read(_path: str) -> bytes:
                return state["buf"]

            def fake_write(_path: str, payload: bytes) -> None:
                writes.append(payload)
                state["buf"] = payload

            res = set_motherboard_static(
                0xC8,
                0xD0,
                0xD8,
                2,
                save_flash=False,
                sysfs_hidraw_root=root,
                use_lock=False,
                io_override=(fake_read, fake_write),
            )
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][SAVE_FLASH_IDX], 0x00)
            self.assertEqual(res.hex_color, "#C8D0D8")
            self.assertEqual(res.brightness_level, 2)
            self.assertTrue(res.writable)

            off_res = turn_off_motherboard(
                save_flash=False,
                sysfs_hidraw_root=root,
                use_lock=False,
                io_override=(fake_read, fake_write),
            )
            self.assertTrue(off_res.is_off)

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
            (root / "hidraw0" / "device").mkdir(parents=True)
            (root / "hidraw0" / "device" / "uevent").write_text(
                "HID_ID=0003:0000046D:0000C52B\nHID_NAME=Logitech Receiver\n"
            )
            (root / "hidraw12" / "device").mkdir(parents=True)
            (root / "hidraw12" / "device" / "uevent").write_text(
                "HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n"
            )
            (root / "hidraw12" / "device" / "report_descriptor").write_bytes(REAL_MSI_0X50_DESCRIPTOR)

            found = find_msi_mystic_light_hidraw(sysfs_hidraw_root=root)
            self.assertEqual(found, ("/dev/hidraw12", "MSI MYSTIC LIGHT"))

            mobo = read_motherboard_color(
                zone="all",
                sysfs_hidraw_root=root,
                report_reader=lambda _path: _make_msi_0x50_report(),
            )
            self.assertEqual(mobo.hex_color, "#7E2E12")
            self.assertEqual(mobo.hidraw_path, "/dev/hidraw12")
            self.assertTrue(mobo.writable)

    def test_sync_mobo_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "furyrgb" / "config.json"
            state = LightingState(mode="sync-mobo", red=0x7E, green=0x2E, blue=0x12, brightness=35, mobo_zone="all")
            save_config(state, cfg)
            loaded = load_config(cfg)
            self.assertEqual(loaded, state)
            self.assertEqual(loaded.brightness, 35)

    def test_restore_sync_mobo_preserves_custom_brightness(self) -> None:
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
