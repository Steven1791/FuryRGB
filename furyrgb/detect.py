"""Safe, SPD-backed detection of Kingston FURY DDR4/DDR5 RGB RAM sticks.

Detection follows a strict two-stage safety pipeline:
1. Read-only sysfs inspection: only consider motherboard SMBus adapters (never
   GPU DDC/I2C buses) and read kernel-exposed SPD EEPROMs (`spd5118` / `ee1004`)
   to confirm Kingston JEDEC manufacturer ID, DDR4/DDR5 generation, and
   supported FURY RGB variant/model bytes.
2. Targeted SMBus verification: only probe `0x60 + slot` (DDR5) or `0x58 + slot`
   (DDR4) for slots confirmed in stage 1, verifying the `"FURY"` signature and
   supported model code inside a properly closed transfer transaction.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .protocol import (
    DDR5_VARIANT_NAMES,
    FURY_BASE_ADDR_DDR4,
    FURY_BASE_ADDR_DDR5,
    FURY_BEGIN_TRANSFER,
    FURY_DDR4_MODELS,
    FURY_DDR5_MODELS,
    FURY_DELAY_SECONDS,
    FURY_END_TRANSFER,
    FURY_REG_APPLY,
    FURY_REG_MODEL,
    FURY_SIG_EXPECTED,
    FURY_SIG_REGS,
    KINGSTON_JEDEC_IDS,
    SPD_DDR4_MFG_OFFSET,
    SPD_DDR4_PART_LEN,
    SPD_DDR4_PART_OFFSET,
    SPD_DDR5_FURY_MODEL_OFFSET,
    SPD_DDR5_FURY_VARIANT_OFFSET,
    SPD_DDR5_MFG_OFFSET,
    SPD_DDR5_PART_LEN,
    SPD_DDR5_PART_OFFSET,
    SPD_MEM_TYPE_DDR4,
    SPD_MEM_TYPE_DDR5,
    SPD_MEM_TYPE_OFFSET,
    is_supported_ddr5_spd,
    leds_per_dimm,
)
from .smbus import LinuxSMBus, SMBusError, SMBusInterface, smbus_process_lock

_I2C_BUS_RE = re.compile(r"^i2c-(\d+)$")
_SPD_DEV_RE = re.compile(r"^(\d+)-005([0-7])$")

# Only scan motherboard SMBus host adapters; never touch GPU/monitor/HDMI/HID buses.
_ALLOWED_ADAPTER_TOKENS = ("smbus", "piix4", "i801", "nct6775", "ismt")
_BLOCKED_ADAPTER_TOKENS = ("nvidia", "amdgpu", "radeon", "nouveau", "intel", "dpddc", "aux", "designware")


@dataclass(frozen=True)
class DetectedStick:
    bus_number: int
    slot_index: int
    rgb_address: int
    generation: str  # "DDR4" or "DDR5"
    model_code: int
    model_name: str
    part_number: str


@dataclass(frozen=True)
class FuryDeviceGroup:
    bus_number: int
    adapter_name: str
    generation: str
    base_address: int
    sticks: tuple[DetectedStick, ...]

    @property
    def slot_indices(self) -> tuple[int, ...]:
        return tuple(s.slot_index for s in self.sticks)

    @property
    def addresses(self) -> tuple[int, ...]:
        return tuple(s.rgb_address for s in self.sticks)

    @property
    def leds_per_stick(self) -> int:
        return leds_per_dimm(self.generation)

    @property
    def total_leds(self) -> int:
        return len(self.sticks) * self.leds_per_stick

    def summary(self) -> str:
        addrs = ", ".join(f"0x{s.rgb_address:02X}" for s in self.sticks)
        parts = sorted({s.part_number for s in self.sticks if s.part_number})
        part_str = f" ({', '.join(parts)})" if parts else ""
        model = self.sticks[0].model_name if self.sticks else f"Kingston FURY {self.generation}"
        return f"{len(self.sticks)}x {model}{part_str} on /dev/i2c-{self.bus_number} [{addrs}]"


@dataclass(frozen=True)
class _SPDCandidate:
    bus_number: int
    slot_index: int
    generation: str
    base_address: int
    part_number: str
    spd_model_code: int | None
    spd_model_name: str | None
    spd_verified: bool


def is_smbus_adapter_name(name: str) -> bool:
    """Return True if sysfs adapter name looks like a motherboard SMBus controller."""
    lower = name.strip().lower()
    if not lower:
        return False
    # Special case: Intel ICH/PCH SMBus is named "SMBus I801 adapter at ..."
    if "smbus" in lower:
        return True
    if any(tok in lower for tok in _BLOCKED_ADAPTER_TOKENS):
        return False
    return any(tok in lower for tok in _ALLOWED_ADAPTER_TOKENS)


def parse_spd_eeprom(data: bytes, bus_number: int, slot_index: int) -> _SPDCandidate | None:
    """Parse raw DDR4/DDR5 SPD bytes and return a candidate if Kingston FURY RGB."""
    if len(data) < 384:
        return None

    mem_type = data[SPD_MEM_TYPE_OFFSET]
    if mem_type == SPD_MEM_TYPE_DDR5:
        if len(data) < 582:
            return None
        mfg = data[SPD_DDR5_MFG_OFFSET : SPD_DDR5_MFG_OFFSET + 2]
        if mfg not in KINGSTON_JEDEC_IDS:
            return None
        part = (
            data[SPD_DDR5_PART_OFFSET : SPD_DDR5_PART_OFFSET + SPD_DDR5_PART_LEN]
            .decode("ascii", errors="ignore")
            .strip("\x00 ")
        )
        variant = data[SPD_DDR5_FURY_VARIANT_OFFSET]
        model = data[SPD_DDR5_FURY_MODEL_OFFSET]
        spd_ok = is_supported_ddr5_spd(variant, model)
        # Refuse known incompatible Kingston DDR5 variants (Limited Edition 0x14, v2 0x20)
        if not spd_ok and model in (0x14, 0x20):
            return None
        model_name = DDR5_VARIANT_NAMES.get(variant) or FURY_DDR5_MODELS.get(model)
        return _SPDCandidate(
            bus_number=bus_number,
            slot_index=slot_index,
            generation="DDR5",
            base_address=FURY_BASE_ADDR_DDR5,
            part_number=part,
            spd_model_code=model,
            spd_model_name=model_name,
            spd_verified=spd_ok,
        )

    if mem_type == SPD_MEM_TYPE_DDR4:
        mfg = data[SPD_DDR4_MFG_OFFSET : SPD_DDR4_MFG_OFFSET + 2]
        if mfg not in KINGSTON_JEDEC_IDS:
            return None
        part = (
            data[SPD_DDR4_PART_OFFSET : SPD_DDR4_PART_OFFSET + SPD_DDR4_PART_LEN]
            .decode("ascii", errors="ignore")
            .strip("\x00 ")
        )
        return _SPDCandidate(
            bus_number=bus_number,
            slot_index=slot_index,
            generation="DDR4",
            base_address=FURY_BASE_ADDR_DDR4,
            part_number=part,
            spd_model_code=None,
            spd_model_name=None,
            spd_verified=False,
        )

    return None


def _read_word_with_retry(
    bus: SMBusInterface,
    addr: int,
    reg: int,
    *,
    retries: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int | None:
    """Read a Fury SMBus word, retrying on transient I/O errors, 0xFFFF, or byte-shifted 0x..FF reads."""
    for _ in range(retries):
        try:
            word = bus.read_word_data(addr, reg)
        except SMBusError:
            word = -1
        sleep_fn(FURY_DELAY_SECONDS)
        if 0 <= word < 0xFFFF and (word & 0xFF) != 0xFF:
            return word
    return None


def verify_fury_stick(
    bus: SMBusInterface,
    candidate: _SPDCandidate,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DetectedStick | None:
    """Verify a candidate stick on SMBus.

    Follows upstream OpenRGB (`KingstonFuryDRAMControllerDetect.cpp`):
    - When DDR5 SPD has already verified a supported Kingston FURY variant/model
      (`candidate.spd_verified`), only verify that the RGB microcontroller at
      `base_address + slot_index` accepts a properly closed transfer transaction
      (`BEGIN_TRANSFER` -> `END_TRANSFER`). Reading signature register `0x01` on
      DDR5 is intentionally skipped because Kingston FURY DDR5 firmware can stop
      returning `'F'` (`0x46`) on `0x01` (e.g. returning `0x015A`) under SMBus
      contention with `spd5118` while all RGB control registers keep working.
    - Otherwise (DDR4 or unverified DDR5 SPD), read and verify the `"FURY"`
      signature and supported model register inside the transaction.
    """
    addr = candidate.base_address + candidate.slot_index
    supported_models = FURY_DDR5_MODELS if candidate.generation == "DDR5" else FURY_DDR4_MODELS

    for attempt in range(3):
        try:
            bus.write_byte_data(addr, FURY_REG_APPLY, FURY_BEGIN_TRANSFER)
        except SMBusError:
            sleep_fn(FURY_DELAY_SECONDS * (attempt + 1))
            continue

        sleep_fn(FURY_DELAY_SECONDS)
        end_ok = False
        result: DetectedStick | None = None
        should_retry = False
        try:
            if candidate.spd_verified:
                model_code = candidate.spd_model_code if candidate.spd_model_code is not None else 0
                model_name = (
                    candidate.spd_model_name
                    or supported_models.get(model_code)
                    or f"Kingston FURY {candidate.generation}"
                )
                result = DetectedStick(
                    bus_number=candidate.bus_number,
                    slot_index=candidate.slot_index,
                    rgb_address=addr,
                    generation=candidate.generation,
                    model_code=model_code,
                    model_name=model_name,
                    part_number=candidate.part_number,
                )
            else:
                sig_bytes = bytearray()
                sig_error = False
                for reg in FURY_SIG_REGS:
                    word = _read_word_with_retry(bus, addr, reg, sleep_fn=sleep_fn)
                    if word is None:
                        sig_error = True
                        break
                    sig_bytes.append((word >> 8) & 0xFF)

                if sig_error or bytes(sig_bytes) != FURY_SIG_EXPECTED:
                    # Retry transient SMBus glitches across outer attempts
                    should_retry = True
                else:
                    model_word = _read_word_with_retry(bus, addr, FURY_REG_MODEL, sleep_fn=sleep_fn)
                    if model_word is None:
                        should_retry = True
                    else:
                        model_code = (model_word >> 8) & 0xFF
                        if model_code in supported_models:
                            model_name = (
                                supported_models.get(model_code)
                                or candidate.spd_model_name
                                or f"Kingston FURY {candidate.generation}"
                            )
                            result = DetectedStick(
                                bus_number=candidate.bus_number,
                                slot_index=candidate.slot_index,
                                rgb_address=addr,
                                generation=candidate.generation,
                                model_code=model_code,
                                model_name=model_name,
                                part_number=candidate.part_number,
                            )
                        else:
                            return None
        finally:
            try:
                bus.write_byte_data(addr, FURY_REG_APPLY, FURY_END_TRANSFER)
                sleep_fn(FURY_DELAY_SECONDS)
                end_ok = True
            except SMBusError:
                end_ok = False

        if result is not None and end_ok:
            return result
        if should_retry or not end_ok:
            sleep_fn(FURY_DELAY_SECONDS * (attempt + 1))
            continue

    return None


def scan_spd_candidates(sysfs_i2c_root: Path = Path("/sys/bus/i2c/devices")) -> dict[int, tuple[str, list[_SPDCandidate]]]:
    """Scan sysfs read-only for SMBus adapters and Kingston FURY SPD EEPROMs."""
    adapters: dict[int, str] = {}
    if not sysfs_i2c_root.is_dir():
        return {}

    for entry in sorted(sysfs_i2c_root.iterdir(), key=lambda p: p.name):
        match = _I2C_BUS_RE.match(entry.name)
        if not match:
            continue
        bus_num = int(match.group(1))
        name_file = entry / "name"
        try:
            adapter_name = name_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if is_smbus_adapter_name(adapter_name):
            adapters[bus_num] = adapter_name

    results: dict[int, tuple[str, list[_SPDCandidate]]] = {}
    for entry in sorted(sysfs_i2c_root.iterdir(), key=lambda p: p.name):
        match = _SPD_DEV_RE.match(entry.name)
        if not match:
            continue
        bus_num = int(match.group(1))
        slot_idx = int(match.group(2))
        if bus_num not in adapters:
            continue
        eeprom_path = entry / "eeprom"
        try:
            raw = eeprom_path.read_bytes()
        except OSError:
            continue
        candidate = parse_spd_eeprom(raw, bus_num, slot_idx)
        if candidate is not None:
            if bus_num not in results:
                results[bus_num] = (adapters[bus_num], [])
            results[bus_num][1].append(candidate)

    return results


def detect_fury_devices(
    *,
    sysfs_i2c_root: Path = Path("/sys/bus/i2c/devices"),
    bus_factory: Callable[[int], SMBusInterface] = LinuxSMBus,
    use_lock: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[FuryDeviceGroup]:
    """Discover and verify all Kingston FURY RGB RAM groups on this machine."""
    groups: list[FuryDeviceGroup] = []

    def _run() -> None:
        # Read SPD EEPROMs inside the SMBus process lock because first access after
        # boot triggers live kernel spd5118/ee1004 SMBus reads on the same bus.
        candidates_by_bus = scan_spd_candidates(sysfs_i2c_root=sysfs_i2c_root)
        for bus_num, (adapter_name, candidates) in sorted(candidates_by_bus.items()):
            # Group by generation in case of unusual multi-gen setups
            by_gen: dict[str, list[_SPDCandidate]] = {}
            for cand in sorted(candidates, key=lambda c: c.slot_index):
                by_gen.setdefault(cand.generation, []).append(cand)

            bus = bus_factory(bus_num)
            try:
                for generation, gen_cands in by_gen.items():
                    verified: list[DetectedStick] = []
                    for cand in gen_cands:
                        stick = verify_fury_stick(bus, cand, sleep_fn=sleep_fn)
                        if stick is not None:
                            verified.append(stick)
                    if verified:
                        groups.append(
                            FuryDeviceGroup(
                                bus_number=bus_num,
                                adapter_name=adapter_name,
                                generation=generation,
                                base_address=gen_cands[0].base_address,
                                sticks=tuple(verified),
                            )
                        )
            finally:
                bus.close()

    if use_lock:
        with smbus_process_lock():
            _run()
    else:
        _run()

    return groups
