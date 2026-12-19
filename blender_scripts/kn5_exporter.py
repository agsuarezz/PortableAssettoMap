"""Pure-Python + Blender binary KN5 v5 exporter and standalone validator.

Generates Assetto Corsa KN5 v5 files directly from a Blender scene with zero
external dependencies (no Pillow, no numpy). Procedural seamless 256x256 PNG
textures are synthesized using Python stdlib ``zlib`` and ``struct``.

Blender imports (``bpy``, ``bmesh``, ``mathutils``) are guarded so that
``validate_kn5_file(path)`` can be imported and executed from pure Python
(e.g., pytest) without Blender installed.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from typing import Any

try:
    import bmesh
    import bpy
    from mathutils import Matrix, Quaternion, Vector

    _HAS_BLENDER = True
except ImportError:  # pragma: no cover - pure-Python validator mode
    bmesh = None  # type: ignore[assignment]
    bpy = None  # type: ignore[assignment]
    Matrix = None  # type: ignore[assignment]
    Quaternion = None  # type: ignore[assignment]
    Vector = None  # type: ignore[assignment]
    _HAS_BLENDER = False

KN5_MAGIC = b"sc6969"
KN5_VERSION = 5
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_VERTICES_PER_MESH = 65535

NODE_CLASS_DUMMY = 1
NODE_CLASS_MESH = 2

DEFAULT_TEXTURES: tuple[str, ...] = (
    "asphalt.png",
    "asphalt_roundabout.png",
    "grass.png",
    "kerb.png",
)

SCENERY_TEXTURES: tuple[str, ...] = (
    "asphalt_1lane.png",
    "asphalt_3lane.png",
    "asphalt_4lane.png",
    "gravel.png",
    "guardrail.png",
    "building_wall.png",
    "building_roof.png",
    "building_wall_warm.png",
    "building_roof_tile.png",
    "building_wall_ind.png",
    "building_roof_ind.png",
    "tree_bark.png",
    "tree_foliage.png",
    "chevron.png",
    "gantry.png",
    "lamp_metal.png",
)


def _std_mat_props(
    ambient: float = 0.35,
    diffuse: float = 0.55,
    specular: float = 0.08,
    spec_exp: float = 14.0,
    emissive: float = 0.0,
) -> tuple[Any, ...]:
    return (
        ("ksAmbient", ambient, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ("ksDiffuse", diffuse, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ("ksSpecular", specular, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ("ksSpecularEXP", spec_exp, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ("ksEmissive", emissive, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
    )


# Canonical material definitions matching generate_track.py material names.
# Calibrated for realistic Assetto Corsa / CSP / Pure daytime exposure (avoid clipping).
DEFAULT_MATERIALS: tuple[dict[str, Any], ...] = (
    {
        "name": "ROAD_asphalt",
        "shader": "ksPerPixel",
        "texture": "asphalt.png",
        "properties": _std_mat_props(0.20, 0.28, 0.06, 18.0, 0.0),
    },
    {
        "name": "ROAD_roundabout",
        "shader": "ksPerPixel",
        "texture": "asphalt_roundabout.png",
        "properties": _std_mat_props(0.20, 0.28, 0.06, 18.0, 0.0),
    },
    {
        "name": "GRASS_terrain",
        "shader": "ksPerPixel",
        "texture": "grass.png",
        "properties": _std_mat_props(0.18, 0.22, 0.01, 4.0, 0.0),
    },
    {
        "name": "KERB_roundabout",
        "shader": "ksPerPixel",
        "texture": "kerb.png",
        "properties": _std_mat_props(0.24, 0.34, 0.05, 12.0, 0.0),
    },
)

OPTIONAL_MATERIALS: tuple[dict[str, Any], ...] = (
    {
        "name": "ROAD_asphalt_1lane",
        "shader": "ksPerPixel",
        "texture": "asphalt_1lane.png",
        "properties": _std_mat_props(0.20, 0.28, 0.06, 18.0, 0.0),
    },
    {
        "name": "ROAD_asphalt_3lane",
        "shader": "ksPerPixel",
        "texture": "asphalt_3lane.png",
        "properties": _std_mat_props(0.20, 0.28, 0.06, 18.0, 0.0),
    },
    {
        "name": "ROAD_asphalt_4lane",
        "shader": "ksPerPixel",
        "texture": "asphalt_4lane.png",
        "properties": _std_mat_props(0.20, 0.28, 0.06, 18.0, 0.0),
    },
    {
        "name": "GRASS_island",
        "shader": "ksPerPixel",
        "texture": "grass.png",
        "properties": _std_mat_props(0.18, 0.22, 0.01, 4.0, 0.0),
    },
    {
        "name": "GRAVEL_shoulder",
        "shader": "ksPerPixel",
        "texture": "gravel.png",
        "properties": _std_mat_props(0.19, 0.24, 0.02, 6.0, 0.0),
    },
    {
        "name": "WALL_guardrail",
        "shader": "ksPerPixel",
        "texture": "guardrail.png",
        "properties": _std_mat_props(0.20, 0.30, 0.22, 32.0, 0.0),
    },
    {
        "name": "BUILDING_wall",
        "shader": "ksPerPixel",
        "texture": "building_wall.png",
        "properties": _std_mat_props(0.22, 0.30, 0.03, 8.0, 0.0),
    },
    {
        "name": "BUILDING_roof",
        "shader": "ksPerPixel",
        "texture": "building_roof.png",
        "properties": _std_mat_props(0.19, 0.25, 0.04, 10.0, 0.0),
    },
    {
        "name": "BUILDING_wall_warm",
        "shader": "ksPerPixel",
        "texture": "building_wall_warm.png",
        "properties": _std_mat_props(0.22, 0.30, 0.03, 8.0, 0.0),
    },
    {
        "name": "BUILDING_roof_tile",
        "shader": "ksPerPixel",
        "texture": "building_roof_tile.png",
        "properties": _std_mat_props(0.20, 0.27, 0.04, 10.0, 0.0),
    },
    {
        "name": "BUILDING_wall_ind",
        "shader": "ksPerPixel",
        "texture": "building_wall_ind.png",
        "properties": _std_mat_props(0.20, 0.28, 0.08, 16.0, 0.0),
    },
    {
        "name": "BUILDING_roof_ind",
        "shader": "ksPerPixel",
        "texture": "building_roof_ind.png",
        "properties": _std_mat_props(0.18, 0.25, 0.12, 22.0, 0.0),
    },
    {
        "name": "TREE_bark",
        "shader": "ksPerPixel",
        "texture": "tree_bark.png",
        "properties": _std_mat_props(0.18, 0.24, 0.01, 4.0, 0.0),
    },
    {
        "name": "TREE_foliage",
        "shader": "ksPerPixel",
        "texture": "tree_foliage.png",
        "properties": _std_mat_props(0.18, 0.24, 0.01, 4.0, 0.0),
    },
    {
        "name": "SIGN_chevron",
        "shader": "ksPerPixel",
        "texture": "chevron.png",
        "properties": _std_mat_props(0.26, 0.38, 0.10, 20.0, 0.02),
    },
    {
        "name": "GANTRY_banner",
        "shader": "ksPerPixel",
        "texture": "gantry.png",
        "properties": _std_mat_props(0.24, 0.36, 0.08, 16.0, 0.01),
    },
    {
        "name": "LAMP_metal",
        "shader": "ksPerPixel",
        "texture": "lamp_metal.png",
        "properties": _std_mat_props(0.18, 0.26, 0.18, 28.0, 0.0),
    },
)


# ---------------------------------------------------------------------------
# Pure-Python procedural PNG generation (stdlib zlib + struct only)
# ---------------------------------------------------------------------------


def _clamp_u8(val: float) -> int:
    if val <= 0.0:
        return 0
    if val >= 255.0:
        return 255
    return int(val + 0.5)


def _hash2d(ix: int, iy: int, period: int, seed: int) -> float:
    """Deterministic periodic integer hash in [0.0, 1.0)."""
    x = ix % period
    y = iy % period
    n = (x * 374761393 + y * 668265263 + seed * 1442695041) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n = n ^ (n >> 16)
    return (n & 0xFFFF) / 65536.0


def _tileable_value_noise(x: int, y: int, size: int, cell_size: int, seed: int) -> float:
    """Smooth bilinear tileable value noise in [0.0, 1.0)."""
    period = max(size // cell_size, 1)
    fx = (x % size) / float(cell_size)
    fy = (y % size) / float(cell_size)
    x0 = int(math.floor(fx))
    y0 = int(math.floor(fy))
    tx = fx - x0
    ty = fy - y0
    # Smoothstep interpolation.
    sx = tx * tx * (3.0 - 2.0 * tx)
    sy = ty * ty * (3.0 - 2.0 * ty)

    n00 = _hash2d(x0, y0, period, seed)
    n10 = _hash2d(x0 + 1, y0, period, seed)
    n01 = _hash2d(x0, y0 + 1, period, seed)
    n11 = _hash2d(x0 + 1, y0 + 1, period, seed)

    nx0 = n00 + (n10 - n00) * sx
    nx1 = n01 + (n11 - n01) * sx
    return nx0 + (nx1 - nx0) * sy


def _encode_png_rgb(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode raw RGB scanlines (width * 3 bytes each) into a valid PNG blob."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_data = bytearray()
    for row in rows:
        raw_data.append(0)  # Filter type 0 (None)
        raw_data.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(raw_data), level=6)
    return PNG_MAGIC + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def _generate_asphalt_png(
    size: int = 512,
    with_centerline: bool = True,
    lanes: int = 2,
) -> bytes:
    """Generate seamless tileable dark asphalt PNG with aggregate grain, wear lanes, and markings.

    Supported lane layouts (when ``with_centerline`` is True):
    - ``lanes == 1``: 1-lane mountain road (solid white edge lines, NO centerline).
    - ``lanes == 2``: 2-lane default road (solid double edge lines + dashed centerline).
    - ``lanes == 3``: 3-lane road (solid edges + 2 dashed inner dividers at 1/3 and 2/3).
    - ``lanes == 4``: 4-lane road (solid edges + double solid center line + 2 dashed dividers at 1/4 and 3/4).
    """
    rows: list[bytes] = []
    scale = size / 256.0
    lane_count = max(1, min(4, int(lanes))) if with_centerline else 0
    dash_period = max(int(round(32 * scale)), 8)

    # Edge line bands (relative to size).
    outer_l0 = int(round(6 * scale))
    outer_l1 = int(round(10 * scale))
    inner_l0 = int(round(13 * scale))
    inner_l1 = int(round(17 * scale))
    outer_r0 = size - 1 - outer_l1
    outer_r1 = size - 1 - outer_l0
    inner_r0 = size - 1 - inner_l1
    inner_r1 = size - 1 - inner_l0

    center_half = max(int(round(3 * scale)), 2)
    divider_half = max(int(round(2 * scale)), 2)
    dbl_offset = max(int(round(4 * scale)), 3)
    dbl_thick = max(int(round(3 * scale)), 2)
    mid = size // 2
    macro_cell = max(int(round(32 * scale)), 8)
    micro_cell = max(int(round(8 * scale)), 2)

    # Precompute dashed divider centers and tire wear centers per lane layout.
    dashed_centers: list[int] = []
    wear_centers: list[float] = []
    wear_half_w = 24.0 * scale
    if lane_count == 1:
        wear_centers = [0.34 * size, 0.66 * size]
        wear_half_w = 20.0 * scale
    elif lane_count == 2:
        dashed_centers = [mid]
        wear_centers = [0.285 * size, 0.715 * size]
    elif lane_count == 3:
        dashed_centers = [int(round(size / 3.0)), int(round(2.0 * size / 3.0))]
        wear_centers = [size / 6.0, 0.5 * size, 5.0 * size / 6.0]
        wear_half_w = 18.0 * scale
    elif lane_count == 4:
        dashed_centers = [int(round(0.25 * size)), int(round(0.75 * size))]
        wear_centers = [0.125 * size, 0.375 * size, 0.625 * size, 0.875 * size]
        wear_half_w = 14.0 * scale

    use_double_edge = lane_count in (0, 2)

    for y in range(size):
        row = bytearray(size * 3)
        dash_on = ((y // dash_period) % 2) == 0 if lane_count in (2, 3, 4) else False
        for x in range(size):
            grain = _hash2d(x, y, size, seed=11) * 18.0 - 9.0
            agg = _hash2d(x, y, size, seed=17)
            agg_boost = 16.0 if agg > 0.94 else (-10.0 if agg < 0.06 else 0.0)
            macro = _tileable_value_noise(x, y, size, macro_cell, seed=23) * 14.0 - 7.0
            micro = _tileable_value_noise(x, y, size, micro_cell, seed=37) * 10.0 - 5.0

            # Subtle darker tire-track wear lanes centered in each lane.
            lane_darken = 0.0
            if wear_centers:
                for wc in wear_centers:
                    dw = abs(x - wc)
                    if dw < wear_half_w:
                        lane_darken = max(lane_darken, (1.0 - dw / wear_half_w) * 11.5)

            base = 52.0 + grain + agg_boost + macro + micro - lane_darken
            r = base
            g = base + 1.0
            b = base + 3.0

            # Solid white edge lines.
            if use_double_edge:
                on_edge_line = (
                    (outer_l0 <= x <= outer_l1)
                    or (inner_l0 <= x <= inner_l1)
                    or (outer_r0 <= x <= outer_r1)
                    or (inner_r0 <= x <= inner_r1)
                )
            else:
                on_edge_line = (outer_l0 <= x <= inner_l0) or (inner_r1 <= x <= outer_r1)

            # Double solid center line for 4-lane highway.
            on_double_center = False
            if lane_count == 4:
                on_double_center = (
                    (mid - dbl_offset - dbl_thick <= x <= mid - dbl_offset)
                    or (mid + dbl_offset <= x <= mid + dbl_offset + dbl_thick)
                )

            # Dashed lane dividers (centerline for 2-lane, 1/3 & 2/3 for 3-lane, 1/4 & 3/4 for 4-lane).
            on_dashed = False
            if dash_on and dashed_centers:
                dh = center_half if lane_count == 2 else divider_half
                for dc in dashed_centers:
                    if dc - dh <= x <= dc + dh - 1:
                        on_dashed = True
                        break

            if on_edge_line:
                paint_noise = _hash2d(x, y, size, seed=53) * 14.0
                r = 232.0 - paint_noise
                g = 232.0 - paint_noise
                b = 228.0 - paint_noise
            elif on_double_center:
                paint_noise = _hash2d(x, y, size, seed=67) * 14.0
                r = 236.0 - paint_noise
                g = 234.0 - paint_noise
                b = 226.0 - paint_noise
            elif on_dashed:
                paint_noise = _hash2d(x, y, size, seed=71) * 16.0
                r = 236.0 - paint_noise
                g = 234.0 - paint_noise
                b = 224.0 - paint_noise

            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_grass_png(size: int = 256) -> bytes:
    """Generate seamless tileable natural olive/green grass noise texture."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        for x in range(size):
            n_coarse = _tileable_value_noise(x, y, size, 32, seed=101)
            n_mid = _tileable_value_noise(x, y, size, 16, seed=131)
            n_fine = _tileable_value_noise(x, y, size, 4, seed=157)
            speck = _hash2d(x, y, size, seed=191) * 2.0 - 1.0

            blend = 0.45 * n_coarse + 0.35 * n_mid + 0.20 * n_fine
            # Olive-to-deep-meadow green palette.
            r = 56.0 + blend * 46.0 + speck * 8.0
            g = 86.0 + blend * 56.0 + speck * 10.0
            b = 34.0 + blend * 26.0 + speck * 6.0

            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_kerb_png(size: int = 256) -> bytes:
    """Generate seamless tileable red and white alternating concrete curb texture."""
    rows: list[bytes] = []
    block_len = 64  # 4 blocks per tile -> 2 red/white cycles
    for y in range(size):
        row = bytearray(size * 3)
        block_idx = y // block_len
        local_y = y % block_len
        is_red = (block_idx % 2) == 0
        is_seam = local_y < 2 or local_y >= block_len - 2
        for x in range(size):
            grain = _hash2d(x, y, size, seed=211) * 14.0 - 7.0
            concrete = _tileable_value_noise(x, y, size, 16, seed=223) * 12.0 - 6.0
            weather = grain + concrete

            if is_seam:
                r = 68.0 + weather
                g = 66.0 + weather
                b = 64.0 + weather
            elif is_red:
                r = 198.0 + weather
                g = 40.0 + weather * 0.5
                b = 36.0 + weather * 0.5
            else:
                r = 228.0 + weather
                g = 226.0 + weather
                b = 220.0 + weather

            # Slight darker outer/inner lip border along U edges.
            if x < 10 or x >= size - 10:
                r *= 0.72
                g *= 0.72
                b *= 0.72

            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_gravel_png(size: int = 256) -> bytes:
    """Generate seamless earthy gravel/dirt shoulder texture."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        for x in range(size):
            n_coarse = _tileable_value_noise(x, y, size, 32, seed=307)
            n_mid = _tileable_value_noise(x, y, size, 8, seed=313)
            pebble = _hash2d(x, y, size, seed=331)
            speck = 26.0 if pebble > 0.90 else (-20.0 if pebble < 0.08 else (pebble - 0.5) * 20.0)
            base = 0.55 * n_coarse + 0.45 * n_mid
            r = 104.0 + base * 48.0 + speck
            g = 92.0 + base * 42.0 + speck * 0.92
            b = 74.0 + base * 32.0 + speck * 0.80
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_guardrail_png(size: int = 128) -> bytes:
    """Generate seamless galvanized corrugated W-beam steel guardrail texture."""
    rows: list[bytes] = []
    two_pi = 2.0 * math.pi
    for y in range(size):
        row = bytearray(size * 3)
        # Double-wave W-beam vertical shading profile.
        v_norm = y / float(size)
        wave = math.sin(v_norm * two_pi * 2.0) * 32.0
        edge_darken = -28.0 if (y < 6 or y >= size - 6) else 0.0
        for x in range(size):
            streak = _tileable_value_noise(x, y, size, 16, seed=401) * 16.0 - 8.0
            grain = _hash2d(x, y, size, seed=409) * 12.0 - 6.0
            base = 166.0 + wave + edge_darken + streak + grain
            idx = x * 3
            row[idx] = _clamp_u8(base - 2.0)
            row[idx + 1] = _clamp_u8(base + 1.0)
            row[idx + 2] = _clamp_u8(base + 6.0)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_wall_png(size: int = 256) -> bytes:
    """Generate warm Canarian/Spanish cream-beige stucco wall with recessed windows, plinth & cornice."""
    rows: list[bytes] = []
    cell_x = 64
    cell_y = 64
    for y in range(size):
        row = bytearray(size * 3)
        ly = y % cell_y
        in_cornice = y < 10
        in_plinth = y >= size - 18
        in_floor_band = ly < 4 or ly >= cell_y - 3
        in_win_y = (16 <= ly <= 44) and not in_cornice and not in_plinth
        in_sill_y = (45 <= ly <= 48) and not in_cornice and not in_plinth
        for x in range(size):
            lx = x % cell_x
            in_win_x = 18 <= lx <= 44
            in_sill_x = 15 <= lx <= 47
            stucco = _tileable_value_noise(x, y, size, 16, seed=503) * 18.0 - 9.0
            coarse = _tileable_value_noise(x, y, size, 32, seed=509) * 12.0 - 6.0
            fine = _hash2d(x, y, size, seed=521) * 8.0 - 4.0

            if in_plinth:
                # Darker stone/concrete plinth band along base of facade.
                stone = _tileable_value_noise(x, y, size, 8, seed=541) * 14.0 - 7.0
                r = 132.0 + stone + fine
                g = 122.0 + stone + fine
                b = 108.0 + stone + fine
            elif in_cornice:
                # Subtle top cornice shadow band.
                shade = -18.0 if y >= 7 else 6.0
                r = 184.0 + shade + fine * 0.6
                g = 168.0 + shade + fine * 0.6
                b = 144.0 + shade + fine * 0.6
            elif in_win_x and in_win_y:
                # Darker recessed reveal, warm timber frame, and tinted glass reflection.
                if lx <= 19 or ly <= 17:
                    # Top/left deep recess shadow.
                    r, g, b = 72.0 + fine * 0.5, 64.0 + fine * 0.5, 56.0 + fine * 0.5
                elif lx <= 21 or lx >= 42 or ly <= 19 or ly >= 42:
                    r, g, b = 108.0 + fine * 0.5, 92.0 + fine * 0.5, 76.0 + fine * 0.5
                elif 30 <= lx <= 32 or 29 <= ly <= 31:
                    r, g, b = 124.0, 114.0, 102.0
                else:
                    gloss = (1.0 - (ly - 19) / 23.0) * 22.0
                    r = 36.0 + gloss * 0.55 + fine * 0.4
                    g = 48.0 + gloss * 0.72 + fine * 0.4
                    b = 64.0 + gloss * 0.90 + fine * 0.4
            elif in_sill_x and in_sill_y:
                r = 168.0 + stucco * 0.4 + fine * 0.4
                g = 154.0 + stucco * 0.4 + fine * 0.4
                b = 134.0 + stucco * 0.4 + fine * 0.4
            elif in_floor_band:
                r = 176.0 + stucco * 0.5
                g = 162.0 + stucco * 0.5
                b = 140.0 + stucco * 0.5
            else:
                r = 212.0 + stucco + coarse * 0.6 + fine
                g = 194.0 + stucco * 0.92 + coarse * 0.55 + fine
                b = 164.0 + stucco * 0.82 + coarse * 0.5 + fine
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_roof_png(size: int = 256) -> bytes:
    """Generate flat volcanic basalt/slate Canarian roof texture (no blowout under Pure/Sol)."""
    rows: list[bytes] = []
    panel_step = 64
    for y in range(size):
        row = bytearray(size * 3)
        ly = y % panel_step
        in_seam_y = ly < 2
        for x in range(size):
            lx = x % panel_step
            in_seam_x = lx < 2
            coarse = _tileable_value_noise(x, y, size, 32, seed=629) * 20.0 - 10.0
            mid = _tileable_value_noise(x, y, size, 12, seed=641) * 16.0 - 8.0
            grit = _hash2d(x, y, size, seed=653) * 16.0 - 8.0
            panel_var = (_hash2d(x // panel_step, y // panel_step, 16, seed=661) - 0.5) * 14.0
            seam = -16.0 if (in_seam_x or in_seam_y) else 0.0
            base = 76.0 + coarse + mid + grit + panel_var + seam
            r = base + 3.0
            g = base + 1.0
            b = base + 2.0
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_roof_tile_png(size: int = 256) -> bytes:
    """Generate seamless muted Mediterranean terracotta Spanish roof tile texture."""
    rows: list[bytes] = []
    tile_w = 16
    tile_h = 32
    for y in range(size):
        row = bytearray(size * 3)
        ty_idx = y // tile_h
        ly = y % tile_h
        overlap_shade = -24.0 if ly < 4 else (ly / float(tile_h)) * 10.0
        for x in range(size):
            sx = (x + (ty_idx % 2) * (tile_w // 2)) % size
            tx_idx = sx // tile_w
            lx = sx % tile_w
            arch = math.sin((lx / float(tile_w)) * math.pi) * 20.0 - 8.0
            tile_var = (_hash2d(tx_idx, ty_idx, 32, seed=607) - 0.5) * 24.0
            weather = _tileable_value_noise(x, y, size, 16, seed=613) * 14.0 - 7.0
            grain = _hash2d(x, y, size, seed=619) * 8.0 - 4.0
            r = 146.0 + arch + overlap_shade + tile_var + weather + grain
            g = 82.0 + arch * 0.55 + overlap_shade * 0.65 + tile_var * 0.55 + weather * 0.6 + grain * 0.6
            b = 60.0 + arch * 0.35 + overlap_shade * 0.45 + tile_var * 0.35 + weather * 0.5 + grain * 0.5
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_wall_warm_png(size: int = 256) -> bytes:
    """Generate warm Mediterranean ochre/terracotta stucco facade with louvered shuttered windows."""
    rows: list[bytes] = []
    cell_x = 64
    cell_y = 64
    for y in range(size):
        row = bytearray(size * 3)
        ly = y % cell_y
        in_cornice = y < 10
        in_plinth = y >= size - 18
        in_floor_band = ly < 4 or ly >= cell_y - 3
        in_win_y = (16 <= ly <= 44) and not in_cornice and not in_plinth
        in_sill_y = (45 <= ly <= 48) and not in_cornice and not in_plinth
        for x in range(size):
            lx = x % cell_x
            in_win_x = 22 <= lx <= 42
            in_shutter_x = (12 <= lx <= 21) or (43 <= lx <= 52)
            in_sill_x = 12 <= lx <= 52
            stucco = _tileable_value_noise(x, y, size, 16, seed=547) * 18.0 - 9.0
            coarse = _tileable_value_noise(x, y, size, 32, seed=557) * 14.0 - 7.0
            fine = _hash2d(x, y, size, seed=563) * 8.0 - 4.0

            if in_plinth:
                stone = _tileable_value_noise(x, y, size, 8, seed=569) * 16.0 - 8.0
                r = 124.0 + stone + fine
                g = 108.0 + stone + fine
                b = 92.0 + stone + fine
            elif in_cornice:
                shade = -18.0 if y >= 7 else 6.0
                r = 166.0 + shade + fine * 0.6
                g = 124.0 + shade + fine * 0.6
                b = 88.0 + shade + fine * 0.6
            elif in_shutter_x and in_win_y:
                # Louvered dark Mediterranean olive-green timber shutters.
                louver = -14.0 if (ly % 4 == 0) else 6.0
                border = -12.0 if (lx in (12, 21, 43, 52) or ly in (16, 44)) else 0.0
                r = 52.0 + louver * 0.7 + border + fine * 0.4
                g = 72.0 + louver + border + fine * 0.4
                b = 54.0 + louver * 0.7 + border + fine * 0.4
            elif in_win_x and in_win_y:
                if lx <= 23 or lx >= 41 or ly <= 17 or ly >= 43:
                    r, g, b = 92.0 + fine * 0.4, 72.0 + fine * 0.4, 54.0 + fine * 0.4
                elif 31 <= lx <= 33 or 29 <= ly <= 31:
                    r, g, b = 108.0, 88.0, 68.0
                else:
                    gloss = (1.0 - (ly - 18) / 26.0) * 18.0
                    r = 34.0 + gloss * 0.55 + fine * 0.4
                    g = 42.0 + gloss * 0.68 + fine * 0.4
                    b = 56.0 + gloss * 0.85 + fine * 0.4
            elif in_sill_x and in_sill_y:
                r = 152.0 + stucco * 0.4 + fine * 0.4
                g = 122.0 + stucco * 0.4 + fine * 0.4
                b = 96.0 + stucco * 0.4 + fine * 0.4
            elif in_floor_band:
                r = 160.0 + stucco * 0.5
                g = 118.0 + stucco * 0.5
                b = 82.0 + stucco * 0.5
            else:
                # Calibrated warm ochre/terracotta stucco (avoids clipping in AC daylight).
                r = 192.0 + stucco + coarse * 0.7 + fine
                g = 138.0 + stucco * 0.85 + coarse * 0.6 + fine
                b = 94.0 + stucco * 0.70 + coarse * 0.5 + fine
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_wall_ind_png(size: int = 256) -> bytes:
    """Generate precast concrete + corrugated steel industrial warehouse facade."""
    rows: list[bytes] = []
    two_pi = 2.0 * math.pi
    for y in range(size):
        row = bytearray(size * 3)
        in_plinth = y >= size - 68
        in_clerestory = 34 <= y <= 54
        in_trim = y < 10 or (55 <= y <= 58) or (size - 72 <= y <= size - 69)
        rib = math.sin((y / float(size)) * two_pi * 24.0)
        for x in range(size):
            seam_x = (x % 64) < 2
            coarse = _tileable_value_noise(x, y, size, 32, seed=577) * 14.0 - 7.0
            fine = _hash2d(x, y, size, seed=587) * 10.0 - 5.0
            seam = -16.0 if seam_x else 0.0

            if in_trim:
                base = 78.0 + coarse * 0.5 + fine * 0.5
                r, g, b = base - 2.0, base + 2.0, base + 8.0
            elif in_clerestory:
                mullion = (x % 32) < 3
                if mullion:
                    r, g, b = 72.0, 76.0, 82.0
                else:
                    gloss = (1.0 - (y - 34) / 20.0) * 18.0
                    r = 44.0 + gloss * 0.6 + fine * 0.4
                    g = 54.0 + gloss * 0.75 + fine * 0.4
                    b = 68.0 + gloss * 0.95 + fine * 0.4
            elif in_plinth:
                # Weathered precast concrete lower wall.
                stain = _tileable_value_noise(x, y, size, 16, seed=593) * 18.0 - 9.0
                base = 122.0 + stain + coarse * 0.5 + fine + seam
                r, g, b = base, base - 1.0, base - 3.0
            else:
                # Corrugated galvanized industrial cladding.
                corrug = math.sin((x / float(size)) * two_pi * 32.0) * 11.0
                base = 148.0 + corrug + rib * 2.5 + coarse * 0.6 + fine * 0.6 + seam
                r, g, b = base - 2.0, base + 1.0, base + 5.0
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_building_roof_ind_png(size: int = 256) -> bytes:
    """Generate ribbed slate-blue-grey corrugated metal industrial roof texture."""
    rows: list[bytes] = []
    two_pi = 2.0 * math.pi
    for y in range(size):
        row = bytearray(size * 3)
        seam_y = (y % 64) < 2
        seam_shade = -18.0 if seam_y else 0.0
        for x in range(size):
            rib = math.sin((x / float(size)) * two_pi * 24.0) * 14.0
            weather = _tileable_value_noise(x, y, size, 32, seed=673) * 16.0 - 8.0
            grain = _hash2d(x, y, size, seed=683) * 8.0 - 4.0
            base = 84.0 + rib + weather + grain + seam_shade
            r = base - 4.0
            g = base + 1.0
            b = base + 8.0
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_tree_bark_png(size: int = 128) -> bytes:
    """Generate seamless vertical furrowed tree bark texture."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        for x in range(size):
            ridge = _tileable_value_noise(x * 3, y // 2, size, 16, seed=701)
            fissure = math.sin((x / float(size)) * 2.0 * math.pi * 10.0 + ridge * 3.0) * 14.0
            grain = _hash2d(x, y, size, seed=719) * 12.0 - 6.0
            r = 82.0 + ridge * 28.0 + fissure + grain
            g = 62.0 + ridge * 22.0 + fissure * 0.78 + grain * 0.8
            b = 46.0 + ridge * 16.0 + fissure * 0.58 + grain * 0.6
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_tree_foliage_png(size: int = 256) -> bytes:
    """Generate rich Mediterranean olive/pine foliage texture."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        for x in range(size):
            n_big = _tileable_value_noise(x, y, size, 32, seed=809)
            n_med = _tileable_value_noise(x, y, size, 8, seed=823)
            leaf = _hash2d(x, y, size, seed=853)
            dapple = 22.0 if leaf > 0.85 else (-20.0 if leaf < 0.14 else 0.0)
            blend = 0.45 * n_big + 0.55 * n_med
            r = 44.0 + blend * 44.0 + dapple * 0.6
            g = 72.0 + blend * 56.0 + dapple * 0.9
            b = 34.0 + blend * 28.0 + dapple * 0.45
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_chevron_png(size: int = 128) -> bytes:
    """Generate high-contrast black and yellow right-pointing warning chevron sign texture."""
    rows: list[bytes] = []
    half_h = size * 0.5
    period = size * 0.5
    for y in range(size):
        row = bytearray(size * 3)
        dy = abs(y - half_h)
        is_border = y < 5 or y >= size - 5
        for x in range(size):
            edge_x = x < 5 or x >= size - 5
            if is_border or edge_x:
                r, g, b = 26.0, 26.0, 28.0
            else:
                # Arrow apex pointing toward +X (right); UV flipped for left curves.
                shifted = (x + dy * 0.85) % period
                is_yellow = shifted < (period * 0.52)
                grain = _hash2d(x, y, size, seed=907) * 8.0 - 4.0
                if is_yellow:
                    r = 244.0 + grain
                    g = 198.0 + grain
                    b = 20.0 + grain * 0.5
                else:
                    r = 22.0 + grain
                    g = 22.0 + grain
                    b = 24.0 + grain
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_gantry_png(width: int = 256, height: int = 64) -> bytes:
    """Generate motorsport checkered overhead start/finish gantry banner texture."""
    rows: list[bytes] = []
    sq = 16
    for y in range(height):
        row = bytearray(width * 3)
        in_stripe = y < 6 or y >= height - 6
        for x in range(width):
            grain = _hash2d(x, y, width, seed=941) * 8.0 - 4.0
            if in_stripe:
                r, g, b = 216.0 + grain, 36.0 + grain * 0.4, 34.0 + grain * 0.4
            elif 64 <= x < width - 64 and 14 <= y < height - 14:
                # Clean dark center motorsport header block with subtle accent border.
                if y == 14 or y == height - 15 or x == 64 or x == width - 65:
                    r, g, b = 238.0, 238.0, 232.0
                else:
                    r, g, b = 22.0 + grain, 28.0 + grain, 38.0 + grain
            else:
                cell = ((x // sq) + (y // sq)) % 2
                if cell == 0:
                    r, g, b = 238.0 + grain, 238.0 + grain, 234.0 + grain
                else:
                    r, g, b = 20.0 + grain, 22.0 + grain, 26.0 + grain
            idx = x * 3
            row[idx] = _clamp_u8(r)
            row[idx + 1] = _clamp_u8(g)
            row[idx + 2] = _clamp_u8(b)
        rows.append(bytes(row))
    return _encode_png_rgb(width, height, rows)


def _generate_lamp_metal_png(size: int = 64) -> bytes:
    """Generate dark slate galvanized pole metal texture."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        for x in range(size):
            brush = _tileable_value_noise(x, y, size, 8, seed=977) * 14.0 - 7.0
            speck = _hash2d(x, y, size, seed=991) * 8.0 - 4.0
            base = 64.0 + brush + speck
            idx = x * 3
            row[idx] = _clamp_u8(base - 2.0)
            row[idx + 1] = _clamp_u8(base + 2.0)
            row[idx + 2] = _clamp_u8(base + 8.0)
        rows.append(bytes(row))
    return _encode_png_rgb(size, size, rows)


def _generate_texture_by_name(tex_name: str, base_size: int = 256) -> bytes:
    asphalt_size = 512 if base_size == 256 else base_size
    if tex_name == "asphalt.png":
        return _generate_asphalt_png(size=asphalt_size, with_centerline=True, lanes=2)
    if tex_name == "asphalt_1lane.png":
        return _generate_asphalt_png(size=512, with_centerline=True, lanes=1)
    if tex_name == "asphalt_3lane.png":
        return _generate_asphalt_png(size=512, with_centerline=True, lanes=3)
    if tex_name == "asphalt_4lane.png":
        return _generate_asphalt_png(size=512, with_centerline=True, lanes=4)
    if tex_name == "asphalt_roundabout.png":
        return _generate_asphalt_png(size=base_size, with_centerline=False, lanes=0)
    if tex_name == "grass.png":
        return _generate_grass_png(size=base_size)
    if tex_name == "kerb.png":
        return _generate_kerb_png(size=base_size)
    if tex_name == "gravel.png":
        return _generate_gravel_png(size=256)
    if tex_name == "guardrail.png":
        return _generate_guardrail_png(size=128)
    if tex_name == "building_wall.png":
        return _generate_building_wall_png(size=256)
    if tex_name == "building_roof.png":
        return _generate_building_roof_png(size=256)
    if tex_name == "building_wall_warm.png":
        return _generate_building_wall_warm_png(size=256)
    if tex_name == "building_roof_tile.png":
        return _generate_building_roof_tile_png(size=256)
    if tex_name == "building_wall_ind.png":
        return _generate_building_wall_ind_png(size=256)
    if tex_name == "building_roof_ind.png":
        return _generate_building_roof_ind_png(size=256)
    if tex_name == "tree_bark.png":
        return _generate_tree_bark_png(size=128)
    if tex_name == "tree_foliage.png":
        return _generate_tree_foliage_png(size=256)
    if tex_name == "chevron.png":
        return _generate_chevron_png(size=128)
    if tex_name == "gantry.png":
        return _generate_gantry_png(width=256, height=64)
    if tex_name == "lamp_metal.png":
        return _generate_lamp_metal_png(size=64)
    raise ValueError(f"Unknown procedural texture name: {tex_name}")


def generate_default_textures(size: int = 256) -> dict[str, bytes]:
    """Generate the 4 base procedural PNG texture blobs keyed by KN5 texture filename."""
    return {
        "asphalt.png": _generate_texture_by_name("asphalt.png", base_size=size),
        "asphalt_roundabout.png": _generate_texture_by_name("asphalt_roundabout.png", base_size=size),
        "grass.png": _generate_texture_by_name("grass.png", base_size=size),
        "kerb.png": _generate_texture_by_name("kerb.png", base_size=size),
    }


# ---------------------------------------------------------------------------
# Binary packing helpers (Little-Endian KN5 v5)
# ---------------------------------------------------------------------------


def _pack_string(text: str) -> bytes:
    encoded = text.encode("utf-8")
    return struct.pack("<I", len(encoded)) + encoded


def _pack_blob(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def _pack_matrix_transposed(mat4: list[list[float]]) -> bytes:
    """Write a 4x4 matrix transposed as 16 little-endian floats."""
    vals: list[float] = []
    for row in range(4):
        for col in range(4):
            vals.append(float(mat4[col][row]))
    return struct.pack("<16f", *vals)


def _identity_mat4() -> list[list[float]]:
    return [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _convert_vec3(x: float, y: float, z: float) -> tuple[float, float, float]:
    """Convert Blender Z-up coords (x, y, z) to Assetto Corsa Y-up (x, z, -y)."""
    return (float(x), float(z), float(-y))


def _normalize_vec3(
    x: float, y: float, z: float, fallback: tuple[float, float, float]
) -> tuple[float, float, float]:
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        return fallback
    length = math.sqrt(x * x + y * y + z * z)
    if length < 1e-8:
        return fallback
    inv = 1.0 / length
    return (x * inv, y * inv, z * inv)


def _convert_quat(q: Any) -> Any:
    """Convert Blender quaternion to AC coordinates (axis converted, same angle)."""
    axis, angle = q.to_axis_angle()
    ax, ay, az = _convert_vec3(axis.x, axis.y, axis.z)
    axis_ac = Vector((ax, ay, az))
    if axis_ac.length < 1e-8:
        return Quaternion((1.0, 0.0, 0.0, 0.0))
    axis_ac.normalize()
    return Quaternion(axis_ac, angle)


def _convert_matrix(mat: Any) -> list[list[float]]:
    """Decompose Blender matrix, convert loc/rot/scale to AC coords, rebuild T @ R @ S."""
    loc, rot, scale = mat.decompose()
    loc_ac = Vector(_convert_vec3(loc.x, loc.y, loc.z))
    rot_ac = _convert_quat(rot)
    scale_ac = (float(scale.x), float(scale.z), float(scale.y))
    m_ac = (
        Matrix.Translation(loc_ac)
        @ rot_ac.to_matrix().to_4x4()
        @ Matrix.Diagonal((scale_ac[0], scale_ac[1], scale_ac[2], 1.0))
    )
    return [[float(m_ac[r][c]) for c in range(4)] for r in range(4)]


# ---------------------------------------------------------------------------
# Mesh extraction & chunking (<= 65535 vertices per KN5 Mesh node)
# ---------------------------------------------------------------------------


def _resolve_material_index(obj: Any, mat_index_by_name: dict[str, int]) -> int:
    if obj.data is not None and len(obj.data.materials) > 0:
        mat = obj.data.materials[0]
        if mat is not None and mat.name in mat_index_by_name:
            return mat_index_by_name[mat.name]
    name_upper = obj.name.upper()
    fallback_rules = (
        ("ASPHALT_1LANE", "ROAD_asphalt_1lane"),
        ("ASPHALT_3LANE", "ROAD_asphalt_3lane"),
        ("ASPHALT_4LANE", "ROAD_asphalt_4lane"),
        ("GRAVEL", "GRAVEL_shoulder"),
        ("GUARDRAIL", "WALL_guardrail"),
        ("ROOF_BUILDINGS_TILE", "BUILDING_roof_tile"),
        ("ROOF_BUILDINGS_IND", "BUILDING_roof_ind"),
        ("ROOF", "BUILDING_roof"),
        ("BUILDINGS_WARM", "BUILDING_wall_warm"),
        ("BUILDINGS_IND", "BUILDING_wall_ind"),
        ("BUILDING", "BUILDING_wall"),
        ("TRUNK", "TREE_bark"),
        ("BARK", "TREE_bark"),
        ("CANOP", "TREE_foliage"),
        ("FOLIAGE", "TREE_foliage"),
        ("CHEVRON", "SIGN_chevron"),
        ("SIGN", "SIGN_chevron"),
        ("GANTRY_POST", "LAMP_metal"),
        ("GANTRY", "GANTRY_banner"),
        ("LAMP", "LAMP_metal"),
        ("KERB", "KERB_roundabout"),
        ("GRASS_ISLAND", "GRASS_island"),
        ("GRASS", "GRASS_terrain"),
        ("ROUNDABOUT", "ROAD_roundabout"),
    )
    for token, mat_name in fallback_rules:
        if token in name_upper and mat_name in mat_index_by_name:
            return mat_index_by_name[mat_name]
    return 0


def _collect_required_material_names(mesh_objects: list[Any]) -> set[str]:
    """Determine which optional scenery materials are actually referenced by scene meshes."""
    known_optional = {mat["name"] for mat in OPTIONAL_MATERIALS}
    needed: set[str] = set()
    for obj in mesh_objects:
        matched = False
        if obj.data is not None and len(obj.data.materials) > 0:
            mat = obj.data.materials[0]
            if mat is not None and mat.name in known_optional:
                needed.add(mat.name)
                matched = True
        if matched:
            continue
        name_upper = obj.name.upper()
        for token, mat_name in (
            ("ASPHALT_1LANE", "ROAD_asphalt_1lane"),
            ("ASPHALT_3LANE", "ROAD_asphalt_3lane"),
            ("ASPHALT_4LANE", "ROAD_asphalt_4lane"),
            ("GRAVEL", "GRAVEL_shoulder"),
            ("GUARDRAIL", "WALL_guardrail"),
            ("ROOF_BUILDINGS_TILE", "BUILDING_roof_tile"),
            ("ROOF_BUILDINGS_IND", "BUILDING_roof_ind"),
            ("ROOF", "BUILDING_roof"),
            ("BUILDINGS_WARM", "BUILDING_wall_warm"),
            ("BUILDINGS_IND", "BUILDING_wall_ind"),
            ("BUILDING", "BUILDING_wall"),
            ("TRUNK", "TREE_bark"),
            ("BARK", "TREE_bark"),
            ("CANOP", "TREE_foliage"),
            ("FOLIAGE", "TREE_foliage"),
            ("CHEVRON", "SIGN_chevron"),
            ("SIGN", "SIGN_chevron"),
            ("GANTRY_POST", "LAMP_metal"),
            ("GANTRY", "GANTRY_banner"),
            ("LAMP", "LAMP_metal"),
            ("GRASS_ISLAND", "GRASS_island"),
        ):
            if token in name_upper:
                needed.add(mat_name)
                break
    return needed


def _compute_bounding_sphere(vertices: list[tuple[float, ...]]) -> tuple[float, float, float, float]:
    if not vertices:
        return (0.0, 0.0, 0.0, 0.0)
    min_x = max_x = vertices[0][0]
    min_y = max_y = vertices[0][1]
    min_z = max_z = vertices[0][2]
    for v in vertices:
        px, py, pz = v[0], v[1], v[2]
        if px < min_x:
            min_x = px
        elif px > max_x:
            max_x = px
        if py < min_y:
            min_y = py
        elif py > max_y:
            max_y = py
        if pz < min_z:
            min_z = pz
        elif pz > max_z:
            max_z = pz
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    cz = (min_z + max_z) * 0.5
    max_r2 = 0.0
    for v in vertices:
        dx = v[0] - cx
        dy = v[1] - cy
        dz = v[2] - cz
        r2 = dx * dx + dy * dy + dz * dz
        if r2 > max_r2:
            max_r2 = r2
    return (cx, cy, cz, math.sqrt(max_r2))


def _extract_mesh_chunks(
    obj: Any, material_id: int
) -> list[dict[str, Any]]:
    """Extract triangulated AC-space geometry split into <=65535-vertex chunks."""
    orig_mesh = obj.data
    tmp_mesh = orig_mesh.copy()

    bm = bmesh.new()
    try:
        bm.from_mesh(tmp_mesh)
        bmesh.ops.triangulate(bm, faces=bm.faces[:], quad_method="BEAUTY", ngon_method="BEAUTY")
        bm.to_mesh(tmp_mesh)
    finally:
        bm.free()

    tmp_mesh.update()

    uv_layer = tmp_mesh.uv_layers.get("UVMap")
    if uv_layer is None and len(tmp_mesh.uv_layers) > 0:
        uv_layer = tmp_mesh.uv_layers.active or tmp_mesh.uv_layers[0]

    has_tangents = False
    if uv_layer is not None:
        try:
            tmp_mesh.calc_tangents(uvmap=uv_layer.name)
            has_tangents = True
        except Exception:
            has_tangents = False

    corner_normals = getattr(tmp_mesh, "corner_normals", None)
    use_corner_normals = corner_normals is not None and len(corner_normals) == len(tmp_mesh.loops)

    world_mat = obj.matrix_world
    normal_mat = world_mat.to_3x3().inverted_safe().transposed()
    tangent_mat = world_mat.to_3x3()

    chunks: list[dict[str, Any]] = []
    cur_verts: list[tuple[float, ...]] = []
    cur_indices: list[int] = []
    cur_lookup: dict[tuple[float, ...], int] = {}

    def _flush_chunk() -> None:
        nonlocal cur_verts, cur_indices, cur_lookup
        if not cur_verts or not cur_indices:
            return
        chunks.append(
            {
                "vertices": cur_verts,
                "indices": cur_indices,
                "material_id": material_id,
                "sphere": _compute_bounding_sphere(cur_verts),
            }
        )
        cur_verts = []
        cur_indices = []
        cur_lookup = {}

    try:
        uv_data = uv_layer.data if uv_layer is not None else None
        for poly in tmp_mesh.polygons:
            loop_ids = poly.loop_indices
            if len(loop_ids) != 3:
                continue

            tri_keys: list[tuple[tuple[float, ...], tuple[float, ...]]] = []
            for l_idx in loop_ids:
                loop = tmp_mesh.loops[l_idx]
                v_idx = loop.vertex_index
                pos_b = world_mat @ tmp_mesh.vertices[v_idx].co
                px, py, pz = _convert_vec3(pos_b.x, pos_b.y, pos_b.z)

                if use_corner_normals:
                    n_src = corner_normals[l_idx].vector
                else:
                    n_src = tmp_mesh.vertices[v_idx].normal
                n_b = normal_mat @ n_src
                nx_raw, ny_raw, nz_raw = _convert_vec3(n_b.x, n_b.y, n_b.z)
                nx, ny, nz = _normalize_vec3(nx_raw, ny_raw, nz_raw, (0.0, 1.0, 0.0))

                if uv_data is not None:
                    uv_raw = uv_data[l_idx].uv
                    u = float(uv_raw[0]) if math.isfinite(uv_raw[0]) else 0.0
                    # DirectX top-down V flip: Blender v=1 (North) -> 0.0 (top), v=0 (South) -> 1.0 (bottom).
                    v = float(1.0 - uv_raw[1]) if math.isfinite(uv_raw[1]) else 0.0
                else:
                    u, v = 0.0, 0.0

                if has_tangents:
                    t_b = tangent_mat @ loop.tangent
                    tx_raw, ty_raw, tz_raw = _convert_vec3(t_b.x, t_b.y, t_b.z)
                    tx, ty, tz = _normalize_vec3(tx_raw, ty_raw, tz_raw, (1.0, 0.0, 0.0))
                else:
                    tx, ty, tz = (1.0, 0.0, 0.0)

                vert_tuple = (px, py, pz, nx, ny, nz, u, v, tx, ty, tz)
                key = (
                    round(px, 5),
                    round(py, 5),
                    round(pz, 5),
                    round(nx, 4),
                    round(ny, 4),
                    round(nz, 4),
                    round(u, 5),
                    round(v, 5),
                    round(tx, 4),
                    round(ty, 4),
                    round(tz, 4),
                )
                tri_keys.append((key, vert_tuple))

            # Ensure adding up to 3 new vertices will not exceed uint16 limit.
            needed_new = sum(1 for key, _ in tri_keys if key not in cur_lookup)
            if len(cur_verts) + needed_new > MAX_VERTICES_PER_MESH:
                _flush_chunk()

            tri_indices: list[int] = []
            for key, vert_tuple in tri_keys:
                idx = cur_lookup.get(key)
                if idx is None:
                    idx = len(cur_verts)
                    cur_verts.append(vert_tuple)
                    cur_lookup[key] = idx
                tri_indices.append(idx)

            # Cyclic winding (i1, i2, i0) matching proven Blender -> AC convention.
            i0, i1, i2 = tri_indices[0], tri_indices[1], tri_indices[2]
            cur_indices.extend((i1, i2, i0))

        _flush_chunk()
    finally:
        if has_tangents:
            try:
                tmp_mesh.free_tangents()
            except Exception:
                pass
        bpy.data.meshes.remove(tmp_mesh)

    return chunks


# ---------------------------------------------------------------------------
# Node serialization
# ---------------------------------------------------------------------------


def _serialize_dummy_node(
    buf: bytearray,
    name: str,
    transform_ac: list[list[float]],
    child_count: int,
    active: bool = True,
) -> None:
    buf.extend(struct.pack("<I", NODE_CLASS_DUMMY))
    buf.extend(_pack_string(name))
    buf.extend(struct.pack("<I", child_count))
    buf.extend(struct.pack("<?", active))
    buf.extend(_pack_matrix_transposed(transform_ac))


def _serialize_mesh_node(buf: bytearray, name: str, chunk: dict[str, Any]) -> None:
    vertices: list[tuple[float, ...]] = chunk["vertices"]
    indices: list[int] = chunk["indices"]
    material_id: int = chunk["material_id"]
    cx, cy, cz, radius = chunk["sphere"]

    if len(vertices) > MAX_VERTICES_PER_MESH:
        raise ValueError(
            f"Mesh '{name}' exceeds KN5 uint16 vertex limit ({len(vertices)} > {MAX_VERTICES_PER_MESH})."
        )

    buf.extend(struct.pack("<I", NODE_CLASS_MESH))
    buf.extend(_pack_string(name))
    buf.extend(struct.pack("<I", 0))  # 0 children
    buf.extend(struct.pack("<4?", True, True, True, False))  # active, cast_shadows, is_visible, is_transparent

    buf.extend(struct.pack("<I", len(vertices)))
    for v in vertices:
        buf.extend(struct.pack("<11f", *v))

    buf.extend(struct.pack("<I", len(indices)))
    if indices:
        buf.extend(struct.pack(f"<{len(indices)}H", *indices))

    buf.extend(struct.pack("<I", material_id))
    buf.extend(struct.pack("<I", 0))  # layer
    buf.extend(struct.pack("<ff", 0.0, 0.0))  # lod_in, lod_out
    buf.extend(struct.pack("<4f", cx, cy, cz, radius))
    buf.extend(struct.pack("<?", True))  # is_renderable


# ---------------------------------------------------------------------------
# Public export API (requires Blender)
# ---------------------------------------------------------------------------


def export_scene_to_kn5(
    output_path: str | Path,
    scene: Any = None,
    external_textures: dict[str, Path | str] | None = None,
) -> dict[str, Any]:
    """Export the Blender scene directly into a valid Assetto Corsa KN5 v5 file.

    Always embeds the 4 base textures (asphalt.png at 512x512, asphalt_roundabout.png,
    grass.png, kerb.png). Procedural scenery textures/materials are included when
    referenced by meshes in the scene. Valid external PNG textures passed via
    ``external_textures`` are embedded verbatim; if ``terrain_ortho.png`` is present,
    ``GRASS_terrain`` points its ``txDiffuse`` mapping to ``terrain_ortho.png``.

    Returns a summary dictionary with exported metadata including ``ortho_embedded``.
    """
    if not _HAS_BLENDER:
        raise RuntimeError("export_scene_to_kn5 requires Blender (bpy/bmesh/mathutils).")

    if scene is None:
        scene = bpy.context.scene

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    mesh_objects = [
        obj for obj in scene.objects if obj.type == "MESH" and obj.data is not None and len(obj.data.polygons) > 0
    ]
    empty_objects = [obj for obj in scene.objects if obj.type == "EMPTY"]

    # Stable deterministic ordering.
    mesh_objects.sort(key=lambda o: o.name)
    empty_objects.sort(key=lambda o: o.name)

    # Always keep the 4 base textures and 4 base materials.
    textures: dict[str, bytes] = generate_default_textures(size=256)
    texture_order: list[str] = list(DEFAULT_TEXTURES)

    materials: list[dict[str, Any]] = [dict(mat) for mat in DEFAULT_MATERIALS]
    needed_optional = _collect_required_material_names(mesh_objects)
    for opt_mat in OPTIONAL_MATERIALS:
        if opt_mat["name"] in needed_optional:
            mat_copy = dict(opt_mat)
            materials.append(mat_copy)
            tex_name = mat_copy["texture"]
            if tex_name not in textures:
                textures[tex_name] = _generate_texture_by_name(tex_name)
                texture_order.append(tex_name)

    # Embed valid external PNG textures (e.g., real IGN PNOA / Esri terrain orthophoto).
    ortho_embedded = False
    if external_textures:
        for tex_name, tex_path in external_textures.items():
            if not tex_name or tex_path is None:
                continue
            ext_file = Path(tex_path)
            if not ext_file.is_file():
                continue
            raw_bytes = ext_file.read_bytes()
            if not raw_bytes.startswith(PNG_MAGIC) or b"IEND" not in raw_bytes:
                continue
            textures[tex_name] = raw_bytes
            if tex_name not in texture_order:
                texture_order.append(tex_name)
            if tex_name == "terrain_ortho.png":
                ortho_embedded = True

    if ortho_embedded:
        for mat in materials:
            if mat["name"] == "GRASS_terrain":
                mat["texture"] = "terrain_ortho.png"
                break

    mat_index_by_name = {mat["name"]: idx for idx, mat in enumerate(materials)}

    buf = bytearray()

    # 1. Header
    buf.extend(KN5_MAGIC)
    buf.extend(struct.pack("<I", KN5_VERSION))

    # 2. Textures Block
    buf.extend(struct.pack("<i", len(texture_order)))
    for tex_name in texture_order:
        png_bytes = textures[tex_name]
        buf.extend(struct.pack("<i", 1))  # is_active
        buf.extend(_pack_string(tex_name))
        buf.extend(_pack_blob(png_bytes))

    # 3. Materials Block
    buf.extend(struct.pack("<i", len(materials)))
    for mat in materials:
        buf.extend(_pack_string(mat["name"]))
        buf.extend(_pack_string(mat["shader"]))
        buf.extend(struct.pack("<B", 0))  # blend_mode = Opaque
        buf.extend(struct.pack("<?", False))  # alpha_tested = False
        buf.extend(struct.pack("<i", 0))  # depth_mode = DepthNormal
        props = mat["properties"]
        buf.extend(struct.pack("<I", len(props)))
        for prop_name, val_a, val_b, val_c, val_d in props:
            buf.extend(_pack_string(prop_name))
            buf.extend(struct.pack("<f", float(val_a)))
            buf.extend(struct.pack("<2f", float(val_b[0]), float(val_b[1])))
            buf.extend(struct.pack("<3f", float(val_c[0]), float(val_c[1]), float(val_c[2])))
            buf.extend(
                struct.pack(
                    "<4f",
                    float(val_d[0]),
                    float(val_d[1]),
                    float(val_d[2]),
                    float(val_d[3]),
                )
            )
        buf.extend(struct.pack("<I", 1))  # texture mappings count
        buf.extend(_pack_string("txDiffuse"))
        buf.extend(struct.pack("<I", 0))  # sampler slot
        buf.extend(_pack_string(mat["texture"]))

    # Pre-extract mesh chunks so we know exact child counts before writing TrackRoot.
    prepared_meshes: list[tuple[str, list[dict[str, Any]]]] = []
    exported_mesh_names: list[str] = []
    for obj in mesh_objects:
        mat_id = _resolve_material_index(obj, mat_index_by_name)
        chunks = _extract_mesh_chunks(obj, mat_id)
        if not chunks:
            continue
        prepared_meshes.append((obj.name, chunks))
        if len(chunks) == 1:
            exported_mesh_names.append(obj.name)
        else:
            for c_idx in range(len(chunks)):
                exported_mesh_names.append(f"{obj.name}_SUB{c_idx}")

    exported_empty_names = [obj.name for obj in empty_objects]

    # 4. Scene Graph Nodes Block (recursive pre-order starting from TrackRoot)
    root_child_count = len(prepared_meshes) + len(empty_objects)
    _serialize_dummy_node(buf, "TrackRoot", _identity_mat4(), root_child_count, active=True)

    for obj_name, chunks in prepared_meshes:
        if len(chunks) == 1:
            _serialize_mesh_node(buf, obj_name, chunks[0])
        else:
            _serialize_dummy_node(buf, obj_name, _identity_mat4(), len(chunks), active=True)
            for c_idx, chunk in enumerate(chunks):
                _serialize_mesh_node(buf, f"{obj_name}_SUB{c_idx}", chunk)

    for obj in empty_objects:
        transform_ac = _convert_matrix(obj.matrix_world)
        _serialize_dummy_node(buf, obj.name, transform_ac, 0, active=True)

    out_path.write_bytes(bytes(buf))
    size_bytes = out_path.stat().st_size

    return {
        "kn5_path": str(out_path),
        "size_bytes": size_bytes,
        "texture_count": len(texture_order),
        "material_count": len(materials),
        "mesh_count": len(exported_mesh_names),
        "empty_count": len(exported_empty_names),
        "meshes": exported_mesh_names,
        "empties": exported_empty_names,
        "ortho_embedded": ortho_embedded,
    }


# ---------------------------------------------------------------------------
# Pure-Python KN5 v5 validator (no Blender dependency)
# ---------------------------------------------------------------------------


class _BinaryReader:
    """Bounds-checked little-endian binary reader."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._size = len(data)
        self.offset = 0

    def _ensure(self, count: int) -> None:
        if count < 0 or self.offset + count > self._size:
            raise ValueError(
                f"Unexpected EOF at offset {self.offset}: need {count} bytes, file size is {self._size}."
            )

    def read_bytes(self, count: int) -> bytes:
        self._ensure(count)
        start = self.offset
        self.offset += count
        return self._data[start : self.offset]

    def read_unpack(self, fmt: str) -> tuple[Any, ...]:
        size = struct.calcsize(fmt)
        raw = self.read_bytes(size)
        return struct.unpack(fmt, raw)

    def read_string(self) -> str:
        (length,) = self.read_unpack("<I")
        raw = self.read_bytes(length)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 string at offset {self.offset - length}: {exc}") from exc

    def read_blob(self) -> bytes:
        (length,) = self.read_unpack("<I")
        return self.read_bytes(length)


def validate_kn5_file(path: str | Path) -> dict[str, Any]:
    """Validate a binary KN5 v5 file strictly from byte 0 to exact EOF.

    Pure-Python (zero Blender or third-party dependencies). Raises ``ValueError``
    on any structural, integrity, or trailing-byte mismatch.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"KN5 file not found: {file_path}")

    data = file_path.read_bytes()
    file_size = len(data)
    if file_size < 10:
        raise ValueError(f"KN5 file too small ({file_size} bytes).")

    reader = _BinaryReader(data)

    # 1. Header
    magic = reader.read_bytes(6)
    if magic != KN5_MAGIC:
        raise ValueError(f"Invalid KN5 magic bytes: {magic!r} (expected {KN5_MAGIC!r}).")

    (version,) = reader.read_unpack("<I")
    if version != KN5_VERSION:
        raise ValueError(f"Unsupported KN5 version: {version} (expected {KN5_VERSION}).")

    # 2. Textures Block
    (tex_count,) = reader.read_unpack("<i")
    if tex_count < 0:
        raise ValueError(f"Negative texture count: {tex_count}.")
    textures: list[dict[str, Any]] = []
    texture_names: set[str] = set()
    for i in range(tex_count):
        (is_active,) = reader.read_unpack("<i")
        tex_name = reader.read_string()
        if not tex_name:
            raise ValueError(f"Texture {i} has an empty filename.")
        blob = reader.read_blob()
        if not blob.startswith(PNG_MAGIC):
            raise ValueError(f"Texture '{tex_name}' blob does not start with valid PNG magic bytes.")
        if b"IEND" not in blob:
            raise ValueError(f"Texture '{tex_name}' blob is missing PNG IEND chunk.")
        texture_names.add(tex_name)
        textures.append(
            {
                "name": tex_name,
                "is_active": bool(is_active),
                "size_bytes": len(blob),
            }
        )

    # 3. Materials Block
    (mat_count,) = reader.read_unpack("<i")
    if mat_count < 0:
        raise ValueError(f"Negative material count: {mat_count}.")
    materials: list[dict[str, Any]] = []
    for i in range(mat_count):
        mat_name = reader.read_string()
        shader_name = reader.read_string()
        if not shader_name:
            raise ValueError(f"Material '{mat_name}' has an empty shader name.")
        (blend_mode,) = reader.read_unpack("<B")
        (alpha_tested,) = reader.read_unpack("<?")
        (depth_mode,) = reader.read_unpack("<i")
        (prop_count,) = reader.read_unpack("<I")
        props: list[str] = []
        prop_values: dict[str, float] = {}
        for _ in range(prop_count):
            prop_name = reader.read_string()
            vals = reader.read_unpack("<10f")  # valueA (1) + valueB (2) + valueC (3) + valueD (4)
            props.append(prop_name)
            prop_values[prop_name] = float(vals[0])
        (mapping_count,) = reader.read_unpack("<I")
        mappings: list[dict[str, Any]] = []
        for _ in range(mapping_count):
            slot_name = reader.read_string()
            (tex_slot,) = reader.read_unpack("<I")
            tex_ref = reader.read_string()
            if tex_ref not in texture_names:
                raise ValueError(
                    f"Material '{mat_name}' references missing texture '{tex_ref}'."
                )
            mappings.append({"slot": slot_name, "index": tex_slot, "texture": tex_ref})
        materials.append(
            {
                "index": i,
                "name": mat_name,
                "shader": shader_name,
                "blend_mode": blend_mode,
                "alpha_tested": bool(alpha_tested),
                "depth_mode": depth_mode,
                "properties": props,
                "property_values": prop_values,
                "mappings": mappings,
            }
        )

    # 4. Scene Graph Nodes Block
    meshes: list[dict[str, Any]] = []
    dummies: dict[str, dict[str, Any]] = {}
    total_vertices = 0
    total_triangles = 0

    def _read_node() -> None:
        nonlocal total_vertices, total_triangles
        (node_class,) = reader.read_unpack("<I")
        node_name = reader.read_string()
        (child_count,) = reader.read_unpack("<I")

        if node_class == NODE_CLASS_DUMMY:
            (active,) = reader.read_unpack("<?")
            flat_mat = reader.read_unpack("<16f")
            # Undo transpose written during serialization -> mat[row][col].
            mat4 = [[0.0] * 4 for _ in range(4)]
            for row in range(4):
                for col in range(4):
                    val = float(flat_mat[row * 4 + col])
                    if not math.isfinite(val):
                        raise ValueError(f"Dummy '{node_name}' has non-finite transform value.")
                    mat4[col][row] = val
            dummies[node_name] = {
                "active": bool(active),
                "child_count": child_count,
                "transform": mat4,
            }
            for _ in range(child_count):
                _read_node()
        elif node_class == NODE_CLASS_MESH:
            if child_count != 0:
                raise ValueError(f"Mesh '{node_name}' must have 0 children (got {child_count}).")
            active, cast_shadows, is_visible, is_transparent = reader.read_unpack("<4?")
            (vert_count,) = reader.read_unpack("<I")
            if vert_count > MAX_VERTICES_PER_MESH:
                raise ValueError(
                    f"Mesh '{node_name}' exceeds max vertex count ({vert_count} > {MAX_VERTICES_PER_MESH})."
                )
            for v_i in range(vert_count):
                vals = reader.read_unpack("<11f")
                for fval in vals:
                    if not math.isfinite(fval):
                        raise ValueError(
                            f"Mesh '{node_name}' vertex {v_i} contains non-finite float."
                        )
                nx, ny, nz = vals[3], vals[4], vals[5]
                n_len = math.sqrt(nx * nx + ny * ny + nz * nz)
                if n_len < 1e-6:
                    raise ValueError(
                        f"Mesh '{node_name}' vertex {v_i} has zero-length normal."
                    )

            (index_count,) = reader.read_unpack("<I")
            if index_count % 3 != 0:
                raise ValueError(
                    f"Mesh '{node_name}' index count ({index_count}) is not divisible by 3."
                )
            if index_count > 0:
                indices = reader.read_unpack(f"<{index_count}H")
                for idx in indices:
                    if idx >= vert_count:
                        raise ValueError(
                            f"Mesh '{node_name}' index {idx} out of range for {vert_count} vertices."
                        )

            (mat_id,) = reader.read_unpack("<I")
            if mat_count > 0 and mat_id >= mat_count:
                raise ValueError(
                    f"Mesh '{node_name}' references invalid material_id {mat_id} (count={mat_count})."
                )
            (layer,) = reader.read_unpack("<I")
            lod_in, lod_out = reader.read_unpack("<ff")
            cx, cy, cz, radius = reader.read_unpack("<4f")
            (is_renderable,) = reader.read_unpack("<?")

            tri_count = index_count // 3
            total_vertices += vert_count
            total_triangles += tri_count
            meshes.append(
                {
                    "name": node_name,
                    "active": bool(active),
                    "cast_shadows": bool(cast_shadows),
                    "is_visible": bool(is_visible),
                    "is_transparent": bool(is_transparent),
                    "is_renderable": bool(is_renderable),
                    "vertex_count": vert_count,
                    "index_count": index_count,
                    "triangle_count": tri_count,
                    "material_id": mat_id,
                    "layer": layer,
                    "lod_in": lod_in,
                    "lod_out": lod_out,
                    "bounding_sphere": (cx, cy, cz, radius),
                }
            )
        else:
            raise ValueError(f"Unknown KN5 node class {node_class} for node '{node_name}'.")

    _read_node()

    if reader.offset != file_size:
        raise ValueError(
            f"KN5 trailing bytes detected: consumed {reader.offset} bytes of {file_size} total."
        )

    return {
        "valid": True,
        "version": version,
        "file_size": file_size,
        "bytes_consumed": reader.offset,
        "textures": textures,
        "materials": materials,
        "meshes": meshes,
        "dummies": dummies,
        "total_vertices": total_vertices,
        "total_triangles": total_triangles,
    }
