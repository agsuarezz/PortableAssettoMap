"""V4 verification tests for Spanish Catastro GML, bridge dip lifting, and Blender terrain fixes."""

from __future__ import annotations

import json
import math
import struct
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from tests.conftest import make_sample_track_spec, resolve_blender_executable

_KN5_MAGIC = b"sc6969"
_NODE_CLASS_DUMMY = 1
_NODE_CLASS_MESH = 2


class _Kn5Reader:
    """Minimal bounds-checked little-endian reader for KN5 v5 mesh vertex inspection."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._size = len(data)
        self.offset = 0

    def read_bytes(self, count: int) -> bytes:
        end = self.offset + count
        if count < 0 or end > self._size:
            raise ValueError(f"Unexpected EOF at offset {self.offset} (need {count}, size {self._size})")
        chunk = self._data[self.offset : end]
        self.offset = end
        return chunk

    def read_unpack(self, fmt: str) -> tuple[Any, ...]:
        return struct.unpack(fmt, self.read_bytes(struct.calcsize(fmt)))

    def read_string(self) -> str:
        (length,) = self.read_unpack("<I")
        return self.read_bytes(length).decode("utf-8")

    def read_blob(self) -> bytes:
        (length,) = self.read_unpack("<I")
        return self.read_bytes(length)


def _read_kn5_mesh_vertices(
    kn5_path: Path,
) -> dict[str, list[tuple[float, float, float, float, float]]]:
    """Read vertices from a KN5 v5 file mapped back to ENU (x, y, z, u, v_dx).

    KN5 stores positions in Assetto Corsa Y-up space ``(x, z, -y)`` converted from
    Blender/ENU Z-up ``(x, y, z)``. Returns a dict mapping mesh name to a list of
    ``(x_enu, y_enu, z_enu, u, v_dx)`` tuples.
    """
    data = kn5_path.read_bytes()
    reader = _Kn5Reader(data)

    magic = reader.read_bytes(6)
    assert magic == _KN5_MAGIC, f"Unexpected KN5 magic: {magic!r}"
    (version,) = reader.read_unpack("<I")
    assert version == 5, f"Unexpected KN5 version: {version}"

    # Skip textures block.
    (tex_count,) = reader.read_unpack("<i")
    for _ in range(tex_count):
        reader.read_unpack("<i")  # is_active
        reader.read_string()  # name
        reader.read_blob()  # png blob

    # Skip materials block.
    (mat_count,) = reader.read_unpack("<i")
    for _ in range(mat_count):
        reader.read_string()  # name
        reader.read_string()  # shader
        reader.read_unpack("<B?i")  # blend_mode, alpha_tested, depth_mode
        (prop_count,) = reader.read_unpack("<I")
        for _ in range(prop_count):
            reader.read_string()
            reader.read_unpack("<10f")
        (mapping_count,) = reader.read_unpack("<I")
        for _ in range(mapping_count):
            reader.read_string()
            reader.read_unpack("<I")
            reader.read_string()

    meshes: dict[str, list[tuple[float, float, float, float, float]]] = {}

    def _visit_node() -> None:
        (node_class,) = reader.read_unpack("<I")
        node_name = reader.read_string()
        (child_count,) = reader.read_unpack("<I")
        if node_class == _NODE_CLASS_DUMMY:
            reader.read_unpack("<?16f")
            for _ in range(child_count):
                _visit_node()
        elif node_class == _NODE_CLASS_MESH:
            reader.read_unpack("<4?")
            (vert_count,) = reader.read_unpack("<I")
            verts: list[tuple[float, float, float, float, float]] = []
            for _ in range(vert_count):
                px, py, pz, _nx, _ny, _nz, u, v, _tx, _ty, _tz = reader.read_unpack("<11f")
                # AC (x, z, -y) -> ENU (x, y, z)
                verts.append((px, -pz, py, u, v))
            (index_count,) = reader.read_unpack("<I")
            if index_count > 0:
                reader.read_bytes(index_count * 2)  # uint16 indices
            reader.read_unpack("<IIff4f?")  # mat_id, layer, lod_in, lod_out, sphere, is_renderable
            meshes[node_name] = verts
        else:
            raise ValueError(f"Unknown KN5 node class {node_class} for {node_name!r}")

    _visit_node()
    assert reader.offset == len(data), f"Trailing bytes reading KN5: {reader.offset} != {len(data)}"
    return meshes


def _collect_mesh_group_vertices(
    all_meshes: dict[str, list[tuple[float, float, float, float, float]]],
    base_name: str,
) -> list[tuple[float, float, float, float, float]]:
    """Collect vertices for a mesh node, including any chunked ``_SUB*`` children."""
    if base_name in all_meshes:
        return list(all_meshes[base_name])
    prefix = f"{base_name}_SUB"
    combined: list[tuple[float, float, float, float, float]] = []
    for name, verts in all_meshes.items():
        if name.startswith(prefix):
            combined.extend(verts)
    return combined


def _nearest_road_segment_info(
    px: float,
    py: float,
    points: list[dict[str, Any]],
) -> tuple[float, float]:
    """Return ``(distance_xy, interpolated_z_road)`` to the nearest road segment."""
    best_dist_sq = float("inf")
    best_z = float(points[0]["z"])
    for i in range(len(points) - 1):
        ax, ay, az = float(points[i]["x"]), float(points[i]["y"]), float(points[i]["z"])
        bx, by, bz = float(points[i + 1]["x"]), float(points[i + 1]["y"]), float(points[i + 1]["z"])
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq < 1e-12:
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
        cx = ax + t * dx
        cy = ay + t * dy
        d_sq = (px - cx) ** 2 + (py - cy) ** 2
        if d_sq < best_dist_sq:
            best_dist_sq = d_sq
            best_z = az + t * (bz - az)
    return math.sqrt(best_dist_sq), best_z


def _signed_lateral_to_road(
    px: float,
    py: float,
    points: list[dict[str, Any]],
) -> tuple[float, float]:
    """Return ``(signed_lateral_m, z_road)`` (+left of heading, -right of heading)."""
    best_dist_sq = float("inf")
    best_signed = 0.0
    best_z = float(points[0]["z"])
    for i in range(len(points) - 1):
        ax, ay, az = float(points[i]["x"]), float(points[i]["y"]), float(points[i]["z"])
        bx, by, bz = float(points[i + 1]["x"]), float(points[i + 1]["y"]), float(points[i + 1]["z"])
        dx, dy = bx - ax, by - ay
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-9:
            continue
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (seg_len * seg_len)))
        cx = ax + t * dx
        cy = ay + t * dy
        vx, vy = px - cx, py - cy
        d_sq = vx * vx + vy * vy
        if d_sq < best_dist_sq:
            best_dist_sq = d_sq
            # 2D cross product (seg_dir x offset) > 0 => left of travel direction.
            best_signed = (dx * vy - dy * vx) / seg_len
            best_z = az + t * (bz - az)
    return best_signed, best_z


def test_parse_catastro_gml_buildings() -> None:
    from backend.scenery_pipeline import parse_catastro_gml_buildings

    # Realistic ISO-8859-1 Spanish D.G. del Catastro INSPIRE WFS XML snippet
    # (EPSG:4258 coordinate order in posList is lat lon).
    xml_text = """<?xml version="1.0" encoding="ISO-8859-1"?>
<!-- Carrizal, Ingenio - España -->
<wfs:FeatureCollection
    xmlns:wfs="http://www.opengis.net/wfs/2.0"
    xmlns:gml="http://www.opengis.net/gml/3.2"
    xmlns:bu-ext2d="http://inspire.ec.europa.eu/schemas/bu-ext2d/4.0"
    xmlns:bu-core2d="http://inspire.ec.europa.eu/schemas/bu-core2d/4.0">
  <wfs:member>
    <bu-ext2d:BuildingPart gml:id="ES.SDGC.BU.TEST_part1">
      <bu-core2d:beginLifespanVersion>2022-03-14T00:00:00</bu-core2d:beginLifespanVersion>
      <bu-ext2d:geometry2D>
        <bu-core2d:BuildingGeometry2D>
          <bu-core2d:geometry>
            <gml:Surface srsName="http://www.opengis.net/def/crs/EPSG/0/4258">
              <gml:patches>
                <gml:PolygonPatch>
                  <gml:exterior>
                    <gml:LinearRing>
                      <gml:posList srsDimension="2">27.91400 -15.40500 27.91400 -15.40488 27.91410 -15.40488 27.91410 -15.40500 27.91400 -15.40500</gml:posList>
                    </gml:LinearRing>
                  </gml:exterior>
                </gml:PolygonPatch>
              </gml:patches>
            </gml:Surface>
          </bu-core2d:geometry>
        </bu-core2d:BuildingGeometry2D>
      </bu-ext2d:geometry2D>
      <bu-ext2d:numberOfFloorsAboveGround>3</bu-ext2d:numberOfFloorsAboveGround>
    </bu-ext2d:BuildingPart>
  </wfs:member>
  <wfs:member>
    <bu-ext2d:BuildingPart gml:id="ES.SDGC.BU.TEST_part2">
      <bu-ext2d:geometry2D>
        <bu-core2d:BuildingGeometry2D>
          <bu-core2d:geometry>
            <gml:Polygon srsName="EPSG:4258">
              <gml:exterior>
                <gml:LinearRing>
                  <gml:posList srsDimension="2">27.91450 -15.40450 27.91450 -15.40440 27.91458 -15.40440 27.91458 -15.40450 27.91450 -15.40450</gml:posList>
                </gml:LinearRing>
              </gml:exterior>
            </gml:Polygon>
          </bu-core2d:geometry>
        </bu-core2d:BuildingGeometry2D>
      </bu-ext2d:geometry2D>
    </bu-ext2d:BuildingPart>
  </wfs:member>
</wfs:FeatureCollection>
"""
    xml_bytes = xml_text.encode("iso-8859-1")
    parsed = parse_catastro_gml_buildings(xml_bytes)

    assert len(parsed) == 2, f"Expected 2 parsed BuildingPart features, got {parsed}"
    by_id = {entry["id"]: entry for entry in parsed}
    assert "ES.SDGC.BU.TEST_part1" in by_id
    assert "ES.SDGC.BU.TEST_part2" in by_id

    part1 = by_id["ES.SDGC.BU.TEST_part1"]
    assert float(part1["height_m"]) == pytest.approx(9.3, abs=0.2)
    latlon = part1["latlon"]
    assert len(latlon) >= 4
    first_lat, first_lon = latlon[0]
    assert first_lat == pytest.approx(27.91400, abs=1e-6)
    assert first_lon == pytest.approx(-15.40500, abs=1e-6)

    part2 = by_id["ES.SDGC.BU.TEST_part2"]
    assert float(part2["height_m"]) == pytest.approx(6.5, abs=0.5)


def test_bridge_narrow_dips_lifts_ravine_and_preserves_climb() -> None:
    from backend.gis_pipeline import _bridge_narrow_dips

    # (a) Flat 100 m elevation road with a narrow 60 m ravine cutout of -12 m.
    s_vals = np.arange(0.0, 265.0, 5.0, dtype=float)
    deck_z = 100.0
    z_ravine = np.full_like(s_vals, deck_z)
    # Cutout centered at s=130 m spanning s in (100, 160) -> width 60 m.
    in_ravine = (s_vals > 100.0) & (s_vals < 160.0)
    z_ravine[in_ravine] = deck_z - 12.0 * np.sin(
        np.pi * (s_vals[in_ravine] - 100.0) / 60.0
    )

    bridged = _bridge_narrow_dips(s_vals, z_ravine)
    assert bridged.shape == z_ravine.shape
    assert np.all(np.isfinite(bridged))
    max_dev = float(np.max(np.abs(bridged - deck_z)))
    assert max_dev < 2.0, (
        f"Expected ravine dip bridged within 2.0 m of {deck_z} m deck, got max deviation {max_dev:.3f} m"
    )

    # (b) Steady monotonic 6% climb must be preserved untouched.
    z_climb = 100.0 + 0.06 * s_vals
    bridged_climb = _bridge_narrow_dips(s_vals, z_climb)
    assert np.allclose(bridged_climb, z_climb, atol=1e-6), (
        f"Steady 6% climb was altered (max diff={float(np.max(np.abs(bridged_climb - z_climb))):.6f} m)"
    )


def _make_steep_cross_slope_v4_spec(slug: str = "tramo_v4_hillside_test") -> dict[str, Any]:
    """Build a V4 track spec with steep +8m/-8m cross-slope terrain, roundabout, and scenery."""
    spec = make_sample_track_spec(
        name="Tramo V4 Hillside Test",
        slug=slug,
        point_count=40,
        spacing_m=10.0,
    )
    points = spec["points"]
    mid = points[len(points) // 2]
    cx, cy, cz = float(mid["x"]), float(mid["y"]), float(mid["z"])
    inner_r, radius, outer_r = 6.0, 10.5, 15.0
    ring_count = 24
    spec["routing_source"] = "offline_demo"
    spec["elevation_source"] = "ign_mdt05"
    spec["ortho_source"] = "ign_pnoa"
    spec["building_source"] = "catastro_es"
    spec["roundabouts"] = [
        {
            "id": "roundabout_0",
            "center_x": round(cx, 4),
            "center_y": round(cy, 4),
            "z": round(cz, 4),
            "radius": radius,
            "inner_radius": inner_r,
            "outer_radius": outer_r,
            "ring_points": [
                {
                    "x": round(cx + radius * math.cos(2.0 * math.pi * i / ring_count), 4),
                    "y": round(cy + radius * math.sin(2.0 * math.pi * i / ring_count), 4),
                    "z": round(cz, 4),
                }
                for i in range(ring_count)
            ],
        }
    ]

    xs = [float(p["x"]) for p in points]
    ys = [float(p["y"]) for p in points]
    margin = 160.0
    origin_x = round(min(xs) - margin, 2)
    origin_y = round(min(ys) - margin, 2)
    width_m = round((max(xs) + margin) - origin_x, 2)
    height_m = round((max(ys) + margin) - origin_y, 2)
    cols, rows = 40, 40

    # Steep cross-slope hillside: +8 m higher on left of road, -8 m lower on right of road.
    elevations: list[list[float]] = []
    for r in range(rows):
        row_vals: list[float] = []
        gy = origin_y + (r / (rows - 1)) * height_m
        for c in range(cols):
            gx = origin_x + (c / (cols - 1)) * width_m
            signed_lat, z_road = _signed_lateral_to_road(gx, gy, points)
            cross_slope = 8.0 * math.tanh(signed_lat / 10.0)
            row_vals.append(round(z_road + cross_slope, 3))
        elevations.append(row_vals)

    spec["terrain_grid"] = {
        "origin_x": origin_x,
        "origin_y": origin_y,
        "width_m": width_m,
        "height_m": height_m,
        "cols": cols,
        "rows": rows,
        "elevations": elevations,
        "ortho_image_path": "terrain_ortho.png",
    }

    # 2 buildings well outside road/roundabout clearance.
    buildings = []
    for b_idx, (pt_idx, side) in enumerate(((8, 1.0), (30, -1.0))):
        pt = points[pt_idx]
        h = float(pt["heading"])
        off = 28.0 * side
        bx = float(pt["x"]) - math.sin(h) * off
        by = float(pt["y"]) + math.cos(h) * off
        bz = float(pt["z"]) + side * 6.0
        buildings.append(
            {
                "id": f"catastro_b_{b_idx}",
                "footprint": [
                    {"x": round(bx - 5.0, 3), "y": round(by - 4.0, 3)},
                    {"x": round(bx + 5.0, 3), "y": round(by - 4.0, 3)},
                    {"x": round(bx + 5.0, 3), "y": round(by + 4.0, 3)},
                    {"x": round(bx - 5.0, 3), "y": round(by + 4.0, 3)},
                ],
                "base_z": round(bz, 3),
                "height_m": 6.2 + b_idx * 3.1,
            }
        )

    # 5 roadside trees outside clearance.
    trees = []
    for t_idx, pt_idx in enumerate((4, 11, 15, 28, 34)):
        pt = points[pt_idx]
        h = float(pt["heading"])
        side = 1.0 if t_idx % 2 == 0 else -1.0
        off = 20.0 * side
        tx = float(pt["x"]) - math.sin(h) * off
        ty = float(pt["y"]) + math.cos(h) * off
        tz = float(pt["z"]) + 8.0 * math.tanh(off / 10.0)
        trees.append(
            {
                "x": round(tx, 3),
                "y": round(ty, 3),
                "z": round(tz, 3),
                "height_m": 7.0 + (t_idx % 3) * 1.5,
                "radius_m": 2.5,
            }
        )

    spec["scenery"] = {
        "buildings": buildings,
        "trees": trees,
        "guardrails": [],
        "chevrons": [],
        "street_lamps": [],
    }
    spec["stats"]["roundabout_count"] = 1
    spec["stats"]["building_count"] = len(buildings)
    spec["stats"]["tree_count"] = len(trees)
    spec["stats"]["guardrail_count"] = 0
    return spec


def test_blender_v4_road_clearance_lighting_and_ortho_uv(
    tmp_path: Path,
    repo_root: Path,
) -> None:
    blender_exe = resolve_blender_executable()
    if not blender_exe:
        pytest.skip("Blender executable not found via BLENDER_PATH, backend/.env, or PATH")

    from PIL import Image

    from blender_scripts.kn5_exporter import validate_kn5_file

    script_path = repo_root / "blender_scripts" / "generate_track.py"
    assert script_path.is_file(), f"Missing Blender script: {script_path}"

    work_dir = tmp_path / "blender_v4_in"
    work_dir.mkdir(parents=True, exist_ok=True)
    ortho_path = work_dir / "terrain_ortho.png"
    Image.new("RGB", (256, 256), color=(112, 102, 86)).save(ortho_path, format="PNG")

    spec = _make_steep_cross_slope_v4_spec()
    spec_path = work_dir / "track_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    out_dir = tmp_path / "blender_v4_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    proc = subprocess.run(
        [
            blender_exe,
            "--background",
            "--python",
            str(script_path),
            "--",
            "--input",
            str(spec_path),
            "--output",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Blender V4 exited with code {proc.returncode}\n"
        f"STDOUT tail:\n{proc.stdout[-2000:]}\n"
        f"STDERR tail:\n{proc.stderr[-2000:]}"
    )

    kn5_path = out_dir / f"{spec['slug']}.kn5"
    assert kn5_path.is_file(), f"Expected V4 KN5 not created: {kn5_path}"

    report = validate_kn5_file(kn5_path)
    assert report["valid"] is True, f"KN5 validation failed: {report}"
    assert report["bytes_consumed"] == report["file_size"]

    mesh_names = {str(m["name"]) for m in report["meshes"]}
    has_near = "1GRASS_terrain" in mesh_names or any(
        name.startswith("1GRASS_terrain_SUB") for name in mesh_names
    )
    has_far = "1GRASS_terrain_far" in mesh_names or any(
        name.startswith("1GRASS_terrain_far_SUB") for name in mesh_names
    )
    assert has_near, f"Missing 1GRASS_terrain mesh in KN5 (got {sorted(mesh_names)})"
    assert has_far, f"Missing 1GRASS_terrain_far mesh in KN5 (got {sorted(mesh_names)})"

    # Verify calibrated GRASS_terrain material properties (no snow-white blowout).
    mats_by_name = {str(m["name"]): m for m in report["materials"]}
    assert "GRASS_terrain" in mats_by_name, f"Missing GRASS_terrain material: {sorted(mats_by_name)}"
    grass_props = mats_by_name["GRASS_terrain"]["property_values"]
    assert float(grass_props["ksDiffuse"]) <= 0.30, (
        f"GRASS_terrain ksDiffuse too high: {grass_props['ksDiffuse']}"
    )
    assert float(grass_props["ksAmbient"]) <= 0.25, (
        f"GRASS_terrain ksAmbient too high: {grass_props['ksAmbient']}"
    )

    # Read vertex positions & UVs straight from the KN5 binary.
    all_verts = _read_kn5_mesh_vertices(kn5_path)
    near_verts = _collect_mesh_group_vertices(all_verts, "1GRASS_terrain")
    far_verts = _collect_mesh_group_vertices(all_verts, "1GRASS_terrain_far")
    assert near_verts, "Expected non-empty vertices for 1GRASS_terrain"
    assert far_verts, "Expected non-empty vertices for 1GRASS_terrain_far"

    # Zero vertices inside the road + shoulder corridor may protrude above z_road.
    corridor_half = float(spec["road_width"]) * 0.5 + float(spec["shoulder_width"])
    points = spec["points"]
    rb = spec["roundabouts"][0]
    rb_cx, rb_cy, rb_z = float(rb["center_x"]), float(rb["center_y"]), float(rb["z"])
    rb_outer = float(rb["outer_radius"])

    protrusions: list[str] = []
    for label, verts in (("1GRASS_terrain", near_verts), ("1GRASS_terrain_far", far_verts)):
        for x, y, z, _u, _v in verts:
            dist_road, z_road = _nearest_road_segment_info(x, y, points)
            if dist_road <= corridor_half + 0.05 and z > z_road + 0.01:
                protrusions.append(
                    f"{label} at ({x:.2f}, {y:.2f}): z={z:.3f} > z_road={z_road:.3f} (dist={dist_road:.2f}m)"
                )
            dist_rb = math.hypot(x - rb_cx, y - rb_cy)
            if dist_rb <= rb_outer + 0.05 and z > rb_z + 0.01:
                protrusions.append(
                    f"{label} at ({x:.2f}, {y:.2f}): z={z:.3f} > rb_z={rb_z:.3f} (rb_dist={dist_rb:.2f}m)"
                )

    assert not protrusions, (
        f"Terrain vertices protrude above road/roundabout corridor ({len(protrusions)}):\n"
        + "\n".join(protrusions[:10])
    )

    # DirectX v UVs for GRASS_terrain must lie cleanly in [-0.01, 1.01] (no -1..0 flip).
    bad_uvs = [
        (u, v) for _x, _y, _z, u, v in near_verts if not (-0.01 <= v <= 1.01 and -0.01 <= u <= 1.01)
    ]
    assert not bad_uvs, (
        f"1GRASS_terrain has out-of-range DirectX UVs ({len(bad_uvs)} vertices), sample={bad_uvs[:5]}"
    )
