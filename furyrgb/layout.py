"""2D physical LED layout model and secure persistence (`~/.config/furyrgb/layout.json`).

Maps each individually addressable hardware LED (Kingston FURY DDR4/DDR5 RAM LEDs
and MSI Mystic Light 0db0:0076 Report 0x51 ARGB header LEDs) onto a 2D canvas
coordinate `(x, y)` so spatial animations (XMAS, Matrix) flow accurately across
the physical PC case.
"""

from __future__ import annotations

import json
import math
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .detect import FuryDeviceGroup
from .motherboard import DIRECT_ZONE_HEADERS, MAX_DIRECT_LEDS_PER_ZONE, MotherboardColor

LAYOUT_MAX_BYTES = 131072  # 128 KiB ceiling
LAYOUT_SCHEMA_VERSION = 2
DEFAULT_GRID_WIDTH = 31   # 24 + 3 left + 4 right
DEFAULT_GRID_HEIGHT = 26  # 16 + 5 top + 5 bottom
MIGRATION_V2_SHIFT_X = 3  # Added columns on the left
MIGRATION_V2_SHIFT_Y = 5  # Added rows on top
MIN_GRID_SIZE = 8
MAX_GRID_SIZE = 64

DEFAULT_MOBO_ZONE_LED_COUNT = 12
MOBO_ZONE_ORDER: tuple[str, ...] = ("jargb1", "jargb2", "jargb3", "jaf")
MOBO_ZONE_LABELS: dict[str, str] = {
    "jargb1": "JARGB1",
    "jargb2": "JARGB2",
    "jargb3": "JARGB3",
    "jaf": "JAF",
}

VALID_SOURCES = frozenset({"ram", "mobo"})
ANIMATION_NAMES: tuple[str, ...] = (
    "xmas",
    "gta6",
    "rainbow",
    "rainbow-h",
    "comet",
    "fire",
    "aurora",
    "ripple",
)


def make_ram_channel(addr: int) -> str:
    return f"0x{addr:02X}"


def make_light_id(source: str, channel: str, led_index: int) -> str:
    return f"{source}:{channel}:{led_index}"


def default_light_label(source: str, channel: str, led_index: int) -> str:
    if source == "ram":
        return f"RAM {channel} #{led_index + 1}"
    pretty = MOBO_ZONE_LABELS.get(channel, channel.upper())
    return f"{pretty} #{led_index + 1}"


@dataclass
class LightNode:
    """Single individually addressable physical LED placed on the 2D grid."""

    id: str
    source: str  # "ram" | "mobo"
    channel: str  # e.g. "0x60", "0x61", "jargb1", "jargb2", "jargb3", "jaf"
    led_index: int
    x: int
    y: int
    label: str = ""
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.source not in VALID_SOURCES:
            raise ValueError(f"LightNode source must be 'ram' or 'mobo', got {self.source!r}")
        if isinstance(self.led_index, bool) or not isinstance(self.led_index, int) or self.led_index < 0:
            raise ValueError(f"LightNode led_index must be a non-negative int, got {self.led_index!r}")
        if isinstance(self.x, bool) or not isinstance(self.x, int):
            raise ValueError(f"LightNode x must be an int, got {self.x!r}")
        if isinstance(self.y, bool) or not isinstance(self.y, int):
            raise ValueError(f"LightNode y must be an int, got {self.y!r}")
        if not self.label:
            self.label = default_light_label(self.source, self.channel, self.led_index)

    @property
    def channel_key(self) -> str:
        return f"{self.source}:{self.channel}"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "source": self.source,
            "channel": self.channel,
            "led_index": self.led_index,
            "x": self.x,
            "y": self.y,
            "label": self.label,
            "enabled": bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, data: object) -> LightNode:
        if not isinstance(data, dict):
            raise ValueError("Light node entry must be a JSON object")
        source = data.get("source")
        channel = data.get("channel")
        led_index = data.get("led_index")
        x = data.get("x")
        y = data.get("y")
        if not isinstance(source, str) or not isinstance(channel, str):
            raise ValueError("Light node source and channel must be strings")
        node_id = data.get("id")
        if not isinstance(node_id, str) or not node_id:
            node_id = make_light_id(source, channel, int(led_index))  # type: ignore[arg-type]
        label = data.get("label", "")
        if not isinstance(label, str):
            label = ""
        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("Light node enabled must be a boolean")
        return cls(
            id=node_id,
            source=source,
            channel=channel,
            led_index=led_index,  # type: ignore[arg-type]
            x=x,  # type: ignore[arg-type]
            y=y,  # type: ignore[arg-type]
            label=label,
            enabled=enabled,
        )


@dataclass
class LedLayout:
    """Complete 2D layout of all physical lights plus animation preferences."""

    grid_width: int = DEFAULT_GRID_WIDTH
    grid_height: int = DEFAULT_GRID_HEIGHT
    nodes: list[LightNode] = field(default_factory=list)
    mobo_zone_counts: dict[str, int] = field(default_factory=dict)
    channel_brightness: dict[str, int] = field(default_factory=dict)
    animation_name: str = "xmas"
    animation_speed: float = 1.0
    animation_brightness: int = 80
    use_ram: bool = True
    use_mobo: bool = True
    version: int = LAYOUT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.grid_width = _clamp_int(self.grid_width, MIN_GRID_SIZE, MAX_GRID_SIZE)
        self.grid_height = _clamp_int(self.grid_height, MIN_GRID_SIZE, MAX_GRID_SIZE)
        for node in self.nodes:
            node.x = _clamp_int(node.x, 0, self.grid_width - 1)
            node.y = _clamp_int(node.y, 0, self.grid_height - 1)
        cleaned_cb: dict[str, int] = {}
        for ck, val in self.channel_brightness.items():
            if isinstance(ck, str) and ck and isinstance(val, int) and not isinstance(val, bool):
                cleaned_cb[ck] = _clamp_int(val, 0, 100)
        self.channel_brightness = cleaned_cb
        if not isinstance(self.animation_speed, (int, float)) or isinstance(self.animation_speed, bool):
            self.animation_speed = 1.0
        self.animation_speed = max(0.2, min(3.0, float(self.animation_speed)))
        self.animation_brightness = _clamp_int(self.animation_brightness, 0, 100)

    def get_channel_brightness(self, channel_key: str) -> int:
        """Return per-unit brightness percentage (0..100, default 100) for a channel."""
        val = self.channel_brightness.get(channel_key, 100)
        return _clamp_int(val, 0, 100)

    def set_channel_brightness(self, channel_key: str, brightness: int) -> None:
        """Set per-unit brightness percentage (0..100) for a channel."""
        self.channel_brightness[channel_key] = _clamp_int(brightness, 0, 100)

    def node_by_id(self, node_id: str) -> LightNode | None:
        for node in self.nodes:
            if node.id == node_id:
                return node
        return None

    def nodes_in_channel(self, channel_key: str) -> list[LightNode]:
        return sorted(
            (n for n in self.nodes if n.channel_key == channel_key),
            key=lambda n: n.led_index,
        )

    def channels(self) -> list[str]:
        seen: list[str] = []
        for node in self.nodes:
            ck = node.channel_key
            if ck not in seen:
                seen.append(ck)
        return seen

    def enabled_nodes(self, *, include_ram: bool = True, include_mobo: bool = True) -> list[LightNode]:
        out: list[LightNode] = []
        for node in self.nodes:
            if not node.enabled:
                continue
            if node.source == "ram" and not include_ram:
                continue
            if node.source == "mobo" and not include_mobo:
                continue
            out.append(node)
        return out

    def move_node(self, node_id: str, dx: int, dy: int) -> bool:
        """Move a single light node by (dx, dy), clamped to the 2D grid bounds."""
        node = self.node_by_id(node_id)
        if node is None:
            return False
        new_x = _clamp_int(node.x + dx, 0, self.grid_width - 1)
        new_y = _clamp_int(node.y + dy, 0, self.grid_height - 1)
        changed = (new_x != node.x) or (new_y != node.y)
        node.x = new_x
        node.y = new_y
        return changed

    def find_next_node_in_direction(
        self,
        node_id: str | None,
        dx: int,
        dy: int,
        *,
        candidates: list[LightNode] | None = None,
    ) -> LightNode | None:
        """Find the nearest LED in direction (dx, dy) from `node_id` for arrow-key browsing.

        Strongly prefers LEDs aligned on the same row/column before stepping diagonally,
        making 2D keyboard navigation across strips, sticks, and fans intuitive.
        """
        pool = self.nodes if candidates is None else candidates
        if not pool:
            return None
        cur = self.node_by_id(node_id) if node_id is not None else None
        if cur is None:
            return pool[0]

        best: LightNode | None = None
        best_score: tuple[float, int, int] | None = None
        for cand in pool:
            if cand.id == cur.id:
                continue
            vx = cand.x - cur.x
            vy = cand.y - cur.y
            primary = vx * dx + vy * dy
            if primary <= 0:
                continue
            perp = abs(vx * dy - vy * dx)
            score = (primary + 2.2 * perp, perp, primary)
            if best_score is None or score < best_score:
                best_score = score
                best = cand
        return best

    def set_node_position(self, node_id: str, x: int, y: int) -> bool:
        """Place a single light node at exact grid coordinates (x, y)."""
        node = self.node_by_id(node_id)
        if node is None:
            return False
        new_x = _clamp_int(x, 0, self.grid_width - 1)
        new_y = _clamp_int(y, 0, self.grid_height - 1)
        changed = (new_x != node.x) or (new_y != node.y)
        node.x = new_x
        node.y = new_y
        return changed

    def move_channel(self, channel_key: str, dx: int, dy: int) -> bool:
        """Move every node in a channel together by (dx, dy) without squashing at walls."""
        members = self.nodes_in_channel(channel_key)
        if not members:
            return False
        # Restrict delta so the whole group moves rigidly without collapsing at edges
        if dx < 0:
            min_x = min(n.x for n in members)
            dx = max(dx, -min_x)
        elif dx > 0:
            max_x = max(n.x for n in members)
            dx = min(dx, (self.grid_width - 1) - max_x)
        if dy < 0:
            min_y = min(n.y for n in members)
            dy = max(dy, -min_y)
        elif dy > 0:
            max_y = max(n.y for n in members)
            dy = min(dy, (self.grid_height - 1) - max_y)
        if dx == 0 and dy == 0:
            return False
        for node in members:
            node.x += dx
            node.y += dy
        return True

    def reverse_channel_order(self, channel_key: str) -> bool:
        """Swap the 2D positions of a channel's LEDs end-to-end (e.g. flip top/bottom)."""
        members = self.nodes_in_channel(channel_key)
        if len(members) < 2:
            return False
        coords = [(n.x, n.y) for n in members]
        coords.reverse()
        for node, (nx, ny) in zip(members, coords):
            node.x, node.y = nx, ny
        return True

    def arrange_channel_column(self, channel_key: str, *, anchor_x: int | None = None, start_y: int | None = None) -> bool:
        """Arrange a channel's LEDs as a neat vertical column (wraps to next column if needed)."""
        members = self.nodes_in_channel(channel_key)
        if not members:
            return False
        ax = members[0].x if anchor_x is None else _clamp_int(anchor_x, 0, self.grid_width - 1)
        if start_y is None:
            sy = max(0, (self.grid_height - min(len(members), self.grid_height)) // 2)
        else:
            sy = _clamp_int(start_y, 0, self.grid_height - 1)
        for idx, node in enumerate(members):
            col_offset = (sy + idx) // self.grid_height
            row = (sy + idx) % self.grid_height
            node.x = _clamp_int(ax + col_offset, 0, self.grid_width - 1)
            node.y = row
        return True

    def arrange_channel_row(self, channel_key: str, *, start_x: int | None = None, anchor_y: int | None = None) -> bool:
        """Arrange a channel's LEDs as a neat horizontal row (wraps to next row if needed)."""
        members = self.nodes_in_channel(channel_key)
        if not members:
            return False
        ay = members[0].y if anchor_y is None else _clamp_int(anchor_y, 0, self.grid_height - 1)
        if start_x is None:
            sx = max(0, (self.grid_width - min(len(members), self.grid_width)) // 2)
        else:
            sx = _clamp_int(start_x, 0, self.grid_width - 1)
        for idx, node in enumerate(members):
            row_offset = (sx + idx) // self.grid_width
            col = (sx + idx) % self.grid_width
            node.x = col
            node.y = _clamp_int(ay + row_offset, 0, self.grid_height - 1)
        return True

    def arrange_channel_ring(
        self,
        channel_key: str,
        *,
        center_x: float | None = None,
        center_y: float | None = None,
        radius: float | None = None,
    ) -> bool:
        """Arrange a channel's LEDs clockwise in a circular fan ring."""
        members = self.nodes_in_channel(channel_key)
        if not members:
            return False
        n = len(members)
        if center_x is None:
            center_x = sum(m.x for m in members) / n
        if center_y is None:
            center_y = sum(m.y for m in members) / n
        if radius is None:
            radius = max(2.0, min(5.0, n / (2.0 * math.pi) + 0.8))
        # Clamp center so ring stays inside grid
        cx = max(radius, min(self.grid_width - 1 - radius, center_x))
        cy = max(radius, min(self.grid_height - 1 - radius, center_y))
        for idx, node in enumerate(members):
            angle = -math.pi / 2.0 + (2.0 * math.pi * idx / n)
            node.x = _clamp_int(round(cx + radius * math.cos(angle)), 0, self.grid_width - 1)
            node.y = _clamp_int(round(cy + radius * math.sin(angle)), 0, self.grid_height - 1)
        return True

    def set_mobo_zone_count(self, zone: str, count: int) -> None:
        """Resize a motherboard ARGB channel's LED list in-place, preserving existing coordinates."""
        if zone not in DIRECT_ZONE_HEADERS:
            raise ValueError(f"Unknown direct motherboard zone: {zone!r}")
        clamped = _clamp_int(count, 0, MAX_DIRECT_LEDS_PER_ZONE)
        self.mobo_zone_counts[zone] = clamped

        channel_key = f"mobo:{zone}"
        existing = {n.led_index: n for n in self.nodes if n.channel_key == channel_key}
        # Build a new list and swap atomically so concurrent animation renders never see partial mutations
        new_nodes = [
            n for n in self.nodes
            if not (n.channel_key == channel_key and n.led_index >= clamped)
        ]

        # Determine sensible default placement for newly added LEDs
        default_col = _default_mobo_zone_column(zone, self.grid_width)
        last_node = existing.get(max(existing)) if existing else None

        for idx in range(clamped):
            if idx in existing:
                continue
            if last_node is not None:
                nx = _clamp_int(last_node.x + ((last_node.y + 1) // self.grid_height), 0, self.grid_width - 1)
                ny = (last_node.y + 1) % self.grid_height
            else:
                nx = _clamp_int(default_col + (idx // self.grid_height), 0, self.grid_width - 1)
                ny = idx % self.grid_height
            node = LightNode(
                id=make_light_id("mobo", zone, idx),
                source="mobo",
                channel=zone,
                led_index=idx,
                x=nx,
                y=ny,
            )
            new_nodes.append(node)
            last_node = node
        self.nodes = new_nodes

    def to_dict(self) -> dict[str, object]:
        return {
            "version": int(self.version),
            "grid_width": self.grid_width,
            "grid_height": self.grid_height,
            "mobo_zone_counts": dict(self.mobo_zone_counts),
            "channel_brightness": dict(self.channel_brightness),
            "animation_name": self.animation_name,
            "animation_speed": round(self.animation_speed, 3),
            "animation_brightness": self.animation_brightness,
            "use_ram": bool(self.use_ram),
            "use_mobo": bool(self.use_mobo),
            "nodes": [n.to_dict() for n in self.nodes],
        }

    @classmethod
    def from_dict(cls, data: object) -> LedLayout:
        if not isinstance(data, dict):
            raise ValueError("Layout JSON root must be an object")
        raw_ver = data.get("version", 1)
        version = raw_ver if (isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 1) else 1
        gw = data.get("grid_width", DEFAULT_GRID_WIDTH)
        gh = data.get("grid_height", DEFAULT_GRID_HEIGHT)
        if isinstance(gw, bool) or not isinstance(gw, int):
            raise ValueError("grid_width must be an integer")
        if isinstance(gh, bool) or not isinstance(gh, int):
            raise ValueError("grid_height must be an integer")

        raw_nodes = data.get("nodes", [])
        if not isinstance(raw_nodes, list):
            raise ValueError("nodes must be a list")
        nodes = [LightNode.from_dict(item) for item in raw_nodes]

        raw_counts = data.get("mobo_zone_counts", {})
        zone_counts: dict[str, int] = {}
        if isinstance(raw_counts, dict):
            for k, v in raw_counts.items():
                if k in DIRECT_ZONE_HEADERS and isinstance(v, int) and not isinstance(v, bool):
                    zone_counts[k] = _clamp_int(v, 0, MAX_DIRECT_LEDS_PER_ZONE)

        raw_cb = data.get("channel_brightness", {})
        channel_brightness: dict[str, int] = {}
        if isinstance(raw_cb, dict):
            for k, v in raw_cb.items():
                if isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool):
                    channel_brightness[k] = _clamp_int(v, 0, 100)

        anim_name = data.get("animation_name", "xmas")
        if not isinstance(anim_name, str) or anim_name not in ANIMATION_NAMES:
            anim_name = "xmas"
        anim_speed = data.get("animation_speed", 1.0)
        anim_brightness = data.get("animation_brightness", 80)
        if isinstance(anim_brightness, bool) or not isinstance(anim_brightness, int):
            anim_brightness = 80
        use_ram = data.get("use_ram", True)
        use_mobo = data.get("use_mobo", True)

        return cls(
            grid_width=gw,
            grid_height=gh,
            nodes=nodes,
            mobo_zone_counts=zone_counts,
            channel_brightness=channel_brightness,
            animation_name=anim_name,
            animation_speed=float(anim_speed) if isinstance(anim_speed, (int, float)) and not isinstance(anim_speed, bool) else 1.0,
            animation_brightness=anim_brightness,
            use_ram=bool(use_ram) if isinstance(use_ram, bool) else True,
            use_mobo=bool(use_mobo) if isinstance(use_mobo, bool) else True,
            version=version,
        )


def _clamp_int(value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer, got {value!r}")
    return max(low, min(high, value))


def _default_mobo_zone_column(zone: str, grid_width: int) -> int:
    mapping = {
        "jargb1": 2,
        "jargb2": 6,
        "jargb3": max(10, grid_width - 3),
        "jaf": max(8, grid_width - 6),
    }
    return _clamp_int(mapping.get(zone, 2), 0, grid_width - 1)


def build_default_layout(
    groups: Iterable[FuryDeviceGroup],
    mobo: MotherboardColor | None = None,
    *,
    grid_width: int = DEFAULT_GRID_WIDTH,
    grid_height: int = DEFAULT_GRID_HEIGHT,
) -> LedLayout:
    """Create a sensible default 2D PC-case layout from detected RAM & Motherboard hardware."""
    nodes: list[LightNode] = []
    zone_counts: dict[str, int] = {}

    # 1. Place detected Kingston FURY RAM sticks as neat vertical columns right-of-center
    ram_sticks: list[tuple[int, int]] = []  # (rgb_address, leds_per_stick)
    for group in groups:
        lps = group.leds_per_stick
        for stick in group.sticks:
            ram_sticks.append((stick.rgb_address, lps))

    ram_start_x = max(10, grid_width // 2)
    for stick_i, (addr, lps) in enumerate(ram_sticks):
        ch = make_ram_channel(addr)
        x = _clamp_int(ram_start_x + stick_i * 2, 0, grid_width - 1)
        start_y = max(0, (grid_height - lps) // 2)
        for led_idx in range(lps):
            y = _clamp_int(start_y + led_idx, 0, grid_height - 1)
            nodes.append(
                LightNode(
                    id=make_light_id("ram", ch, led_idx),
                    source="ram",
                    channel=ch,
                    led_index=led_idx,
                    x=x,
                    y=y,
                )
            )

    # 2. Place MSI Mystic Light direct ARGB headers if direct-writable
    if mobo is not None and mobo.direct_writable:
        hw_counts = dict(mobo.zone_led_counts)
        for zone in MOBO_ZONE_ORDER:
            hw_c = hw_counts.get(zone, 0)
            if zone == "jaf":
                count = min(hw_c, DEFAULT_MOBO_ZONE_LED_COUNT) if hw_c > 0 else 0
            else:
                count = min(hw_c, DEFAULT_MOBO_ZONE_LED_COUNT) if hw_c > 0 else DEFAULT_MOBO_ZONE_LED_COUNT
            zone_counts[zone] = count
            col_x = _default_mobo_zone_column(zone, grid_width)
            start_y = max(0, (grid_height - min(count, grid_height)) // 2)
            for led_idx in range(count):
                x = _clamp_int(col_x + (led_idx // grid_height), 0, grid_width - 1)
                y = (start_y + led_idx) % grid_height
                nodes.append(
                    LightNode(
                        id=make_light_id("mobo", zone, led_idx),
                        source="mobo",
                        channel=zone,
                        led_index=led_idx,
                        x=x,
                        y=y,
                    )
                )

    return LedLayout(
        grid_width=grid_width,
        grid_height=grid_height,
        nodes=nodes,
        mobo_zone_counts=zone_counts,
        use_ram=bool(ram_sticks),
        use_mobo=bool(mobo is not None and mobo.direct_writable),
    )


def merge_layout_with_hardware(
    saved: LedLayout | None,
    groups: Iterable[FuryDeviceGroup],
    mobo: MotherboardColor | None = None,
) -> LedLayout:
    """Reconcile a saved 2D layout with currently detected hardware, preserving user coordinates.

    Migrates v1 schemas (24x16 / 28x21) non-destructively to v2 (31x26) by adding
    3 empty columns on the left, 4 on the right, 5 empty rows on top, and 5 at the bottom
    (shifting existing v1 node positions by +3 in X and +5 in Y exactly once).
    """
    fresh = build_default_layout(groups, mobo)
    if saved is None:
        return fresh

    migrate_v1 = saved.version < LAYOUT_SCHEMA_VERSION
    shift_x = MIGRATION_V2_SHIFT_X if migrate_v1 else 0
    shift_y = MIGRATION_V2_SHIFT_Y if migrate_v1 else 0
    target_w = max(saved.grid_width + shift_x, DEFAULT_GRID_WIDTH)
    target_h = max(saved.grid_height + shift_y, DEFAULT_GRID_HEIGHT)

    saved_by_id = {n.id: n for n in saved.nodes}
    merged_nodes: list[LightNode] = []

    # Always include all detected RAM LEDs (preserving saved coordinates)
    for node in fresh.nodes:
        if node.source != "ram":
            continue
        prev = saved_by_id.get(node.id)
        if prev is not None:
            merged_nodes.append(
                LightNode(
                    id=node.id,
                    source=node.source,
                    channel=node.channel,
                    led_index=node.led_index,
                    x=_clamp_int(prev.x + shift_x, 0, target_w - 1),
                    y=_clamp_int(prev.y + shift_y, 0, target_h - 1),
                    label=prev.label or node.label,
                    enabled=prev.enabled,
                )
            )
        else:
            merged_nodes.append(node)

    # For motherboard zones, respect saved zone counts when motherboard is direct-writable
    merged_zone_counts: dict[str, int] = {}
    if mobo is not None and mobo.direct_writable:
        for zone in MOBO_ZONE_ORDER:
            count = saved.mobo_zone_counts.get(zone, fresh.mobo_zone_counts.get(zone, 0))
            count = _clamp_int(count, 0, MAX_DIRECT_LEDS_PER_ZONE)
            merged_zone_counts[zone] = count
            col_x = _default_mobo_zone_column(zone, target_w)
            start_y = max(0, (target_h - min(count, target_h)) // 2)
            for led_idx in range(count):
                nid = make_light_id("mobo", zone, led_idx)
                prev = saved_by_id.get(nid)
                if prev is not None:
                    merged_nodes.append(
                        LightNode(
                            id=nid,
                            source="mobo",
                            channel=zone,
                            led_index=led_idx,
                            x=_clamp_int(prev.x + shift_x, 0, target_w - 1),
                            y=_clamp_int(prev.y + shift_y, 0, target_h - 1),
                            label=prev.label or default_light_label("mobo", zone, led_idx),
                            enabled=prev.enabled,
                        )
                    )
                else:
                    merged_nodes.append(
                        LightNode(
                            id=nid,
                            source="mobo",
                            channel=zone,
                            led_index=led_idx,
                            x=_clamp_int(col_x + (led_idx // target_h), 0, target_w - 1),
                            y=(start_y + led_idx) % target_h,
                        )
                    )

    return LedLayout(
        grid_width=target_w,
        grid_height=target_h,
        nodes=merged_nodes,
        mobo_zone_counts=merged_zone_counts,
        channel_brightness=dict(saved.channel_brightness),
        animation_name=saved.animation_name,
        animation_speed=saved.animation_speed,
        animation_brightness=saved.animation_brightness,
        use_ram=saved.use_ram,
        use_mobo=saved.use_mobo,
        version=LAYOUT_SCHEMA_VERSION,
    )


def default_layout_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "furyrgb" / "layout.json"


def load_layout(path: Path | None = None) -> LedLayout | None:
    """Safely read and validate saved 2D LED layout; returns None if absent."""
    layout_path = path or default_layout_path()
    try:
        fd = os.open(layout_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot safely open layout file {layout_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Layout path is not a regular file: {layout_path}")
        if st.st_size > LAYOUT_MAX_BYTES:
            raise ValueError(f"Layout file exceeds {LAYOUT_MAX_BYTES} bytes limit")
        raw = os.read(fd, LAYOUT_MAX_BYTES + 1)
    finally:
        os.close(fd)

    if len(raw) > LAYOUT_MAX_BYTES:
        raise ValueError(f"Layout file exceeds {LAYOUT_MAX_BYTES} bytes limit")

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in layout file {layout_path}: {exc}") from exc

    return LedLayout.from_dict(parsed)


def save_layout(layout: LedLayout, path: Path | None = None) -> Path:
    """Atomically write 2D LED layout with private permissions (dir 0700, file 0600)."""
    layout_path = path or default_layout_path()
    layout_dir = layout_path.parent
    layout_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(layout_dir, 0o700)

    if layout_path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink layout path: {layout_path}")

    payload = (json.dumps(layout.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(payload) > LAYOUT_MAX_BYTES:
        raise ValueError(f"Layout payload exceeds {LAYOUT_MAX_BYTES} bytes limit")

    fd, tmp_name = tempfile.mkstemp(prefix=".layout-", suffix=".tmp", dir=str(layout_dir))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, layout_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise

    return layout_path
