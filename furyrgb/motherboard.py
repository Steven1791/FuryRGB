"""Read-only MSI Mystic Light USB HID reader (0db0:0076, Report 0x50).

Strictly read-only: opens `/dev/hidraw<N>` with `O_RDONLY | O_NOFOLLOW | O_CLOEXEC`
and only issues `HIDIOCGFEATURE` (Get Feature Report). Never writes to the
motherboard controller.
"""

from __future__ import annotations

import fcntl
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MSI_MYSTIC_VID = 0x0DB0
MSI_MYSTIC_PID_COMMON = 0x0076

REPORT_ID_CONFIG = 0x50
REPORT_LEN_CONFIG = 290

# Slot indices inside Report 0x50 (each slot is 16 bytes starting at byte 1)
ZONE_SLOTS: dict[str, int] = {
    "jargb1": 0,
    "jargb2": 1,
    "jargb3": 2,
    "jaf": 3,
    "jrgb1": 9,
    "all": 17,  # Global / Sync-All slot (bytes 273..288)
}

MSI_0X50_MODES: dict[int, str] = {
    0x00: "Off",
    0x01: "Wave",
    0x02: "Static",
    0x04: "Breathing",
    0x05: "Rainbow",
    0x09: "Direct",
}

_HIDRAW_RE = re.compile(r"^hidraw(\d+)$")


class MotherboardReadError(OSError):
    """Raised when the MSI Mystic Light HID controller cannot be read."""


@dataclass(frozen=True)
class MotherboardColor:
    """Color and brightness read from an MSI Mystic Light zone."""

    device_name: str
    hidraw_path: str
    zone: str
    mode_code: int
    mode_name: str
    red: int
    green: int
    blue: int
    brightness_level: int  # 0..5 hardware steps
    brightness_percent: int  # 0..100 mapped for Fury RAM

    @property
    def is_off(self) -> bool:
        return (
            self.mode_code == 0x00
            or self.brightness_percent == 0
            or (self.red == 0 and self.green == 0 and self.blue == 0)
        )

    @property
    def hex_color(self) -> str:
        return f"#{self.red:02X}{self.green:02X}{self.blue:02X}"


def _hidiocgfeature(length: int) -> int:
    # Linux <linux/hidraw.h>: _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x07, len)
    return (3 << 30) | (ord("H") << 8) | 0x07 | (length << 16)


def parse_msi_report_0x50(
    report: bytes,
    *,
    zone: str = "all",
    device_name: str = "MSI MYSTIC LIGHT",
    hidraw_path: str = "",
) -> MotherboardColor:
    """Decode a 290-byte MSI Mystic Light Feature Report 0x50."""
    if zone not in ZONE_SLOTS:
        raise ValueError(f"Unknown MSI zone {zone!r}; valid zones: {sorted(ZONE_SLOTS)}")
    if len(report) < REPORT_LEN_CONFIG:
        raise MotherboardReadError(
            f"Unexpected MSI report 0x50 length: got {len(report)} bytes, expected {REPORT_LEN_CONFIG}"
        )
    if report[0] != REPORT_ID_CONFIG:
        raise MotherboardReadError(
            f"Unexpected MSI report ID: 0x{report[0]:02X} (expected 0x{REPORT_ID_CONFIG:02X})"
        )

    slot_idx = ZONE_SLOTS[zone]
    offset = 1 + slot_idx * 16

    mode_code = report[offset]
    red = report[offset + 1]
    green = report[offset + 2]
    blue = report[offset + 3]
    param = report[offset + 14]

    # Byte +14 packs bits 2..4 as brightness level 1..5 (5 = max)
    raw_level = (param >> 2) & 0x07
    if mode_code == 0x00:
        brightness_level = 0
        brightness_percent = 0
    else:
        brightness_level = min(max(raw_level, 1), 5)
        brightness_percent = brightness_level * 20

    return MotherboardColor(
        device_name=device_name,
        hidraw_path=hidraw_path,
        zone=zone,
        mode_code=mode_code,
        mode_name=MSI_0X50_MODES.get(mode_code, f"Mode 0x{mode_code:02X}"),
        red=red,
        green=green,
        blue=blue,
        brightness_level=brightness_level,
        brightness_percent=brightness_percent,
    )


def find_msi_mystic_light_hidraw(
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
) -> tuple[str, str] | None:
    """Locate the `/dev/hidraw<N>` node for MSI Mystic Light (0db0:0076)."""
    if not sysfs_hidraw_root.is_dir():
        return None

    expected_hid_id = f"0003:{MSI_MYSTIC_VID:08X}:{MSI_MYSTIC_PID_COMMON:08X}"

    for entry in sorted(sysfs_hidraw_root.iterdir(), key=lambda p: p.name):
        if not _HIDRAW_RE.match(entry.name):
            continue
        uevent_path = entry / "device" / "uevent"
        try:
            uevent = uevent_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        hid_id = ""
        hid_name = "MSI MYSTIC LIGHT"
        for line in uevent.splitlines():
            if line.startswith("HID_ID="):
                hid_id = line.split("=", 1)[1].strip().upper()
            elif line.startswith("HID_NAME="):
                hid_name = line.split("=", 1)[1].strip() or hid_name

        if hid_id == expected_hid_id:
            return f"/dev/{entry.name}", hid_name

    return None


def _read_hidraw_feature_0x50(device_path: str) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(device_path, flags)
    except PermissionError as exc:
        raise MotherboardReadError(
            f"Permission denied opening {device_path} (read-only)."
        ) from exc
    except OSError as exc:
        raise MotherboardReadError(f"Failed opening {device_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISCHR(st.st_mode):
            raise MotherboardReadError(f"Refusing {device_path}: not a character device")

        buf = bytearray(REPORT_LEN_CONFIG)
        buf[0] = REPORT_ID_CONFIG
        try:
            res = fcntl.ioctl(fd, _hidiocgfeature(len(buf)), buf)
        except OSError as exc:
            raise MotherboardReadError(
                f"HIDIOCGFEATURE(0x50) failed on {device_path}: {exc}"
            ) from exc
        return bytes(buf[:res])
    finally:
        os.close(fd)


def read_motherboard_color(
    *,
    zone: str = "all",
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
    report_reader: Callable[[str], bytes] = _read_hidraw_feature_0x50,
) -> MotherboardColor:
    """Read the current MSI Mystic Light color from the motherboard (read-only)."""
    found = find_msi_mystic_light_hidraw(sysfs_hidraw_root=sysfs_hidraw_root)
    if found is None:
        raise MotherboardReadError(
            "No supported MSI Mystic Light controller (0db0:0076) detected."
        )
    device_path, device_name = found
    report = report_reader(device_path)
    return parse_msi_report_0x50(
        report,
        zone=zone,
        device_name=device_name,
        hidraw_path=device_path,
    )
