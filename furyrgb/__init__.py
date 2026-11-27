"""FuryRGB — minimal, secure Linux controller for Kingston FURY RGB DRAM."""

from .config import LightingState, load_config, save_config
from .controller import FuryController, HardwareState
from .detect import DetectedStick, FuryDeviceGroup, detect_fury_devices
from .motherboard import (
    MotherboardColor,
    MotherboardReadError,
    MotherboardWriteError,
    read_motherboard_color,
    set_motherboard_static,
    turn_off_motherboard,
)

__version__ = "0.3.0"

__all__ = [
    "__version__",
    "DetectedStick",
    "FuryController",
    "FuryDeviceGroup",
    "HardwareState",
    "LightingState",
    "MotherboardColor",
    "MotherboardReadError",
    "MotherboardWriteError",
    "detect_fury_devices",
    "load_config",
    "read_motherboard_color",
    "save_config",
    "set_motherboard_static",
    "turn_off_motherboard",
]
