"""FuryRGB — minimal, secure Linux controller for Kingston FURY RGB DRAM."""

from .config import LightingState, load_config, save_config
from .controller import FuryController, HardwareState
from .detect import DetectedStick, FuryDeviceGroup, detect_fury_devices
from .motherboard import MotherboardColor, MotherboardReadError, read_motherboard_color

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "DetectedStick",
    "FuryController",
    "FuryDeviceGroup",
    "HardwareState",
    "LightingState",
    "MotherboardColor",
    "MotherboardReadError",
    "detect_fury_devices",
    "load_config",
    "read_motherboard_color",
    "save_config",
]
