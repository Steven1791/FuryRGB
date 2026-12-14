"""Security and functional tests for config persistence and CLI parsing."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from furyrgb.cli import _parse_color_arg, main as cli_main
from furyrgb.config import CONFIG_MAX_BYTES, LightingState, load_config, save_config


class TestConfigSecurity(unittest.TestCase):
    def test_atomic_save_and_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "furyrgb" / "config.json"
            state = LightingState(mode="static", red=255, green=110, blue=0, brightness=55)
            save_config(state, cfg)

            dir_mode = stat.S_IMODE(os.stat(cfg.parent).st_mode)
            file_mode = stat.S_IMODE(os.stat(cfg).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)

            loaded = load_config(cfg)
            self.assertEqual(loaded, state)

    def test_symlink_rejected_on_load_and_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.json"
            target.write_text('{"mode":"off","red":0,"green":0,"blue":0,"brightness":0}\n')
            link = Path(tmp) / "link.json"
            link.symlink_to(target)

            with self.assertRaises(ValueError):
                load_config(link)
            with self.assertRaises(ValueError):
                save_config(LightingState(mode="off"), link)

    def test_oversized_and_malformed_configs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.json"
            big.write_bytes(b" " * (CONFIG_MAX_BYTES + 10))
            with self.assertRaises(ValueError):
                load_config(big)

            bad_mode = Path(tmp) / "bad_mode.json"
            bad_mode.write_text('{"mode":"rainbow","red":0,"green":0,"blue":0,"brightness":50}')
            with self.assertRaises(ValueError):
                load_config(bad_mode)

            bad_range = Path(tmp) / "bad_range.json"
            bad_range.write_text('{"mode":"static","red":300,"green":0,"blue":0,"brightness":50}')
            with self.assertRaises(ValueError):
                load_config(bad_range)

            bad_bool = Path(tmp) / "bad_bool.json"
            bad_bool.write_text('{"mode":"static","red":true,"green":0,"blue":0,"brightness":50}')
            with self.assertRaises(ValueError):
                load_config(bad_bool)

            bad_anim_missing = Path(tmp) / "bad_anim_missing.json"
            bad_anim_missing.write_text('{"mode":"animate","red":0,"green":0,"blue":0,"brightness":50}')
            with self.assertRaises(ValueError):
                load_config(bad_anim_missing)

            bad_anim_name = Path(tmp) / "bad_anim_name.json"
            bad_anim_name.write_text(
                '{"mode":"animate","animation_name":"not-real","red":0,"green":0,"blue":0,"brightness":50}'
            )
            with self.assertRaises(ValueError):
                load_config(bad_anim_name)

    def test_animate_mode_roundtrip_and_restore_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "furyrgb" / "config.json"
            state = LightingState(
                mode="animate",
                red=255,
                green=110,
                blue=0,
                brightness=63,
                animation_name="gta6",
            )
            save_config(state, cfg)
            loaded = load_config(cfg)
            self.assertEqual(loaded, state)
            self.assertEqual(loaded.animation_name, "gta6")

            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = tmp
            try:
                self.assertEqual(cli_main(["restore"]), 0)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg


class TestCLIColorParsing(unittest.TestCase):
    def test_parse_color_arg_formats(self) -> None:
        self.assertEqual(_parse_color_arg("#FF8800"), (255, 136, 0))
        self.assertEqual(_parse_color_arg("00ff10"), (0, 255, 16))
        self.assertEqual(_parse_color_arg("10, 20, 30"), (10, 20, 30))
        for bad in ("10,20", "10,20,300", "abc,0,0", "#12345"):
            with self.assertRaises(ValueError):
                _parse_color_arg(bad)

    def test_cli_invalid_color_returns_error(self) -> None:
        self.assertEqual(cli_main(["set", "not-a-color", "--no-save"]), 1)
        self.assertEqual(cli_main(["set", "#FF0000", "--brightness", "150", "--no-save"]), 1)


if __name__ == "__main__":
    unittest.main()
