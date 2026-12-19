"""Integration tests for headless Blender KN5 export and pure-Python validator."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import pytest

from tests.conftest import make_sample_track_spec, resolve_blender_executable


def _make_track_spec_with_roundabout(slug: str = "tramo_rotonda_kn5_test") -> dict:
    """Build a deterministic Contract B v2 track spec containing one roundabout."""
    spec = make_sample_track_spec(
        name="Tramo Rotonda KN5 Test",
        slug=slug,
        point_count=40,
        spacing_m=10.0,
    )
    points = spec["points"]
    mid = points[len(points) // 2]
    cx = float(mid["x"])
    cy = float(mid["y"])
    cz = float(mid["z"])
    inner_r = 6.0
    radius = 10.5
    outer_r = 15.0
    ring_count = 24
    ring_points = [
        {
            "x": round(cx + radius * math.cos(2.0 * math.pi * i / ring_count), 4),
            "y": round(cy + radius * math.sin(2.0 * math.pi * i / ring_count), 4),
            "z": round(cz, 4),
        }
        for i in range(ring_count)
    ]

    spec["routing_source"] = "offline_demo"
    spec["roundabouts"] = [
        {
            "id": "roundabout_0",
            "center_x": round(cx, 4),
            "center_y": round(cy, 4),
            "z": round(cz, 4),
            "radius": radius,
            "inner_radius": inner_r,
            "outer_radius": outer_r,
            "ring_points": ring_points,
        }
    ]
    spec["stats"]["roundabout_count"] = 1
    return spec


def _extract_name(entry: object) -> str:
    if isinstance(entry, dict):
        return str(entry.get("name", ""))
    return str(entry)


def _extract_forward_z_ac(matrix: list[list[float]]) -> tuple[float, float, float]:
    """Extract normalized AC local +Z forward vector from a 4x4 transform matrix.

    ``validate_kn5_file`` transposes the serialized KN5 row-major matrix back
    to standard column-vector ``mat[row][col]`` layout, where column 0 = +X,
    column 1 = +Y, column 2 = +Z (forward), and column 3 = translation.
    """
    fx, fy, fz = float(matrix[0][2]), float(matrix[1][2]), float(matrix[2][2])
    length = math.sqrt(fx * fx + fy * fy + fz * fz)
    assert length > 1e-6, f"Degenerate forward vector in transform matrix: {matrix}"
    return fx / length, fy / length, fz / length


def test_blender_exports_valid_kn5_with_roundabout_and_aligned_start(
    tmp_path: Path,
    repo_root: Path,
) -> None:
    blender_exe = resolve_blender_executable()
    if not blender_exe:
        pytest.skip("Blender executable not found via BLENDER_PATH, backend/.env, or PATH")

    from blender_scripts.kn5_exporter import validate_kn5_file

    script_path = repo_root / "blender_scripts" / "generate_track.py"
    assert script_path.is_file(), f"Missing Blender script: {script_path}"

    spec = _make_track_spec_with_roundabout()
    spec_path = tmp_path / "roundabout_track_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    out_dir = tmp_path / "blender_kn5_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        blender_exe,
        "--background",
        "--python",
        str(script_path),
        "--",
        "--input",
        str(spec_path),
        "--output",
        str(out_dir),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Blender exited with code {proc.returncode}\n"
        f"STDOUT tail:\n{proc.stdout[-2000:]}\n"
        f"STDERR tail:\n{proc.stderr[-2000:]}"
    )

    slug = spec["slug"]
    kn5_path = out_dir / f"{slug}.kn5"
    assert kn5_path.is_file(), f"Expected KN5 not created: {kn5_path}"
    assert kn5_path.stat().st_size > 0

    fbx_path = out_dir / f"{slug}.fbx"
    assert fbx_path.is_file(), f"Expected FBX not created: {fbx_path}"

    info_path = out_dir / "blender_export_info.json"
    assert info_path.is_file(), f"Missing export info JSON: {info_path}"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert info.get("kn5_path"), f"Missing kn5_path in blender_export_info.json: {info}"
    assert len(info.get("roundabout_meshes", [])) >= 1, (
        f"Expected roundabout_meshes in export info: {info}"
    )

    report = validate_kn5_file(kn5_path)
    assert report["valid"] is True, f"KN5 validation failed: {report}"
    assert report["version"] == 5
    assert report["bytes_consumed"] == report["file_size"]
    assert report["total_vertices"] > 0
    assert report["total_triangles"] > 0

    # Textures check
    textures = report["textures"]
    assert textures, "Expected non-empty textures list in KN5"
    texture_names = {_extract_name(t) for t in textures}
    required_textures = {
        "asphalt.png",
        "grass.png",
        "kerb.png",
        "asphalt_roundabout.png",
    }
    missing_textures = required_textures - texture_names
    assert not missing_textures, (
        f"Missing expected textures in KN5: {sorted(missing_textures)} (got {sorted(texture_names)})"
    )

    # Materials check: all must use ksPerPixel
    materials = report["materials"]
    assert materials, "Expected non-empty materials list in KN5"
    for mat in materials:
        assert isinstance(mat, dict), f"Unexpected material entry format: {mat!r}"
        assert mat.get("shader") == "ksPerPixel", (
            f"Expected shader ksPerPixel for material {mat!r}"
        )

    # Meshes check
    mesh_names = {_extract_name(m) for m in report["meshes"]}
    required_meshes = {
        "1ROAD_asphalt",
        "1GRASS_terrain",
        "1ROAD_roundabout_0",
        "1KERB_island_0",
        "1GRASS_island_0",
    }
    missing_meshes = required_meshes - mesh_names
    assert not missing_meshes, (
        f"Missing expected meshes in KN5: {sorted(missing_meshes)} (got {sorted(mesh_names)})"
    )

    # Dummies check
    dummies = report["dummies"]
    required_dummies = {
        "AC_START_0",
        "AC_PIT_0",
        "AC_HOTLAP_START_0",
        "AC_TIME_0_L",
        "AC_TIME_0_R",
    }
    missing_dummies = required_dummies - set(dummies.keys())
    assert not missing_dummies, (
        f"Missing required AC dummies in KN5: {sorted(missing_dummies)} (got {sorted(dummies.keys())})"
    )

    # Verify AC_START_0 transform matrix is 4x4 finite and forward +Z aligns with AC track direction
    start_dummy = dummies["AC_START_0"]
    matrix = start_dummy.get("transform")
    assert isinstance(matrix, list) and len(matrix) == 4, (
        f"Expected 4x4 transform matrix for AC_START_0, got: {matrix!r}"
    )
    for row in matrix:
        assert isinstance(row, list) and len(row) == 4, (
            f"Expected 4 columns in transform row, got: {row!r}"
        )
        for val in row:
            assert math.isfinite(float(val)), f"Non-finite value in AC_START_0 matrix: {matrix!r}"

    p0 = spec["points"][0]
    p1 = spec["points"][1]
    dx = float(p1["x"]) - float(p0["x"])
    dy = float(p1["y"]) - float(p0["y"])
    # Blender ENU (x=East, y=North, z=Up) -> AC (X=x, Y=z, Z=-y)
    tx, ty, tz = dx, 0.0, -dy
    tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
    assert tlen > 1e-6
    track_dir_ac = (tx / tlen, ty / tlen, tz / tlen)

    fwd_ac = _extract_forward_z_ac(matrix)
    dot = fwd_ac[0] * track_dir_ac[0] + fwd_ac[1] * track_dir_ac[1] + fwd_ac[2] * track_dir_ac[2]
    assert dot > 0.7, (
        f"AC_START_0 forward +Z {fwd_ac} does not align with AC track direction {track_dir_ac} "
        f"(dot={dot:.4f}, matrix={matrix})"
    )


def _make_v3_track_spec_with_ortho_and_scenery(slug: str = "tramo_v3_scenery_test") -> dict:
    """Build a deterministic V3 track spec with terrain_grid, ortho, roundabout, and scenery."""
    spec = _make_track_spec_with_roundabout(slug=slug)
    points = spec["points"]
    xs = [float(p["x"]) for p in points]
    ys = [float(p["y"]) for p in points]
    zs = [float(p["z"]) for p in points]

    margin = 120.0
    origin_x = round(min(xs) - margin, 2)
    origin_y = round(min(ys) - margin, 2)
    width_m = round((max(xs) + margin) - origin_x, 2)
    height_m = round((max(ys) + margin) - origin_y, 2)
    cols, rows = 16, 16

    elevations: list[list[float]] = []
    for r in range(rows):
        row_vals: list[float] = []
        gy = origin_y + (r / (rows - 1)) * height_m
        for c in range(cols):
            gx = origin_x + (c / (cols - 1)) * width_m
            # Nearest centerline height + gentle surrounding relief.
            best_i = min(range(len(points)), key=lambda i: (xs[i] - gx) ** 2 + (ys[i] - gy) ** 2)
            relief = 2.0 * math.sin(gx / 80.0) + 1.5 * math.cos(gy / 90.0)
            row_vals.append(round(zs[best_i] + relief, 3))
        elevations.append(row_vals)

    spec["elevation_source"] = "ign_mdt05"
    spec["ortho_source"] = "ign_pnoa"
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

    # Build 3 buildings well outside road and roundabout clearance.
    buildings = []
    for b_idx, pt_idx in enumerate((6, 12, 30)):
        pt = points[pt_idx]
        bx = float(pt["x"])
        by = float(pt["y"]) + 28.0 * (1.0 if b_idx % 2 == 0 else -1.0)
        bz = float(pt["z"])
        buildings.append(
            {
                "id": f"building_{b_idx}",
                "footprint": [
                    {"x": round(bx - 5.0, 3), "y": round(by - 4.0, 3)},
                    {"x": round(bx + 5.0, 3), "y": round(by - 4.0, 3)},
                    {"x": round(bx + 5.0, 3), "y": round(by + 4.0, 3)},
                    {"x": round(bx - 5.0, 3), "y": round(by + 4.0, 3)},
                ],
                "base_z": round(bz, 3),
                "height_m": 6.5 + b_idx * 2.0,
            }
        )

    # 10 roadside trees outside clearance.
    trees = []
    for t_idx in range(10):
        pt = points[3 + t_idx * 3]
        side = 1.0 if t_idx % 2 == 0 else -1.0
        tx = float(pt["x"])
        ty = float(pt["y"]) + side * 20.0
        tz = float(pt["z"])
        trees.append(
            {
                "x": round(tx, 3),
                "y": round(ty, 3),
                "z": round(tz, 3),
                "height_m": 7.5 + (t_idx % 3) * 1.5,
                "radius_m": 2.6,
            }
        )

    # 1 guardrail polyline flanking early section.
    guardrail_pts = []
    for pt in points[4:12]:
        h = float(pt["heading"])
        off = 5.2
        gx = float(pt["x"]) - math.sin(h) * off
        gy = float(pt["y"]) + math.cos(h) * off
        guardrail_pts.append({"x": round(gx, 3), "y": round(gy, 3), "z": round(float(pt["z"]), 3)})
    guardrails = [{"id": "guardrail_0", "points": guardrail_pts}]

    # 2 chevron warning signs.
    chevrons = [
        {
            "x": round(float(points[8]["x"]) - math.sin(float(points[8]["heading"])) * 5.8, 3),
            "y": round(float(points[8]["y"]) + math.cos(float(points[8]["heading"])) * 5.8, 3),
            "z": round(float(points[8]["z"]), 3),
            "heading": float(points[8]["heading"]),
            "direction": "right",
        },
        {
            "x": round(float(points[10]["x"]) - math.sin(float(points[10]["heading"])) * 5.8, 3),
            "y": round(float(points[10]["y"]) + math.cos(float(points[10]["heading"])) * 5.8, 3),
            "z": round(float(points[10]["z"]), 3),
            "heading": float(points[10]["heading"]),
            "direction": "right",
        },
    ]

    # 4 street lamps around the roundabout outer ring.
    rb = spec["roundabouts"][0]
    street_lamps = []
    for l_idx in range(4):
        ang = 2.0 * math.pi * l_idx / 4.0
        lx = float(rb["center_x"]) + (float(rb["outer_radius"]) + 2.2) * math.cos(ang)
        ly = float(rb["center_y"]) + (float(rb["outer_radius"]) + 2.2) * math.sin(ang)
        street_lamps.append(
            {
                "x": round(lx, 3),
                "y": round(ly, 3),
                "z": round(float(rb["z"]), 3),
                "heading": round(ang + math.pi, 6),
            }
        )

    spec["scenery"] = {
        "buildings": buildings,
        "trees": trees,
        "guardrails": guardrails,
        "chevrons": chevrons,
        "street_lamps": street_lamps,
    }
    spec["stats"]["building_count"] = len(buildings)
    spec["stats"]["tree_count"] = len(trees)
    spec["stats"]["guardrail_count"] = len(guardrails)
    return spec


def test_blender_exports_valid_v3_kn5_with_ortho_terrain_and_scenery(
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

    work_dir = tmp_path / "blender_v3_in"
    work_dir.mkdir(parents=True, exist_ok=True)
    ortho_path = work_dir / "terrain_ortho.png"
    Image.new("RGB", (256, 256), color=(118, 128, 92)).save(ortho_path, format="PNG")

    spec = _make_v3_track_spec_with_ortho_and_scenery()
    spec_path = work_dir / "track_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    out_dir = tmp_path / "blender_v3_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        blender_exe,
        "--background",
        "--python",
        str(script_path),
        "--",
        "--input",
        str(spec_path),
        "--output",
        str(out_dir),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Blender V3 exited with code {proc.returncode}\n"
        f"STDOUT tail:\n{proc.stdout[-2000:]}\n"
        f"STDERR tail:\n{proc.stderr[-2000:]}"
    )

    slug = spec["slug"]
    kn5_path = out_dir / f"{slug}.kn5"
    assert kn5_path.is_file(), f"Expected V3 KN5 not created: {kn5_path}"

    info_path = out_dir / "blender_export_info.json"
    assert info_path.is_file(), f"Missing export info JSON: {info_path}"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert info.get("ortho_embedded") is True, f"Expected ortho_embedded=True: {info}"
    assert info.get("terrain_mode") == "grid", f"Expected terrain_mode='grid': {info}"
    assert len(info.get("scenery_meshes", [])) > 0, f"Expected scenery_meshes populated: {info}"

    report = validate_kn5_file(kn5_path)
    assert report["valid"] is True, f"V3 KN5 validation failed: {report}"
    assert report["version"] == 5
    assert report["bytes_consumed"] == report["file_size"]
    assert report["total_vertices"] > 0
    assert report["total_triangles"] > 0

    texture_names = {_extract_name(t) for t in report["textures"]}
    required_textures = {
        "asphalt.png",
        "grass.png",
        "kerb.png",
        "asphalt_roundabout.png",
        "terrain_ortho.png",
    }
    missing_textures = required_textures - texture_names
    assert not missing_textures, (
        f"Missing expected V3 textures in KN5: {sorted(missing_textures)} (got {sorted(texture_names)})"
    )

    mesh_names = {_extract_name(m) for m in report["meshes"]}
    required_meshes = {
        "1ROAD_asphalt",
        "1GRAVEL_shoulder",
        "1GRASS_terrain",
        "1ROAD_roundabout_0",
        "1KERB_island_0",
        "1GRASS_island_0",
        "1WALL_guardrail",
        "1WALL_buildings",
        "ROOF_buildings",
        "TREE_trunks",
        "TREE_canopies",
        "SIGN_chevrons",
        "LAMP_posts",
        "GANTRY_start",
        "GANTRY_finish",
    }
    missing_meshes = required_meshes - mesh_names
    assert not missing_meshes, (
        f"Missing expected V3 meshes in KN5: {sorted(missing_meshes)} (got {sorted(mesh_names)})"
    )
