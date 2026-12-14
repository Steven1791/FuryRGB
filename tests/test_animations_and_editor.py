"""Unit & safety tests for per-LED Direct Mode (RAM + MSI 0x51), 2D Layout, Animations, and Runner."""

from __future__ import annotations

import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from furyrgb import cli
from furyrgb.animations import (
    ANIMATION_NAMES,
    Gta6Animation,
    HorizontalRainbowAnimation,
    PulseAnimation,
    XmasAnimation,
    create_animation,
)
from furyrgb.animator import (
    AnimationRunner,
    apply_channel_brightness,
    frame_to_mobo_buffers,
    frame_to_ram_buffers,
    ram_stick_brightness_maps,
)
from furyrgb.controller import FuryController, FuryDirectSession
from furyrgb.detect import DetectedStick, FuryDeviceGroup
from furyrgb.layout import (
    LAYOUT_MAX_BYTES,
    LedLayout,
    LightNode,
    build_default_layout,
    load_layout,
    merge_layout_with_hardware,
    save_layout,
)
from furyrgb.motherboard import (
    GLOBAL_MODE_IDX,
    MSI_MODE_DIRECT,
    MSI_MODE_STATIC,
    REPORT_ID_CONFIG,
    REPORT_ID_PER_LED,
    REPORT_LEN_CONFIG,
    REPORT_LEN_PER_LED,
    SAVE_FLASH_IDX,
    MotherboardWriteError,
    MsiDirectSession,
    build_msi_direct_setup_report_0x50,
    build_msi_per_led_report_0x51,
    has_feature_report_0x51_727,
    parse_msi_report_0x50,
)
from furyrgb.protocol import (
    FURY_MODE_DIRECT,
    FURY_MODE_RAINBOW,
    FURY_MODE_STATIC,
    FURY_REG_BASE_BLUE,
    FURY_REG_BASE_GREEN,
    FURY_REG_BASE_RED,
    FURY_REG_BRIGHTNESS,
    FURY_REG_INDEX,
    FURY_REG_MODE,
)
from furyrgb.smbus import SMBusError
from tests.test_motherboard import (
    OLDER_MSI_0X52_DESCRIPTOR,
    REAL_MSI_0X50_DESCRIPTOR,
    _make_msi_0x50_report,
)
from tests.test_protocol_and_controller import FakeFurySMBus


def _make_fake_group() -> FuryDeviceGroup:
    return FuryDeviceGroup(
        bus_number=9,
        adapter_name="SMBus PIIX4",
        generation="DDR5",
        base_address=0x60,
        sticks=(
            DetectedStick(9, 0, 0x60, "DDR5", 0x10, "Kingston FURY Beast DDR5", "KF560C40-16"),
            DetectedStick(9, 1, 0x61, "DDR5", 0x10, "Kingston FURY Beast DDR5", "KF560C40-16"),
        ),
    )


class TestRamDirectMode(unittest.TestCase):
    def test_direct_session_writes_per_led_registers_and_caches(self) -> None:
        group = _make_fake_group()
        fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_RAINBOW)
        ctrl = FuryController(
            group,
            bus_factory=lambda _n: fake_bus,
            use_lock=False,
            sleep_fn=lambda _s: None,
        )
        sess = FuryDirectSession(ctrl)
        sess.begin(brightness=75)

        # Transitioning from Rainbow -> Direct must have sent preamble (FURY_REG_INDEX)
        idx_writes = [op for op in fake_bus.ops if op[0] == "W" and op[2] == FURY_REG_INDEX]
        self.assertEqual(len(idx_writes), 2)
        for addr in (0x60, 0x61):
            self.assertEqual(fake_bus.regs[addr][FURY_REG_MODE], FURY_MODE_DIRECT)
            self.assertEqual(fake_bus.regs[addr][FURY_REG_BRIGHTNESS], 75)
            self.assertFalse(fake_bus.in_tx[addr])

        # Frame 1: light LED 0 red on 0x60, LED 11 green on 0x61
        stick0 = [(0, 0, 0)] * 12
        stick1 = [(0, 0, 0)] * 12
        stick0[0] = (255, 10, 20)
        stick1[11] = (5, 240, 30)

        fake_bus.ops.clear()
        rows = sess.write_frame({0x60: stick0, 0x61: stick1}, brightness=75, delta_threshold=0)
        self.assertEqual(rows, 36)  # First frame populates all 12*3 registers
        self.assertEqual(fake_bus.regs[0x60][FURY_REG_BASE_RED], 255)
        self.assertEqual(fake_bus.regs[0x60][FURY_REG_BASE_GREEN], 10)
        self.assertEqual(fake_bus.regs[0x60][FURY_REG_BASE_BLUE], 20)
        self.assertEqual(fake_bus.regs[0x61][FURY_REG_BASE_RED + 11 * 3], 5)
        self.assertEqual(fake_bus.regs[0x61][FURY_REG_BASE_GREEN + 11 * 3], 240)
        self.assertEqual(fake_bus.regs[0x61][FURY_REG_BASE_BLUE + 11 * 3], 30)

        # Identical second frame must perform ZERO SMBus writes
        fake_bus.ops.clear()
        rows2 = sess.write_frame({0x60: stick0, 0x61: stick1}, brightness=75, delta_threshold=0)
        self.assertEqual(rows2, 0)
        self.assertEqual(fake_bus.ops, [])

        # Changing only 1 LED's blue channel writes only 1 register row!
        stick0_next = list(stick0)
        stick0_next[0] = (255, 10, 100)
        rows3 = sess.write_frame({0x60: stick0_next, 0x61: stick1}, brightness=75, delta_threshold=0)
        self.assertEqual(rows3, 1)
        self.assertEqual(fake_bus.regs[0x60][FURY_REG_BASE_BLUE], 100)

        # Tiny delta (< delta_threshold) is skipped unless endpoint 0 or 255
        stick0_tiny = list(stick0_next)
        stick0_tiny[0] = (255, 12, 101)
        rows4 = sess.write_frame({0x60: stick0_tiny, 0x61: stick1}, brightness=75, delta_threshold=4)
        self.assertEqual(rows4, 0)

    def test_direct_frame_always_closes_tx_on_error(self) -> None:
        group = _make_fake_group()
        fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_DIRECT)
        ctrl = FuryController(
            group,
            bus_factory=lambda _n: fake_bus,
            use_lock=False,
            sleep_fn=lambda _s: None,
        )
        sess = FuryDirectSession(ctrl)
        sess.begin(brightness=80)
        fake_bus.fail_on_write = (0x60, FURY_REG_BASE_GREEN)
        with self.assertRaises(SMBusError):
            sess.write_frame(
                {0x60: [(100, 100, 100)] * 12, 0x61: [(0, 0, 0)] * 12},
                brightness=80,
                delta_threshold=0,
            )
        self.assertFalse(fake_bus.in_tx[0x60])
        self.assertFalse(fake_bus.in_tx[0x61])


class TestMsiDirectMode0x51(unittest.TestCase):
    def test_descriptor_check_for_0x51_727b(self) -> None:
        self.assertTrue(has_feature_report_0x51_727(REAL_MSI_0X50_DESCRIPTOR))
        self.assertFalse(has_feature_report_0x51_727(OLDER_MSI_0X52_DESCRIPTOR))
        self.assertFalse(has_feature_report_0x51_727(b""))

    def test_direct_setup_rmw_is_strictly_volatile_and_preserves_other_slots(self) -> None:
        orig = _make_msi_0x50_report()
        setup = build_msi_direct_setup_report_0x50(orig, zone_led_counts={"jargb1": 24})
        self.assertEqual(len(setup), REPORT_LEN_CONFIG)
        self.assertEqual(setup[0], REPORT_ID_CONFIG)
        # Byte 289 MUST ALWAYS be 0x00 (zero flash wear)
        self.assertEqual(setup[SAVE_FLASH_IDX], 0x00)
        self.assertEqual(setup[GLOBAL_MODE_IDX], MSI_MODE_DIRECT)
        # JARGB1..3 + JAF switched to Direct (0x09)
        for slot in (0, 1, 2, 3):
            self.assertEqual(setup[1 + slot * 16], MSI_MODE_DIRECT)
        # Unrelated slots (e.g. slot 9 JRGB1) untouched
        for i in range(1 + 9 * 16, 1 + 10 * 16):
            self.assertEqual(setup[i], orig[i])

    def test_build_0x51_packet_layout(self) -> None:
        pkt = build_msi_per_led_report_0x51("jargb2", [(255, 0, 128), (10, 20, 30)], led_count=30)
        self.assertEqual(len(pkt), REPORT_LEN_PER_LED)
        self.assertEqual(pkt[0], REPORT_ID_PER_LED)
        self.assertEqual(pkt[1], 0x09)
        self.assertEqual(pkt[2], 0x04)  # ARGB type
        self.assertEqual(pkt[3], 0x01)  # JARGB2 = 1
        self.assertEqual(pkt[4], 0x00)
        self.assertEqual(pkt[5], 0x00)
        self.assertEqual(pkt[6], 30)
        self.assertEqual(tuple(pkt[7:10]), (255, 0, 128))
        self.assertEqual(tuple(pkt[10:13]), (10, 20, 30))
        self.assertEqual(tuple(pkt[13:16]), (0, 0, 0))

        pkt_jaf = build_msi_per_led_report_0x51("jaf", [(1, 2, 3)], led_count=8)
        self.assertEqual((pkt_jaf[2], pkt_jaf[3], pkt_jaf[6]), (0x08, 0x00, 8))

        with self.assertRaises(ValueError):
            build_msi_per_led_report_0x51("invalid", [(0, 0, 0)])

    def test_msi_direct_session_lifecycle_and_volatile_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(REAL_MSI_0X50_DESCRIPTOR)

            initial_report = _make_msi_0x50_report(global_mode=MSI_MODE_STATIC, global_rgb=(0xFF, 0x55, 0x00))
            writes: list[bytes] = []

            def fake_read(_path: str) -> bytes:
                return initial_report

            def fake_write(_path: str, payload: bytes) -> None:
                writes.append(payload)

            sess = MsiDirectSession(
                sysfs_hidraw_root=root,
                use_lock=False,
                io_override=(fake_read, fake_write),
            )
            sess.open(zone_led_counts={"jargb1": 12})
            # First write: volatile 0x50 Direct setup
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][0], REPORT_ID_CONFIG)
            self.assertEqual(writes[0][SAVE_FLASH_IDX], 0x00)

            sent = sess.write_zones({"jargb1": [(255, 0, 0)] * 12})
            self.assertEqual(sent, 1)
            self.assertEqual(writes[-1][0], REPORT_ID_PER_LED)
            self.assertEqual(len(writes[-1]), REPORT_LEN_PER_LED)

            # Identical frame skipped
            sent2 = sess.write_zones({"jargb1": [(255, 0, 0)] * 12})
            self.assertEqual(sent2, 0)

            # Close restores original Report 0x50 with save_flash=0x00
            sess.close(restore_previous=True)
            self.assertEqual(writes[-1][0], REPORT_ID_CONFIG)
            self.assertEqual(writes[-1][SAVE_FLASH_IDX], 0x00)
            self.assertEqual(writes[-1][GLOBAL_MODE_IDX], MSI_MODE_STATIC)

    def test_msi_direct_session_resends_volatile_0x50_when_zone_grows_past_30(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(REAL_MSI_0X50_DESCRIPTOR)

            initial_report = _make_msi_0x50_report(global_mode=MSI_MODE_STATIC)
            writes: list[bytes] = []

            sess = MsiDirectSession(
                sysfs_hidraw_root=root,
                use_lock=False,
                io_override=(lambda _p: initial_report, lambda _p, payload: writes.append(payload)),
            )
            sess.open(zone_led_counts={"jargb2": 30})
            self.assertEqual(len(writes), 1)
            # Slot 1 (jargb2) starts at offset 1 + 1*16 = 17, led_count byte at +15 = index 32
            self.assertEqual(writes[0][32], 30)

            # Frame with 30 LEDs should NOT resend Report 0x50
            sess.write_zones({"jargb2": [(10, 20, 30)] * 30})
            self.assertEqual(len(writes), 2)
            self.assertEqual(writes[1][0], REPORT_ID_PER_LED)
            self.assertEqual(writes[1][6], 30)

            # Growing live to 48 LEDs MUST resend volatile Report 0x50 (48) before Report 0x51 (48)
            colors_48 = [(0, 0, 0)] * 48
            colors_48[30] = (255, 128, 64)  # LED #31
            colors_48[47] = (12, 34, 56)    # LED #48
            sess.write_zones({"jargb2": colors_48})
            self.assertEqual(len(writes), 4)
            # Re-sent Report 0x50
            self.assertEqual(writes[2][0], REPORT_ID_CONFIG)
            self.assertEqual(writes[2][SAVE_FLASH_IDX], 0x00)
            self.assertEqual(writes[2][32], 48)
            # Followed by Report 0x51 with count=48 and LED #31 / #48 RGB data intact
            self.assertEqual(writes[3][0], REPORT_ID_PER_LED)
            self.assertEqual(writes[3][6], 48)
            self.assertEqual(tuple(writes[3][7 + 30 * 3 : 7 + 31 * 3]), (255, 128, 64))
            self.assertEqual(tuple(writes[3][7 + 47 * 3 : 7 + 48 * 3]), (12, 34, 56))

            # Subsequent 48-LED frame with different color does NOT resend Report 0x50 again
            colors_48_next = list(colors_48)
            colors_48_next[30] = (1, 2, 3)
            sess.write_zones({"jargb2": colors_48_next})
            self.assertEqual(len(writes), 5)
            self.assertEqual(writes[4][0], REPORT_ID_PER_LED)
            self.assertEqual(writes[4][6], 48)

            sess.close(restore_previous=True)

    def test_msi_direct_session_refuses_board_without_0x51(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(OLDER_MSI_0X52_DESCRIPTOR)

            sess = MsiDirectSession(sysfs_hidraw_root=root, use_lock=False)
            with self.assertRaises(MotherboardWriteError):
                sess.open()


class TestLayoutAndAnimations(unittest.TestCase):
    def test_default_layout_movement_arrangements_and_secure_persistence(self) -> None:
        group = _make_fake_group()
        mobo = parse_msi_report_0x50(
            _make_msi_0x50_report(),
            writable=True,
            direct_writable=True,
        )
        layout = build_default_layout([group], mobo)
        # 2x12 RAM LEDs + 3x12 JARGB LEDs (JAF=0 by default) = 60 nodes
        self.assertEqual(len(layout.nodes), 60)

        # Move single node Up / Down / Left / Right
        nid = "ram:0x60:0"
        node = layout.node_by_id(nid)
        assert node is not None
        x0, y0 = node.x, node.y
        self.assertTrue(layout.move_node(nid, 1, 0))
        self.assertEqual((node.x, node.y), (x0 + 1, y0))
        self.assertTrue(layout.move_node(nid, -1, -1))
        self.assertEqual((node.x, node.y), (x0, y0 - 1))
        # Clamp at top-left edge
        layout.set_node_position(nid, 0, 0)
        self.assertFalse(layout.move_node(nid, -1, 0))
        self.assertFalse(layout.move_node(nid, 0, -1))

        # Rigid channel movement preserves relative spacing
        members_before = [(n.x, n.y) for n in layout.nodes_in_channel("ram:0x61")]
        self.assertTrue(layout.move_channel("ram:0x61", 2, 1))
        members_after = [(n.x, n.y) for n in layout.nodes_in_channel("ram:0x61")]
        self.assertEqual(members_after, [(x + 2, y + 1) for x, y in members_before])

        # Reverse order swaps first and last coordinates
        first_before = (members_after[0][0], members_after[0][1])
        last_before = (members_after[-1][0], members_after[-1][1])
        self.assertTrue(layout.reverse_channel_order("ram:0x61"))
        rev = layout.nodes_in_channel("ram:0x61")
        self.assertEqual((rev[0].x, rev[0].y), last_before)
        self.assertEqual((rev[-1].x, rev[-1].y), first_before)

        # Ring, Row, Column helpers keep all nodes inside grid bounds
        for fn in (layout.arrange_channel_ring, layout.arrange_channel_row, layout.arrange_channel_column):
            self.assertTrue(fn("mobo:jargb1"))
            for n in layout.nodes_in_channel("mobo:jargb1"):
                self.assertTrue(0 <= n.x < layout.grid_width)
                self.assertTrue(0 <= n.y < layout.grid_height)

        # Resize motherboard zone count preserves existing coords
        layout.set_node_position("mobo:jargb1:0", 3, 4)
        layout.set_mobo_zone_count("jargb1", 20)
        self.assertEqual(len(layout.nodes_in_channel("mobo:jargb1")), 20)
        n0 = layout.node_by_id("mobo:jargb1:0")
        assert n0 is not None
        self.assertEqual((n0.x, n0.y), (3, 4))
        layout.set_mobo_zone_count("jargb1", 0)
        self.assertEqual(len(layout.nodes_in_channel("mobo:jargb1")), 0)

        # Atomic persistence & permissions + symlink/size security checks
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "furyrgb" / "layout.json"
            save_layout(layout, path)
            self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

            loaded = load_layout(path)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(len(loaded.nodes), len(layout.nodes))
            self.assertEqual(loaded.mobo_zone_counts["jargb1"], 0)

            merged = merge_layout_with_hardware(loaded, [group], mobo)
            self.assertEqual(merged.mobo_zone_counts["jargb1"], 0)
            m_ram = merged.node_by_id("ram:0x60:0")
            assert m_ram is not None
            self.assertEqual((m_ram.x, m_ram.y), (0, 0))

            # Symlink rejected
            link = Path(tmp) / "link.json"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                load_layout(link)
            with self.assertRaises(ValueError):
                save_layout(layout, link)

            # Oversized rejected
            big = Path(tmp) / "big.json"
            big.write_bytes(b" " * (LAYOUT_MAX_BYTES + 16))
            with self.assertRaises(ValueError):
                load_layout(big)

    def test_xmas_matrix_and_pulse_spatial_rendering(self) -> None:
        layout = LedLayout(
            grid_width=16,
            grid_height=12,
            nodes=[
                LightNode(id=f"ram:0x60:{i}", source="ram", channel="0x60", led_index=i, x=4, y=i)
                for i in range(12)
            ]
            + [
                LightNode(id=f"mobo:jargb1:{i}", source="mobo", channel="jargb1", led_index=i, x=12, y=i)
                for i in range(12)
            ],
        )

        # XMAS animation: spatially varied, time-varying, brightness-scaled
        xmas = create_animation("xmas")
        self.assertIsInstance(xmas, XmasAnimation)
        f1 = xmas.render(layout, 0.0, speed=1.0, brightness=100)
        f2 = xmas.render(layout, 1.5, speed=1.0, brightness=100)
        self.assertEqual(len(f1), 24)
        self.assertNotEqual(f1, f2)
        self.assertGreater(len(set(f1.values())), 3)
        f_off = xmas.render(layout, 0.5, speed=1.0, brightness=0)
        self.assertTrue(all(rgb == (0, 0, 0) for rgb in f_off.values()))

        # GTA 6 neon horizontal rainbow without green: same x = same color, 100% neon saturation, never green-dominant
        gta6 = create_animation("gta6")
        self.assertIsInstance(gta6, Gta6Animation)
        fg1 = gta6.render(layout, 0.0, speed=1.0, brightness=100)
        fg2 = gta6.render(layout, 1.2, speed=1.0, brightness=100)
        self.assertNotEqual(fg1, fg2)
        self.assertEqual(fg1["ram:0x60:0"], fg1["ram:0x60:11"])  # same x=4
        self.assertNotEqual(fg1["ram:0x60:0"], fg1["mobo:jargb1:0"])  # x=4 vs x=12
        for step in range(20):
            fg = gta6.render(layout, step * 0.2, speed=1.0, brightness=100)
            for r, g, b in fg.values():
                self.assertEqual(min(r, g, b), 0)       # 100% full neon saturation
                self.assertEqual(max(r, g, b), 255)     # full brightness
                self.assertFalse(g > r and g > b)       # never green-dominant!

        # Horizontal Rainbow: identical color along any vertical column (same x), distinct across x
        rh = create_animation("rainbow-h")
        self.assertIsInstance(rh, HorizontalRainbowAnimation)
        frh = rh.render(layout, 0.25, speed=1.0, brightness=100)
        self.assertEqual(frh["ram:0x60:0"], frh["ram:0x60:11"])  # same x=4
        self.assertNotEqual(frh["ram:0x60:0"], frh["mobo:jargb1:0"])  # x=4 vs x=12

        # Matrix was removed
        with self.assertRaises(ValueError):
            create_animation("matrix")

        # All named 2D animations (xmas, gta6, rainbow, rainbow-h, comet, fire, aurora, ripple)
        for effect_name in ANIMATION_NAMES:
            anim = create_animation(effect_name)
            self.assertEqual(anim.name, effect_name)
            frames = [anim.render(layout, step * 0.35, speed=1.0, brightness=100) for step in range(6)]
            # Valid RGB tuples for every node and visibly dynamic over time
            self.assertTrue(any(f != frames[0] for f in frames[1:]), f"{effect_name} did not animate")
            self.assertTrue(
                any(sum(rgb) > 60 for f in frames for rgb in f.values()),
                f"{effect_name} produced no visible light",
            )
            for f in frames:
                self.assertEqual(len(f), 24)
                for r, g, b in f.values():
                    self.assertTrue(0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255)
            f_zero = anim.render(layout, 0.7, speed=1.0, brightness=0)
            self.assertTrue(all(rgb == (0, 0, 0) for rgb in f_zero.values()))

        # Pulse locator: ONLY target LED(s) light up, all others remain (0, 0, 0)
        pulse = PulseAnimation(["ram:0x60:3"])
        fp_peak = pulse.render(layout, 0.0, speed=1.0, brightness=100)
        fp_trough = pulse.render(layout, 1.11, speed=1.0, brightness=100)
        self.assertGreater(sum(fp_peak["ram:0x60:3"]), 700)
        self.assertLess(sum(fp_trough["ram:0x60:3"]), sum(fp_peak["ram:0x60:3"]))
        self.assertGreater(sum(fp_trough["ram:0x60:3"]), 100)
        for nid, rgb in fp_peak.items():
            if nid != "ram:0x60:3":
                self.assertEqual(rgb, (0, 0, 0))

    def test_animation_runner_drives_both_ram_and_mobo_and_restores(self) -> None:
        group = _make_fake_group()
        fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_STATIC)
        mobo = parse_msi_report_0x50(_make_msi_0x50_report(), writable=True, direct_writable=True)
        layout = build_default_layout([group], mobo)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_dir = root / "hidraw12" / "device"
            dev_dir.mkdir(parents=True)
            (dev_dir / "uevent").write_text("HID_ID=0003:00000DB0:00000076\nHID_NAME=MSI MYSTIC LIGHT\n")
            (dev_dir / "report_descriptor").write_bytes(REAL_MSI_0X50_DESCRIPTOR)

            mobo_writes: list[bytes] = []
            init_rep = _make_msi_0x50_report(global_mode=MSI_MODE_STATIC)

            def make_mobo_sess() -> MsiDirectSession:
                return MsiDirectSession(
                    sysfs_hidraw_root=root,
                    use_lock=False,
                    io_override=(lambda _p: init_rep, lambda _p, payload: mobo_writes.append(payload)),
                )

            def make_ctrl(g: FuryDeviceGroup) -> FuryController:
                return FuryController(
                    g,
                    bus_factory=lambda _n: fake_bus,
                    use_lock=False,
                    sleep_fn=lambda _s: None,
                )

            frames_seen: list[dict[str, tuple[int, int, int]]] = []
            errors: list[str] = []

            runner = AnimationRunner(
                layout=layout,
                groups=[group],
                use_ram=True,
                use_mobo=True,
                fps=30.0,
                on_frame=lambda f: frames_seen.append(f),
                on_error=lambda e: errors.append(e),
                controller_factory=make_ctrl,
                mobo_session_factory=make_mobo_sess,
            )

            runner.start("xmas", speed=1.2, brightness=90)
            time.sleep(0.12)
            runner.set_mode("gta6")
            time.sleep(0.12)
            runner.set_mode("rainbow-h")
            time.sleep(0.08)
            runner.set_mode("pulse", pulse_targets=["ram:0x60:0"])
            time.sleep(0.12)
            runner.stop(restore_mobo=True)

            self.assertEqual(errors, [])
            self.assertGreater(len(frames_seen), 3)
            # RAM switched cleanly to Direct mode and transactions closed
            self.assertEqual(fake_bus.regs[0x60][FURY_REG_MODE], FURY_MODE_DIRECT)
            self.assertFalse(fake_bus.in_tx[0x60])
            self.assertFalse(fake_bus.in_tx[0x61])
            # MSI sent 0x50 volatile setup, 0x51 per-LED frames, and 0x50 volatile restore!
            self.assertGreaterEqual(len(mobo_writes), 3)
            self.assertEqual(mobo_writes[0][0], REPORT_ID_CONFIG)
            self.assertEqual(mobo_writes[0][SAVE_FLASH_IDX], 0x00)
            self.assertTrue(any(w[0] == REPORT_ID_PER_LED and len(w) == REPORT_LEN_PER_LED for w in mobo_writes))
            self.assertEqual(mobo_writes[-1][0], REPORT_ID_CONFIG)
            self.assertEqual(mobo_writes[-1][SAVE_FLASH_IDX], 0x00)
            self.assertEqual(mobo_writes[-1][GLOBAL_MODE_IDX], MSI_MODE_STATIC)

    def test_buffer_mapping_and_cli_validation(self) -> None:
        group = _make_fake_group()
        mobo = parse_msi_report_0x50(_make_msi_0x50_report(), writable=True, direct_writable=True)
        layout = build_default_layout([group], mobo)
        frame = {"ram:0x60:2": (11, 22, 33), "mobo:jargb1:4": (44, 55, 66)}
        ram_bufs = frame_to_ram_buffers(layout, frame, [group])
        self.assertEqual(ram_bufs[0][0x60][2], (11, 22, 33))
        self.assertEqual(ram_bufs[0][0x60][0], (0, 0, 0))
        mobo_bufs = frame_to_mobo_buffers(layout, frame)
        self.assertEqual(mobo_bufs["jargb1"][4], (44, 55, 66))

        # CLI validation rejects bad speed/brightness
        self.assertEqual(cli.main(["animate", "xmas", "--speed", "9.0"]), 1)
        self.assertEqual(cli.main(["animate", "gta6", "--brightness", "150"]), 1)

    def test_saved_24x16_schema_expands_to_31x26_with_padding_and_per_unit_brightness(self) -> None:
        group = _make_fake_group()
        mobo = parse_msi_report_0x50(_make_msi_0x50_report(), writable=True, direct_writable=True)

        # Simulate an existing v1 24x16 saved schema (without channel_brightness)
        old_saved = LedLayout(
            version=1,
            grid_width=24,
            grid_height=16,
            mobo_zone_counts={"jargb1": 16, "jargb2": 30, "jargb3": 16, "jaf": 0},
            nodes=[
                LightNode(id="ram:0x60:0", source="ram", channel="0x60", led_index=0, x=13, y=13),
                LightNode(id="mobo:jargb2:1", source="mobo", channel="jargb2", led_index=1, x=23, y=7),
                LightNode(id="mobo:jargb3:0", source="mobo", channel="jargb3", led_index=0, x=0, y=15),
            ],
        )
        merged = merge_layout_with_hardware(old_saved, [group], mobo)
        # Expanded +3 cols left, +4 cols right (24->31) and +5 rows top, +5 rows bottom (16->26)
        self.assertEqual((merged.grid_width, merged.grid_height), (31, 26))
        self.assertEqual(merged.version, 2)
        # Every saved coordinate shifted exactly (+3, +5) to leave 3 left cols and 5 top rows empty
        self.assertEqual((merged.node_by_id("ram:0x60:0").x, merged.node_by_id("ram:0x60:0").y), (16, 18))  # type: ignore[union-attr]
        self.assertEqual((merged.node_by_id("mobo:jargb2:1").x, merged.node_by_id("mobo:jargb2:1").y), (26, 12))  # type: ignore[union-attr]
        self.assertEqual((merged.node_by_id("mobo:jargb3:0").x, merged.node_by_id("mobo:jargb3:0").y), (3, 20))  # type: ignore[union-attr]
        # Can move into all 4 newly added margins (left 0..2, top 0..4, right 27..30, bottom 21..25)
        self.assertTrue(merged.move_node("mobo:jargb2:1", 4, 0))
        self.assertEqual(merged.node_by_id("mobo:jargb2:1").x, 30)  # type: ignore[union-attr]
        self.assertTrue(merged.move_node("mobo:jargb3:0", -3, 5))
        self.assertEqual((merged.node_by_id("mobo:jargb3:0").x, merged.node_by_id("mobo:jargb3:0").y), (0, 25))  # type: ignore[union-attr]

        # Per-unit brightness persistence & idempotence on reload (v2 must NOT shift again!)
        merged.set_channel_brightness("ram:0x60", 50)
        merged.set_channel_brightness("ram:0x61", 25)
        merged.set_channel_brightness("mobo:jargb1", 40)
        merged.set_channel_brightness("mobo:jargb2", 0)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "layout.json"
            save_layout(merged, p)
            reloaded = load_layout(p)
            assert reloaded is not None
            self.assertEqual(reloaded.version, 2)
            self.assertEqual((reloaded.grid_width, reloaded.grid_height), (31, 26))
            self.assertEqual(reloaded.get_channel_brightness("ram:0x60"), 50)
            self.assertEqual(reloaded.get_channel_brightness("ram:0x61"), 25)
            self.assertEqual(reloaded.get_channel_brightness("mobo:jargb1"), 40)
            self.assertEqual(reloaded.get_channel_brightness("mobo:jargb2"), 0)
            self.assertEqual(reloaded.get_channel_brightness("mobo:jargb3"), 100)

            remerged = merge_layout_with_hardware(reloaded, [group], mobo)
            self.assertEqual((remerged.node_by_id("ram:0x60:0").x, remerged.node_by_id("ram:0x60:0").y), (16, 18))  # type: ignore[union-attr]
            self.assertEqual((remerged.node_by_id("mobo:jargb3:0").x, remerged.node_by_id("mobo:jargb3:0").y), (0, 25))  # type: ignore[union-attr]

        scaled = apply_channel_brightness(
            merged,
            {
                "mobo:jargb1:0": (200, 100, 50),
                "mobo:jargb2:1": (200, 100, 50),
                "mobo:jargb3:0": (200, 100, 50),
            },
        )
        self.assertEqual(scaled["mobo:jargb1:0"], (80, 40, 20))
        self.assertEqual(scaled["mobo:jargb2:1"], (0, 0, 0))
        self.assertEqual(scaled["mobo:jargb3:0"], (200, 100, 50))

        # Per-stick hardware brightness map for RAM (master=80 -> 0x60=40, 0x61=20)
        br_maps = ram_stick_brightness_maps(merged, [group], 80)
        self.assertEqual(br_maps, [{0x60: 40, 0x61: 20}])

        # Verify FuryDirectSession writes independent brightness per stick
        fake_bus = FakeFurySMBus(9, [0x60, 0x61], initial_mode=FURY_MODE_DIRECT)
        ctrl = FuryController(group, bus_factory=lambda _n: fake_bus, use_lock=False, sleep_fn=lambda _s: None)
        sess = FuryDirectSession(ctrl)
        sess.begin(brightness=80)
        sess.write_frame(
            {0x60: [(100, 0, 0)] * 12, 0x61: [(0, 100, 0)] * 12},
            brightness=br_maps[0],
            delta_threshold=0,
        )
        self.assertEqual(fake_bus.regs[0x60][FURY_REG_BRIGHTNESS], 40)
        self.assertEqual(fake_bus.regs[0x61][FURY_REG_BRIGHTNESS], 20)

    def test_directional_arrow_navigation_for_space_grab_workflow(self) -> None:
        layout = LedLayout(
            grid_width=20,
            grid_height=20,
            nodes=[
                LightNode(id="mobo:jargb3:0", source="mobo", channel="jargb3", led_index=0, x=3, y=15),
                LightNode(id="mobo:jargb3:1", source="mobo", channel="jargb3", led_index=1, x=4, y=15),
                LightNode(id="mobo:jargb3:2", source="mobo", channel="jargb3", led_index=2, x=5, y=15),
                LightNode(id="ram:0x60:0", source="ram", channel="0x60", led_index=0, x=4, y=8),
            ],
        )
        # Moving right along a horizontal row steps cleanly to the adjacent LED
        n1 = layout.find_next_node_in_direction("mobo:jargb3:0", 1, 0)
        self.assertIsNotNone(n1)
        assert n1 is not None
        self.assertEqual(n1.id, "mobo:jargb3:1")

        # Moving up jumps cleanly to the LED directly above (ram:0x60:0)
        n_up = layout.find_next_node_in_direction("mobo:jargb3:1", 0, -1)
        self.assertIsNotNone(n_up)
        assert n_up is not None
        self.assertEqual(n_up.id, "ram:0x60:0")

        # Moving down from RAM returns to the aligned LED below
        n_down = layout.find_next_node_in_direction("ram:0x60:0", 0, 1)
        self.assertIsNotNone(n_down)
        assert n_down is not None
        self.assertEqual(n_down.id, "mobo:jargb3:1")

        # After grabbing jargb3:0 and moving it down 3 rows, releasing and pressing Right still hops to jargb3:1
        layout.move_node("mobo:jargb3:0", 0, 3)  # now at (3, 18)
        n_after_move = layout.find_next_node_in_direction("mobo:jargb3:0", 1, 0)
        self.assertIsNotNone(n_after_move)
        assert n_after_move is not None
        self.assertEqual(n_after_move.id, "mobo:jargb3:1")

        # No LED further left from x=3 -> returns None cleanly
        self.assertIsNone(layout.find_next_node_in_direction("mobo:jargb3:0", -1, 0))


if __name__ == "__main__":
    unittest.main()
