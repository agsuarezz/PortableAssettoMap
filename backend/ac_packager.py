"""Assetto Corsa / Content Manager track packager.

Produces a ready-to-import ZIP archive structured under
``content/tracks/<slug>/`` with forward-slash archive paths, generated map and
UI imagery (Pillow), AC configuration INIs, ``ui_track.json``, optional FBX
mesh, and Spanish ksEditor instructions.
"""

from __future__ import annotations

import io
import json
import math
import re
import zipfile
from pathlib import Path
from typing import Any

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


def _render_map_and_ini(points: list[dict[str, Any]]) -> tuple[bytes, str]:
    """Generate top-down track map.png and matching data/map.ini."""
    xs, zs, _, _ = _extract_ac_xz(points)
    min_x, max_x = min(xs), max(xs)
    min_z, max_z = min(zs), max(zs)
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

    coords = [
        ((x + x_offset) / scale_factor, (z + z_offset) / scale_factor)
        for x, z in zip(xs, zs)
    ]

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if len(coords) >= 2:
        draw.line(coords, fill=(10, 12, 16, 175), width=16, joint="curve")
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


def _render_outline_png(points: list[dict[str, Any]], size: int = 512) -> bytes:
    """Generate crisp white track outline on transparent 512x512 canvas."""
    xs, zs, _, _ = _extract_ac_xz(points)
    min_x, max_x = min(xs), max(xs)
    min_z, max_z = min(zs), max(zs)
    span_x = max(max_x - min_x, 1.0)
    span_z = max(max_z - min_z, 1.0)

    pad = 48
    scale = (size - 2 * pad) / max(span_x, span_z)
    offset_x = (size - span_x * scale) * 0.5
    offset_y = (size - span_z * scale) * 0.5

    coords = [
        (offset_x + (x - min_x) * scale, offset_y + (z - min_z) * scale)
        for x, z in zip(xs, zs)
    ]

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if len(coords) >= 2:
        draw.line(coords, fill=(255, 255, 255, 255), width=10, joint="curve")
    return _image_to_png_bytes(img)


def _render_preview_png(track_spec: dict[str, Any]) -> bytes:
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
    xs, zs, elevs, dists = _extract_ac_xz(points)

    # Left panel: route silhouette.
    map_box = (48, 96, 560, 444)
    draw.rounded_rectangle(map_box, radius=14, fill=(22, 29, 41, 220), outline=(51, 65, 85, 255), width=2)
    min_x, max_x = min(xs), max(xs)
    min_z, max_z = min(zs), max(zs)
    span_x = max(max_x - min_x, 1.0)
    span_z = max(max_z - min_z, 1.0)
    box_w = map_box[2] - map_box[0] - 56
    box_h = map_box[3] - map_box[1] - 56
    scale = min(box_w / span_x, box_h / span_z)
    ox = map_box[0] + 28 + (box_w - span_x * scale) * 0.5
    oy = map_box[1] + 28 + (box_h - span_z * scale) * 0.5
    coords = [(ox + (x - min_x) * scale, oy + (z - min_z) * scale) for x, z in zip(xs, zs)]
    if len(coords) >= 2:
        draw.line(coords, fill=(248, 113, 113, 95), width=12, joint="curve")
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
    footer = f"Point-to-Point  |  Coords: {lat:.4f}, {lon:.4f}  |  Generado para Assetto Corsa / ksEditor"
    draw.text((48, 492), footer, fill=(148, 163, 184, 255), font=font_sub)

    return _image_to_png_bytes(img)


def _build_surfaces_ini() -> str:
    """Build valid Assetto Corsa data/surfaces.ini matching 1ROAD_ and 1GRASS_."""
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
    )


def _build_ui_track_json(track_spec: dict[str, Any], slug: str) -> dict[str, Any]:
    """Build valid ui/ui_track.json metadata for Assetto Corsa / Content Manager."""
    name = str(track_spec.get("name") or slug.replace("_", " ").title())
    stats = track_spec.get("stats") or {}
    origin = track_spec.get("origin") or {}
    length_m = float(stats.get("length_m", 0.0))
    road_width = float(track_spec.get("road_width", 7.0))
    gain_m = float(stats.get("elevation_gain_m", 0.0))
    max_grade = float(stats.get("max_grade_pct", 0.0))
    lat = float(origin.get("lat", 0.0))
    lon = float(origin.get("lon", 0.0))
    used_fallback = bool(track_spec.get("used_fallback", False))

    desc = (
        f"Tramo punto a punto generado automáticamente ({length_m:.0f} m, "
        f"desnivel positivo {gain_m:.0f} m, pendiente máx. {max_grade:.1f}%)."
    )
    if used_fallback:
        desc += " Incluye perfil de demostración/fallback offline."

    return {
        "name": name,
        "description": desc,
        "tags": ["point to point", "touge", "rally", "mountain", "generated"],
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


def _build_readme_kseditor(slug: str, name: str, has_fbx: bool) -> str:
    """Build concise Spanish instructions for exporting FBX -> KN5 in ksEditor."""
    fbx_note = (
        f"Archivo incluido: content/tracks/{slug}/{slug}.fbx"
        if has_fbx
        else "Nota: Este paquete se generó sin archivo .fbx adjunto."
    )
    return (
        f"INSTRUCCIONES DE IMPORTACIÓN EN KSEDITOR — {name}\n"
        "============================================================\n\n"
        f"{fbx_note}\n\n"
        "1. Abre ksEditor (incluido en el SDK de Assetto Corsa: sdk/editor/ksEditor.exe).\n"
        f"2. Pulsa File -> Open FBX y selecciona: {slug}.fbx\n"
        "3. Verifica los objetos importados:\n"
        "   - 1ROAD_asphalt  (malla física de carretera -> superficie ROAD)\n"
        "   - 1GRASS_terrain (malla física de arcén/terreno -> superficie GRASS)\n"
        "   - Empties: AC_START_0, AC_PIT_0, AC_TIME_0_L, AC_TIME_0_R, AC_TIME_1_L, AC_TIME_1_R\n"
        "4. Revisa la orientación de los empties (si el coche mira al revés, gira AC_START_0\n"
        "   y AC_PIT_0 180 grados en el eje Y dentro de ksEditor o antes de exportar).\n"
        "5. Asigna los shaders deseados (ej. ksPerPixel para carretera y terreno) y texturas.\n"
        f"6. Pulsa File -> Save KN5 y guarda el archivo como:\n"
        f"   content/tracks/{slug}/{slug}.kn5\n"
        f"7. Copia la carpeta content/tracks/{slug}/ dentro de la instalación de Assetto Corsa\n"
        "   (o arrastra el archivo .zip directamente a Content Manager una vez añadido el .kn5).\n"
    )


def package_track(
    track_spec: dict,
    fbx_path: str | Path | None,
    output_zip_path: str | Path,
    extra_files: dict[str, Path] | None = None,
) -> Path:
    """Package a generated Assetto Corsa track into a Content Manager-ready ZIP.

    Args:
        track_spec: Track specification dictionary (Contract B).
        fbx_path: Optional path to the exported ``<slug>.fbx`` mesh.
        output_zip_path: Destination path for the resulting ``.zip`` archive.
        extra_files: Optional mapping of archive-relative path -> source Path.

    Returns:
        Resolved Path to the written ``.zip`` archive.
    """
    slug = _safe_slug(track_spec.get("slug"))
    name = str(track_spec.get("name") or slug.replace("_", " ").title())
    points = track_spec.get("points")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("track_spec['points'] must contain at least 2 points.")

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

    map_png_bytes, map_ini_text = _render_map_and_ini(points)
    outline_png_bytes = _render_outline_png(points)
    preview_png_bytes = _render_preview_png(track_spec)
    surfaces_ini_text = _build_surfaces_ini()
    ui_track_data = _build_ui_track_json(track_spec, slug)

    fbx_file = Path(fbx_path) if fbx_path is not None else None
    include_fbx = bool(fbx_file is not None and fbx_file.is_file())
    readme_text = _build_readme_kseditor(slug, name, include_fbx)

    with zipfile.ZipFile(out_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_fbx and fbx_file is not None:
            zf.write(fbx_file, arcname=_normalize_arc_path(f"{root_prefix}/{slug}.fbx"))

        zf.writestr(_normalize_arc_path(f"{root_prefix}/map.png"), map_png_bytes)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/data/map.ini"), map_ini_text)
        zf.writestr(_normalize_arc_path(f"{root_prefix}/data/surfaces.ini"), surfaces_ini_text)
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
