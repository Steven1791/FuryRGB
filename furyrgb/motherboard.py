"""Safe MSI Mystic Light USB HID reader & writer (0db0:0076, Report 0x50, 290 bytes).

Security & hardware safety guarantees:
- Strictly verifies VID/PID (0db0:0076) AND parses the kernel-exposed HID
  report descriptor to confirm Feature Report 0x50 has exact size 289 (+1 ID = 290)
  before permitting writes (refuses older 185-byte 0x52 boards sharing PID 0x0076).
- Validates `/dev/hidraw<N>` via `O_NOFOLLOW | O_CLOEXEC`, `S_ISCHR`, and exact
  sysfs `major:minor` device number match.
- Uses Read-Modify-Write (RMW) exclusively: reads the board's live 290-byte
  Report 0x50 and mutates ONLY the Global (Sync/All) slot (bytes 273..276,
  286..287) and commit byte (289), preserving all board-specific headers.
- Volatile by default (`byte 289 = 0x00`): never writes controller flash unless
  `save_flash=True` is explicitly requested.
- Serialized with an exclusive per-user `fcntl.flock` lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .protocol import validate_rgb

MSI_MYSTIC_VID = 0x0DB0
MSI_MYSTIC_PID_COMMON = 0x0076

REPORT_ID_CONFIG = 0x50
REPORT_PAYLOAD_LEN_CONFIG = 289  # Excluding 1-byte Report ID
REPORT_LEN_CONFIG = 290          # Including 1-byte Report ID

REPORT_ID_PER_LED = 0x51
REPORT_PAYLOAD_LEN_PER_LED = 726  # Excluding 1-byte Report ID (6 hdr + 240*3 RGB)
REPORT_LEN_PER_LED = 727          # Including 1-byte Report ID
MAX_DIRECT_LEDS_PER_ZONE = 240

# Global / Sync-All slot byte indices inside 290-byte Report 0x50
GLOBAL_MODE_IDX = 273
GLOBAL_RED_IDX = 274
GLOBAL_GREEN_IDX = 275
GLOBAL_BLUE_IDX = 276
GLOBAL_SUB_IDX = 286
GLOBAL_PARAM_IDX = 287
SAVE_FLASH_IDX = 289

MSI_MODE_OFF = 0x00
MSI_MODE_WAVE = 0x01
MSI_MODE_STATIC = 0x02
MSI_MODE_BREATHING = 0x04
MSI_MODE_RAINBOW = 0x05
MSI_MODE_DIRECT = 0x09

# Per-LED Report 0x51 header selectors (hdr0, hdr1) matching OpenRGB MSIMotherboard761Controller
DIRECT_ZONE_HEADERS: dict[str, tuple[int, int]] = {
    "jargb1": (0x04, 0x00),
    "jargb2": (0x04, 0x01),
    "jargb3": (0x04, 0x02),
    "jaf": (0x08, 0x00),
}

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


class MotherboardWriteError(OSError):
    """Raised when writing to the MSI Mystic Light HID controller is refused or fails."""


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
    writable: bool = False
    direct_writable: bool = False
    zone_led_counts: tuple[tuple[str, int], ...] = ()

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


def _hidiocsfeature(length: int) -> int:
    # Linux <linux/hidraw.h>: _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x06, len)
    return (3 << 30) | (ord("H") << 8) | 0x06 | (length << 16)


def _hidiocgfeature(length: int) -> int:
    # Linux <linux/hidraw.h>: _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x07, len)
    return (3 << 30) | (ord("H") << 8) | 0x07 | (length << 16)


def validate_mobo_level(level: int) -> int:
    """Validate MSI hardware brightness step in 1..5."""
    if isinstance(level, bool) or not isinstance(level, int) or not (1 <= level <= 5):
        raise ValueError(f"Motherboard brightness level must be an integer in 1..5, got {level!r}")
    return level


def pack_msi_static_param(level: int) -> int:
    """Encode byte 287 for MSI Report 0x50 Static mode (speed=1, use_palette=1, animate=1)."""
    lv = validate_mobo_level(level)
    # bit 7: animate=1, bit 6: dir=0, bit 5: use_palette=1, bits 4..2: level (1..5), bits 1..0: speed=1
    return (1 << 7) | (1 << 5) | (lv << 2) | 1


def _feature_report_payload_bytes(descriptor: bytes, target_report_id: int) -> int | None:
    """Parse a USB HID report descriptor and return the Feature report payload size in bytes."""
    if not descriptor or len(descriptor) > 4096:
        return None

    i = 0
    n = len(descriptor)
    report_id: int | None = None
    report_size_bits = 0
    report_count = 0
    feature_bits = 0
    saw_feature = False

    while i < n:
        prefix = descriptor[i]
        if prefix == 0xFE:
            # Long item: next byte is data length, followed by 1-byte tag + data
            if i + 2 >= n:
                return None
            data_len = descriptor[i + 1]
            i += 3 + data_len
            continue

        size_code = prefix & 0x03
        data_len = 4 if size_code == 3 else size_code
        item_type = (prefix >> 2) & 0x03  # 0=Main, 1=Global, 2=Local
        tag = (prefix >> 4) & 0x0F

        if i + 1 + data_len > n:
            return None

        raw = descriptor[i + 1 : i + 1 + data_len]
        val = int.from_bytes(raw, "little", signed=False) if data_len > 0 else 0
        i += 1 + data_len

        if item_type == 1:  # Global items
            if tag == 0x7:  # Report Size (bits)
                report_size_bits = val
            elif tag == 0x8:  # Report ID
                report_id = val
            elif tag == 0x9:  # Report Count
                report_count = val
        elif item_type == 0:  # Main items
            if tag == 0xB:  # Feature
                if report_id == target_report_id:
                    saw_feature = True
                    feature_bits += report_size_bits * report_count

    if not saw_feature or (feature_bits % 8) != 0:
        return None
    return feature_bits // 8


def has_feature_report_0x50_290(descriptor: bytes) -> bool:
    """Parse a USB HID report descriptor and confirm Feature Report 0x50 is 289 bytes (+1 ID = 290).

    Strictly prevents writing a 290-byte Report 0x50 payload to older MSI
    0db0:0076 motherboards (such as 185-byte Report 0x52 generations).
    """
    return _feature_report_payload_bytes(descriptor, REPORT_ID_CONFIG) == REPORT_PAYLOAD_LEN_CONFIG


def has_feature_report_0x51_727(descriptor: bytes) -> bool:
    """Confirm the HID report descriptor declares a 726-byte (+1 ID = 727) Feature Report 0x51."""
    return _feature_report_payload_bytes(descriptor, REPORT_ID_PER_LED) == REPORT_PAYLOAD_LEN_PER_LED


def parse_msi_zone_led_counts(report: bytes) -> dict[str, int]:
    """Read hardware-configured LED count bytes for direct ARGB zones from Report 0x50."""
    if len(report) < REPORT_LEN_CONFIG or report[0] != REPORT_ID_CONFIG:
        return {}
    counts: dict[str, int] = {}
    for zone_name in ("jargb1", "jargb2", "jargb3", "jaf"):
        slot_idx = ZONE_SLOTS[zone_name]
        offset = 1 + slot_idx * 16
        counts[zone_name] = int(report[offset + 15])
    return counts


def build_msi_direct_setup_report_0x50(
    current_report: bytes,
    *,
    zone_led_counts: dict[str, int] | None = None,
) -> bytes:
    """Build a strictly volatile (save_flash=0x00) Report 0x50 that enables Direct mode (0x09).

    Uses Read-Modify-Write on the live 290-byte Report 0x50 so all unrelated board
    slots are preserved untouched, and ALWAYS clears byte 289 (zero flash wear).
    """
    if len(current_report) != REPORT_LEN_CONFIG:
        raise MotherboardWriteError(
            f"Refusing Direct setup RMW: live report length is {len(current_report)}, expected {REPORT_LEN_CONFIG}"
        )
    if current_report[0] != REPORT_ID_CONFIG:
        raise MotherboardWriteError(
            f"Refusing Direct setup RMW: live report ID is 0x{current_report[0]:02X}, expected 0x{REPORT_ID_CONFIG:02X}"
        )

    buf = bytearray(current_report)
    counts = zone_led_counts or {}

    for zone_name in ("jargb1", "jargb2", "jargb3", "jaf"):
        slot_idx = ZONE_SLOTS[zone_name]
        off = 1 + slot_idx * 16
        existing_count = buf[off + 15]
        req_count = counts.get(zone_name, existing_count)
        led_count = max(existing_count, req_count, 30)
        led_count = min(max(int(led_count), 1), MAX_DIRECT_LEDS_PER_ZONE)
        buf[off] = MSI_MODE_DIRECT
        buf[off + 13] = 0x03
        buf[off + 14] = 0x15
        buf[off + 15] = led_count

    # Put Global / Sync-All slot into Direct mode so it does not override per-LED 0x51 frames
    buf[GLOBAL_MODE_IDX] = MSI_MODE_DIRECT
    buf[GLOBAL_SUB_IDX] = 0x03
    buf[GLOBAL_PARAM_IDX] = 0x95
    buf[SAVE_FLASH_IDX] = 0x00  # Strictly volatile — never write to NVRAM flash!
    return bytes(buf)


def build_msi_per_led_report_0x51(
    zone: str,
    colors: list[tuple[int, int, int]],
    *,
    led_count: int | None = None,
) -> bytes:
    """Build a 727-byte transient Feature Report 0x51 for per-LED Direct Mode."""
    if zone not in DIRECT_ZONE_HEADERS:
        raise ValueError(f"Unsupported direct MSI zone {zone!r}; valid zones: {sorted(DIRECT_ZONE_HEADERS)}")
    hdr0, hdr1 = DIRECT_ZONE_HEADERS[zone]
    count = len(colors) if led_count is None else int(led_count)
    if count < 1 or count > MAX_DIRECT_LEDS_PER_ZONE:
        raise ValueError(f"led_count must be in 1..{MAX_DIRECT_LEDS_PER_ZONE}, got {count!r}")

    buf = bytearray(REPORT_LEN_PER_LED)
    buf[0] = REPORT_ID_PER_LED
    buf[1] = 0x09
    buf[2] = hdr0
    buf[3] = hdr1
    buf[4] = 0x00
    buf[5] = 0x00
    buf[6] = count

    limit = min(len(colors), count)
    for i in range(limit):
        r, g, b = validate_rgb(*colors[i])
        base = 7 + i * 3
        buf[base] = r
        buf[base + 1] = g
        buf[base + 2] = b
    return bytes(buf)


def build_msi_rmw_report_0x50(
    current_report: bytes,
    *,
    mode: int,
    red: int = 0,
    green: int = 0,
    blue: int = 0,
    level: int = 4,
    save_flash: bool = False,
) -> bytes:
    """Apply a minimal Read-Modify-Write update to the Global slot of a live 290-byte 0x50 report."""
    if len(current_report) != REPORT_LEN_CONFIG:
        raise MotherboardWriteError(
            f"Refusing RMW: live report length is {len(current_report)}, expected {REPORT_LEN_CONFIG}"
        )
    if current_report[0] != REPORT_ID_CONFIG:
        raise MotherboardWriteError(
            f"Refusing RMW: live report ID is 0x{current_report[0]:02X}, expected 0x{REPORT_ID_CONFIG:02X}"
        )

    buf = bytearray(current_report)
    if mode == MSI_MODE_OFF:
        # Keep Global Sync active in Static mode with #000000 at min brightness step.
        # Setting mode=0x00 / param=0x00 releases Global override on B850 boards so
        # individual JARGB headers stay lit; Static #000000 keeps all synced LEDs dark.
        buf[GLOBAL_MODE_IDX] = MSI_MODE_STATIC
        buf[GLOBAL_RED_IDX] = 0
        buf[GLOBAL_GREEN_IDX] = 0
        buf[GLOBAL_BLUE_IDX] = 0
        buf[GLOBAL_SUB_IDX] = 0x00
        buf[GLOBAL_PARAM_IDX] = pack_msi_static_param(1)
    elif mode == MSI_MODE_STATIC:
        r, g, b = validate_rgb(red, green, blue)
        param = pack_msi_static_param(level)
        buf[GLOBAL_MODE_IDX] = MSI_MODE_STATIC
        buf[GLOBAL_RED_IDX] = r
        buf[GLOBAL_GREEN_IDX] = g
        buf[GLOBAL_BLUE_IDX] = b
        buf[GLOBAL_SUB_IDX] = 0x00
        buf[GLOBAL_PARAM_IDX] = param
    else:
        raise ValueError(f"Unsupported motherboard write mode: 0x{mode:02X}")

    buf[SAVE_FLASH_IDX] = 0x01 if save_flash else 0x00
    return bytes(buf)


def parse_msi_report_0x50(
    report: bytes,
    *,
    zone: str = "all",
    device_name: str = "MSI MYSTIC LIGHT",
    hidraw_path: str = "",
    writable: bool = False,
    direct_writable: bool = False,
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

    raw_level = (param >> 2) & 0x07
    if mode_code == MSI_MODE_OFF or (mode_code == MSI_MODE_STATIC and red == 0 and green == 0 and blue == 0):
        brightness_level = 0
        brightness_percent = 0
    else:
        brightness_level = min(max(raw_level, 1), 5)
        brightness_percent = brightness_level * 20

    zone_counts = tuple(parse_msi_zone_led_counts(report).items())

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
        writable=writable,
        direct_writable=direct_writable,
        zone_led_counts=zone_counts,
    )


def _mobo_lock_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        base = Path(runtime_dir)
        if base.is_dir() and not base.is_symlink():
            return base / "furyrgb-mobo.lock"
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "furyrgb"
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return cache_dir / "furyrgb-mobo.lock"


@contextlib.contextmanager
def _mobo_process_lock() -> Iterator[None]:
    lock_path = _mobo_lock_path()
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MotherboardWriteError(f"Refusing non-regular lock file: {lock_path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _parse_sysfs_dev_numbers(entry: Path) -> tuple[int, int] | None:
    try:
        raw = (entry / "dev").read_text(encoding="utf-8", errors="ignore").strip()
        maj_s, min_s = raw.split(":", 1)
        return int(maj_s), int(min_s)
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class _MsiHidDevice:
    device_path: str
    device_name: str
    sysfs_entry: Path
    descriptor_verified_0x50: bool
    descriptor_verified_0x51: bool
    expected_devnum: tuple[int, int] | None


def _locate_msi_device(
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
) -> _MsiHidDevice | None:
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
            desc_ok_50 = False
            desc_ok_51 = False
            try:
                desc_bytes = (entry / "device" / "report_descriptor").read_bytes()
                desc_ok_50 = has_feature_report_0x50_290(desc_bytes)
                desc_ok_51 = has_feature_report_0x51_727(desc_bytes)
            except OSError:
                desc_ok_50 = False
                desc_ok_51 = False
            return _MsiHidDevice(
                device_path=f"/dev/{entry.name}",
                device_name=hid_name,
                sysfs_entry=entry,
                descriptor_verified_0x50=desc_ok_50,
                descriptor_verified_0x51=desc_ok_51,
                expected_devnum=_parse_sysfs_dev_numbers(entry),
            )

    return None


def find_msi_mystic_light_hidraw(
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
) -> tuple[str, str] | None:
    """Locate the `/dev/hidraw<N>` node for MSI Mystic Light (0db0:0076)."""
    dev = _locate_msi_device(sysfs_hidraw_root=sysfs_hidraw_root)
    if dev is None:
        return None
    return dev.device_path, dev.device_name


def _open_verified_hidraw(dev: _MsiHidDevice, *, writable: bool) -> int:
    flags = (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC
    err_cls = MotherboardWriteError if writable else MotherboardReadError
    try:
        fd = os.open(dev.device_path, flags)
    except PermissionError as exc:
        mode_str = "read/write" if writable else "read-only"
        raise err_cls(f"Permission denied opening {dev.device_path} ({mode_str}).") from exc
    except OSError as exc:
        raise err_cls(f"Failed opening {dev.device_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISCHR(st.st_mode):
            raise err_cls(f"Refusing {dev.device_path}: not a character device")
        if dev.expected_devnum is not None:
            actual = (os.major(st.st_rdev), os.minor(st.st_rdev))
            if actual != dev.expected_devnum:
                raise err_cls(
                    f"Refusing {dev.device_path}: device number {actual} does not match sysfs {dev.expected_devnum}"
                )
    except Exception:
        os.close(fd)
        raise
    return fd


def _read_feature_0x50_fd(fd: int, device_path: str) -> bytes:
    buf = bytearray(REPORT_LEN_CONFIG)
    buf[0] = REPORT_ID_CONFIG
    try:
        res = fcntl.ioctl(fd, _hidiocgfeature(len(buf)), buf)
    except OSError as exc:
        raise MotherboardReadError(f"HIDIOCGFEATURE(0x50) failed on {device_path}: {exc}") from exc
    return bytes(buf[:res])


def _read_hidraw_feature_0x50(device_path: str, dev: _MsiHidDevice | None = None) -> bytes:
    if dev is not None:
        fd = _open_verified_hidraw(dev, writable=False)
    else:
        fd = os.open(device_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        st = os.fstat(fd)
        if not stat.S_ISCHR(st.st_mode):
            os.close(fd)
            raise MotherboardReadError(f"Refusing {device_path}: not a character device")
    try:
        return _read_feature_0x50_fd(fd, device_path)
    finally:
        os.close(fd)


def read_motherboard_color(
    *,
    zone: str = "all",
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
    report_reader: Callable[[str], bytes] | None = None,
) -> MotherboardColor:
    """Read the current MSI Mystic Light color from the motherboard (read-only)."""
    dev = _locate_msi_device(sysfs_hidraw_root=sysfs_hidraw_root)
    if dev is None:
        raise MotherboardReadError(
            "No supported MSI Mystic Light controller (0db0:0076) detected."
        )
    if report_reader is not None:
        report = report_reader(dev.device_path)
    else:
        report = _read_hidraw_feature_0x50(dev.device_path, dev=dev)
    return parse_msi_report_0x50(
        report,
        zone=zone,
        device_name=dev.device_name,
        hidraw_path=dev.device_path,
        writable=dev.descriptor_verified_0x50,
        direct_writable=dev.descriptor_verified_0x50 and dev.descriptor_verified_0x51,
    )


def set_motherboard_global(
    *,
    mode: int,
    red: int = 0,
    green: int = 0,
    blue: int = 0,
    level: int = 4,
    save_flash: bool = False,
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
    use_lock: bool = True,
    io_override: tuple[Callable[[str], bytes], Callable[[str, bytes], None]] | None = None,
) -> MotherboardColor:
    """Safely update MSI Mystic Light Global (Sync/All) state via Read-Modify-Write.

    Defaults to `save_flash=False` (volatile, zero NVRAM wear). Refuses writes
    if the device's HID report descriptor does not explicitly advertise a
    290-byte Feature Report 0x50.
    """
    dev = _locate_msi_device(sysfs_hidraw_root=sysfs_hidraw_root)
    if dev is None:
        raise MotherboardWriteError(
            "No supported MSI Mystic Light controller (0db0:0076) detected."
        )
    if not dev.descriptor_verified_0x50:
        raise MotherboardWriteError(
            f"Refusing write to {dev.device_path}: HID report descriptor does not declare "
            "a 290-byte Feature Report 0x50 (unsafe or different MSI protocol generation)."
        )

    def _do_write() -> MotherboardColor:
        if io_override is not None:
            reader, writer = io_override
            live_report = reader(dev.device_path)
            updated = build_msi_rmw_report_0x50(
                live_report,
                mode=mode,
                red=red,
                green=green,
                blue=blue,
                level=level,
                save_flash=save_flash,
            )
            writer(dev.device_path, updated)
            verify_report = reader(dev.device_path)
            return parse_msi_report_0x50(
                verify_report,
                zone="all",
                device_name=dev.device_name,
                hidraw_path=dev.device_path,
                writable=True,
                direct_writable=dev.descriptor_verified_0x51,
            )

        fd = _open_verified_hidraw(dev, writable=True)
        try:
            live_report = _read_feature_0x50_fd(fd, dev.device_path)
            updated = build_msi_rmw_report_0x50(
                live_report,
                mode=mode,
                red=red,
                green=green,
                blue=blue,
                level=level,
                save_flash=save_flash,
            )
            payload = bytearray(updated)
            try:
                fcntl.ioctl(fd, _hidiocsfeature(len(payload)), payload)
            except OSError as exc:
                raise MotherboardWriteError(
                    f"HIDIOCSFEATURE(0x50) failed on {dev.device_path}: {exc}"
                ) from exc

            # Allow the Nuvoton MCU brief settle time before readback verification
            time.sleep(0.05)
            verify_report = _read_feature_0x50_fd(fd, dev.device_path)
            return parse_msi_report_0x50(
                verify_report,
                zone="all",
                device_name=dev.device_name,
                hidraw_path=dev.device_path,
                writable=True,
                direct_writable=dev.descriptor_verified_0x51,
            )
        finally:
            os.close(fd)

    if use_lock:
        with _mobo_process_lock():
            return _do_write()
    return _do_write()


def set_motherboard_static(
    red: int,
    green: int,
    blue: int,
    level: int = 4,
    *,
    save_flash: bool = False,
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
    use_lock: bool = True,
    io_override: tuple[Callable[[str], bytes], Callable[[str, bytes], None]] | None = None,
) -> MotherboardColor:
    """Set MSI Mystic Light Global static color and hardware brightness step (1..5)."""
    return set_motherboard_global(
        mode=MSI_MODE_STATIC,
        red=red,
        green=green,
        blue=blue,
        level=level,
        save_flash=save_flash,
        sysfs_hidraw_root=sysfs_hidraw_root,
        use_lock=use_lock,
        io_override=io_override,
    )


def turn_off_motherboard(
    *,
    save_flash: bool = False,
    sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
    use_lock: bool = True,
    io_override: tuple[Callable[[str], bytes], Callable[[str, bytes], None]] | None = None,
) -> MotherboardColor:
    """Turn off MSI Mystic Light Global lighting."""
    return set_motherboard_global(
        mode=MSI_MODE_OFF,
        save_flash=save_flash,
        sysfs_hidraw_root=sysfs_hidraw_root,
        use_lock=use_lock,
        io_override=io_override,
    )


class MsiDirectSession:
    """Flash-safe transient per-LED Direct Mode session for MSI 0db0:0076 (Report 0x51).

    Security & hardware safety guarantees:
    - Requires HID report descriptor verification for BOTH Report 0x50 (290B)
      and Report 0x51 (727B).
    - Snapshots live Report 0x50 on entry and puts zones into Direct mode (0x09)
      with byte 289 strictly forced to 0x00 (zero NVRAM flash wear).
    - Streams transient 727-byte Report 0x51 per-LED frames.
    - Cleanly restores the volatile Report 0x50 snapshot on close when requested.
    """

    def __init__(
        self,
        *,
        sysfs_hidraw_root: Path = Path("/sys/class/hidraw"),
        use_lock: bool = True,
        io_override: tuple[Callable[[str], bytes], Callable[[str, bytes], None]] | None = None,
    ) -> None:
        self._sysfs_root = sysfs_hidraw_root
        self._use_lock = use_lock
        self._io_override = io_override
        self._dev: _MsiHidDevice | None = None
        self._fd: int | None = None
        self._saved_report_0x50: bytes | None = None
        self._base_report_0x50: bytes | None = None
        self._zone_counts: dict[str, int] = {}
        self._active_zone_counts: dict[str, int] = {}
        self._last_zone_payloads: dict[str, bytes] = {}

    @property
    def is_open(self) -> bool:
        return self._dev is not None and (self._fd is not None or self._io_override is not None)

    def _send_feature(self, payload: bytes) -> None:
        assert self._dev is not None
        if self._io_override is not None:
            _reader, writer = self._io_override
            writer(self._dev.device_path, payload)
            return
        assert self._fd is not None
        buf = bytearray(payload)
        try:
            fcntl.ioctl(self._fd, _hidiocsfeature(len(buf)), buf)
        except OSError as exc:
            raise MotherboardWriteError(
                f"HIDIOCSFEATURE(0x{payload[0]:02X}) failed on {self._dev.device_path}: {exc}"
            ) from exc

    def open(self, *, zone_led_counts: dict[str, int] | None = None) -> None:
        """Open verified hidraw device, snapshot Report 0x50, and enter volatile Direct mode."""
        if self.is_open:
            return
        dev = _locate_msi_device(sysfs_hidraw_root=self._sysfs_root)
        if dev is None:
            raise MotherboardWriteError(
                "No supported MSI Mystic Light controller (0db0:0076) detected."
            )
        if not (dev.descriptor_verified_0x50 and dev.descriptor_verified_0x51):
            raise MotherboardWriteError(
                f"Refusing Direct Mode on {dev.device_path}: HID report descriptor does not "
                "declare both Report 0x50 (290B) and Report 0x51 (727B)."
            )

        self._dev = dev
        self._zone_counts = dict(zone_led_counts or {})
        self._last_zone_payloads.clear()

        def _init_io() -> None:
            if self._io_override is not None:
                reader, _writer = self._io_override
                live_report = reader(dev.device_path)
            else:
                self._fd = _open_verified_hidraw(dev, writable=True)
                live_report = _read_feature_0x50_fd(self._fd, dev.device_path)

            # Force byte 289 = 0x00 on the restore snapshot so restoring never wears flash!
            snap = bytearray(live_report)
            if len(snap) == REPORT_LEN_CONFIG:
                snap[SAVE_FLASH_IDX] = 0x00
                self._saved_report_0x50 = bytes(snap)
                self._base_report_0x50 = bytes(snap)

            setup_report = build_msi_direct_setup_report_0x50(
                live_report,
                zone_led_counts=self._zone_counts,
            )
            self._send_feature(setup_report)
            self._active_zone_counts = parse_msi_zone_led_counts(setup_report)

        try:
            if self._use_lock:
                with _mobo_process_lock():
                    _init_io()
            else:
                _init_io()
        except Exception:
            self.close(restore_previous=False)
            raise

    def write_zones(
        self,
        colors_by_zone: dict[str, list[tuple[int, int, int]]],
        *,
        pad_count: int = 30,
    ) -> int:
        """Stream transient Report 0x51 frames for each provided ARGB zone.

        Returns the number of zones transmitted (skips unchanged frames).
        """
        if not self.is_open:
            raise MotherboardWriteError("MsiDirectSession is not open")

        setup_report: bytes | None = None
        grown_zones: dict[str, int] = {}
        for zone_name, colors in colors_by_zone.items():
            if zone_name not in DIRECT_ZONE_HEADERS:
                continue
            hw_count = max(len(colors), self._zone_counts.get(zone_name, 0), pad_count)
            hw_count = min(max(hw_count, 1), MAX_DIRECT_LEDS_PER_ZONE)
            if hw_count > self._active_zone_counts.get(zone_name, 0):
                grown_zones[zone_name] = hw_count

        if grown_zones and self._base_report_0x50 is not None:
            self._zone_counts.update(grown_zones)
            setup_report = build_msi_direct_setup_report_0x50(
                self._base_report_0x50,
                zone_led_counts=self._zone_counts,
            )
            self._last_zone_payloads.clear()

        packets: list[tuple[str, bytes]] = []
        for zone_name, colors in colors_by_zone.items():
            if zone_name not in DIRECT_ZONE_HEADERS:
                continue
            hw_count = max(len(colors), self._zone_counts.get(zone_name, 0), pad_count)
            hw_count = min(max(hw_count, 1), MAX_DIRECT_LEDS_PER_ZONE)
            pkt = build_msi_per_led_report_0x51(zone_name, colors, led_count=hw_count)
            if self._last_zone_payloads.get(zone_name) != pkt:
                packets.append((zone_name, pkt))

        if setup_report is None and not packets:
            return 0

        def _send_all() -> None:
            if setup_report is not None:
                self._send_feature(setup_report)
                self._active_zone_counts = parse_msi_zone_led_counts(setup_report)
            for zone_name, pkt in packets:
                self._send_feature(pkt)
                self._last_zone_payloads[zone_name] = pkt

        if self._use_lock:
            with _mobo_process_lock():
                _send_all()
        else:
            _send_all()
        return len(packets)

    def close(self, *, restore_previous: bool = True) -> None:
        """Close the Direct Mode session, optionally restoring the volatile Report 0x50 snapshot."""
        try:
            if restore_previous and self.is_open and self._saved_report_0x50 is not None:
                def _restore() -> None:
                    assert self._saved_report_0x50 is not None
                    self._send_feature(self._saved_report_0x50)

                try:
                    if self._use_lock:
                        with _mobo_process_lock():
                            _restore()
                    else:
                        _restore()
                except OSError:
                    pass
        finally:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            self._dev = None
            self._saved_report_0x50 = None
            self._base_report_0x50 = None
            self._active_zone_counts.clear()
            self._last_zone_payloads.clear()

    def __enter__(self) -> MsiDirectSession:
        self.open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close(restore_previous=True)
