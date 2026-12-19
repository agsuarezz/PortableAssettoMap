"""Assetto Corsa / Content Manager track packager.

Produces a ready-to-import ZIP archive structured under
``content/tracks/<slug>/`` with forward-slash archive paths, generated map and
UI imagery (Pillow), AC configuration INIs, ``ui_track.json``, optional direct
``.kn5`` + ``models.ini``, optional ``.fbx`` mesh, and Spanish instructions.
"""

from __future__ import annotations

import io
import json
import math
import re
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def _safe_slug(slug: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (slug or "track").lower()).strip("_")
    return cleaned or "track"


def _normalize_arc_path(path: str) -> str:
    """Force POSIX forward slashes and strip redundant leading slashes."""
    normalized = path.replace("\\", "/").strip("/")
    return re.sub(r"/+", "/", normalized)


def _image_to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _load_font(size: int) -> ImageFont.ImageFont:
    """Load a clean sans-serif font when available, falling back to Pillow default."""
    candidates = ("arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf")
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _extract_ac_xz(points: list[dict[str, Any]]) -> tuple[list[float], list[float], list[float], list[float]]:
    """Convert local track points (x=East, y=North, z=Up) to AC (X, Z) coords.

    Matches Blender FBX export with axis_forward='-Z', axis_up='Y':
    AC X = x, AC Y (height) = z, AC Z = -y.
    """
    xs: list[float] = []
    zs: list[float] = []
    elevs: list[float] = []
    dists: list[float] = []

    cum_dist = 0.0
    for idx, p in enumerate(points):
        x = float(p["x"])
        y = float(p["y"])
        z = float(p.get("z", 0.0))
        if idx > 0:
            prev = points[idx - 1]
            cum_dist += math.hypot(x - float(prev["x"]), y - float(prev["y"]))
        d = float(p.get("distance", cum_dist))
        xs.append(x)
        zs.append(-y)
        elevs.append(z)
        dists.append(d)

    return xs, zs, elevs, dists


def _extract_roundabout_rings_ac_xz(
    roundabouts: list[dict[str, Any]] | None,
) -> tuple[list[list[tuple[float, float]]], list[float], list[float]]:
    """Convert roundabout rings to AC (X, Z) polylines and collect bound coordinates."""
    if not isinstance(roundabouts, list):
        return [], [], []

    rings: list[list[tuple[float, float]]] = []
    bound_xs: list[float] = []
    bound_zs: list[float] = []

    for rb in roundabouts:
        if not isinstance(rb, dict):
            continue
        raw_ring = rb.get("ring_points")
        ring_ac: list[tuple[float, float]] = []
        if isinstance(raw_ring, list) and len(raw_ring) >= 3:
            for pt in raw_ring:
                if isinstance(pt, dict):
                    rx = float(pt["x"])
                    ry = float(pt["y"])
                elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    rx = float(pt[0])
                    ry = float(pt[1])
                else:
                    continue
                ring_ac.append((rx, -ry))
            if ring_ac and ring_ac[0] != ring_ac[-1]:
                ring_ac.append(ring_ac[0])
        elif "center_x" in rb and "center_y" in rb:
            cx = float(rb["center_x"])
            cy = float(rb["center_y"])
            radius = float(rb.get("radius", 12.0))
            segs = 36
            for s in range(segs + 1):
                ang = (s / float(segs)) * 2.0 * math.pi
                ring_ac.append((cx + radius * math.cos(ang), -(cy + radius * math.sin(ang))))

        if ring_ac:
            rings.append(ring_ac)
            for rx, rz in ring_ac:
                bound_xs.append(rx)
                bound_zs.append(rz)

        # Ensure bounds include the full outer radius of the roundabout asphalt.
        if "center_x" in rb and "center_y" in rb:
            cx = float(rb["center_x"])
            cy = float(rb["center_y"])
            radius = float(rb.get("radius", 12.0))
            rb_width = float(rb.get("road_width", 7.0))
            outer_r = float(rb.get("outer_radius", radius + rb_width * 0.5))
            bound_xs.extend((cx - outer_r, cx + outer_r))
            bound_zs.extend((-cy - outer_r, -cy + outer_r))

    return rings, bound_xs, bound_zs


def _render_map_and_ini(
    points: list[dict[str, Any]],
    roundabouts: list[dict[str, Any]] | None = None,
) -> tuple[bytes, str]:
    """Generate top-down track map.png and matching data/map.ini."""
    xs, zs, _, _ = _extract_ac_xz(points)
    rb_rings, rb_xs, rb_zs = _extract_roundabout_rings_ac_xz(roundabouts)
    all_xs = xs + rb_xs
    all_zs = zs + rb_zs
    min_x, max_x = min(all_xs), max(all_xs)
    min_z, max_z = min(all_zs), max(all_zs)
    span_x = max(max_x - min_x, 1.0)
    span_z = max(max_z - min_z, 1.0)

    max_size = 1024
    margin = 48
    inner_max = max_size - 2 * margin
    scale_factor = max(span_x, span_z) / float(inner_max)

    width = max(int(math.ceil(span_x / scale_factor)) + 2 * margin, 256)
    height = max(int(math.ceil(span_z / scale_factor)) + 2 * margin, 256)
    width = min(width, max_size)
    height = min(height, max_size)

    # Offsets satisfy AC convention: pixel_x = (ac_x + X_OFFSET) / SCALE_FACTOR
    x_offset = -min_x + ((width - (span_x / scale_factor)) * 0.5) * scale_factor
    z_offset = -min_z + ((height - (span_z / scale_factor)) * 0.5) * scale_factor

    def _to_px(x: float, z: float) -> tuple[float, float]:
        return ((x + x_offset) / scale_factor, (z + z_offset) / scale_factor)

    coords = [_to_px(x, z) for x, z in zip(xs, zs)]
    rb_px_rings = [[_to_px(rx, rz) for rx, rz in ring] for ring in rb_rings]

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    for ring_px in rb_px_rings:
        draw.line(ring_px, fill=(10, 12, 16, 175), width=14, joint="curve")
    if len(coords) >= 2:
        draw.line(coords, fill=(10, 12, 16, 175), width=16, joint="curve")

    for ring_px in rb_px_rings:
        draw.line(ring_px, fill=(248, 250, 252, 255), width=7, joint="curve")
    if len(coords) >= 2:
        draw.line(coords, fill=(248, 250, 252, 255), width=8, joint="curve")
        # Subtle start/finish markers (green start, red finish).
        sx, sy = coords[0]
        fx, fy = coords[-1]
        draw.ellipse((sx - 8, sy - 8, sx + 8, sy + 8), fill=(34, 197, 94, 255))
        draw.ellipse((fx - 8, fy - 8, fx + 8, fy + 8), fill=(239, 68, 68, 255))

    map_ini = (
        "[PARAMETERS]\n"
        f"WIDTH={width}\n"
        f"HEIGHT={height}\n"
        f"MARGIN={margin}\n"
        f"SCALE_FACTOR={scale_factor:.6f}\n"
        f"MAX_SIZE={max_size}\n"
        f"X_OFFSET={x_offset:.4f}\n"
        f"Z_OFFSET={z_offset:.4f}\n"
        "DRAWING_SIZE=10\n"
    )
    return _image_to_png_bytes(img), map_ini


def _render_outline_png(
    points: list[dict[str, Any]],
    roundabouts: list[dict[str, Any]] | None = None,
    size: int = 512,
) -> bytes:
    """Generate crisp white track outline (including roundabouts) on transparent canvas."""
    xs, zs, _, _ = _extract_ac_xz(points)
    rb_rings, rb_xs, rb_zs = _extract_roundabout_rings_ac_xz(roundabouts)
    all_xs = xs + rb_xs
    all_zs = zs + rb_zs
    min_x, max_x = min(all_xs), max(all_xs)
    min_z, max_z = min(all_zs), max(all_zs)
    span_x = max(max_x - min_x, 1.0)
    span_z = max(max_z - min_z, 1.0)

    pad = 48
    scale = (size - 2 * pad) / max(span_x, span_z)
    offset_x = (size - span_x * scale) * 0.5
    offset_y = (size - span_z * scale) * 0.5

    def _to_px(x: float, z: float) -> tuple[float, float]:
        return (offset_x + (x - min_x) * scale, offset_y + (z - min_z) * scale)

    coords = [_to_px(x, z) for x, z in zip(xs, zs)]
    rb_px_rings = [[_to_px(rx, rz) for rx, rz in ring] for ring in rb_rings]

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for ring_px in rb_px_rings:
        draw.line(ring_px, fill=(255, 255, 255, 255), width=8, joint="curve")
    if len(coords) >= 2:
        draw.line(coords, fill=(255, 255, 255, 255), width=10, joint="curve")
    return _image_to_png_bytes(img)


def _extract_v3_metadata(track_spec: dict[str, Any]) -> dict[str, Any]:
    """Extract optional V3 elevation, orthophoto, and scenery counts safely."""
    stats = track_spec.get("stats") or {}
    scenery = track_spec.get("scenery") or {}
    elev_src = str(track_spec.get("elevation_source") or stats.get("elevation_source") or "").strip()
    ortho_src = str(track_spec.get("ortho_source") or stats.get("ortho_source") or "").strip()
    lidar_src = str(track_spec.get("lidar_source") or stats.get("lidar_source") or "").strip()
    lidar_points = int(stats.get("lidar_point_count") or stats.get("lidar_points") or 0)
    building_src = str(
        track_spec.get("building_source")
        or stats.get("building_source")
        or scenery.get("building_source")
        or ""
    ).strip()
    building_count = int(
        stats.get("building_count")
        if stats.get("building_count") is not None
        else len(scenery.get("buildings") or [])
    )
    tree_count = int(
        stats.get("tree_count")
        if stats.get("tree_count") is not None
        else len(scenery.get("trees") or [])
    )
    return {
        "elevation_source": elev_src,
        "ortho_source": ortho_src,
        "lidar_source": lidar_src,
        "lidar_points": max(0, lidar_points),
        "building_source": building_src,
        "building_count": max(0, building_count),
        "tree_count": max(0, tree_count),
    }


def _format_source_label(code: str) -> str:
    labels = {
        "ign_mdt05": "IGN MDT05 (5m)",
        "ign_pnoa_lidar": "IGN PNOA-LiDAR",
        "pnoa_lidar": "IGN PNOA-LiDAR",
        "eudem25m": "EU-DEM (25m)",
        "open_meteo": "Open-Meteo",
        "open_elevation": "Open-Elevation",
        "offline_demo": "Demo offline",
        "fallback": "Fallback",
        "ign_pnoa": "IGN PNOA",
        "esri_world_imagery": "Esri Satélite",
        "procedural": "Procedural",
        "catastro_es": "Catastro España",
        "overpass": "OpenStreetMap",
    }
    return labels.get(code, code)


def _render_preview_png(track_spec: dict[str, Any], has_kn5: bool = False) -> bytes:
    """Generate a clean 1022x575 Content Manager preview card."""
    width, height = 1022, 575
    img = Image.new("RGBA", (width, height), (14, 18, 26, 255))
    draw = ImageDraw.Draw(img)

    # Vertical dark motorsport gradient backdrop.
    for row in range(height):
        t = row / float(height - 1)
        r = int(12 + 12 * t)
        g = int(16 + 18 * t)
        b = int(24 + 24 * t)
        draw.line([(0, row), (width, row)], fill=(r, g, b, 255))

    # Subtle accent bar at top.
    draw.rectangle((0, 0, width, 6), fill=(239, 68, 68, 255))

    points = track_spec.get("points") or [{"x": 0.0, "y": 0.0, "z": 0.0, "distance": 0.0}]
    roundabouts = track_spec.get("roundabouts") or []
    xs, zs, elevs, dists = _extract_ac_xz(points)
    rb_rings, rb_xs, rb_zs = _extract_roundabout_rings_ac_xz(roundabouts)

    # Left panel: route silhouette.
    map_box = (48, 96, 560, 444)
    draw.rounded_rectangle(map_box, radius=14, fill=(22, 29, 41, 220), outline=(51, 65, 85, 255), width=2)
    all_xs = xs + rb_xs
    all_zs = zs + rb_zs
    min_x, max_x = min(all_xs), max(all_xs)
    min_z, max_z = min(all_zs), max(all_zs)
    span_x = max(max_x - min_x, 1.0)
    span_z = max(max_z - min_z, 1.0)
    box_w = map_box[2] - map_box[0] - 56
    box_h = map_box[3] - map_box[1] - 56
    scale = min(box_w / span_x, box_h / span_z)
    ox = map_box[0] + 28 + (box_w - span_x * scale) * 0.5
    oy = map_box[1] + 28 + (box_h - span_z * scale) * 0.5

    def _to_px(x: float, z: float) -> tuple[float, float]:
        return (ox + (x - min_x) * scale, oy + (z - min_z) * scale)

    coords = [_to_px(x, z) for x, z in zip(xs, zs)]
    rb_px_rings = [[_to_px(rx, rz) for rx, rz in ring] for ring in rb_rings]

    for ring_px in rb_px_rings:
        draw.line(ring_px, fill=(248, 113, 113, 95), width=10, joint="curve")
    if len(coords) >= 2:
        draw.line(coords, fill=(248, 113, 113, 95), width=12, joint="curve")

    for ring_px in rb_px_rings:
        draw.line(ring_px, fill=(248, 250, 252, 255), width=4, joint="curve")
    if len(coords) >= 2:
        draw.line(coords, fill=(248, 250, 252, 255), width=5, joint="curve")
        sx, sy = coords[0]
        fx, fy = coords[-1]
        draw.ellipse((sx - 6, sy - 6, sx + 6, sy + 6), fill=(34, 197, 94, 255))
        draw.ellipse((fx - 6, fy - 6, fx + 6, fy + 6), fill=(239, 68, 68, 255))

    # Right panel: elevation profile mini-graph.
    elev_box = (590, 96, 974, 300)
    draw.rounded_rectangle(elev_box, radius=14, fill=(22, 29, 41, 220), outline=(51, 65, 85, 255), width=2)
    min_e, max_e = min(elevs), max(elevs)
    span_e = max(max_e - min_e, 1.0)
    max_d = max(dists[-1] - dists[0], 1.0)
    gx0, gy0, gx1, gy1 = elev_box[0] + 24, elev_box[1] + 40, elev_box[2] - 24, elev_box[3] - 26
    gw = gx1 - gx0
    gh = gy1 - gy0

    profile_pts = [
        (gx0 + ((d - dists[0]) / max_d) * gw, gy1 - ((e - min_e) / span_e) * gh)
        for d, e in zip(dists, elevs)
    ]
    if len(profile_pts) >= 2:
        poly = [(gx0, gy1)] + profile_pts + [(gx1, gy1)]
        draw.polygon(poly, fill=(56, 189, 248, 55))
        draw.line(profile_pts, fill=(56, 189, 248, 255), width=3)

    # Typography and stats.
    font_title = _load_font(34)
    font_sub = _load_font(18)
    font_label = _load_font(16)
    font_val = _load_font(24)

    name = str(track_spec.get("name") or "Tramo generado")
    stats = track_spec.get("stats") or {}
    origin = track_spec.get("origin") or {}
    length_m = float(stats.get("length_m", max_d))
    gain_m = float(stats.get("elevation_gain_m", 0.0))
    max_grade = float(stats.get("max_grade_pct", 0.0))
    road_width = float(track_spec.get("road_width", 7.0))

    draw.text((48, 30), name[:46], fill=(248, 250, 252, 255), font=font_title)
    draw.text((gx0, elev_box[1] + 12), "PERFIL DE ELEVACIÓN", fill=(148, 163, 184, 255), font=font_label)

    # Stats card.
    stats_box = (590, 320, 974, 444)
    draw.rounded_rectangle(stats_box, radius=14, fill=(22, 29, 41, 220), outline=(51, 65, 85, 255), width=2)
    draw.text((614, 338), "LONGITUD", fill=(148, 163, 184, 255), font=font_label)
    draw.text((614, 360), f"{length_m / 1000.0:.2f} km", fill=(248, 250, 252, 255), font=font_val)
    draw.text((800, 338), "DESNIVEL +", fill=(148, 163, 184, 255), font=font_label)
    draw.text((800, 360), f"{gain_m:.0f} m", fill=(248, 250, 252, 255), font=font_val)
    draw.text((614, 398), f"Pendiente máx.: {max_grade:.1f}%", fill=(203, 213, 225, 255), font=font_label)
    draw.text((800, 398), f"Ancho: {road_width:.1f} m", fill=(203, 213, 225, 255), font=font_label)

    # Footer metadata.
    lat = float(origin.get("lat", 0.0))
    lon = float(origin.get("lon", 0.0))
    v3_meta = _extract_v3_metadata(track_spec)
    status_label = (
        "Listo para Content Manager (.kn5)"
        if has_kn5
        else "Generado para Assetto Corsa / ksEditor"
    )
    footer = f"Point-to-Point  |  Coords: {lat:.4f}, {lon:.4f}  |  {status_label}"
    draw.text((48, 482), footer, fill=(148, 163, 184, 255), font=font_sub)

    sub_parts: list[str] = []
    if v3_meta["elevation_source"]:
        sub_parts.append(f"Elevación: {_format_source_label(v3_meta['elevation_source'])}")
    if v3_meta["ortho_source"]:
        sub_parts.append(f"Ortofoto: {_format_source_label(v3_meta['ortho_source'])}")
    if v3_meta["building_count"] > 0 or v3_meta["tree_count"] > 0:
        sub_parts.append(
            f"Escenario: {v3_meta['building_count']} edificios, {v3_meta['tree_count']} árboles"
        )
    if sub_parts:
        draw.text((48, 514), "  |  ".join(sub_parts), fill=(100, 116, 139, 255), font=font_label)

    return _image_to_png_bytes(img)


def _tileable_value_noise_np(
    size: int,
    period: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Generate a seamless periodic 2D smoothstep value-noise field in [0.0, 1.0]."""
    grid = rng.random((period, period), dtype=np.float32)
    coords = (np.arange(size, dtype=np.float32) * float(period)) / float(size)
    idx0 = np.floor(coords).astype(np.int32) % period
    idx1 = (idx0 + 1) % period
    t = coords - np.floor(coords)
    s = t * t * (3.0 - 2.0 * t)

    sx = s[None, :]
    sy = s[:, None]

    g00 = grid[idx0[:, None], idx0[None, :]]
    g10 = grid[idx0[:, None], idx1[None, :]]
    g01 = grid[idx1[:, None], idx0[None, :]]
    g11 = grid[idx1[:, None], idx1[None, :]]

    nx0 = g00 + (g10 - g00) * sx
    nx1 = g01 + (g11 - g01) * sx
    return (nx0 + (nx1 - nx0) * sy).astype(np.float32)


def _height_to_normal_png(height: np.ndarray, strength: float) -> bytes:
    """Convert a periodic 2D heightfield in [0, 1] into a seamless tangent-space normal map PNG."""
    h = np.asarray(height, dtype=np.float32)
    dx = (np.roll(h, -1, axis=1) - np.roll(h, 1, axis=1)) * (0.5 * strength)
    dy = (np.roll(h, -1, axis=0) - np.roll(h, 1, axis=0)) * (0.5 * strength)
    nx = -dx
    ny = -dy
    nz = np.ones_like(h, dtype=np.float32)
    inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz)
    rgb = np.stack((nx * inv_len, ny * inv_len, nz * inv_len), axis=-1)
    rgb_u8 = np.clip((rgb * 0.5 + 0.5) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
    return _image_to_png_bytes(Image.fromarray(rgb_u8, mode="RGB"))


def _generate_terrain_detail_and_normal_pngs(size: int = 512) -> tuple[bytes, bytes]:
    """Generate seamless 512x512 rocky soil/earth detail RGB PNG and matching normal map PNG."""
    rng = np.random.default_rng(202605)
    n8 = _tileable_value_noise_np(size, 8, rng)
    n16 = _tileable_value_noise_np(size, 16, rng)
    n32 = _tileable_value_noise_np(size, 32, rng)
    n64 = _tileable_value_noise_np(size, 64, rng)
    n128 = _tileable_value_noise_np(size, 128, rng)
    fine = rng.random((size, size), dtype=np.float32)

    height = (
        0.24 * n8
        + 0.22 * n16
        + 0.20 * n32
        + 0.16 * n64
        + 0.10 * n128
        + 0.08 * fine
    )
    # Enhance pebble/gravel relief deterministically while staying in [0, 1].
    pebble = (fine > 0.93).astype(np.float32) * 0.14 - (fine < 0.06).astype(np.float32) * 0.10
    height = np.clip(height + pebble, 0.0, 1.0)

    # Balanced neutral-earthy rocky soil albedo tuned for ksPerPixelMultiMap (140x tiling).
    micro = (fine - 0.5) * 20.0
    rock_mask = (n32 * 0.55 + n64 * 0.45)
    r = 114.0 + height * 58.0 + rock_mask * 12.0 + micro
    g = 112.0 + height * 54.0 + rock_mask * 9.0 + micro * 0.95
    b = 98.0 + height * 46.0 + rock_mask * 6.0 + micro * 0.85

    rgb = np.stack((r, g, b), axis=-1)
    rgb_u8 = np.clip(rgb + 0.5, 0.0, 255.0).astype(np.uint8)
    detail_png = _image_to_png_bytes(Image.fromarray(rgb_u8, mode="RGB"))
    normal_png = _height_to_normal_png(height, strength=5.0)
    return detail_png, normal_png


def _generate_asphalt_normal_png(size: int = 512) -> bytes:
    """Generate seamless 512x512 asphalt aggregate tangent-space normal map PNG."""
    rng = np.random.default_rng(202607)
    macro = _tileable_value_noise_np(size, 16, rng)
    mid = _tileable_value_noise_np(size, 64, rng)
    chips = _tileable_value_noise_np(size, 128, rng)
    grit = rng.random((size, size), dtype=np.float32)
    height = np.clip(0.12 * macro + 0.22 * mid + 0.30 * chips + 0.36 * grit, 0.0, 1.0)
    return _height_to_normal_png(height, strength=6.5)


def _build_csp_ext_config_ini() -> str:
    """Build Custom Shaders Patch extension/ext_config.ini for Assetto Corsa.

    Uses CSP's native ``PROP_N = name, value`` syntax and keeps matte
    ``ksPerPixel`` on ``GRASS_terrain`` (avoiding missing-``txMaps`` specular
    whiteout that occurs when forcing ``ksPerPixelMultiMap`` without a map).
    """
    return (
        "[INCLUDE: common/materials_track.ini]\n"
        "\n"
        "[SHADER_REPLACEMENT_0]\n"
        "MATERIALS = GRASS_terrain\n"
        "SHADER = ksPerPixel\n"
        "PROP_0 = ksAmbient, 0.14\n"
        "PROP_1 = ksDiffuse, 0.18\n"
        "PROP_2 = ksSpecular, 0.0\n"
        "PROP_3 = ksSpecularEXP, 1.0\n"
        "PROP_4 = ksEmissive, 0.0\n"
        "\n"
        "[SHADER_REPLACEMENT_1]\n"
        "MATERIALS = ROAD_asphalt, ROAD_roundabout, ROAD_asphalt_1lane, ROAD_asphalt_3lane, ROAD_asphalt_4lane\n"
        "SHADER = ksPerPixel\n"
        "PROP_0 = ksAmbient, 0.16\n"
        "PROP_1 = ksDiffuse, 0.24\n"
        "PROP_2 = ksSpecular, 0.04\n"
        "PROP_3 = ksSpecularEXP, 14.0\n"
        "RESOURCE_0 = txNormal\n"
        "RESOURCE_FILE_0 = asphalt_nm.png\n"
        "\n"
        "[SHADER_REPLACEMENT_2]\n"
        "MATERIALS = BUILDING_wall, BUILDING_wall_warm, BUILDING_wall_ind, BUILDING_roof, BUILDING_roof_tile, BUILDING_roof_ind\n"
        "SHADER = ksPerPixel\n"
        "PROP_0 = ksAmbient, 0.14\n"
        "PROP_1 = ksDiffuse, 0.20\n"
        "PROP_2 = ksSpecular, 0.01\n"
        "PROP_3 = ksSpecularEXP, 6.0\n"
        "\n"
        "[SHADER_REPLACEMENT_3]\n"
        "MATERIALS = LAMP_metal\n"
        "SHADER = ksPerPixel\n"
        "PROP_0 = ksAmbient, 0.10\n"
        "PROP_1 = ksDiffuse, 0.16\n"
        "PROP_2 = ksSpecular, 0.05\n"
        "PROP_3 = ksSpecularEXP, 20.0\n"
        "\n"
        "[GRASS_FX]\n"
        "GRASS_MATERIALS = GRASS_terrain, GRASS_island\n"
        "OCCLUDING_MATERIALS = ROAD_asphalt, ROAD_roundabout, ROAD_asphalt_1lane, ROAD_asphalt_3lane, ROAD_asphalt_4lane, GRAVEL_shoulder, KERB_roundabout, BUILDING_wall, BUILDING_wall_warm, BUILDING_wall_ind\n"
        "TRIM_PERIOD = 365\n"
        "MASK_MAIN_THRESHOLD = 0.12\n"
        "SHAPE_SIZE = 1.0, 1.8\n"
        "SHAPE_TIDY = 0.45\n"
        "SHAPE_CUT = 0.10\n"
        "\n"
        "[LIGHT_SERIES_0]\n"
        "MESHES = LAMP_posts\n"
        "COLOR = 255, 204, 140, 0.9\n"
        "RANGE = 22\n"
        "SPOT = 130\n"
        "OFFSET = 0, -0.3, 0\n"
        "DIRECTION = 0, -1, 0\n"
        "FADE_AT = 450\n"
        "FADE_SMOOTH = 80\n"
        "CONDITION = NIGHT_SMOOTH\n"
        "ACTIVE = 1\n"
        "\n"
        "[RAIN_FX]\n"
        "PUDDLES_MATERIALS = ROAD_asphalt, ROAD_roundabout, ROAD_asphalt_1lane, ROAD_asphalt_3lane, ROAD_asphalt_4lane\n"
        "SOAKING_MATERIALS = GRASS_terrain, GRASS_island, GRAVEL_shoulder, KERB_roundabout\n"
        "ROUGH_MATERIALS = BUILDING_wall, BUILDING_wall_warm, BUILDING_wall_ind, BUILDING_roof, BUILDING_roof_tile, BUILDING_roof_ind, TREE_foliage, TREE_bark\n"
    )


def _build_models_ini(slug: str) -> str:
    """Build valid Assetto Corsa models.ini pointing to the exported KN5 file."""
    return (
        "[MODEL_0]\n"
        f"FILE={slug}.kn5\n"
        "POSITION=0,0,0\n"
        "ROTATION=0,0,0\n"
    )


def _build_surfaces_ini() -> str:
    """Build valid Assetto Corsa data/surfaces.ini matching 1ROAD_, 1GRASS_, 1KERB_, 1GRAVEL_, and 1WALL_."""
    return (
        "[SURFACE_0]\n"
        "KEY=ROAD\n"
        "FRICTION=0.98\n"
        "DAMPING=0\n"
        "WAV=asphalt.wav\n"
        "WAV_PITCH=0\n"
        "FF_EFFECT=0\n"
        "DIRT_ADDITIVE=0\n"
        "BLACK_FLAG_TIME=0\n"
        "IS_VALID_TRACK=1\n"
        "SIN_HEIGHT=0\n"
        "SIN_LENGTH=0\n"
        "IS_PITLANE=0\n"
        "VIBRATION_GAIN=0\n"
        "VIBRATION_LENGTH=0\n"
        "\n"
        "[SURFACE_1]\n"
        "KEY=GRASS\n"
        "FRICTION=0.60\n"
        "DAMPING=0.02\n"
        "WAV=grass.wav\n"
        "WAV_PITCH=0\n"
        "FF_EFFECT=1\n"
        "DIRT_ADDITIVE=1\n"
        "BLACK_FLAG_TIME=0\n"
        "IS_VALID_TRACK=0\n"
        "SIN_HEIGHT=0.03\n"
        "SIN_LENGTH=0.5\n"
        "IS_PITLANE=0\n"
        "VIBRATION_GAIN=0.4\n"
        "VIBRATION_LENGTH=0.6\n"
        "\n"
        "[SURFACE_2]\n"
        "KEY=KERB\n"
        "FRICTION=0.92\n"
        "DAMPING=0\n"
        "WAV=kerb.wav\n"
        "WAV_PITCH=0\n"
        "FF_EFFECT=1\n"
        "DIRT_ADDITIVE=0\n"
        "BLACK_FLAG_TIME=0\n"
        "IS_VALID_TRACK=1\n"
        "SIN_HEIGHT=0.02\n"
        "SIN_LENGTH=0.3\n"
        "IS_PITLANE=0\n"
        "VIBRATION_GAIN=0.6\n"
        "VIBRATION_LENGTH=0.4\n"
        "\n"
        "[SURFACE_3]\n"
        "KEY=GRAVEL\n"
        "FRICTION=0.78\n"
        "DAMPING=0.015\n"
        "WAV=gravel.wav\n"
        "WAV_PITCH=0\n"
        "FF_EFFECT=1\n"
        "DIRT_ADDITIVE=0.6\n"
        "BLACK_FLAG_TIME=0\n"
        "IS_VALID_TRACK=0\n"
        "SIN_HEIGHT=0.02\n"
        "SIN_LENGTH=0.5\n"
        "IS_PITLANE=0\n"
        "VIBRATION_GAIN=0.25\n"
        "VIBRATION_LENGTH=0.5\n"
        "\n"
        "[SURFACE_4]\n"
        "KEY=WALL\n"
        "FRICTION=0.50\n"
        "DAMPING=0.0\n"
        "WAV=\n"
        "WAV_PITCH=0\n"
        "FF_EFFECT=0\n"
        "DIRT_ADDITIVE=0\n"
        "BLACK_FLAG_TIME=0\n"
        "IS_VALID_TRACK=0\n"
        "SIN_HEIGHT=0\n"
        "SIN_LENGTH=0\n"
        "IS_PITLANE=0\n"
        "VIBRATION_GAIN=0.0\n"
        "VIBRATION_LENGTH=0.0\n"
    )


def _build_ui_track_json(track_spec: dict[str, Any], slug: str) -> dict[str, Any]:
    """Build valid ui/ui_track.json metadata for Assetto Corsa / Content Manager."""
    name = str(track_spec.get("name") or slug.replace("_", " ").title())
    stats = track_spec.get("stats") or {}
    origin = track_spec.get("origin") or {}
    roundabouts = track_spec.get("roundabouts") or []
    v3_meta = _extract_v3_metadata(track_spec)
    length_m = float(stats.get("length_m", 0.0))
    road_width = float(track_spec.get("road_width", 7.0))
    gain_m = float(stats.get("elevation_gain_m", 0.0))
    max_grade = float(stats.get("max_grade_pct", 0.0))
    lat = float(origin.get("lat", 0.0))
    lon = float(origin.get("lon", 0.0))
    used_fallback = bool(track_spec.get("used_fallback", False))

    tags = ["point to point", "touge", "rally", "mountain", "generated", "csp"]
    if isinstance(roundabouts, list) and len(roundabouts) > 0:
        tags.append("roundabout")
    if v3_meta["elevation_source"] in ("ign_mdt05", "ign_pnoa_lidar", "pnoa_lidar") or v3_meta["lidar_source"]:
        tags.append("lidar")
    if v3_meta["ortho_source"] in ("ign_pnoa", "esri_world_imagery"):
        tags.append("orthophoto")
    if v3_meta["building_count"] > 0 or v3_meta["tree_count"] > 0:
        tags.append("scenery")

    desc = (
        f"Tramo punto a punto generado automáticamente ({length_m:.0f} m, "
        f"desnivel positivo {gain_m:.0f} m, pendiente máx. {max_grade:.1f}%)."
    )
    meta_bits: list[str] = []
    if v3_meta["elevation_source"]:
        meta_bits.append(f"elevación {_format_source_label(v3_meta['elevation_source'])}")
    if v3_meta["lidar_source"] or v3_meta["lidar_points"] > 0:
        lidar_desc = f"LiDAR {_format_source_label(v3_meta['lidar_source'] or 'pnoa_lidar')}"
        if v3_meta["lidar_points"] > 0:
            lidar_desc += f" ({v3_meta['lidar_points']} pts)"
        meta_bits.append(lidar_desc)
    if v3_meta["ortho_source"]:
        meta_bits.append(f"ortofoto {_format_source_label(v3_meta['ortho_source'])}")
    if v3_meta["building_count"] > 0 or v3_meta["tree_count"] > 0:
        scenery_desc = (
            f"escenario ({v3_meta['building_count']} edificios, {v3_meta['tree_count']} árboles"
        )
        if v3_meta["building_source"]:
            scenery_desc += f", edificios {_format_source_label(v3_meta['building_source'])}"
        scenery_desc += ")"
        meta_bits.append(scenery_desc)
    elif v3_meta["building_source"]:
        meta_bits.append(f"edificios {_format_source_label(v3_meta['building_source'])}")
    if meta_bits:
        desc += " Fuentes: " + ", ".join(meta_bits) + "."
    desc += (
        " Incluye extensión CSP (ext_config.ini): GrassFX, Detail Maps, mapas normales"
        " (asfalto y terreno), RainFX e iluminación nocturna de farolas."
    )
    if used_fallback:
        desc += " Incluye perfil de demostración/fallback offline."

    return {
        "name": name,
        "description": desc,
        "tags": tags,
        "geotags": [f"{lat:.5f} N" if lat >= 0 else f"{abs(lat):.5f} S", f"{lon:.5f} E" if lon >= 0 else f"{abs(lon):.5f} W"],
        "country": "Custom",
        "city": "Generated Stage",
        "length": str(int(round(length_m))),
        "width": f"{road_width:.1f}",
        "pitboxes": "1",
        "run": "Point to Point",
        "author": "PortableAssettoMap",
        "version": str(track_spec.get("version") or "1.0"),
    }


def _build_readme_kseditor(
    slug: str,
    name: str,
    has_fbx: bool,
    has_kn5: bool = False,
    v3_meta: dict[str, Any] | None = None,
) -> str:
    """Build concise Spanish installation/import instructions."""
    lidar_line = ""
    if v3_meta and (v3_meta.get("lidar_source") or v3_meta.get("lidar_points", 0) > 0):
        src_lbl = _format_source_label(str(v3_meta.get("lidar_source") or "pnoa_lidar"))
        pts = int(v3_meta.get("lidar_points") or 0)
        lidar_line = (
            f"Datos PNOA-LiDAR integrados: {src_lbl}"
            + (f" ({pts} puntos)" if pts > 0 else "")
            + "\n"
        )

    csp_section = (
        "Extensión Custom Shaders Patch (CSP) incluida en extension/:\n"
        "   - extension/ext_config.ini        (GrassFX, RainFX, Detail/Normal Maps, farolas nocturnas)\n"
        "   - extension/terrain_detail.png    (textura de detalle roca/tierra 512x512 seamless)\n"
        "   - extension/terrain_detail_nm.png (mapa normal de terreno 512x512 seamless)\n"
        "   - extension/asphalt_nm.png        (mapa normal de árido de asfalto 512x512 seamless)\n\n"
    )

    if has_kn5:
        fbx_note = (
            f"Además se incluye el archivo fuente opcional content/tracks/{slug}/{slug}.fbx "
            "por si deseas editar el tramo en Blender o ksEditor."
            if has_fbx
            else "Nota: Este paquete se generó sin archivo .fbx fuente adicional."
        )
        return (
            f"INSTALACIÓN DIRECTA EN CONTENT MANAGER — {name}\n"
            "============================================================\n\n"
            f"Archivo listo para jugar: content/tracks/{slug}/{slug}.kn5\n"
            f"Manifiesto incluido: content/tracks/{slug}/models.ini\n"
            f"{lidar_line}\n"
            "Este archivo .zip ya contiene el modelo .kn5 binario generado automáticamente.\n"
            "NO es necesario abrir ksEditor manualmente.\n\n"
            "1. Arrastra este archivo .zip directamente sobre la ventana de Content Manager\n"
            "   (o descomprime content/tracks/" + f"{slug}/ dentro de tu instalación de Assetto Corsa).\n"
            "2. En Content Manager, pulsa 'Install' para completar la instalación.\n"
            "3. Selecciona el circuito en modo Practice o Hotlap y sal a rodar.\n\n"
            "Objetos incluidos en el .kn5:\n"
            "   - 1ROAD_asphalt / 1ROAD_asphalt_* / 1ROAD_roundabout_* (superficie ROAD multicarril)\n"
            "   - 1GRAVEL_shoulder                                     (superficie GRAVEL)\n"
            "   - 1GRASS_terrain / 1GRASS_terrain_far / 1GRASS_island_* (superficie GRASS)\n"
            "   - 1KERB_island_*                                       (superficie KERB)\n"
            "   - 1WALL_guardrail / 1WALL_buildings* / ROOF_buildings* (superficie WALL + 3 estilos)\n"
            "   - Empties: AC_START_0, AC_PIT_0, AC_HOTLAP_START_0,\n"
            "     AC_TIME_0_L, AC_TIME_0_R, AC_TIME_1_L, AC_TIME_1_R\n\n"
            f"{csp_section}"
            f"{fbx_note}\n"
        )

    fbx_note = (
        f"Archivo incluido: content/tracks/{slug}/{slug}.fbx"
        if has_fbx
        else "Nota: Este paquete se generó sin archivo .fbx adjunto."
    )
    return (
        f"INSTRUCCIONES DE IMPORTACIÓN EN KSEDITOR — {name}\n"
        "============================================================\n\n"
        f"{fbx_note}\n"
        f"{lidar_line}\n"
        "1. Abre ksEditor (incluido en el SDK de Assetto Corsa: sdk/editor/ksEditor.exe).\n"
        f"2. Pulsa File -> Open FBX y selecciona: {slug}.fbx\n"
        "3. Verifica los objetos importados:\n"
        "   - 1ROAD_asphalt / 1ROAD_asphalt_* (mallas físicas de carretera -> superficie ROAD)\n"
        "   - 1GRASS_terrain (malla física de arcén/terreno -> superficie GRASS)\n"
        "   - 1WALL_buildings* / ROOF_buildings* (edificios en 3 estilos españoles/canarios)\n"
        "   - Empties: AC_START_0, AC_PIT_0, AC_HOTLAP_START_0,\n"
        "     AC_TIME_0_L, AC_TIME_0_R, AC_TIME_1_L, AC_TIME_1_R\n"
        "4. Revisa la orientación de los empties (si el coche mira al revés, gira AC_START_0\n"
        "   y AC_PIT_0 180 grados en el eje Y dentro de ksEditor o antes de exportar).\n"
        "5. Asigna los shaders deseados (ej. ksPerPixel para carretera y terreno) y texturas.\n"
        f"6. Pulsa File -> Save KN5 y guarda el archivo como:\n"
        f"   content/tracks/{slug}/{slug}.kn5\n"
        f"7. Copia la carpeta content/tracks/{slug}/ dentro de la instalación de Assetto Corsa\n"
        "   (o arrastra el archivo .zip directamente a Content Manager una vez añadido el .kn5).\n\n"
        f"{csp_section}"
    )


def package_track(
    track_spec: dict,
    fbx_path: str | Path | None,
    output_zip_path: str | Path,
    kn5_path: str | Path | None = None,
    extra_files: dict[str, Path] | None = None,
) -> Path:
    """Package a generated Assetto Corsa track into a Content Manager-ready ZIP.

    Args:
        track_spec: Track specification dictionary (Contract B).
        fbx_path: Optional path to the exported ``<slug>.fbx`` mesh.
        output_zip_path: Destination path for the resulting ``.zip`` archive.
        kn5_path: Optional path to the exported ``<slug>.kn5`` binary model.
            When provided and present on disk, both ``<slug>.kn5`` and
            ``models.ini`` are included for direct Content Manager import.
        extra_files: Optional mapping of archive-relative path -> source Path.

    Returns:
        Resolved Path to the written ``.zip`` archive.
    """
    slug = _safe_slug(track_spec.get("slug"))
    name = str(track_spec.get("name") or slug.replace("_", " ").title())
    points = track_spec.get("points")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("track_spec['points'] must contain at least 2 points.")

    roundabouts = track_spec.get("roundabouts") or []

    # Touch contract keys explicitly for clarity and consistency with gis_pipeline.
    _ = (
        track_spec.get("road_width"),
        track_spec.get("shoulder_width"),
        track_spec.get("terrain_margin"),
        track_spec.get("stats"),
        track_spec.get("origin"),
    )

    out_zip = Path(output_zip_path)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    root_prefix = f"content/tracks/{slug}"

    kn5_file = Path(kn5_path) if kn5_path is not None else None
    include_kn5 = bool(kn5_file is not None and kn5_file.is_file())
    fbx_file = Path(fbx_path) if fbx_path is not None else None
    include_fbx = bool(fbx_file is not None and fbx_file.is_file())

    v3_meta = _extract_v3_metadata(track_spec)
    map_png_bytes, map_ini_text = _render_map_and_ini(points, roundabouts=roundabouts)
    outline_png_bytes = _render_outline_png(points, roundabouts=roundabouts)
    preview_png_bytes = _render_preview_png(track_spec, has_kn5=include_kn5)
    surfaces_ini_text = _build_surfaces_ini()
    ui_track_data = _build_ui_track_json(track_spec, slug)
    readme_text = _build_readme_kseditor(
        slug, name, include_fbx, has_kn5=include_kn5, v3_meta=v3_meta
    )
    ext_config_ini = _build_csp_ext_config_ini()
    terrain_detail_png, terrain_detail_nm_png = _generate_terrain_detail_and_normal_pngs(size=512)
    asphalt_nm_png = _generate_asphalt_normal_png(size=512)

    with zipfile.ZipFile(out_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_kn5 and kn5_file is not None:
            zf.write(kn5_file, arcname=_normalize_arc_path(f"{root_prefix}/{slug}.kn5"))
            zf.writestr(_normalize_arc_path(f"{root_prefix}/models.ini"), _build_models_ini(slug))

        if include_fbx and fbx_file is not None:
            zf.write(fbx_file, arcname=_normalize_arc_path(f"{root_prefix}/{slug}.fbx"))

        zf.writestr(_normalize_arc_path(f"{root_prefix}/map.png"), map_png_bytes)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/data/map.ini"), map_ini_text)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/data/surfaces.ini"), surfaces_ini_text)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/extension/ext_config.ini"), ext_config_ini)
        zf.writestr(
            _normalize_arc_path(f"{root_prefix}/extension/terrain_detail.png"),
            terrain_detail_png,
        )
        zf.writestr(
            _normalize_arc_path(f"{root_prefix}/extension/terrain_detail_nm.png"),
            terrain_detail_nm_png,
        )
        zf.writestr(
            _normalize_arc_path(f"{root_prefix}/extension/asphalt_nm.png"),
            asphalt_nm_png,
        )
        zf.writestr(
            _normalize_arc_path(f"{root_prefix}/ui/ui_track.json"),
            json.dumps(ui_track_data, indent=2, ensure_ascii=False),
        )
        zf.writestr(_normalize_arc_path(f"{root_prefix}/ui/preview.png"), preview_png_bytes)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/ui/outline.png"), outline_png_bytes)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/README_KSEDITOR.txt"), readme_text)

        if extra_files:
            for arc_rel_path, src_path in extra_files.items():
                src = Path(src_path)
                if not src.is_file():
                    continue
                cleaned = _normalize_arc_path(arc_rel_path)
                if cleaned.startswith("content/tracks/"):
                    arcname = cleaned
                else:
                    arcname = _normalize_arc_path(f"{root_prefix}/{cleaned}")
                zf.write(src, arcname=arcname)

    return out_zip.resolve()
