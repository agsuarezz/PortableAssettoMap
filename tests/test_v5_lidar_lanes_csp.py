"""V5 verification tests: Catastro patio filter, PNOA-LiDAR, dynamic lanes, 3-style buildings, CSP."""

from __future__ import annotations

import io
import json
import math
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import main as backend_main
from backend.ac_packager import package_track
from tests.conftest import make_sample_track_spec, resolve_blender_executable
from tests.test_catastro_and_terrain_v4 import (
    _collect_mesh_group_vertices,
    _read_kn5_mesh_vertices,
    _signed_lateral_to_road,
)

_EARTH_RADIUS_M = 6_371_000.0


def _wgs84_to_utm_via_module(lidar_pipeline: Any, lat: float, lon: float, zone: int = 28) -> tuple[float, float]:
    """Call backend.lidar_pipeline's WGS84 -> UTM converter using common public helper names."""
    for name in ("wgs84_to_utm", "latlon_to_utm", "ll_to_utm"):
        fn = getattr(lidar_pipeline, name, None)
        if callable(fn):
            result = fn(lat, lon, zone)
            # Support either (easting, northing) tuple or (np.ndarray, np.ndarray)
            return float(result[0]), float(result[1])
    raise AttributeError(
        "backend.lidar_pipeline must expose a WGS84->UTM helper "
        "(expected wgs84_to_utm, latlon_to_utm, or ll_to_utm)"
    )


def _enu_to_latlon(origin_lat: float, origin_lon: float, x_m: float, y_m: float) -> tuple[float, float]:
    """Convert local ENU meters to WGS84 (lat, lon) around origin."""
    dlat = math.degrees(y_m / _EARTH_RADIUS_M)
    dlon = math.degrees(x_m / (_EARTH_RADIUS_M * math.cos(math.radians(origin_lat))))
    return origin_lat + dlat, origin_lon + dlon


def _build_synthetic_las_file(
    las_path: Path,
    lidar_pipeline: Any,
    origin_lat: float = 27.9136,
    origin_lon: float = -15.4065,
    base_elev_m: float = 50.0,
    zone: int = 28,
) -> tuple[Path, int]:
    """Create a synthetic REGCAN95 UTM 28N LAS file aligned with (origin_lat, origin_lon).

    Includes:
    - Class 2 ground at z = base_elev_m across x in [-20, 140], y in [-60, 80]
    - Class 6 building roof at z = base_elev_m + 11.5 m inside x in [35, 55], y in [25, 45]
    - Class 5 tree grove (12 clusters, 12 m spacing) at z = base_elev_m + 9.0 m south of road
    """
    laspy = pytest.importorskip("laspy")

    xs_e: list[float] = []
    ys_n: list[float] = []
    zs: list[float] = []
    classes: list[int] = []

    def _add_enu_point(x_m: float, y_m: float, z_m: float, cls: int) -> None:
        lat_p, lon_p = _enu_to_latlon(origin_lat, origin_lon, x_m, y_m)
        e, n = _wgs84_to_utm_via_module(lidar_pipeline, lat_p, lon_p, zone=zone)
        xs_e.append(e)
        ys_n.append(n)
        zs.append(z_m)
        classes.append(cls)

    # Ground grid (Class 2) every 5 m so terrain cells have clean returns.
    for gx in range(-20, 145, 5):
        for gy in range(-60, 85, 5):
            _add_enu_point(float(gx), float(gy), base_elev_m, 2)

    # Building roof points (Class 6) at +11.5 m above base_elev_m.
    for bx in range(37, 54, 4):
        for by in range(27, 44, 4):
            _add_enu_point(float(bx), float(by), base_elev_m + 11.5, 6)

    # Tree grove (Class 5): 12 clusters (4x3, 12 m apart >= 6 m min spacing), well outside
    # road/shoulder/building clearance so TREE_MIN_REPLACE_COUNT (10) is satisfied.
    for tx in (65.0, 77.0, 89.0, 101.0):
        for ty in (-25.0, -37.0, -49.0):
            for dx in (-1.5, 0.0, 1.5):
                for dy in (-1.5, 0.0, 1.5):
                    z_off = 9.0 if (dx == 0.0 and dy == 0.0) else 7.8
                    _add_enu_point(tx + dx, ty + dy, base_elev_m + z_off, 5)

    x_arr = np.asarray(xs_e, dtype=np.float64)
    y_arr = np.asarray(ys_n, dtype=np.float64)
    z_arr = np.asarray(zs, dtype=np.float64)
    c_arr = np.asarray(classes, dtype=np.uint8)

    header = laspy.LasHeader(point_format=3, version="1.2")
    header.scales = np.array([0.01, 0.01, 0.01], dtype=np.float64)
    header.offsets = np.array(
        [math.floor(float(x_arr.min())), math.floor(float(y_arr.min())), 0.0],
        dtype=np.float64,
    )

    las = laspy.LasData(header)
    las.x = x_arr
    las.y = y_arr
    las.z = z_arr
    las.classification = c_arr
    las.write(str(las_path))
    return las_path, int(len(x_arr))


def _nearest_road_segment_width_and_z(
    px: float,
    py: float,
    points: list[dict[str, Any]],
    default_width: float,
) -> tuple[float, float, float]:
    """Return ``(distance_xy, interpolated_z_road, interpolated_width)`` to nearest road segment."""
    best_dist_sq = float("inf")
    best_z = float(points[0]["z"])
    best_w = float(points[0].get("width", default_width))
    for i in range(len(points) - 1):
        ax, ay, az = float(points[i]["x"]), float(points[i]["y"]), float(points[i]["z"])
        bx, by, bz = float(points[i + 1]["x"]), float(points[i + 1]["y"]), float(points[i + 1]["z"])
        aw = float(points[i].get("width", default_width))
        bw = float(points[i + 1].get("width", default_width))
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
            best_w = aw + t * (bw - aw)
    return math.sqrt(best_dist_sq), best_z, best_w


def _has_mesh_group(mesh_names: set[str], base_name: str) -> bool:
    """Return True if base_name or any chunked ``<base_name>_SUB*`` mesh is present."""
    if base_name in mesh_names:
        return True
    prefix = f"{base_name}_SUB"
    return any(name.startswith(prefix) for name in mesh_names)


def test_catastro_skips_zero_floor_patios_and_keeps_missing_floors() -> None:
    from backend.scenery_pipeline import parse_catastro_gml_buildings

    xml_text = """<?xml version="1.0" encoding="ISO-8859-1"?>
<!-- Carrizal, Ingenio - España -->
<wfs:FeatureCollection
    xmlns:wfs="http://www.opengis.net/wfs/2.0"
    xmlns:gml="http://www.opengis.net/gml/3.2"
    xmlns:bu-ext2d="http://inspire.ec.europa.eu/schemas/bu-ext2d/4.0"
    xmlns:bu-core2d="http://inspire.ec.europa.eu/schemas/bu-core2d/4.0">
  <wfs:member>
    <bu-ext2d:BuildingPart gml:id="ES.SDGC.BU.PATIO">
      <bu-ext2d:geometry2D>
        <bu-core2d:BuildingGeometry2D>
          <bu-core2d:geometry>
            <gml:Surface srsName="http://www.opengis.net/def/crs/EPSG/0/4258">
              <gml:patches>
                <gml:PolygonPatch>
                  <gml:exterior>
                    <gml:LinearRing>
                      <gml:posList srsDimension="2">27.91350 -15.40600 27.91350 -15.40588 27.91360 -15.40588 27.91360 -15.40600 27.91350 -15.40600</gml:posList>
                    </gml:LinearRing>
                  </gml:exterior>
                </gml:PolygonPatch>
              </gml:patches>
            </gml:Surface>
          </bu-core2d:geometry>
        </bu-core2d:BuildingGeometry2D>
      </bu-ext2d:geometry2D>
      <bu-ext2d:numberOfFloorsAboveGround>0</bu-ext2d:numberOfFloorsAboveGround>
    </bu-ext2d:BuildingPart>
  </wfs:member>
  <wfs:member>
    <bu-ext2d:BuildingPart gml:id="ES.SDGC.BU.FOUR_FLOORS">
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
      <bu-ext2d:numberOfFloorsAboveGround>4</bu-ext2d:numberOfFloorsAboveGround>
    </bu-ext2d:BuildingPart>
  </wfs:member>
  <wfs:member>
    <bu-ext2d:BuildingPart gml:id="ES.SDGC.BU.MISSING_FLOORS">
      <bu-ext2d:geometry2D>
        <bu-core2d:BuildingGeometry2D>
          <bu-core2d:geometry>
            <gml:Polygon srsName="EPSG:4258">
              <gml:exterior>
                <gml:LinearRing>
                  <gml:posList srsDimension="2">27.91450 -15.40450 27.91450 -15.40438 27.91460 -15.40438 27.91460 -15.40450 27.91450 -15.40450</gml:posList>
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
    parsed = parse_catastro_gml_buildings(xml_text.encode("iso-8859-1"))
    by_id = {entry["id"]: entry for entry in parsed}

    assert "ES.SDGC.BU.PATIO" not in by_id, f"0-floor patio should be skipped, got {parsed}"
    assert "ES.SDGC.BU.FOUR_FLOORS" in by_id
    assert "ES.SDGC.BU.MISSING_FLOORS" in by_id
    assert len(parsed) == 2

    assert float(by_id["ES.SDGC.BU.FOUR_FLOORS"]["height_m"]) == pytest.approx(12.4, abs=0.2)
    assert float(by_id["ES.SDGC.BU.MISSING_FLOORS"]["height_m"]) == pytest.approx(6.5, abs=0.2)


def test_lidar_inspect_and_refine_with_synthetic_las(tmp_path: Path) -> None:
    pytest.importorskip("laspy")
    from backend import lidar_pipeline

    origin_lat = 27.9136
    origin_lon = -15.4065
    base_elev_m = 50.0
    las_path, total_points = _build_synthetic_las_file(
        tmp_path / "synthetic_gran_canaria.las",
        lidar_pipeline,
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        base_elev_m=base_elev_m,
        zone=28,
    )

    info = lidar_pipeline.inspect_lidar_file(las_path, ref_latlon=(origin_lat, origin_lon))
    assert info["point_count"] == total_points
    assert "28N" in str(info["detected_crs"]) or "4083" in str(info["detected_crs"])
    assert info["classes"]["ground"] > 0
    assert info["classes"]["building"] > 0
    assert info["classes"]["vegetation"] > 0

    bounds = info["bounds_wgs84"]
    assert bounds["south"] <= origin_lat <= bounds["north"]
    assert bounds["west"] <= origin_lon <= bounds["east"]

    # Straight East road at y=0, z_rel=0 (absolute elevation 50.0 m).
    points = [
        {
            "x": float(i * 10.0),
            "y": 0.0,
            "z": 0.0,
            "distance": float(i * 10.0),
            "heading": 0.0,
            "grade": 0.0,
        }
        for i in range(13)
    ]
    origin_ll = {"lat": origin_lat, "lon": origin_lon, "elevation": base_elev_m}
    cols, rows = 33, 29
    terrain_grid = {
        "origin_x": -20.0,
        "origin_y": -60.0,
        "width_m": 160.0,
        "height_m": 140.0,
        "cols": cols,
        "rows": rows,
        "elevations": [[0.0 for _ in range(cols)] for _ in range(rows)],
    }
    buildings = [
        {
            "id": "bldg_lidar_0",
            "footprint": [
                {"x": 35.0, "y": 25.0},
                {"x": 55.0, "y": 25.0},
                {"x": 55.0, "y": 45.0},
                {"x": 35.0, "y": 45.0},
            ],
            "base_z": 0.0,
            "height_m": 6.5,
        }
    ]
    trees: list[dict[str, Any]] = []
    roundabouts: list[dict[str, Any]] = []

    result = lidar_pipeline.process_lidar_for_track(
        laz_path=las_path,
        points=points,
        origin_ll=origin_ll,
        terrain_grid=terrain_grid,
        buildings=buildings,
        trees=trees,
        roundabouts=roundabouts,
        road_width=7.0,
        shoulder_width=2.5,
    )

    assert int(result.get("buildings_refined", 0)) >= 1, f"Expected refined building, got {result}"
    refined_buildings = result.get("buildings", buildings)
    assert float(refined_buildings[0]["height_m"]) == pytest.approx(11.5, abs=0.8)
    assert int(result.get("trees_added", 0)) >= 10, f"Expected real Class 5 tree grove extracted, got {result}"


def test_api_lidar_upload_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("laspy")
    from backend import lidar_pipeline

    isolated_jobs_dir = tmp_path / "jobs"
    isolated_jobs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backend_main, "JOBS_DIR", isolated_jobs_dir)

    las_path, total_points = _build_synthetic_las_file(
        tmp_path / "upload_test.las",
        lidar_pipeline,
    )
    client = TestClient(backend_main.app)

    las_bytes = las_path.read_bytes()
    resp = client.post(
        "/lidar/upload",
        files={"file": ("upload_test.las", las_bytes, "application/octet-stream")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert isinstance(data["lidar_id"], str) and data["lidar_id"]
    assert data["point_count"] == total_points
    assert "28N" in str(data["detected_crs"]) or "4083" in str(data["detected_crs"])
    assert data["classes"]["ground"] > 0
    assert data["classes"]["building"] > 0
    assert data["classes"]["vegetation"] > 0
    for key in ("south", "north", "west", "east"):
        assert key in data["bounds_wgs84"]

    bad_resp = client.post(
        "/lidar/upload",
        files={"file": ("not_a_las.txt", b"invalid lidar payload", "text/plain")},
    )
    assert bad_resp.status_code in (400, 422), bad_resp.text


def _make_v5_variable_width_spec(slug: str = "tramo_v5_lanes_csp_test") -> dict[str, Any]:
    """Build a V5 steep +8/-8 m cross-slope spec transitioning smoothly from 2 to 4 lanes."""
    spec = make_sample_track_spec(
        name="Tramo V5 Lanes CSP Test",
        slug=slug,
        point_count=40,
        spacing_m=10.0,
    )
    points = spec["points"]

    # Smooth cosine ramp from 2 lanes (7.0 m) to 4 lanes (13.5 m) between indices 16..20.
    ramp_start, ramp_end = 16, 20
    for i, pt in enumerate(points):
        if i <= ramp_start:
            pt["lanes"] = 2
            pt["width"] = 7.0
        elif i >= ramp_end:
            pt["lanes"] = 4
            pt["width"] = 13.5
        else:
            t = (i - ramp_start) / float(ramp_end - ramp_start)
            s = 0.5 - 0.5 * math.cos(math.pi * t)
            pt["lanes"] = 2 if t < 0.5 else 4
            pt["width"] = round(7.0 + s * (13.5 - 7.0), 4)

    spec["lane_profile"] = {"min_lanes": 2, "max_lanes": 4, "dominant_lanes": 2}
    spec["routing_source"] = "offline_demo"
    spec["elevation_source"] = "ign_mdt05"
    spec["ortho_source"] = "ign_pnoa"
    spec["building_source"] = "catastro_es"

    # Roundabout cleanly inside the 2-lane section (index 9).
    rb_pt = points[9]
    cx, cy, cz = float(rb_pt["x"]), float(rb_pt["y"]), float(rb_pt["z"])
    inner_r, radius, outer_r = 6.0, 10.5, 15.0
    ring_count = 24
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

    # All 3 building styles well outside widened road + shoulder clearance.
    styles = (
        ("canarian_white", 22, 1.0, 6.2),
        ("terracotta_warm", 28, -1.0, 9.3),
        ("industrial_slate", 34, 1.0, 8.0),
    )
    buildings = []
    for idx, (style, pt_idx, side, height_m_b) in enumerate(styles):
        pt = points[pt_idx]
        h = float(pt["heading"])
        off = 32.0 * side
        bx = float(pt["x"]) - math.sin(h) * off
        by = float(pt["y"]) + math.cos(h) * off
        bz = float(pt["z"]) + side * 6.5
        buildings.append(
            {
                "id": f"v5_b_{idx}_{style}",
                "style": style,
                "footprint": [
                    {"x": round(bx - 5.5, 3), "y": round(by - 4.5, 3)},
                    {"x": round(bx + 5.5, 3), "y": round(by - 4.5, 3)},
                    {"x": round(bx + 5.5, 3), "y": round(by + 4.5, 3)},
                    {"x": round(bx - 5.5, 3), "y": round(by + 4.5, 3)},
                ],
                "base_z": round(bz, 3),
                "height_m": height_m_b,
            }
        )

    spec["scenery"] = {
        "buildings": buildings,
        "trees": [],
        "guardrails": [],
        "chevrons": [],
        "street_lamps": [],
    }
    spec["stats"]["roundabout_count"] = 1
    spec["stats"]["building_count"] = len(buildings)
    spec["stats"]["tree_count"] = 0
    spec["stats"]["guardrail_count"] = 0
    return spec


def test_dynamic_lanes_variable_width_blender_kn5(
    tmp_path: Path,
    repo_root: Path,
) -> None:
    blender_exe = resolve_blender_executable()
    if not blender_exe:
        pytest.skip("Blender executable not found via BLENDER_PATH, backend/.env, or PATH")

    from blender_scripts.kn5_exporter import validate_kn5_file

    script_path = repo_root / "blender_scripts" / "generate_track.py"
    assert script_path.is_file(), f"Missing Blender script: {script_path}"

    work_dir = tmp_path / "blender_v5_in"
    work_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (256, 256), color=(112, 102, 86)).save(
        work_dir / "terrain_ortho.png", format="PNG"
    )

    spec = _make_v5_variable_width_spec()
    spec_path = work_dir / "track_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    out_dir = tmp_path / "blender_v5_out"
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
        f"Blender V5 exited with code {proc.returncode}\n"
        f"STDOUT tail:\n{proc.stdout[-2000:]}\n"
        f"STDERR tail:\n{proc.stderr[-2000:]}"
    )

    kn5_path = out_dir / f"{spec['slug']}.kn5"
    assert kn5_path.is_file(), f"Expected V5 KN5 not created: {kn5_path}"

    report = validate_kn5_file(kn5_path)
    assert report["valid"] is True, f"KN5 validation failed: {report}"
    assert report["bytes_consumed"] == report["file_size"]

    mesh_names = {str(m["name"]) for m in report["meshes"]}
    expected_groups = (
        "1ROAD_asphalt",
        "1ROAD_asphalt_4lane",
        "1WALL_buildings",
        "ROOF_buildings",
        "1WALL_buildings_warm",
        "ROOF_buildings_tile",
        "1WALL_buildings_ind",
        "ROOF_buildings_ind",
        "1GRASS_terrain",
        "1GRASS_terrain_far",
    )
    for group in expected_groups:
        assert _has_mesh_group(mesh_names, group), (
            f"Missing mesh group {group!r} in KN5 (got {sorted(mesh_names)})"
        )

    all_verts = _read_kn5_mesh_vertices(kn5_path)
    near_verts = _collect_mesh_group_vertices(all_verts, "1GRASS_terrain")
    far_verts = _collect_mesh_group_vertices(all_verts, "1GRASS_terrain_far")
    assert near_verts, "Expected non-empty vertices for 1GRASS_terrain"
    assert far_verts, "Expected non-empty vertices for 1GRASS_terrain_far"

    points = spec["points"]
    default_w = float(spec["road_width"])
    shoulder_w = float(spec["shoulder_width"])
    rb = spec["roundabouts"][0]
    rb_cx, rb_cy, rb_z = float(rb["center_x"]), float(rb["center_y"]), float(rb["z"])
    rb_outer = float(rb["outer_radius"])

    protrusions: list[str] = []
    for label, verts in (("1GRASS_terrain", near_verts), ("1GRASS_terrain_far", far_verts)):
        for x, y, z, _u, _v in verts:
            dist_road, z_road, width_here = _nearest_road_segment_width_and_z(x, y, points, default_w)
            corridor_half = width_here * 0.5 + shoulder_w
            if dist_road <= corridor_half + 0.05 and z > z_road + 0.01:
                protrusions.append(
                    f"{label} at ({x:.2f}, {y:.2f}): z={z:.3f} > z_road={z_road:.3f} "
                    f"(dist={dist_road:.2f}m, corridor_half={corridor_half:.2f}m)"
                )
            dist_rb = math.hypot(x - rb_cx, y - rb_cy)
            if dist_rb <= rb_outer + 0.05 and z > rb_z + 0.01:
                protrusions.append(
                    f"{label} at ({x:.2f}, {y:.2f}): z={z:.3f} > rb_z={rb_z:.3f} (rb_dist={dist_rb:.2f}m)"
                )

    assert not protrusions, (
        f"Terrain vertices protrude above variable-width road/roundabout ({len(protrusions)}):\n"
        + "\n".join(protrusions[:10])
    )


def test_ac_packager_includes_csp_ext_config_and_detail_textures(
    tmp_path: Path,
    sample_track_spec: dict,
    dummy_fbx_path: Path,
    dummy_kn5_path: Path,
) -> None:
    slug = sample_track_spec["slug"]
    out_zip = tmp_path / f"{slug}_v5_csp.zip"
    package_track(
        track_spec=sample_track_spec,
        fbx_path=dummy_fbx_path,
        kn5_path=dummy_kn5_path,
        output_zip_path=out_zip,
    )

    prefix = f"content/tracks/{slug}"
    ext_config_entry = f"{prefix}/extension/ext_config.ini"
    png_entries = (
        f"{prefix}/extension/terrain_detail.png",
        f"{prefix}/extension/terrain_detail_nm.png",
        f"{prefix}/extension/asphalt_nm.png",
    )

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        assert all("\\" not in n for n in names), f"Backslash in ZIP member names: {names}"
        name_set = set(names)

        assert ext_config_entry in name_set, f"Missing {ext_config_entry} in ZIP"
        ext_cfg = zf.read(ext_config_entry).decode("utf-8")
        for section in ("[GRASS_FX]", "[SHADER_REPLACEMENT_0]", "[LIGHT_SERIES_0]", "[RAIN_FX]"):
            assert section in ext_cfg, f"Missing {section} in extension/ext_config.ini"

        for entry in png_entries:
            assert entry in name_set, f"Missing {entry} in ZIP"
            raw = zf.read(entry)
            with Image.open(io.BytesIO(raw)) as img:
                img.verify()
            with Image.open(io.BytesIO(raw)) as img:
                assert img.format == "PNG", f"{entry} is not PNG (got {img.format})"
                assert img.size == (512, 512), f"{entry} expected 512x512, got {img.size}"
