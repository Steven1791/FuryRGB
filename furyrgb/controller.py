"""High-level Kingston FURY RGB controller for static color, brightness, and off.

Designed cleanly so future animation modes (breathing, rainbow, per-LED direct)
can be added without changing the SMBus transaction or safety layer.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass
from typing import Callable, Iterator

from .config import LightingState
from .detect import FuryDeviceGroup
from .protocol import (
    FURY_BEGIN_TRANSFER,
    FURY_DELAY_SECONDS,
    FURY_DIR_BOTTOM_TO_TOP,
    FURY_END_TRANSFER,
    FURY_MODE_STATIC,
    FURY_REG_APPLY,
    FURY_REG_BRIGHTNESS,
    FURY_REG_DELAY,
    FURY_REG_DIRECTION,
    FURY_REG_INDEX,
    FURY_REG_MODE,
    FURY_REG_MODE_BASE_BLUE,
    FURY_REG_MODE_BASE_GREEN,
    FURY_REG_MODE_BASE_RED,
    FURY_REG_NUM_COLORS,
    FURY_REG_NUM_SLOTS,
    FURY_REG_SPEED,
    MODE_NAMES,
    validate_brightness,
    validate_rgb,
)
from .smbus import LinuxSMBus, SMBusError, SMBusInterface, smbus_process_lock


@dataclass(frozen=True)
class HardwareState:
    """Snapshot read directly from the first stick's RGB registers."""

    mode_code: int
    mode_name: str
    brightness: int
    red: int
    green: int
    blue: int

    @property
    def is_off(self) -> bool:
        return self.mode_code == FURY_MODE_STATIC and (
            self.brightness == 0 or (self.red == 0 and self.green == 0 and self.blue == 0)
        )


class FuryController:
    """Controls one verified group of Kingston FURY RAM sticks on an SMBus."""

    def __init__(
        self,
        group: FuryDeviceGroup,
        *,
        bus_factory: Callable[[int], SMBusInterface] = LinuxSMBus,
        use_lock: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not group.sticks:
            raise ValueError("FuryDeviceGroup must contain at least one verified stick")
        self.group = group
        self._bus_factory = bus_factory
        self._use_lock = use_lock
        self._sleep = sleep_fn

    @contextlib.contextmanager
    def _open_bus(self) -> Iterator[SMBusInterface]:
        if self._use_lock:
            with smbus_process_lock():
                bus = self._bus_factory(self.group.bus_number)
                try:
                    yield bus
                finally:
                    bus.close()
        else:
            bus = self._bus_factory(self.group.bus_number)
            try:
                yield bus
            finally:
                bus.close()

    def _smbus_write_retry(self, bus: SMBusInterface, addr: int, reg: int, val: int) -> None:
        last_exc: Exception | None = None
        for retry in range(1, 6):
            try:
                bus.write_byte_data(addr, reg, val)
                return
            except SMBusError as exc:
                last_exc = exc
                self._sleep(3 * retry * FURY_DELAY_SECONDS)
        assert last_exc is not None
        raise last_exc

    def _smbus_read_retry(self, bus: SMBusInterface, addr: int, reg: int) -> int:
        last_exc: Exception | None = None
        for retry in range(1, 6):
            try:
                word = bus.read_word_data(addr, reg)
                if 0 <= word < 0xFFFF:
                    return (word >> 8) & 0xFF
            except SMBusError as exc:
                last_exc = exc
            self._sleep(3 * retry * FURY_DELAY_SECONDS)
        if last_exc is not None:
            raise last_exc
        raise SMBusError(f"SMBus read returned 0xFFFF after retries (addr=0x{addr:02X}, reg=0x{reg:02X})")

    def _write_all(self, bus: SMBusInterface, reg: int, val: int) -> None:
        for addr in self.group.addresses:
            self._smbus_write_retry(bus, addr, reg, val)
        self._sleep(FURY_DELAY_SECONDS)

    @contextlib.contextmanager
    def _transaction(self, bus: SMBusInterface) -> Iterator[None]:
        self._write_all(bus, FURY_REG_APPLY, FURY_BEGIN_TRANSFER)
        try:
            yield
        finally:
            # Always terminate the transfer so DIMM controllers never hang mid-frame.
            self._write_all(bus, FURY_REG_APPLY, FURY_END_TRANSFER)

    def _send_preamble(self, bus: SMBusInterface) -> None:
        """Reset slot synchronization index prior to switching hardware modes."""
        with self._transaction(bus):
            self._write_all(bus, FURY_REG_INDEX, 0)

    def read_state(self) -> HardwareState:
        """Read the current mode, brightness, and static RGB color from hardware."""
        addr = self.group.addresses[0]
        with self._open_bus() as bus:
            self._smbus_write_retry(bus, addr, FURY_REG_APPLY, FURY_BEGIN_TRANSFER)
            self._sleep(FURY_DELAY_SECONDS)
            try:
                mode = self._smbus_read_retry(bus, addr, FURY_REG_MODE)
                self._sleep(FURY_DELAY_SECONDS)
                brightness = self._smbus_read_retry(bus, addr, FURY_REG_BRIGHTNESS)
                self._sleep(FURY_DELAY_SECONDS)
                red = self._smbus_read_retry(bus, addr, FURY_REG_MODE_BASE_RED)
                self._sleep(FURY_DELAY_SECONDS)
                green = self._smbus_read_retry(bus, addr, FURY_REG_MODE_BASE_GREEN)
                self._sleep(FURY_DELAY_SECONDS)
                blue = self._smbus_read_retry(bus, addr, FURY_REG_MODE_BASE_BLUE)
                self._sleep(FURY_DELAY_SECONDS)
            finally:
                self._smbus_write_retry(bus, addr, FURY_REG_APPLY, FURY_END_TRANSFER)
                self._sleep(FURY_DELAY_SECONDS)

        return HardwareState(
            mode_code=mode,
            mode_name=MODE_NAMES.get(mode, f"Unknown (0x{mode:02X})"),
            brightness=min(brightness, 100),
            red=red,
            green=green,
            blue=blue,
        )

    def apply_static(
        self,
        red: int,
        green: int,
        blue: int,
        brightness: int = 80,
        *,
        force_preamble: bool = False,
    ) -> None:
        """Set all verified sticks in this group to a solid static RGB color."""
        r, g, b = validate_rgb(red, green, blue)
        br = validate_brightness(brightness)
        num_slots = min(len(self.group.sticks), 4)

        with self._open_bus() as bus:
            need_preamble = force_preamble
            if not need_preamble:
                # Check current mode on first stick; send preamble if transitioning modes
                first_addr = self.group.addresses[0]
                self._smbus_write_retry(bus, first_addr, FURY_REG_APPLY, FURY_BEGIN_TRANSFER)
                self._sleep(FURY_DELAY_SECONDS)
                try:
                    current_mode = self._smbus_read_retry(bus, first_addr, FURY_REG_MODE)
                finally:
                    self._smbus_write_retry(bus, first_addr, FURY_REG_APPLY, FURY_END_TRANSFER)
                    self._sleep(FURY_DELAY_SECONDS)
                need_preamble = current_mode != FURY_MODE_STATIC

            if need_preamble:
                self._send_preamble(bus)

            with self._transaction(bus):
                self._write_all(bus, FURY_REG_MODE, FURY_MODE_STATIC)
                self._write_all(bus, FURY_REG_DIRECTION, FURY_DIR_BOTTOM_TO_TOP)
                self._write_all(bus, FURY_REG_DELAY, 0)
                self._write_all(bus, FURY_REG_SPEED, 0)
                self._write_all(bus, FURY_REG_NUM_COLORS, 1)
                self._write_all(bus, FURY_REG_MODE_BASE_RED, r)
                self._write_all(bus, FURY_REG_MODE_BASE_GREEN, g)
                self._write_all(bus, FURY_REG_MODE_BASE_BLUE, b)
                self._write_all(bus, FURY_REG_BRIGHTNESS, br)
                self._write_all(bus, FURY_REG_NUM_SLOTS, num_slots)

    def turn_off(self, *, force_preamble: bool = False) -> None:
        """Turn off all RAM LEDs cleanly (Static #000000 at 0% brightness)."""
        self.apply_static(0, 0, 0, 0, force_preamble=force_preamble)

    def apply_state(self, state: LightingState, *, force_preamble: bool = False) -> None:
        """Apply a persisted LightingState ('static', 'off', or 'sync-mobo')."""
        if state.mode == "off":
            self.turn_off(force_preamble=force_preamble)
        elif state.mode in ("static", "sync-mobo"):
            if state.brightness == 0 or (state.red == 0 and state.green == 0 and state.blue == 0):
                self.turn_off(force_preamble=force_preamble)
            else:
                self.apply_static(
                    state.red,
                    state.green,
                    state.blue,
                    state.brightness,
                    force_preamble=force_preamble,
                )
        else:
            raise ValueError(f"Unsupported lighting mode: {state.mode!r}")
