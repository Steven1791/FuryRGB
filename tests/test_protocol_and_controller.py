"""Unit tests for Kingston FURY protocol, SPD detection, and SMBus controller."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from furyrgb.config import LightingState
from furyrgb.controller import FuryController
from furyrgb.detect import detect_fury_devices, is_smbus_adapter_name, parse_spd_eeprom
from furyrgb.protocol import (
    FURY_BEGIN_TRANSFER,
    FURY_END_TRANSFER,
    FURY_MODE_RAINBOW,
    FURY_MODE_STATIC,
    FURY_REG_APPLY,
    FURY_REG_BRIGHTNESS,
    FURY_REG_INDEX,
    FURY_REG_MODE,
    FURY_REG_MODE_BASE_BLUE,
    FURY_REG_MODE_BASE_GREEN,
    FURY_REG_MODE_BASE_RED,
    FURY_REG_MODEL,
    FURY_REG_NUM_COLORS,
    FURY_REG_NUM_SLOTS,
    SPD_DDR4_MFG_OFFSET,
    SPD_DDR4_PART_OFFSET,
    SPD_DDR5_FURY_MODEL_OFFSET,
    SPD_DDR5_FURY_VARIANT_OFFSET,
    SPD_DDR5_MFG_OFFSET,
    SPD_DDR5_PART_OFFSET,
    SPD_MEM_TYPE_DDR4,
    SPD_MEM_TYPE_DDR5,
    SPD_MEM_TYPE_OFFSET,
    format_hex_color,
    parse_hex_color,
    validate_brightness,
    validate_rgb,
)
from furyrgb.smbus import SMBusError, _validate_addr, _validate_bus_number


def _make_ddr5_spd(
    *,
    mfg: bytes = b"\x01\x98",
    part: str = "KF560C40-16",
    variant: int = 0x01,
    model: int = 0x10,
) -> bytes:
    buf = bytearray(1024)
    buf[SPD_MEM_TYPE_OFFSET] = SPD_MEM_TYPE_DDR5
    buf[SPD_DDR5_MFG_OFFSET : SPD_DDR5_MFG_OFFSET + 2] = mfg
    part_bytes = part.encode("ascii").ljust(30, b" ")
    buf[SPD_DDR5_PART_OFFSET : SPD_DDR5_PART_OFFSET + 30] = part_bytes
    buf[SPD_DDR5_FURY_VARIANT_OFFSET] = variant
    buf[SPD_DDR5_FURY_MODEL_OFFSET] = model
    return bytes(buf)


def _make_ddr4_spd(
    *,
    mfg: bytes = b"\x01\x98",
    part: str = "KF432C16BB/16",
) -> bytes:
    buf = bytearray(512)
    buf[SPD_MEM_TYPE_OFFSET] = SPD_MEM_TYPE_DDR4
    buf[SPD_DDR4_MFG_OFFSET : SPD_DDR4_MFG_OFFSET + 2] = mfg
    part_bytes = part.encode("ascii").ljust(20, b" ")
    buf[SPD_DDR4_PART_OFFSET : SPD_DDR4_PART_OFFSET + 20] = part_bytes
    return bytes(buf)


class FakeFurySMBus:
    """In-memory mock of a multi-stick Kingston FURY SMBus."""

    def __init__(self, bus_number: int, stick_addrs: list[int], *, initial_mode: int = FURY_MODE_RAINBOW) -> None:
        self.bus_number = bus_number
        self.closed = False
        self.ops: list[tuple[str, int, int, int | None]] = []
        self.in_tx: dict[int, bool] = {a: False for a in stick_addrs}
        self.regs: dict[int, dict[int, int]] = {}
        self.flaky_reads: dict[tuple[int, int], int] = {}
        self.raw_read_queue: dict[tuple[int, int], list[int]] = {}
        self.fail_on_write: tuple[int, int] | None = None

        for a in stick_addrs:
            self.regs[a] = {
                0x01: ord("F"),
                0x02: ord("U"),
                0x03: ord("R"),
                0x04: ord("Y"),
                FURY_REG_MODEL: 0x10,
                FURY_REG_MODE: initial_mode,
                FURY_REG_BRIGHTNESS: 80,
                FURY_REG_MODE_BASE_RED: 255,
                FURY_REG_MODE_BASE_GREEN: 0,
                FURY_REG_MODE_BASE_BLUE: 0,
            }

    def write_byte_data(self, addr: int, register: int, value: int) -> None:
        self.ops.append(("W", addr, register, value))
        if addr not in self.regs:
            raise SMBusError(f"No device at 0x{addr:02X}")
        if self.fail_on_write == (addr, register):
            raise SMBusError("Injected write failure")
        if register == FURY_REG_APPLY:
            if value == FURY_BEGIN_TRANSFER:
                self.in_tx[addr] = True
            elif value == FURY_END_TRANSFER:
                self.in_tx[addr] = False
        self.regs[addr][register] = value

    def read_word_data(self, addr: int, register: int) -> int:
        self.ops.append(("R", addr, register, None))
        if addr not in self.regs:
            raise SMBusError(f"No device at 0x{addr:02X}")
        queued = self.raw_read_queue.get((addr, register))
        if queued:
            return queued.pop(0)
        flaky_left = self.flaky_reads.get((addr, register), 0)
        if flaky_left > 0:
            self.flaky_reads[(addr, register)] = flaky_left - 1
            return 0xFFFF
        hi = self.regs[addr].get(register, 0) & 0xFF
        return (hi << 8) | 0x5A

    def close(self) -> None:
        self.closed = True


class TestProtocolValidation(unittest.TestCase):
    def test_rgb_validation(self) -> None:
        self.assertEqual(validate_rgb(0, 128, 255), (0, 128, 255))
        for bad in ((-1, 0, 0), (256, 0, 0), (True, 0, 0), (0, False, 0), ("255", 0, 0)):
            with self.assertRaises(ValueError):
                validate_rgb(*bad)  # type: ignore[arg-type]

    def test_brightness_validation(self) -> None:
        self.assertEqual(validate_brightness(0), 0)
        self.assertEqual(validate_brightness(100), 100)
        for bad in (-1, 101, True, False, 50.5, "50"):
            with self.assertRaises(ValueError):
                validate_brightness(bad)  # type: ignore[arg-type]

    def test_hex_parsing_and_formatting(self) -> None:
        self.assertEqual(parse_hex_color("#ff7800"), (255, 120, 0))
        self.assertEqual(parse_hex_color("00aaff"), (0, 170, 255))
        self.assertEqual(format_hex_color(10, 20, 30), "#0A141E")
        for bad in ("#FFF", "#GGGGGG", "1234567", "", "red"):
            with self.assertRaises(ValueError):
                parse_hex_color(bad)

    def test_smbus_bounds_validation(self) -> None:
        self.assertEqual(_validate_addr(0x60), 0x60)
        for bad_addr in (0x00, 0x07, 0x78, 0x7F, -1, True):
            with self.assertRaises(ValueError):
                _validate_addr(bad_addr)  # type: ignore[arg-type]
        for bad_bus in (-1, 99999, True):
            with self.assertRaises(ValueError):
                _validate_bus_number(bad_bus)  # type: ignore[arg-type]


class TestDetectionAndController(unittest.TestCase):
    def test_adapter_filtering(self) -> None:
        self.assertTrue(is_smbus_adapter_name("SMBus PIIX4 adapter port 0 at 0b00"))
        self.assertTrue(is_smbus_adapter_name("SMBus I801 adapter at efa0"))
        self.assertFalse(is_smbus_adapter_name("NVIDIA i2c adapter 1 at 1:00.0"))
        self.assertFalse(is_smbus_adapter_name("AMDGPU DM i2c hw bus 0"))
        self.assertFalse(is_smbus_adapter_name("Synopsys DesignWare I2C adapter"))

    def test_spd_parsing_allowlist(self) -> None:
        cand = parse_spd_eeprom(_make_ddr5_spd(variant=0x01, model=0x10), 9, 0)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertTrue(cand.spd_verified)
        self.assertEqual(cand.part_number, "KF560C40-16")

        # Non-Kingston rejected
        self.assertIsNone(parse_spd_eeprom(_make_ddr5_spd(mfg=b"\x02\x9E"), 9, 0))
        # Incompatible Kingston Limited Edition (0x14) and v2 (0x20) rejected
        self.assertIsNone(parse_spd_eeprom(_make_ddr5_spd(variant=0x01, model=0x14), 9, 0))
        self.assertIsNone(parse_spd_eeprom(_make_ddr5_spd(variant=0x01, model=0x20), 9, 0))

    def test_detect_handles_transient_ffff_and_controller_apply_and_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            # Motherboard SMBus bus 9 with 2 Kingston Fury DDR5 sticks
            (sysfs / "i2c-9").mkdir()
            (sysfs / "i2c-9" / "name").write_text("SMBus PIIX4 adapter port 0 at 0b00\n")
            for slot in (0, 1):
                d = sysfs / f"9-005{slot}"
                d.mkdir()
                (d / "eeprom").write_bytes(_make_ddr5_spd())
            # GPU bus 4 that must be ignored
            (sysfs / "i2c-4").mkdir()
            (sysfs / "i2c-4" / "name").write_text("NVIDIA i2c adapter 1 at 1:00.0\n")

            fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_RAINBOW)
            # Reproduce real-world 0xFFFF transient on 0x61 register 1
            fake_bus.flaky_reads[(0x61, 0x01)] = 2

            groups = detect_fury_devices(
                sysfs_i2c_root=sysfs,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(groups), 1)
            group = groups[0]
            self.assertEqual(group.addresses, (0x60, 0x61))
            self.assertFalse(fake_bus.in_tx[0x60])
            self.assertFalse(fake_bus.in_tx[0x61])

            # Apply static color from Rainbow mode -> must send preamble (FURY_REG_INDEX)
            fake_bus.ops.clear()
            ctrl = FuryController(
                group,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            ctrl.apply_static(12, 180, 250, 65)

            index_writes = [op for op in fake_bus.ops if op[0] == "W" and op[2] == FURY_REG_INDEX]
            self.assertEqual(len(index_writes), 2)
            for addr in (0x60, 0x61):
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE], FURY_MODE_STATIC)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_NUM_COLORS], 1)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_RED], 12)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_GREEN], 180)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_BLUE], 250)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_BRIGHTNESS], 65)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_NUM_SLOTS], 2)
                self.assertFalse(fake_bus.in_tx[addr])

            hw = ctrl.read_state()
            self.assertEqual((hw.red, hw.green, hw.blue, hw.brightness), (12, 180, 250, 65))
            self.assertFalse(hw.is_off)

            # Second static write should skip preamble since already in Static mode
            fake_bus.ops.clear()
            ctrl.turn_off()
            index_writes_2 = [op for op in fake_bus.ops if op[0] == "W" and op[2] == FURY_REG_INDEX]
            self.assertEqual(len(index_writes_2), 0)

            hw_off = ctrl.read_state()
            self.assertTrue(hw_off.is_off)
            self.assertEqual((hw_off.red, hw_off.green, hw_off.blue, hw_off.brightness), (0, 0, 0, 0))

            # apply_state('static') restores color
            ctrl.apply_state(LightingState(mode="static", red=255, green=100, blue=0, brightness=40))
            hw_restored = ctrl.read_state()
            self.assertEqual((hw_restored.red, hw_restored.green, hw_restored.blue, hw_restored.brightness), (255, 100, 0, 40))

    def test_transaction_always_closes_on_midframe_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            (sysfs / "i2c-9").mkdir()
            (sysfs / "i2c-9" / "name").write_text("SMBus PIIX4 adapter port 0 at 0b00\n")
            (sysfs / "9-0050").mkdir()
            (sysfs / "9-0050" / "eeprom").write_bytes(_make_ddr5_spd())

            fake_bus = FakeFurySMBus(9, [0x60], initial_mode=FURY_MODE_STATIC)
            groups = detect_fury_devices(
                sysfs_i2c_root=sysfs,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            ctrl = FuryController(
                groups[0],
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            fake_bus.fail_on_write = (0x60, FURY_REG_BRIGHTNESS)
            with self.assertRaises(SMBusError):
                ctrl.apply_static(255, 0, 0, 50)
            # Even after mid-frame error, END_TRANSFER must have been written!
            self.assertFalse(fake_bus.in_tx[0x60])

    def test_ddr5_spd_verified_detects_both_sticks_even_with_corrupted_reg01(self) -> None:
        """Regression test: DDR5 stick whose register 0x01 returns 0x015A instead of 'F' must still be detected."""
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            (sysfs / "i2c-9").mkdir()
            (sysfs / "i2c-9" / "name").write_text("SMBus PIIX4 adapter port 0 at 0b00\n")
            for slot in (0, 1):
                d = sysfs / f"9-005{slot}"
                d.mkdir()
                (d / "eeprom").write_bytes(_make_ddr5_spd(variant=0x01, model=0x10))

            fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_STATIC)
            # Reproduce live hardware bug: 0x60 register 0x01 returns 0x01 instead of 0x46 ('F')
            fake_bus.regs[0x60][0x01] = 0x01

            groups = detect_fury_devices(
                sysfs_i2c_root=sysfs,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0].addresses, (0x60, 0x61))
            self.assertEqual(groups[0].sticks[0].model_code, 0x10)
            self.assertEqual(groups[0].sticks[0].model_name, "Kingston FURY Beast DDR5")
            # Must not touch signature register 0x01 for SPD-verified DDR5 sticks (matches OpenRGB)
            sig_reads = [op for op in fake_bus.ops if op[0] == "R" and op[2] in (0x01, 0x02, 0x03, 0x04)]
            self.assertEqual(sig_reads, [])

            ctrl = FuryController(
                groups[0],
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            ctrl.apply_static(255, 85, 0, 63)
            for addr in (0x60, 0x61):
                self.assertEqual(fake_bus.regs[addr][FURY_REG_NUM_SLOTS], 2)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_RED], 255)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_GREEN], 85)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE_BASE_BLUE], 0)
                self.assertEqual(fake_bus.regs[addr][FURY_REG_BRIGHTNESS], 63)

    def test_ddr4_detection_retries_byte_shifted_glitch_and_rejects_non_fury(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            (sysfs / "i2c-9").mkdir()
            (sysfs / "i2c-9" / "name").write_text("SMBus PIIX4 adapter port 0 at 0b00\n")
            for slot in (0, 1):
                d = sysfs / f"9-005{slot}"
                d.mkdir()
                (d / "eeprom").write_bytes(_make_ddr4_spd())

            fake_bus = FakeFurySMBus(9, [0x58, 0x59], initial_mode=FURY_MODE_STATIC)
            fake_bus.regs[0x58][FURY_REG_MODEL] = 0x23
            # Slot 0 has a byte-shifted 0x5AFF glitch then 0xFFFF before succeeding
            fake_bus.raw_read_queue[(0x58, 0x01)] = [0x5AFF, 0xFFFF]
            # Slot 1 is a non-FURY device at 0x59
            fake_bus.regs[0x59][0x01] = ord("N")
            fake_bus.regs[0x59][0x02] = ord("O")
            fake_bus.regs[0x59][0x03] = ord("P")
            fake_bus.regs[0x59][0x04] = ord("E")

            groups = detect_fury_devices(
                sysfs_i2c_root=sysfs,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0].addresses, (0x58,))
            self.assertEqual(groups[0].sticks[0].model_code, 0x23)

    def test_apply_static_sends_preamble_when_only_second_stick_is_non_static(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            (sysfs / "i2c-9").mkdir()
            (sysfs / "i2c-9" / "name").write_text("SMBus PIIX4 adapter port 0 at 0b00\n")
            for slot in (0, 1):
                d = sysfs / f"9-005{slot}"
                d.mkdir()
                (d / "eeprom").write_bytes(_make_ddr5_spd())

            fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_STATIC)
            fake_bus.regs[0x61][FURY_REG_MODE] = FURY_MODE_RAINBOW
            groups = detect_fury_devices(
                sysfs_i2c_root=sysfs,
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            fake_bus.ops.clear()
            ctrl = FuryController(
                groups[0],
                bus_factory=lambda _n: fake_bus,
                use_lock=False,
                sleep_fn=lambda _s: None,
            )
            ctrl.apply_static(200, 100, 50, 75)
            index_writes = [op for op in fake_bus.ops if op[0] == "W" and op[2] == FURY_REG_INDEX]
            self.assertEqual(len(index_writes), 2)
            self.assertEqual(fake_bus.regs[0x60][FURY_REG_MODE], FURY_MODE_STATIC)
            self.assertEqual(fake_bus.regs[0x61][FURY_REG_MODE], FURY_MODE_STATIC)


if __name__ == "__main__":
    unittest.main()
