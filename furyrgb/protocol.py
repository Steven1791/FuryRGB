"""Kingston FURY DDR4/DDR5 RGB SMBus register definitions and constants.

Register layout and transaction sequencing follow the documented OpenRGB
KingstonFuryDRAMController protocol.
"""

from __future__ import annotations

# SMBus 7-bit base addresses (slot index 0..7 is added to base)
FURY_BASE_ADDR_DDR4 = 0x58
FURY_BASE_ADDR_DDR5 = 0x60

# Required inter-command delay for the Fury microcontroller (10 ms)
FURY_DELAY_SECONDS = 0.010

# Transaction control register and commands
FURY_REG_APPLY = 0x08
FURY_BEGIN_TRANSFER = 0x53
FURY_END_TRANSFER = 0x44

# Signature & identification registers (read_word_data, high byte contains value)
FURY_SIG_REGS = (0x01, 0x02, 0x03, 0x04)
FURY_SIG_EXPECTED = b"FURY"
FURY_REG_MODEL = 0x06

# Configuration & color registers
FURY_REG_MODE = 0x09
FURY_REG_INDEX = 0x0B
FURY_REG_DIRECTION = 0x0C
FURY_REG_DELAY = 0x0D
FURY_REG_SPEED = 0x0E
FURY_REG_BRIGHTNESS = 0x20
FURY_REG_NUM_SLOTS = 0x27
FURY_REG_NUM_COLORS = 0x30
FURY_REG_MODE_BASE_RED = 0x31
FURY_REG_MODE_BASE_GREEN = 0x32
FURY_REG_MODE_BASE_BLUE = 0x33

# Per-LED direct registers (0x50 + 3*led_idx, 0x51 + 3*led_idx, 0x52 + 3*led_idx)
FURY_REG_BASE_RED = 0x50
FURY_REG_BASE_GREEN = 0x51
FURY_REG_BASE_BLUE = 0x52

FURY_LEDS_PER_DIMM_DDR4 = 10
FURY_LEDS_PER_DIMM_DDR5 = 12


def leds_per_dimm(generation: str) -> int:
    """Return the hardware LED count per DIMM for DDR4 (10) or DDR5 (12)."""
    return FURY_LEDS_PER_DIMM_DDR4 if generation.upper() == "DDR4" else FURY_LEDS_PER_DIMM_DDR5

# Mode values
FURY_MODE_STATIC = 0x00
FURY_MODE_RAINBOW = 0x01
FURY_MODE_RHYTHM = 0x02
FURY_MODE_BREATH = 0x03
FURY_MODE_DYNAMIC = 0x04
FURY_MODE_SLIDE = 0x05
FURY_MODE_COMET = 0x06
FURY_MODE_VOLTAGE = 0x07
FURY_MODE_COUNTDOWN = 0x08
FURY_MODE_FLAME = 0x09
FURY_MODE_TWILIGHT = 0x0A
FURY_MODE_FURY = 0x0B
FURY_MODE_DIRECT = 0x10
FURY_MODE_PRISM = 0x11

MODE_NAMES: dict[int, str] = {
    FURY_MODE_STATIC: "Static",
    FURY_MODE_RAINBOW: "Rainbow",
    FURY_MODE_RHYTHM: "Rhythm",
    FURY_MODE_BREATH: "Breath",
    FURY_MODE_DYNAMIC: "Dynamic",
    FURY_MODE_SLIDE: "Slide",
    FURY_MODE_COMET: "Comet",
    FURY_MODE_VOLTAGE: "Voltage",
    FURY_MODE_COUNTDOWN: "Countdown",
    FURY_MODE_FLAME: "Flame",
    FURY_MODE_TWILIGHT: "Twilight",
    FURY_MODE_FURY: "Fury",
    FURY_MODE_DIRECT: "Direct",
    FURY_MODE_PRISM: "Prism",
}

# Direction constants
FURY_DIR_BOTTOM_TO_TOP = 0x01
FURY_DIR_TOP_TO_BOTTOM = 0x02

# Supported hardware model codes (register 0x06 high byte / SPD model byte)
FURY_DDR4_MODELS: dict[int, str] = {
    0x21: "Kingston FURY Beast White DDR4",
    0x23: "Kingston FURY Beast DDR4",
}

FURY_DDR5_MODELS: dict[int, str] = {
    0x10: "Kingston FURY Beast DDR5",
    0x11: "Kingston FURY Renegade DDR5",
    0x12: "Kingston FURY Beast White DDR5",
    0x13: "Kingston FURY DDR5 RGB",
    0x15: "Kingston FURY Beast DDR5 (Rev 2)",
}

# SPD constants
SPD_MEM_TYPE_OFFSET = 2
SPD_MEM_TYPE_DDR4 = 0x0C
SPD_MEM_TYPE_DDR5 = 0x12

# JEDEC Manufacturer ID for Kingston (continuation count 0x01, code 0x98)
SPD_DDR4_MFG_OFFSET = 320
SPD_DDR4_PART_OFFSET = 329
SPD_DDR4_PART_LEN = 20

SPD_DDR5_MFG_OFFSET = 512
SPD_DDR5_PART_OFFSET = 521
SPD_DDR5_PART_LEN = 30
SPD_DDR5_FURY_VARIANT_OFFSET = 0x243  # 0x22B + 0x18
SPD_DDR5_FURY_MODEL_OFFSET = 0x244    # 0x22B + 0x19

KINGSTON_JEDEC_IDS = frozenset({
    b"\x01\x98",
})

# DDR5 SPD allowlist from OpenRGB TestDDR5SPD.
# Explicitly excludes Limited Edition (0x14) and v2 (0x20) which use a different API.
DDR5_SPD_SUPPORTED: dict[int, frozenset[int]] = {
    0x00: frozenset({0x11, 0x13, 0x15}),  # Renegade
    0x01: frozenset({0x10, 0x13, 0x15}),  # Beast
    0x02: frozenset({0x12, 0x13, 0x15}),  # Renegade White
    0x03: frozenset({0x12, 0x13, 0x15}),  # Beast White
}

DDR5_VARIANT_NAMES: dict[int, str] = {
    0x00: "Kingston FURY Renegade DDR5",
    0x01: "Kingston FURY Beast DDR5",
    0x02: "Kingston FURY Renegade White DDR5",
    0x03: "Kingston FURY Beast White DDR5",
}


def is_supported_ddr5_spd(variant: int, model: int) -> bool:
    """Return True if DDR5 SPD variant/model pair uses the standard Fury protocol."""
    allowed = DDR5_SPD_SUPPORTED.get(variant)
    return allowed is not None and model in allowed


def validate_rgb(red: int, green: int, blue: int) -> tuple[int, int, int]:
    """Validate and return (r, g, b) integer channels in 0..255."""
    values = []
    for name, val in (("red", red), ("green", green), ("blue", blue)):
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 255):
            raise ValueError(f"{name} must be an integer in 0..255, got {val!r}")
        values.append(val)
    return values[0], values[1], values[2]


def validate_brightness(brightness: int) -> int:
    """Validate and return brightness integer in 0..100."""
    if isinstance(brightness, bool) or not isinstance(brightness, int) or not (0 <= brightness <= 100):
        raise ValueError(f"brightness must be an integer in 0..100, got {brightness!r}")
    return brightness


def parse_hex_color(color_str: str) -> tuple[int, int, int]:
    """Parse '#RRGGBB' or 'RRGGBB' hex color into (r, g, b)."""
    if not isinstance(color_str, str):
        raise ValueError("Color must be a string")
    raw = color_str.strip()
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in raw):
        raise ValueError(f"Invalid hex color {color_str!r}; expected #RRGGBB or RRGGBB")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def format_hex_color(red: int, green: int, blue: int) -> str:
    """Format validated RGB values as uppercase '#RRGGBB'."""
    r, g, b = validate_rgb(red, green, blue)
    return f"#{r:02X}{g:02X}{b:02X}"
