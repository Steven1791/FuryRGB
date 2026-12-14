"""Real-time multi-device animation & LED pulse runner (Kingston FURY RAM + MSI ARGB).

Renders 2D spatial frames at ~25 FPS:
- Emits live RGB frames to an optional GUI preview callback at full frame rate.
- Streams transient 727-byte Report 0x51 frames to MSI Mystic Light ARGB headers
  (strictly volatile, zero flash wear, cleanly restores Report 0x50 snapshot on stop).
- Dispatches the latest RAM per-LED frame to a decoupled background SMBus writer
  using FuryDirectSession (CachedWrite) so slower I2C writes never throttle the
  motherboard ARGB headers or the GUI preview.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Iterable

from .animations import PulseAnimation, RGB, SpatialAnimation, create_animation
from .controller import FuryController, FuryDirectSession
from .detect import FuryDeviceGroup
from .layout import LedLayout, MOBO_ZONE_ORDER, make_ram_channel
from .motherboard import MotherboardWriteError, MsiDirectSession
from .smbus import SMBusError


def frame_to_ram_buffers(
    layout: LedLayout,
    frame: dict[str, RGB],
    groups: Iterable[FuryDeviceGroup],
) -> list[dict[int, list[RGB]]]:
    """Convert a node-ID RGB frame into per-group `{addr: [(r, g, b), ...]}` lists."""
    # Map (channel_str, led_index) -> RGB for enabled RAM nodes
    ram_lookup: dict[tuple[str, int], RGB] = {}
    for node in layout.nodes:
        if node.source != "ram":
            continue
        col = frame.get(node.id)
        if col is not None:
            ram_lookup[(node.channel, node.led_index)] = col

    out: list[dict[int, list[RGB]]] = []
    for group in groups:
        lps = group.leds_per_stick
        by_addr: dict[int, list[RGB]] = {}
        for stick in group.sticks:
            ch = make_ram_channel(stick.rgb_address)
            by_addr[stick.rgb_address] = [
                ram_lookup.get((ch, idx), (0, 0, 0)) for idx in range(lps)
            ]
        out.append(by_addr)
    return out


def frame_to_mobo_buffers(
    layout: LedLayout,
    frame: dict[str, RGB],
) -> dict[str, list[RGB]]:
    """Convert a node-ID RGB frame into `{zone_name: [(r, g, b), ...]}` for MSI 0x51."""
    zone_lookup: dict[str, dict[int, RGB]] = {z: {} for z in MOBO_ZONE_ORDER}
    max_idx: dict[str, int] = {z: layout.mobo_zone_counts.get(z, 0) for z in MOBO_ZONE_ORDER}

    for node in layout.nodes:
        if node.source != "mobo" or node.channel not in zone_lookup:
            continue
        col = frame.get(node.id)
        if col is not None:
            zone_lookup[node.channel][node.led_index] = col
        if node.led_index + 1 > max_idx[node.channel]:
            max_idx[node.channel] = node.led_index + 1

    out: dict[str, list[RGB]] = {}
    for zone in MOBO_ZONE_ORDER:
        count = max_idx[zone]
        if count <= 0 and not zone_lookup[zone]:
            # Still zero out active headers with a minimal black frame so stopped zones stay dark
            out[zone] = []
            continue
        out[zone] = [zone_lookup[zone].get(i, (0, 0, 0)) for i in range(count)]
    return out


def apply_channel_brightness(layout: LedLayout, frame: dict[str, RGB]) -> dict[str, RGB]:
    """Scale each node's RGB color by its RGB unit's configured per-channel brightness (0..100%)."""
    if not layout.channel_brightness:
        return frame
    scaled: dict[str, RGB] = {}
    node_ch = {n.id: n.channel_key for n in layout.nodes}
    for nid, (r, g, b) in frame.items():
        ck = node_ch.get(nid)
        if ck is None:
            scaled[nid] = (r, g, b)
            continue
        unit_br = layout.get_channel_brightness(ck)
        if unit_br >= 100:
            scaled[nid] = (r, g, b)
        elif unit_br <= 0:
            scaled[nid] = (0, 0, 0)
        else:
            s = unit_br / 100.0
            scaled[nid] = (int(round(r * s)), int(round(g * s)), int(round(b * s)))
    return scaled


def ram_stick_brightness_maps(
    layout: LedLayout,
    groups: Iterable[FuryDeviceGroup],
    master_brightness: int,
    *,
    apply_unit_scale: bool = True,
) -> list[dict[int, int]]:
    """Compute per-stick hardware brightness `{addr: 0..100}` combining master and per-unit sliders."""
    out: list[dict[int, int]] = []
    m_br = max(0, min(100, int(master_brightness)))
    for group in groups:
        by_addr: dict[int, int] = {}
        for stick in group.sticks:
            if apply_unit_scale:
                ck = f"ram:{make_ram_channel(stick.rgb_address)}"
                unit_br = layout.get_channel_brightness(ck)
                by_addr[stick.rgb_address] = max(0, min(100, int(round(m_br * (unit_br / 100.0)))))
            else:
                by_addr[stick.rgb_address] = m_br
        out.append(by_addr)
    return out


class AnimationRunner:
    """Thread-safe real-time runner for 2D spatial animations and LED `pulse`."""

    def __init__(
        self,
        *,
        layout: LedLayout,
        groups: list[FuryDeviceGroup] | None = None,
        use_ram: bool = True,
        use_mobo: bool = True,
        fps: float = 25.0,
        on_frame: Callable[[dict[str, RGB]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        controller_factory: Callable[[FuryDeviceGroup], FuryController] = FuryController,
        mobo_session_factory: Callable[[], MsiDirectSession] = MsiDirectSession,
    ) -> None:
        self._lock = threading.RLock()
        self._layout = layout
        self._groups = list(groups or [])
        self._use_ram = bool(use_ram and self._groups)
        self._use_mobo = bool(use_mobo)
        self._fps = max(5.0, min(60.0, float(fps)))
        self._on_frame = on_frame
        self._on_error = on_error
        self._controller_factory = controller_factory
        self._mobo_session_factory = mobo_session_factory

        self._mode: str = "xmas"  # "xmas" | "matrix" | "pulse"
        self._animation: SpatialAnimation = create_animation("xmas")
        self._pulse_anim = PulseAnimation()
        self._speed: float = layout.animation_speed
        self._brightness: int = layout.animation_brightness

        self._stop_event = threading.Event()
        self._render_thread: threading.Thread | None = None
        self._ram_thread: threading.Thread | None = None

        # Single-slot mailbox from render thread -> RAM SMBus writer thread
        self._ram_cond = threading.Condition()
        self._pending_ram_frame: tuple[list[dict[int, list[RGB]]], list[dict[int, int]], int] | None = None
        self._ram_errors_reported = False
        self._mobo_errors_reported = False

    @property
    def is_running(self) -> bool:
        return self._render_thread is not None and self._render_thread.is_alive()

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    def update_layout(self, layout: LedLayout) -> None:
        with self._lock:
            self._layout = layout

    def set_params(
        self,
        *,
        speed: float | None = None,
        brightness: int | None = None,
    ) -> None:
        with self._lock:
            if speed is not None:
                self._speed = max(0.2, min(3.0, float(speed)))
            if brightness is not None:
                self._brightness = max(0, min(100, int(brightness)))

    def set_mode(
        self,
        mode: str,
        *,
        pulse_targets: Iterable[str] | None = None,
    ) -> None:
        key = mode.strip().lower()
        with self._lock:
            if key == "pulse":
                self._mode = "pulse"
                if pulse_targets is not None:
                    self._pulse_anim.set_targets(list(pulse_targets))
            else:
                self._animation = create_animation(key)
                self._mode = key

    def set_pulse_targets(self, target_ids: Iterable[str]) -> None:
        with self._lock:
            self._pulse_anim.set_targets(list(target_ids))

    def start(
        self,
        mode: str = "xmas",
        *,
        pulse_targets: Iterable[str] | None = None,
        speed: float | None = None,
        brightness: int | None = None,
    ) -> None:
        """Start streaming frames in background threads (idempotent if already running)."""
        self.set_params(speed=speed, brightness=brightness)
        self.set_mode(mode, pulse_targets=pulse_targets)
        if self.is_running:
            return

        self._stop_event.clear()
        self._ram_errors_reported = False
        self._mobo_errors_reported = False
        with self._ram_cond:
            self._pending_ram_frame = None

        if self._use_ram and self._groups:
            self._ram_thread = threading.Thread(
                target=self._ram_worker_loop,
                name="furyrgb-ram-anim",
                daemon=True,
            )
            self._ram_thread.start()

        self._render_thread = threading.Thread(
            target=self._render_loop,
            name="furyrgb-render-anim",
            daemon=True,
        )
        self._render_thread.start()

    def stop(self, *, restore_mobo: bool = True, timeout: float = 3.0) -> None:
        """Stop all animation threads cleanly and release hardware sessions."""
        self._restore_mobo_on_close = restore_mobo
        self._stop_event.set()
        with self._ram_cond:
            self._ram_cond.notify_all()

        if self._render_thread is not None:
            self._render_thread.join(timeout=timeout)
            self._render_thread = None
        if self._ram_thread is not None:
            self._ram_thread.join(timeout=timeout)
            self._ram_thread = None

    def _emit_error(self, msg: str) -> None:
        if self._on_error is not None:
            try:
                self._on_error(msg)
            except Exception:
                pass

    def _ram_worker_loop(self) -> None:
        sessions: list[FuryDirectSession] = []
        try:
            with self._lock:
                initial_br = self._brightness
            for group in self._groups:
                ctrl = self._controller_factory(group)
                sess = FuryDirectSession(ctrl)
                sess.begin(brightness=initial_br)
                sessions.append(sess)
        except (SMBusError, OSError, ValueError) as exc:
            if not self._ram_errors_reported:
                self._ram_errors_reported = True
                self._emit_error(f"RAM Direct Mode error: {exc}")
            return

        while not self._stop_event.is_set():
            with self._ram_cond:
                while self._pending_ram_frame is None and not self._stop_event.is_set():
                    self._ram_cond.wait(timeout=0.1)
                if self._stop_event.is_set():
                    break
                payload = self._pending_ram_frame
                self._pending_ram_frame = None

            if payload is None:
                continue
            per_group_colors, per_group_brightness, delta_thresh = payload
            for sess, colors_by_addr, br_by_addr in zip(sessions, per_group_colors, per_group_brightness):
                if self._stop_event.is_set():
                    break
                try:
                    sess.write_frame(
                        colors_by_addr,
                        brightness=br_by_addr,
                        delta_threshold=delta_thresh,
                    )
                except (SMBusError, OSError) as exc:
                    if not self._ram_errors_reported:
                        self._ram_errors_reported = True
                        self._emit_error(f"RAM SMBus frame error: {exc}")
                    # Brief backoff on transient SMBus error rather than crashing loop
                    self._stop_event.wait(0.15)

    def _render_loop(self) -> None:
        self._restore_mobo_on_close = True
        mobo_session: MsiDirectSession | None = None

        if self._use_mobo:
            try:
                with self._lock:
                    zone_counts = dict(self._layout.mobo_zone_counts)
                sess = self._mobo_session_factory()
                sess.open(zone_led_counts=zone_counts)
                mobo_session = sess
            except (MotherboardWriteError, OSError) as exc:
                mobo_session = None
                if not self._mobo_errors_reported:
                    self._mobo_errors_reported = True
                    self._emit_error(f"Motherboard Direct Mode unavailable: {exc}")

        frame_period = 1.0 / self._fps
        t0 = time.monotonic()

        try:
            while not self._stop_event.is_set():
                tick_start = time.monotonic()
                elapsed = tick_start - t0

                with self._lock:
                    layout = self._layout
                    mode = self._mode
                    speed = self._speed
                    brightness = self._brightness
                    anim: SpatialAnimation = self._pulse_anim if mode == "pulse" else self._animation

                # Preview + Motherboard ARGB use brightness-scaled RGB
                if mode == "pulse":
                    preview_frame = anim.render(
                        layout,
                        elapsed,
                        speed=speed,
                        brightness=brightness,
                        nodes=layout.nodes,
                    )
                    ram_full_frame = anim.render(
                        layout,
                        elapsed,
                        speed=speed,
                        brightness=100 if brightness > 0 else 0,
                        nodes=layout.nodes,
                    )
                    delta_thresh = 5  # Smooth calm breathing without hammering SMBus on tiny diffs
                else:
                    enabled = layout.enabled_nodes(include_ram=True, include_mobo=True)
                    raw_preview = anim.render(
                        layout,
                        elapsed,
                        speed=speed,
                        brightness=brightness,
                        nodes=enabled,
                    )
                    preview_frame = apply_channel_brightness(layout, raw_preview)
                    ram_full_frame = anim.render(
                        layout,
                        elapsed,
                        speed=speed,
                        brightness=100 if brightness > 0 else 0,
                        nodes=enabled,
                    )
                    delta_thresh = 4  # Skip tiny 1..3 channel diffs to keep SMBus fast & fluid

                # 1. Notify GUI live 2D canvas
                if self._on_frame is not None:
                    try:
                        self._on_frame(preview_frame)
                    except Exception:
                        pass

                # 2. Push transient 727-byte Report 0x51 frames to MSI motherboard ARGB headers
                if mobo_session is not None and mobo_session.is_open:
                    mobo_zones = frame_to_mobo_buffers(layout, preview_frame)
                    try:
                        mobo_session.write_zones(mobo_zones)
                    except (MotherboardWriteError, OSError) as exc:
                        if not self._mobo_errors_reported:
                            self._mobo_errors_reported = True
                            self._emit_error(f"Motherboard frame write failed: {exc}")

                # 3. Enqueue latest RAM frame (overwriting stale frame so RAM never falls behind)
                if self._use_ram and self._groups:
                    ram_br_maps = ram_stick_brightness_maps(
                        layout,
                        self._groups,
                        brightness,
                        apply_unit_scale=(mode != "pulse"),
                    )
                    ram_buffers = frame_to_ram_buffers(layout, ram_full_frame, self._groups)
                    # Force zero RGB on sticks whose effective brightness is 0%
                    for g_buf, g_br in zip(ram_buffers, ram_br_maps):
                        for addr, eff_br in g_br.items():
                            if eff_br <= 0 and addr in g_buf:
                                g_buf[addr] = [(0, 0, 0)] * len(g_buf[addr])
                    with self._ram_cond:
                        self._pending_ram_frame = (ram_buffers, ram_br_maps, delta_thresh)
                        self._ram_cond.notify()

                # Sleep remaining frame budget
                spent = time.monotonic() - tick_start
                remaining = frame_period - spent
                if remaining > 0.001:
                    self._stop_event.wait(remaining)
        finally:
            if mobo_session is not None:
                mobo_session.close(restore_previous=getattr(self, "_restore_mobo_on_close", True))
