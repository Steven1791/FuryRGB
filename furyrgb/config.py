"""Secure configuration persistence and user-level systemd login restore helper."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .animations import ANIMATION_NAMES
from .protocol import format_hex_color, validate_brightness, validate_rgb

CONFIG_MAX_BYTES = 8192
VALID_MODES = frozenset({"static", "off", "sync-mobo", "animate"})
VALID_MOBO_ZONES = frozenset({"all", "jargb1", "jargb2", "jargb3", "jaf", "jrgb1"})
SYSTEMD_SERVICE_NAME = "furyrgb-restore.service"


@dataclass(frozen=True)
class LightingState:
    """User lighting preference (static, off, sync-mobo, or 2D animation)."""

    mode: str = "static"  # "static" | "off" | "sync-mobo" | "animate"
    red: int = 255
    green: int = 120
    blue: int = 0
    brightness: int = 60
    mobo_zone: str = "all"
    animation_name: str = ""

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_MODES)}, got {self.mode!r}")
        if self.mobo_zone not in VALID_MOBO_ZONES:
            raise ValueError(f"mobo_zone must be one of {sorted(VALID_MOBO_ZONES)}, got {self.mobo_zone!r}")
        if not isinstance(self.animation_name, str):
            raise ValueError(f"animation_name must be a string, got {self.animation_name!r}")
        if self.mode == "animate":
            if self.animation_name not in ANIMATION_NAMES:
                raise ValueError(
                    f"animation_name must be one of {list(ANIMATION_NAMES)} when mode='animate', "
                    f"got {self.animation_name!r}"
                )
        elif self.animation_name and self.animation_name not in ANIMATION_NAMES:
            raise ValueError(
                f"animation_name must be empty or one of {list(ANIMATION_NAMES)}, "
                f"got {self.animation_name!r}"
            )
        validate_rgb(self.red, self.green, self.blue)
        validate_brightness(self.brightness)

    @property
    def hex_color(self) -> str:
        return format_hex_color(self.red, self.green, self.blue)

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "version": 1,
            "mode": self.mode,
            "red": self.red,
            "green": self.green,
            "blue": self.blue,
            "brightness": self.brightness,
            "mobo_zone": self.mobo_zone,
        }
        if self.animation_name:
            data["animation_name"] = self.animation_name
        return data

    @classmethod
    def from_dict(cls, data: object) -> LightingState:
        if not isinstance(data, dict):
            raise ValueError("Configuration root must be a JSON object")
        mode = data.get("mode", "static")
        red = data.get("red", 255)
        green = data.get("green", 120)
        blue = data.get("blue", 0)
        brightness = data.get("brightness", 60)
        mobo_zone = data.get("mobo_zone", "all")
        animation_name = data.get("animation_name", "")
        return cls(
            mode=mode,
            red=red,
            green=green,
            blue=blue,
            brightness=brightness,
            mobo_zone=mobo_zone,
            animation_name=animation_name,
        )


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "furyrgb" / "config.json"


def load_config(path: Path | None = None) -> LightingState | None:
    """Safely read and validate saved lighting state; returns None if absent."""
    cfg_path = path or default_config_path()
    try:
        fd = os.open(cfg_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot safely open config file {cfg_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Config path is not a regular file: {cfg_path}")
        if st.st_size > CONFIG_MAX_BYTES:
            raise ValueError(f"Config file exceeds {CONFIG_MAX_BYTES} bytes limit")
        raw = os.read(fd, CONFIG_MAX_BYTES + 1)
    finally:
        os.close(fd)

    if len(raw) > CONFIG_MAX_BYTES:
        raise ValueError(f"Config file exceeds {CONFIG_MAX_BYTES} bytes limit")

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in config file {cfg_path}: {exc}") from exc

    return LightingState.from_dict(parsed)


def save_config(state: LightingState, path: Path | None = None) -> Path:
    """Atomically write lighting state with private permissions (dir 0700, file 0600)."""
    cfg_path = path or default_config_path()
    cfg_dir = cfg_path.parent
    cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)

    if cfg_path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink config path: {cfg_path}")

    payload = (json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(cfg_dir))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, cfg_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        with _suppress_oserror():
            tmp_path.unlink()
        raise

    return cfg_path


class _suppress_oserror:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, *_rest: object) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)


def systemd_unit_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "systemd" / "user" / SYSTEMD_SERVICE_NAME


def _resolve_restore_exec() -> str:
    """Resolve an absolute, argument-safe ExecStart command for `furyrgb restore`."""
    local_bin = Path.home() / ".local" / "bin" / "furyrgb"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return f'"{local_bin}" restore'
    which_bin = shutil.which("furyrgb")
    if which_bin:
        return f'"{Path(which_bin).resolve()}" restore'
    # Fallback: run via current python interpreter with PYTHONPATH pointing to package root
    pkg_parent = Path(__file__).resolve().parent.parent
    py_exe = Path(sys.executable).resolve()
    return f'"{py_exe}" -m furyrgb restore'


def _systemd_unit_content() -> str:
    exec_start = _resolve_restore_exec()
    pkg_parent = Path(__file__).resolve().parent.parent
    env_line = ""
    if "-m furyrgb" in exec_start:
        env_line = f'Environment="PYTHONPATH={pkg_parent}"\n'
    return (
        "[Unit]\n"
        "Description=Restore saved Kingston FURY RAM RGB lighting\n"
        "After=default.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{env_line}"
        f"ExecStart={exec_start}\n"
        "NoNewPrivileges=yes\n"
        "UMask=0077\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _run_systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise RuntimeError("systemctl not found on PATH")
    return subprocess.run(
        [systemctl, "--user", *args],
        check=False,
        capture_output=True,
        text=True,
    )


def is_autostart_enabled() -> bool:
    """Return True if the user systemd login-restore service is installed and enabled."""
    unit = systemd_unit_path()
    if not unit.is_file():
        return False
    try:
        proc = _run_systemctl("is-enabled", SYSTEMD_SERVICE_NAME)
        return proc.returncode == 0
    except RuntimeError:
        return False


def enable_autostart() -> Path:
    """Install and enable hardened user-level systemd service to restore RGB at login."""
    unit = systemd_unit_path()
    unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if unit.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink unit file: {unit}")
    unit.write_text(_systemd_unit_content(), encoding="utf-8")
    os.chmod(unit, 0o644)

    proc_reload = _run_systemctl("daemon-reload")
    if proc_reload.returncode != 0:
        raise RuntimeError(f"systemctl --user daemon-reload failed: {proc_reload.stderr.strip()}")
    proc_enable = _run_systemctl("enable", SYSTEMD_SERVICE_NAME)
    if proc_enable.returncode != 0:
        raise RuntimeError(f"systemctl --user enable failed: {proc_enable.stderr.strip()}")
    return unit


def disable_autostart() -> None:
    """Disable and remove the user-level systemd restore service."""
    unit = systemd_unit_path()
    if shutil.which("systemctl"):
        _run_systemctl("disable", SYSTEMD_SERVICE_NAME)
    if unit.exists() and not unit.is_symlink():
        unit.unlink()
    if shutil.which("systemctl"):
        _run_systemctl("daemon-reload")


def tray_autostart_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "autostart" / "furyrgb-tray.desktop"


def is_tray_autostart_enabled() -> bool:
    """Return True if the XDG desktop autostart entry for the taskbar tray is installed."""
    return tray_autostart_path().is_file()


def enable_tray_autostart() -> Path:
    """Install an XDG autostart entry that starts FuryRGB quietly in the taskbar tray."""
    path = tray_autostart_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink autostart file: {path}")

    local_gui = Path.home() / ".local" / "bin" / "furyrgb-gui"
    if local_gui.is_file() and os.access(local_gui, os.X_OK):
        exec_cmd = f"{local_gui} --tray"
    else:
        exec_cmd = f"{Path(sys.executable).resolve()} -m furyrgb gui --tray"

    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=FuryRGB\n"
        "Comment=Kingston FURY RGB RAM taskbar controller\n"
        f"Exec={exec_cmd}\n"
        "Icon=furyrgb\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o644)
    return path


def disable_tray_autostart() -> None:
    """Remove the XDG tray autostart entry."""
    path = tray_autostart_path()
    if path.exists() and not path.is_symlink():
        path.unlink()
