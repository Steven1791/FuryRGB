"""Pure-stdlib Linux I2C/SMBus ioctl wrapper with strict device validation & locking.

Zero third-party dependencies: communicates directly with Linux `/dev/i2c-<N>`
character devices using `fcntl.ioctl` and `ctypes` structures matching
`<linux/i2c.h>` and `<linux/i2c-dev.h>`.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import os
import stat
from pathlib import Path
from typing import Iterator, Protocol

# Linux <linux/i2c-dev.h> constants
I2C_SLAVE = 0x0703
I2C_SMBUS = 0x0720
I2C_CHAR_MAJOR = 89

# Linux <linux/i2c.h> SMBus constants
I2C_SMBUS_WRITE = 0
I2C_SMBUS_READ = 1
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_WORD_DATA = 3


class _I2CSmbusData(ctypes.Union):
    _fields_ = [
        ("byte", ctypes.c_uint8),
        ("word", ctypes.c_uint16),
        ("block", ctypes.c_uint8 * 34),
    ]


class _I2CSmbusIoctlData(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(_I2CSmbusData)),
    ]


class SMBusError(OSError):
    """Raised when an SMBus I/O or device validation operation fails."""


class SMBusInterface(Protocol):
    """Minimal SMBus protocol implemented by LinuxSMBus and unit-test fakes."""

    bus_number: int

    def write_byte_data(self, addr: int, register: int, value: int) -> None: ...

    def read_word_data(self, addr: int, register: int) -> int: ...

    def close(self) -> None: ...


def _validate_bus_number(bus_number: int) -> int:
    if isinstance(bus_number, bool) or not isinstance(bus_number, int) or not (0 <= bus_number <= 4096):
        raise ValueError(f"Invalid I2C bus number: {bus_number!r}")
    return bus_number


def _validate_addr(addr: int) -> int:
    # Restrict to valid 7-bit user-addressable SMBus range (exclude reserved 0x00..0x07, 0x78..0x7F)
    if isinstance(addr, bool) or not isinstance(addr, int) or not (0x08 <= addr <= 0x77):
        raise ValueError(f"Invalid 7-bit SMBus address: 0x{addr:02X}" if isinstance(addr, int) else f"Invalid address: {addr!r}")
    return addr


def _validate_u8(name: str, val: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 0xFF):
        raise ValueError(f"{name} must be 0..255, got {val!r}")
    return val


def _lock_file_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        base = Path(runtime_dir)
        if base.is_dir() and not base.is_symlink():
            return base / "furyrgb.lock"
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "furyrgb"
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return cache_dir / "furyrgb.lock"


@contextlib.contextmanager
def smbus_process_lock() -> Iterator[None]:
    """Serialize FuryRGB SMBus transactions across concurrent processes."""
    lock_path = _lock_file_path()
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SMBusError(f"Refusing non-regular lock file: {lock_path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class LinuxSMBus:
    """Secure Linux `/dev/i2c-<N>` SMBus client using stdlib ioctl only."""

    def __init__(self, bus_number: int) -> None:
        self.bus_number = _validate_bus_number(bus_number)
        self.device_path = f"/dev/i2c-{self.bus_number}"
        self._current_addr: int | None = None
        self._fd: int | None = None

        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(self.device_path, flags)
        except PermissionError as exc:
            raise SMBusError(
                f"Permission denied opening {self.device_path}. "
                "Ensure your user has rw access to the SMBus i2c device."
            ) from exc
        except OSError as exc:
            raise SMBusError(f"Failed to open {self.device_path}: {exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != I2C_CHAR_MAJOR:
                raise SMBusError(
                    f"Refusing {self.device_path}: not a Linux I2C character device (major {I2C_CHAR_MAJOR})"
                )
        except Exception:
            os.close(fd)
            raise

        self._fd = fd

    def __enter__(self) -> LinuxSMBus:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
                self._current_addr = None

    def _require_fd(self) -> int:
        if self._fd is None:
            raise SMBusError("SMBus device is closed")
        return self._fd

    def _select_slave(self, addr: int) -> None:
        valid_addr = _validate_addr(addr)
        fd = self._require_fd()
        if self._current_addr != valid_addr:
            try:
                fcntl.ioctl(fd, I2C_SLAVE, valid_addr)
            except OSError as exc:
                raise SMBusError(
                    f"Failed selecting SMBus address 0x{valid_addr:02X} on {self.device_path}: {exc}"
                ) from exc
            self._current_addr = valid_addr

    def write_byte_data(self, addr: int, register: int, value: int) -> None:
        reg = _validate_u8("register", register)
        val = _validate_u8("value", value)
        self._select_slave(addr)
        fd = self._require_fd()

        data = _I2CSmbusData()
        data.byte = val
        args = _I2CSmbusIoctlData(
            read_write=I2C_SMBUS_WRITE,
            command=reg,
            size=I2C_SMBUS_BYTE_DATA,
            data=ctypes.pointer(data),
        )
        try:
            fcntl.ioctl(fd, I2C_SMBUS, args)
        except OSError as exc:
            raise SMBusError(
                f"SMBus write failed (bus={self.bus_number}, addr=0x{addr:02X}, reg=0x{reg:02X}, val=0x{val:02X}): {exc}"
            ) from exc

    def read_word_data(self, addr: int, register: int) -> int:
        reg = _validate_u8("register", register)
        self._select_slave(addr)
        fd = self._require_fd()

        data = _I2CSmbusData()
        args = _I2CSmbusIoctlData(
            read_write=I2C_SMBUS_READ,
            command=reg,
            size=I2C_SMBUS_WORD_DATA,
            data=ctypes.pointer(data),
        )
        try:
            fcntl.ioctl(fd, I2C_SMBUS, args)
        except OSError as exc:
            raise SMBusError(
                f"SMBus read_word failed (bus={self.bus_number}, addr=0x{addr:02X}, reg=0x{reg:02X}): {exc}"
            ) from exc
        return int(data.word)
