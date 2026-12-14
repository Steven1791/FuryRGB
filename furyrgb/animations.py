"""2D spatial RGB animation engine (XMAS, GTA 6, Rainbow, Rainbow H, Comet, Fire, Aurora, Ripple, Pulse).

100% Python standard library. Every animation renders purely from each LightNode's
physical 2D `(x, y)` grid coordinates so the same frame drives both the live GUI
2D canvas preview and the physical Kingston FURY RAM + MSI ARGB hardware.
"""

from __future__ import annotations

import colorsys
import math
import random
from dataclasses import dataclass
from typing import Protocol

from .layout import ANIMATION_NAMES, LedLayout, LightNode

RGB = tuple[int, int, int]

ANIMATION_SHORT_LABELS: dict[str, str] = {
    "xmas": "XMAS",
    "gta6": "GTA 6",
    "rainbow": "Rainbow",
    "rainbow-h": "Rainbow H",
    "comet": "Comet",
    "fire": "Fire",
    "aurora": "Aurora",
    "ripple": "Ripple",
}

ANIMATION_LABELS: dict[str, str] = {
    "xmas": "XMAS (Holiday Garland & Falling Snow)",
    "gta6": "GTA 6 (Horizontal Vice Sunset & Neon Pink Wave)",
    "rainbow": "Rainbow (2D Diagonal Spectrum Wave)",
    "rainbow-h": "Horizontal Rainbow (Left-to-Right Spectrum Wave)",
    "comet": "Comet (2D Shooting Stars & Trails)",
    "fire": "Fire (2D Rising Flames & Embers)",
    "aurora": "Aurora (2D Northern Lights Ribbons)",
    "ripple": "Ripple (2D Expanding Color Waves)",
}


def _hsv_rgb(h: float, s: float, v: float) -> RGB:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, v)))
    return (_clamp_u8(r * 255.0), _clamp_u8(g * 255.0), _clamp_u8(b * 255.0))


def _clamp_u8(val: float) -> int:
    if val <= 0.0:
        return 0
    if val >= 255.0:
        return 255
    return int(round(val))


def _scale_rgb(rgb: RGB, scale: float) -> RGB:
    s = max(0.0, min(1.0, scale))
    return (_clamp_u8(rgb[0] * s), _clamp_u8(rgb[1] * s), _clamp_u8(rgb[2] * s))


def _lerp_rgb(a: RGB, b: RGB, t: float) -> RGB:
    u = max(0.0, min(1.0, t))
    return (
        _clamp_u8(a[0] + (b[0] - a[0]) * u),
        _clamp_u8(a[1] + (b[1] - a[1]) * u),
        _clamp_u8(a[2] + (b[2] - a[2]) * u),
    )


def _blend_screen(base: RGB, add: RGB, strength: float) -> RGB:
    s = max(0.0, min(1.0, strength))
    return (
        _clamp_u8(base[0] + (add[0] - base[0]) * s),
        _clamp_u8(base[1] + (add[1] - base[1]) * s),
        _clamp_u8(base[2] + (add[2] - base[2]) * s),
    )


class SpatialAnimation(Protocol):
    name: str

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]: ...


@dataclass(frozen=True)
class _Snowflake:
    x0: float
    y_phase: float
    fall_speed: float
    sway_amp: float
    sway_freq: float
    radius: float


class XmasAnimation:
    """Festive 2D Christmas animation: garland waves, falling snow, and fairy-light twinkles."""

    name = "xmas"

    # Rich holiday palette: Crimson Red, Pine Green, Warm Gold, Deep Red, Evergreen
    _PALETTE: tuple[RGB, ...] = (
        (255, 18, 12),   # Holiday Red
        (0, 220, 48),    # Pine Emerald Green
        (255, 168, 18),  # Warm Gold
        (235, 12, 24),   # Berry Crimson
        (0, 195, 64),    # Holly Green
    )
    _SNOW_COLOR: RGB = (255, 250, 240)
    _TWINKLE_COLOR: RGB = (255, 225, 120)

    def __init__(self, *, seed: int = 1225) -> None:
        rng = random.Random(seed)
        self._flakes: tuple[_Snowflake, ...] = tuple(
            _Snowflake(
                x0=rng.uniform(0.0, 1.0),
                y_phase=rng.uniform(0.0, 1.0),
                fall_speed=rng.uniform(0.10, 0.24),
                sway_amp=rng.uniform(0.02, 0.06),
                sway_freq=rng.uniform(0.6, 1.4),
                radius=rng.uniform(0.08, 0.14),
            )
            for _ in range(14)
        )

    def _garland_color(self, phase: float) -> RGB:
        n = len(self._PALETTE)
        pos = (phase % 1.0) * n
        idx = int(pos) % n
        nxt = (idx + 1) % n
        frac = pos - int(pos)
        # Steep cosine ease keeps colors saturated and crisp rather than muddy brown
        eased = 0.5 - 0.5 * math.cos(math.pi * frac)
        # Dip slightly in the transition between red and green for sparkling bulb separation
        dip = 1.0 - 0.22 * math.sin(math.pi * frac)
        col = _lerp_rgb(self._PALETTE[idx], self._PALETTE[nxt], eased)
        return _scale_rgb(col, dip)

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        # Precompute normalized 2D snowflake positions (drifting downward: increasing y)
        flake_pos: list[tuple[float, float, float]] = []
        for f in self._flakes:
            fy = (f.y_phase + ts * f.fall_speed) % 1.25 - 0.12
            fx = (f.x0 + f.sway_amp * math.sin(ts * f.sway_freq + f.y_phase * 6.2831)) % 1.0
            flake_pos.append((fx, fy, f.radius))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            ny = node.y / gh

            # 1. Sweeping diagonal holiday garland wave across the 2D layout
            wave_phase = nx * 0.65 + ny * 0.35 - ts * 0.14
            base = self._garland_color(wave_phase)

            # 2. Gentle warm fairy-light twinkle keyed deterministically per LED position
            h = (node.x * 37 + node.y * 91 + node.led_index * 17) & 0xFF
            twinkle_wave = math.sin(ts * (2.2 + (h % 7) * 0.25) + h * 0.31)
            if twinkle_wave > 0.86:
                tw_strength = ((twinkle_wave - 0.86) / 0.14) ** 2 * 0.72
                base = _blend_screen(base, self._TWINKLE_COLOR, tw_strength)

            # 3. Falling 2D snow glints (vertical top->bottom motion)
            snow_strength = 0.0
            for fx, fy, rad in flake_pos:
                dx = nx - fx
                dy = ny - fy
                dist_sq = dx * dx + dy * dy
                rad_sq = rad * rad
                if dist_sq < rad_sq:
                    intensity = math.exp(-3.2 * dist_sq / rad_sq)
                    if intensity > snow_strength:
                        snow_strength = intensity
            if snow_strength > 0.05:
                base = _blend_screen(base, self._SNOW_COLOR, min(0.95, snow_strength))

            frame[node.id] = _scale_rgb(base, br_scale)
        return frame


class Gta6Animation:
    """Extreme 100%-saturation neon horizontal rainbow without green (Cyan -> Blue -> Purple -> Magenta -> Hot Pink -> Red -> Orange -> Gold)."""

    name = "gta6"

    # Full-saturation HSV hue arc avoiding green (0.14..0.55):
    # 0.56 (Neon Cyan) -> 0.67 (Electric Blue) -> 0.77 (Neon Purple) -> 0.85 (Neon Magenta)
    # -> 0.93 (Hot Pink) -> 1.00/0.00 (Neon Red) -> 0.06 (Neon Orange) -> 0.13 (Neon Gold)
    _HUE_MIN: float = 0.56
    _HUE_MAX: float = 1.13  # 0.13 mod 1.0 (Neon Gold, strictly before yellow-green)

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        hue_span = self._HUE_MAX - self._HUE_MIN
        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            # Seamless horizontal wave folding smoothly back & forth across the non-green neon arc
            phase = (nx - ts * 0.25) % 1.0
            tri = 1.0 - abs(2.0 * phase - 1.0)
            hue = (self._HUE_MIN + tri * hue_span) % 1.0
            frame[node.id] = _hsv_rgb(hue, 1.0, br_scale)
        return frame


class PulseAnimation:
    """Locator pulse effect for the 2D Editor: pulses selected LED(s) brightly while darkening others."""

    name = "pulse"

    def __init__(
        self,
        target_ids: set[str] | list[str] | tuple[str, ...] = (),
        *,
        pulse_color: RGB = (255, 255, 255),
        background_color: RGB = (0, 0, 0),
    ) -> None:
        self.target_ids: set[str] = set(target_ids)
        self.pulse_color = pulse_color
        self.background_color = background_color

    def set_targets(self, target_ids: set[str] | list[str] | tuple[str, ...]) -> None:
        self.target_ids = set(target_ids)

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.nodes if nodes is None else nodes
        br_scale = max(0.0, min(1.0, brightness / 100.0))
        # Calm 0.45 Hz slow breathing glow (~2.2s cycle), starting bright so the LED is
        # immediately visible when selected and never strobes while moving lights around.
        wave = 0.5 + 0.5 * math.cos(2.0 * math.pi * 0.45 * t)
        pulse_level = (0.22 + 0.78 * wave) * br_scale
        lit = _scale_rgb(self.pulse_color, pulse_level)
        bg = _scale_rgb(self.background_color, br_scale)

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            frame[node.id] = lit if node.id in self.target_ids else bg
        return frame


class RainbowAnimation:
    """Smooth 2D diagonal spectrum wave flowing seamlessly across the physical PC case."""

    name = "rainbow"

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            ny = node.y / gh
            # Diagonal spectrum sweep with gentle organic wave ripple
            hue = (nx * 0.72 + ny * 0.42 - ts * 0.24 + 0.04 * math.sin(ny * 4.0 + ts * 0.9)) % 1.0
            frame[node.id] = _hsv_rgb(hue, 1.0, br_scale)
        return frame


class HorizontalRainbowAnimation:
    """Crisp horizontal 2D rainbow sweeping cleanly left-to-right across the case."""

    name = "rainbow-h"

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            hue = (nx - ts * 0.25) % 1.0
            frame[node.id] = _hsv_rgb(hue, 1.0, br_scale)
        return frame


@dataclass(frozen=True)
class _CometTrack:
    y_start: float
    y_slope: float
    speed_x: float
    phase: float
    hue_base: float
    direction: float  # +1.0 left->right, -1.0 right->left
    trail_len: float
    width: float


class CometAnimation:
    """2D Shooting Comets streaking diagonally across the layout with bright heads and glowing tails."""

    name = "comet"

    def __init__(self, *, seed: int = 2026) -> None:
        rng = random.Random(seed)
        self._comets: tuple[_CometTrack, ...] = (
            _CometTrack(y_start=0.18, y_slope=0.32, speed_x=0.58, phase=0.00, hue_base=0.54, direction=1.0, trail_len=0.55, width=0.15),
            _CometTrack(y_start=0.76, y_slope=-0.38, speed_x=0.47, phase=0.37, hue_base=0.88, direction=-1.0, trail_len=0.50, width=0.15),
            _CometTrack(y_start=0.46, y_slope=0.18, speed_x=0.66, phase=0.68, hue_base=0.11, direction=1.0, trail_len=0.48, width=0.14),
            _CometTrack(y_start=0.10, y_slope=0.65, speed_x=0.42, phase=0.22, hue_base=0.35, direction=-1.0, trail_len=0.46, width=0.14),
        )
        # Subtle starfield phases
        self._star_seed = rng.randint(1, 9999)

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        # Precompute each comet's head, unit travel vector, and shifting hue
        span = 1.85  # Extra margin off-screen so comets enter & exit cleanly
        active: list[tuple[float, float, float, float, float, float, float]] = []
        for c in self._comets:
            prog = (c.phase + ts * c.speed_x) % span - 0.35
            hx = prog if c.direction > 0 else (1.0 - prog)
            hy = c.y_start + c.y_slope * prog
            vx = c.direction
            vy = c.y_slope
            vlen = math.hypot(vx, vy)
            ux, uy = vx / vlen, vy / vlen
            hue = (c.hue_base + ts * 0.05) % 1.0
            active.append((hx, hy, ux, uy, c.trail_len, c.width, hue))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            ny = node.y / gh

            # Faint deep-space starfield shimmer
            h_hash = (node.x * 53 + node.y * 97 + self._star_seed) & 0xFF
            tw = math.sin(ts * (1.8 + (h_hash % 5) * 0.3) + h_hash * 0.41)
            bg_v = 0.14 * ((tw - 0.85) / 0.15) ** 2 if tw > 0.85 else 0.0
            acc_r = bg_v * 165.0
            acc_g = bg_v * 195.0
            acc_b = bg_v * 255.0

            for hx, hy, ux, uy, trail_len, width, hue in active:
                dx = nx - hx
                dy = ny - hy
                # Project onto comet travel direction: negative along_dir = behind the head (in the tail)
                along = dx * ux + dy * uy
                perp = abs(-dx * uy + dy * ux)
                if perp > width * 1.8:
                    continue

                perp_falloff = math.exp(-3.5 * (perp / width) ** 2)
                if -0.05 <= along <= 0.10:
                    # Blazing white-hot head
                    head_falloff = math.exp(-((along / 0.08) ** 2)) * perp_falloff
                    tint = _hsv_rgb(hue, 0.35, 1.0)
                    head_col = _lerp_rgb(tint, (255, 255, 255), 0.72)
                    acc_r += head_col[0] * head_falloff
                    acc_g += head_col[1] * head_falloff
                    acc_b += head_col[2] * head_falloff
                elif -trail_len <= along < -0.05:
                    # Long glowing plasma tail fading behind head
                    frac = (-along - 0.05) / max(0.05, trail_len - 0.05)
                    tail_intensity = math.exp(-3.1 * frac) * perp_falloff
                    tail_hue = (hue + 0.08 * frac) % 1.0
                    tc = _hsv_rgb(tail_hue, 0.92, 1.0)
                    acc_r += tc[0] * tail_intensity
                    acc_g += tc[1] * tail_intensity
                    acc_b += tc[2] * tail_intensity

            frame[node.id] = _scale_rgb((_clamp_u8(acc_r), _clamp_u8(acc_g), _clamp_u8(acc_b)), br_scale)
        return frame


class FireAnimation:
    """2D Fireplace & Rising Embers: roaring flames licking upward from the bottom of the PC case."""

    name = "fire"

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            # height = 0.0 at bottom (y = gh), 1.0 at top (y = 0)
            height = 1.0 - (node.y / gh)

            # Layered rising turbulence waves (moving upward as ts increases)
            w1 = math.sin(nx * 7.5 + ts * 2.1 + math.cos(height * 4.5 - ts * 3.8))
            w2 = math.sin(nx * 14.0 - ts * 3.4 + height * 9.0 - ts * 6.2)
            w3 = math.cos(nx * 5.0 + height * 12.0 - ts * 5.0)
            flicker = 0.5 + 0.25 * w1 + 0.16 * w2 + 0.09 * w3

            # Heat is strongest at the bottom and tapers toward the top
            heat = max(0.0, min(1.0, (1.12 - height * 1.15) * (0.58 + 0.62 * flicker)))

            # Rising bright ember sparks in the upper region
            spark_wave = math.sin(nx * 23.0 + (height - ts * 0.55) * 18.0) * math.cos(nx * 11.0 - ts * 2.7)
            if spark_wave > 0.88 and height > 0.35:
                heat = max(heat, min(1.0, 0.55 + (spark_wave - 0.88) * 3.5))

            # Classic blackbody-inspired fire ramp: black -> deep red -> orange -> gold -> white-yellow core
            if heat < 0.08:
                col: RGB = (0, 0, 0)
            elif heat < 0.40:
                u = (heat - 0.08) / 0.32
                col = _lerp_rgb((35, 2, 0), (225, 22, 0), u)
            elif heat < 0.75:
                u = (heat - 0.40) / 0.35
                col = _lerp_rgb((225, 22, 0), (255, 130, 8), u)
            else:
                u = (heat - 0.75) / 0.25
                col = _lerp_rgb((255, 130, 8), (255, 235, 140), u)

            frame[node.id] = _scale_rgb(col, br_scale)
        return frame


class AuroraAnimation:
    """2D Northern Lights: undulating ribbons of emerald, arctic cyan, and violet across the grid."""

    name = "aurora"

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            ny = node.y / gh

            # Two flowing curtain ribbons undulating vertically across X
            curtain1_y = 0.38 + 0.24 * math.sin(nx * 4.2 + ts * 0.75) + 0.10 * math.cos(nx * 7.8 - ts * 0.45)
            curtain2_y = 0.64 + 0.20 * math.cos(nx * 3.5 - ts * 0.55) + 0.08 * math.sin(nx * 6.5 + ts * 0.85)

            glow1 = math.exp(-((ny - curtain1_y) / 0.22) ** 2)
            glow2 = math.exp(-((ny - curtain2_y) / 0.25) ** 2)

            # Vertical shimmer bands inside the aurora curtains
            shimmer = 0.72 + 0.28 * math.sin(nx * 10.0 + ts * 1.6 + ny * 2.0)

            # Curtain 1: Emerald Green <-> Arctic Cyan; Curtain 2: Teal <-> Royal Violet
            c1 = _lerp_rgb((0, 255, 120), (0, 210, 255), 0.5 + 0.5 * math.sin(nx * 3.0 + ts * 0.4))
            c2 = _lerp_rgb((40, 140, 255), (175, 45, 255), 0.5 + 0.5 * math.cos(nx * 2.5 - ts * 0.35))

            r = (c1[0] * glow1 + c2[0] * glow2 * 0.85) * shimmer
            g = (c1[1] * glow1 + c2[1] * glow2 * 0.85) * shimmer
            b = (c1[2] * glow1 + c2[2] * glow2 * 0.85) * shimmer

            # Subtle deep arctic night floor
            r = max(r, 4.0)
            g = max(g, 10.0)
            b = max(b, 22.0)

            frame[node.id] = _scale_rgb((_clamp_u8(r), _clamp_u8(g), _clamp_u8(b)), br_scale)
        return frame


class RippleAnimation:
    """2D Expanding Concentric Color Ripples radiating across the 2D light map."""

    name = "ripple"

    def render(
        self,
        layout: LedLayout,
        t: float,
        *,
        speed: float = 1.0,
        brightness: int = 100,
        nodes: list[LightNode] | None = None,
    ) -> dict[str, RGB]:
        target_nodes = layout.enabled_nodes() if nodes is None else nodes
        gw = max(1, layout.grid_width - 1)
        gh = max(1, layout.grid_height - 1)
        ts = t * max(0.1, speed)
        br_scale = max(0.0, min(1.0, brightness / 100.0))

        # Slowly orbiting 2D ripple center
        cx = 0.5 + 0.26 * math.sin(ts * 0.42)
        cy = 0.5 + 0.24 * math.cos(ts * 0.33)

        frame: dict[str, RGB] = {}
        for node in target_nodes:
            nx = node.x / gw
            ny = node.y / gh
            dist = math.hypot(nx - cx, ny - cy)

            # Outward expanding concentric wave rings
            wave = 0.5 + 0.5 * math.cos(dist * 15.0 - ts * 4.8)
            val = (0.14 + 0.86 * (wave ** 1.6)) * br_scale
            hue = (dist * 0.85 - ts * 0.20) % 1.0
            frame[node.id] = _hsv_rgb(hue, 0.95, val)
        return frame


def create_animation(name: str) -> SpatialAnimation:
    """Instantiate a named 2D spatial animation."""
    key = name.strip().lower()
    if key == "xmas":
        return XmasAnimation()
    if key == "gta6":
        return Gta6Animation()
    if key == "rainbow":
        return RainbowAnimation()
    if key == "rainbow-h":
        return HorizontalRainbowAnimation()
    if key == "comet":
        return CometAnimation()
    if key == "fire":
        return FireAnimation()
    if key == "aurora":
        return AuroraAnimation()
    if key == "ripple":
        return RippleAnimation()
    raise ValueError(f"Unknown animation {name!r}; expected one of: {', '.join(ANIMATION_NAMES)}")
