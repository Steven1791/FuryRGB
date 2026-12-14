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
    FURY_MODE_DIRECT,
    FURY_MODE_STATIC,
    FURY_REG_APPLY,
    FURY_REG_BASE_BLUE,
    FURY_REG_BASE_GREEN,
    FURY_REG_BASE_RED,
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
                if 0 <= word < 0xFFFF and (word & 0xFF) != 0xFF:
                    return (word >> 8) & 0xFF
            except SMBusError as exc:
                last_exc = exc
            self._sleep(3 * retry * FURY_DELAY_SECONDS)
        if last_exc is not None:
            raise last_exc
        raise SMBusError(f"SMBus read returned invalid word after retries (addr=0x{addr:02X}, reg=0x{reg:02X})")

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
                # Check current mode across all sticks; send preamble if any stick is not in Static mode
                with self._transaction(bus):
                    for addr in self.group.addresses:
                        current_mode = self._smbus_read_retry(bus, addr, FURY_REG_MODE)
                        self._sleep(FURY_DELAY_SECONDS)
                        if current_mode != FURY_MODE_STATIC:
                            need_preamble = True
                            break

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

    def apply_direct(
        self,
        colors_by_addr: dict[int, list[tuple[int, int, int]]],
        brightness: int = 80,
        *,
        force_preamble: bool = False,
    ) -> None:
        """One-shot per-LED direct RGB update across all sticks in this group."""
        session = FuryDirectSession(self)
        session.begin(brightness=brightness, force_preamble=force_preamble)
        session.write_frame(colors_by_addr, brightness=brightness, delta_threshold=0)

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


class FuryDirectSession:
    """Cached per-LED Direct Mode (0x10) writer for smooth real-time RAM animations.

    Mirrors OpenRGB's KingstonFuryDRAMController CachedWrite strategy: tracks the
    last written byte for every (stick_addr, register) and transmits only registers
    that actually changed, dramatically increasing SMBus animation frame rate while
    always closing BEGIN_TRANSFER / END_TRANSFER frames safely.
    """

    def __init__(self, controller: FuryController) -> None:
        self.controller = controller
        self.group = controller.group
        self._reg_cache: dict[int, dict[int, int]] = {
            addr: {} for addr in self.group.addresses
        }
        self._initialized = False

    def reset_cache(self) -> None:
        for cache in self._reg_cache.values():
            cache.clear()
        self._initialized = False

    def _cached_write_row(
        self,
        bus: SMBusInterface,
        reg: int,
        values_by_addr: dict[int, int],
        *,
        delta_threshold: int = 0,
    ) -> bool:
        wrote = False
        for addr in self.group.addresses:
            if addr not in values_by_addr:
                continue
            val = values_by_addr[addr]
            prev = self._reg_cache[addr].get(reg)
            if prev is not None:
                if prev == val:
                    continue
                if delta_threshold > 0 and val not in (0, 255) and abs(val - prev) < delta_threshold:
                    continue
            self.controller._smbus_write_retry(bus, addr, reg, val)
            self._reg_cache[addr][reg] = val
            wrote = True
        if wrote:
            self.controller._sleep(FURY_DELAY_SECONDS)
        return wrote

    def begin(self, *, brightness: int = 80, force_preamble: bool = False) -> None:
        """Switch sticks into FURY_MODE_DIRECT (0x10) if not already in Direct mode."""
        br = validate_brightness(brightness)
        num_slots = min(len(self.group.sticks), 4)
        with self.controller._open_bus() as bus:
            need_preamble = force_preamble
            if not need_preamble:
                with self.controller._transaction(bus):
                    for addr in self.group.addresses:
                        current_mode = self.controller._smbus_read_retry(bus, addr, FURY_REG_MODE)
                        self.controller._sleep(FURY_DELAY_SECONDS)
                        if current_mode != FURY_MODE_DIRECT:
                            need_preamble = True
                            break

            if need_preamble:
                self.controller._send_preamble(bus)

            with self.controller._transaction(bus):
                self.controller._write_all(bus, FURY_REG_MODE, FURY_MODE_DIRECT)
                self.controller._write_all(bus, FURY_REG_BRIGHTNESS, br)
                self.controller._write_all(bus, FURY_REG_NUM_SLOTS, num_slots)
                for addr in self.group.addresses:
                    self._reg_cache[addr][FURY_REG_MODE] = FURY_MODE_DIRECT
                    self._reg_cache[addr][FURY_REG_BRIGHTNESS] = br
                    self._reg_cache[addr][FURY_REG_NUM_SLOTS] = num_slots
        self._initialized = True

    def write_frame(
        self,
        colors_by_addr: dict[int, list[tuple[int, int, int]]],
        *,
        brightness: int | dict[int, int] | None = None,
        delta_threshold: int = 3,
    ) -> int:
        """Write only changed per-LED RGB registers in a single safe SMBus transaction.

        `brightness` may be a single integer (0..100) applied to all sticks, or a
        per-stick `{addr: brightness}` mapping for independent per-DIMM brightness.
        Returns the number of register rows actually written over SMBus.
        """
        if not self._initialized:
            init_br = 80
            if isinstance(brightness, int) and not isinstance(brightness, bool):
                init_br = brightness
            elif isinstance(brightness, dict) and brightness:
                init_br = next(iter(brightness.values()))
            self.begin(brightness=init_br)

        br_map: dict[int, int] | None = None
        if isinstance(brightness, dict):
            br_map = {
                addr: validate_brightness(brightness[addr])
                for addr in self.group.addresses
                if addr in brightness
            }
        elif brightness is not None:
            br_val = validate_brightness(brightness)
            br_map = {addr: br_val for addr in self.group.addresses}

        leds_per_stick = self.group.leds_per_stick

        # Pre-validate & check if anything actually needs to be written
        pending_rows: list[tuple[int, dict[int, int]]] = []
        if br_map:
            if any(self._reg_cache[a].get(FURY_REG_BRIGHTNESS) != val for a, val in br_map.items()):
                pending_rows.append((FURY_REG_BRIGHTNESS, br_map))

        for led_idx in range(leds_per_stick):
            r_reg = FURY_REG_BASE_RED + 3 * led_idx
            g_reg = FURY_REG_BASE_GREEN + 3 * led_idx
            b_reg = FURY_REG_BASE_BLUE + 3 * led_idx
            reds: dict[int, int] = {}
            greens: dict[int, int] = {}
            blues: dict[int, int] = {}
            for addr in self.group.addresses:
                stick_colors = colors_by_addr.get(addr)
                if stick_colors is None or led_idx >= len(stick_colors):
                    continue
                r, g, b = validate_rgb(*stick_colors[led_idx])
                reds[addr] = r
                greens[addr] = g
                blues[addr] = b
            # Follow OpenRGB's verified R, B, G write order
            if reds:
                pending_rows.append((r_reg, reds))
            if blues:
                pending_rows.append((b_reg, blues))
            if greens:
                pending_rows.append((g_reg, greens))

        # Check quickly if any pending row would actually emit a write
        def _row_needs_write(reg: int, vals: dict[int, int], thresh: int) -> bool:
            for addr, val in vals.items():
                prev = self._reg_cache[addr].get(reg)
                if prev is None or prev == val:
                    if prev is None:
                        return True
                    continue
                if thresh > 0 and val not in (0, 255) and abs(val - prev) < thresh:
                    continue
                return True
            return False

        needs_any = any(
            _row_needs_write(reg, vals, 0 if reg == FURY_REG_BRIGHTNESS else delta_threshold)
            for reg, vals in pending_rows
        )
        if not needs_any:
            return 0

        rows_written = 0
        with self.controller._open_bus() as bus:
            with self.controller._transaction(bus):
                for reg, vals in pending_rows:
                    thresh = 0 if reg == FURY_REG_BRIGHTNESS else delta_threshold
                    if self._cached_write_row(bus, reg, vals, delta_threshold=thresh):
                        rows_written += 1
        return rows_written
