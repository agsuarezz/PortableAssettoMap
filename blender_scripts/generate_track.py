"""Headless Blender script to generate a drivable Assetto Corsa point-to-point track.

Usage:
    blender --background --python blender_scripts/generate_track.py -- \
        --input <track_spec.json> --output <output_dir>

Compatible with Blender 3.6, 4.x, and 5.x (no deprecated use_auto_smooth).
Zero external dependencies outside Blender's bundled Python/bpy/mathutils.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

import bpy
from mathutils import Vector

ROAD_MESH_NAME = "1ROAD_asphalt"
SHOULDER_MESH_NAME = "1GRAVEL_shoulder"
TERRAIN_MESH_NAME = "1GRASS_terrain"
TERRAIN_FAR_MESH_NAME = "1GRASS_terrain_far"
GUARDRAIL_MESH_NAME = "1WALL_guardrail"
BUILDING_WALL_MESH_NAME = "1WALL_buildings"
BUILDING_ROOF_MESH_NAME = "ROOF_buildings"
TREE_TRUNK_MESH_NAME = "TREE_trunks"
TREE_CANOPY_MESH_NAME = "TREE_canopies"
CHEVRON_MESH_NAME = "SIGN_chevrons"
LAMP_MESH_NAME = "LAMP_posts"
GANTRY_START_MESH_NAME = "GANTRY_start"
GANTRY_FINISH_MESH_NAME = "GANTRY_finish"
GANTRY_POSTS_MESH_NAME = "GANTRY_posts"

ROAD_MATERIAL_NAME = "ROAD_asphalt"
ROAD_ROUNDABOUT_MATERIAL_NAME = "ROAD_roundabout"
TERRAIN_MATERIAL_NAME = "GRASS_terrain"
GRASS_ISLAND_MATERIAL_NAME = "GRASS_island"
KERB_MATERIAL_NAME = "KERB_roundabout"
GRAVEL_MATERIAL_NAME = "GRAVEL_shoulder"
GUARDRAIL_MATERIAL_NAME = "WALL_guardrail"
BUILDING_WALL_MATERIAL_NAME = "BUILDING_wall"
BUILDING_ROOF_MATERIAL_NAME = "BUILDING_roof"
TREE_TRUNK_MATERIAL_NAME = "TREE_bark"
TREE_CANOPY_MATERIAL_NAME = "TREE_foliage"
CHEVRON_MATERIAL_NAME = "SIGN_chevron"
LAMP_MATERIAL_NAME = "LAMP_metal"
GANTRY_MATERIAL_NAME = "GANTRY_banner"

LANE_MESH_AND_MATERIAL: dict[int, tuple[str, str]] = {
    1: ("1ROAD_asphalt_1lane", "ROAD_asphalt_1lane"),
    2: (ROAD_MESH_NAME, ROAD_MATERIAL_NAME),
    3: ("1ROAD_asphalt_3lane", "ROAD_asphalt_3lane"),
    4: ("1ROAD_asphalt_4lane", "ROAD_asphalt_4lane"),
}

BUILDING_STYLE_SPECS: dict[
    str,
    tuple[
        str,
        str,
        tuple[float, float, float, float],
        str,
        str,
        tuple[float, float, float, float],
    ],
] = {
    "canarian_white": (
        BUILDING_WALL_MESH_NAME,
        BUILDING_WALL_MATERIAL_NAME,
        (0.82, 0.78, 0.70, 1.0),
        BUILDING_ROOF_MESH_NAME,
        BUILDING_ROOF_MATERIAL_NAME,
        (0.30, 0.30, 0.31, 1.0),
    ),
    "terracotta_warm": (
        "1WALL_buildings_warm",
        "BUILDING_wall_warm",
        (0.75, 0.54, 0.37, 1.0),
        "ROOF_buildings_tile",
        "BUILDING_roof_tile",
        (0.60, 0.32, 0.22, 1.0),
    ),
    "industrial_slate": (
        "1WALL_buildings_ind",
        "BUILDING_wall_ind",
        (0.56, 0.58, 0.60, 1.0),
        "ROOF_buildings_ind",
        "BUILDING_roof_ind",
        (0.33, 0.36, 0.40, 1.0),
    ),
}

EMPTY_HEIGHT_ABOVE_ROAD = 0.8
ROUNDABOUT_SEGMENTS = 48
CORRIDOR_MASK_RADIUS_M = 160.0
FAR_CORRIDOR_RADIUS_M = 280.0
FAR_ROAD_CUTOUT_M = 45.0
FAR_ROUNDABOUT_CUTOUT_PAD_M = 30.0
FAR_BOUNDARY_DIP_M = 1.2
NEAR_TERRAIN_OFFSETS: tuple[float, ...] = (0.0, 3.0, 8.0, 16.0, 30.0, 50.0, 70.0)
NEAR_TERRAIN_BLEND_M = 18.0

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from kn5_exporter import export_scene_to_kn5


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments appearing strictly after '--'."""
    if argv is None:
        argv = sys.argv
    if "--" in argv:
        script_args = argv[argv.index("--") + 1 :]
    else:
        script_args = []

    parser = argparse.ArgumentParser(
        description="Generate an Assetto Corsa FBX track mesh from a JSON track spec."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to input track_spec.json file.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Directory where <slug>.fbx and blender_export_info.json are written.",
    )
    return parser.parse_args(script_args)


def load_spec(spec_path: Path) -> dict[str, Any]:
    """Load and validate minimal structure of track_spec.json."""
    with spec_path.open("r", encoding="utf-8") as f:
        spec = json.load(f)

    points = spec.get("points")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("track_spec.json must contain at least 2 points.")
    return spec


def _station_width(p: dict[str, Any], default_road_width: float) -> float:
    """Return clamped per-station road width in meters (>= 3.0)."""
    raw = p.get("width", default_road_width)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = float(default_road_width)
    if not math.isfinite(val):
        val = float(default_road_width)
    return max(val, 3.0)


def _station_lanes(p: dict[str, Any]) -> int:
    """Return clamped per-station lane count in [1, 4] (default 2)."""
    raw = p.get("lanes", 2)
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        val = 2
    return max(1, min(4, val))


def _sample_station_width(
    points: list[dict[str, float]],
    target_distance: float,
    default_road_width: float,
) -> float:
    """Linearly interpolate road width at a target longitudinal distance."""
    if not points:
        return max(float(default_road_width), 3.0)
    if target_distance <= points[0]["distance"]:
        return _station_width(points[0], default_road_width)
    if target_distance >= points[-1]["distance"]:
        return _station_width(points[-1], default_road_width)
    for i in range(len(points) - 1):
        d0 = points[i]["distance"]
        d1 = points[i + 1]["distance"]
        if d0 <= target_distance <= d1:
            span = max(d1 - d0, 1e-6)
            t = (target_distance - d0) / span
            w0 = _station_width(points[i], default_road_width)
            w1 = _station_width(points[i + 1], default_road_width)
            return w0 + (w1 - w0) * t
    return _station_width(points[-1], default_road_width)


def normalize_points(raw_points: list[dict[str, Any]]) -> list[dict[str, float]]:
    """Normalize point dicts and fill optional derived fields (including width & lanes)."""
    pts: list[dict[str, float]] = []
    cum_dist = 0.0
    prev_x = 0.0
    prev_y = 0.0
    prev_z = 0.0

    for idx, p in enumerate(raw_points):
        x = float(p["x"])
        y = float(p["y"])
        z = float(p["z"])

        if idx > 0:
            ds = math.hypot(x - prev_x, y - prev_y)
            cum_dist += ds
        else:
            ds = 0.0

        dist = float(p.get("distance", cum_dist))
        heading = float(p["heading"]) if "heading" in p and p["heading"] is not None else None
        grade = float(p["grade"]) if "grade" in p and p["grade"] is not None else None

        pt_dict: dict[str, float] = {
            "x": x,
            "y": y,
            "z": z,
            "distance": dist,
            "heading": heading if heading is not None else 0.0,
            "has_heading": 1.0 if heading is not None else 0.0,
            "grade": grade if grade is not None else 0.0,
            "has_grade": 1.0 if grade is not None else 0.0,
        }
        if "width" in p and p["width"] is not None:
            try:
                w_val = float(p["width"])
                if math.isfinite(w_val):
                    pt_dict["width"] = max(w_val, 3.0)
            except (TypeError, ValueError):
                pass
        if "lanes" in p and p["lanes"] is not None:
            try:
                pt_dict["lanes"] = float(max(1, min(4, int(round(float(p["lanes"]))))))
            except (TypeError, ValueError):
                pass

        pts.append(pt_dict)
        prev_x, prev_y, prev_z = x, y, z

    # Backfill missing headings/grades from finite differences.
    n = len(pts)
    for i in range(n):
        p_prev = pts[max(0, i - 1)]
        p_next = pts[min(n - 1, i + 1)]
        dx = p_next["x"] - p_prev["x"]
        dy = p_next["y"] - p_prev["y"]
        dz = p_next["z"] - p_prev["z"]
        horiz = math.hypot(dx, dy)
        if not pts[i]["has_heading"] and horiz > 1e-6:
            pts[i]["heading"] = math.atan2(dy, dx)
        if not pts[i]["has_grade"] and horiz > 1e-6:
            pts[i]["grade"] = dz / horiz

    return pts


def compute_frames(
    points: list[dict[str, float]], smooth_window: int = 2
) -> tuple[list[Vector], list[Vector], list[Vector]]:
    """Compute smoothed horizontal tangents, right normals, and 3D tangents.

    Right vector in XY plane for tangent (tx, ty, 0) with +Z up is (ty, -tx, 0).
    """
    n = len(points)
    raw_xy_tangents: list[Vector] = []
    raw_3d_tangents: list[Vector] = []

    for i in range(n):
        p_prev = points[max(0, i - 1)]
        p_next = points[min(n - 1, i + 1)]
        dx = p_next["x"] - p_prev["x"]
        dy = p_next["y"] - p_prev["y"]
        dz = p_next["z"] - p_prev["z"]

        horiz_len = math.hypot(dx, dy)
        if horiz_len > 1e-6:
            tx_xy = dx / horiz_len
            ty_xy = dy / horiz_len
        else:
            h = points[i]["heading"]
            tx_xy = math.cos(h)
            ty_xy = math.sin(h)

        raw_xy_tangents.append(Vector((tx_xy, ty_xy, 0.0)))

        t3 = Vector((dx, dy, dz))
        if t3.length > 1e-6:
            t3.normalize()
        else:
            g = points[i]["grade"]
            t3 = Vector((tx_xy, ty_xy, g)).normalized()
        raw_3d_tangents.append(t3)

    # Weighted smoothing on horizontal tangents to reduce ribbon twist on sharp bends.
    xy_tangents: list[Vector] = []
    rights: list[Vector] = []
    tangents_3d: list[Vector] = []

    for i in range(n):
        acc = Vector((0.0, 0.0, 0.0))
        acc_3d = Vector((0.0, 0.0, 0.0))
        start_j = max(0, i - smooth_window)
        end_j = min(n - 1, i + smooth_window)
        for j in range(start_j, end_j + 1):
            w = float(smooth_window + 1 - abs(j - i))
            acc += raw_xy_tangents[j] * w
            acc_3d += raw_3d_tangents[j] * w

        if acc.length > 1e-6:
            acc.normalize()
        else:
            acc = raw_xy_tangents[i].copy()

        # Rotate tangent 90 degrees clockwise in XY plane -> right perpendicular.
        right = Vector((acc.y, -acc.x, 0.0)).normalized()
        xy_tangents.append(acc)
        rights.append(right)

        if acc_3d.length > 1e-6:
            acc_3d.normalize()
        else:
            acc_3d = raw_3d_tangents[i].copy()
        tangents_3d.append(acc_3d)

    return xy_tangents, rights, tangents_3d


def clear_scene() -> None:
    """Reset Blender to a completely empty scene."""
    bpy.ops.wm.read_factory_settings(use_empty=True)


def create_principled_material(
    name: str,
    base_color: tuple[float, float, float, float],
    roughness: float,
    specular: float = 0.25,
) -> bpy.types.Material:
    """Create a Principled BSDF material compatible with Blender 3.6, 4.x, and 5.x."""
    mat = bpy.data.materials.new(name=name)
    if bpy.app.version < (5, 0, 0):
        mat.use_nodes = True

    bsdf = None
    if mat.node_tree is not None:
        for node in mat.node_tree.nodes:
            if node.type == "BSDF_PRINCIPLED":
                bsdf = node
                break

    if bsdf is not None:
        if "Base Color" in bsdf.inputs:
            bsdf.inputs["Base Color"].default_value = base_color
        if "Roughness" in bsdf.inputs:
            bsdf.inputs["Roughness"].default_value = roughness
        if "Specular IOR Level" in bsdf.inputs:
            bsdf.inputs["Specular IOR Level"].default_value = specular
        elif "Specular" in bsdf.inputs:
            bsdf.inputs["Specular"].default_value = specular

    return mat


def _build_mesh_object(
    name: str,
    vertices: list[tuple[float, float, float]],
    faces: list[tuple[int, ...]],
    uv_per_vertex: list[tuple[float, float]],
    material: bpy.types.Material,
    smooth: bool = True,
) -> bpy.types.Object:
    """Create a mesh object with a repeatable UVMap and material."""
    mesh = bpy.data.meshes.new(name=name)
    mesh.from_pydata(vertices, [], faces)
    mesh.update()

    # Smooth shading compatible with Blender 3.6, 4.x, and 5.3 (no use_auto_smooth).
    if smooth:
        for poly in mesh.polygons:
            poly.use_smooth = True

    uv_layer = mesh.uv_layers.new(name="UVMap")
    for poly in mesh.polygons:
        for loop_idx in poly.loop_indices:
            vert_idx = mesh.loops[loop_idx].vertex_index
            uv_layer.data[loop_idx].uv = uv_per_vertex[vert_idx]

    if material is not None:
        mesh.materials.append(material)

    obj = bpy.data.objects.new(name=name, object_data=mesh)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def _get_or_create_material(
    name: str,
    base_color: tuple[float, float, float, float],
    roughness: float,
    specular: float = 0.20,
) -> bpy.types.Material:
    existing = bpy.data.materials.get(name)
    if existing is not None:
        return existing
    return create_principled_material(name, base_color, roughness, specular)


def build_shoulder_mesh(
    points: list[dict[str, float]],
    rights: list[Vector],
    road_width: float,
    shoulder_width: float,
    roundabouts: list[dict[str, float]] | None = None,
) -> bpy.types.Object:
    """Build drivable gravel shoulder strips flanking both sides of the asphalt ribbon."""
    shoulder_w = max(shoulder_width, 0.5)
    safe_shoulder = max(shoulder_w, 1.0)

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []

    def _depress_shoulder(x: float, y: float, z: float) -> float:
        if not roundabouts:
            return z
        out_z = z
        for rb in roundabouts:
            dx = x - rb["center_x"]
            dy = y - rb["center_y"]
            if dx * dx + dy * dy <= (rb["outer_radius"] + 0.5) ** 2:
                out_z = min(out_z, rb["z"] - 0.35)
        return out_z

    def _add_strip(side_sign: float) -> None:
        base_v = len(vertices)
        for p, right in zip(points, rights):
            half_w = _station_width(p, road_width) * 0.5
            center = Vector((p["x"], p["y"], p["z"]))
            dist = p["distance"]
            inner_pt = center + right * (side_sign * half_w)
            outer_pt = center + right * (side_sign * (half_w + shoulder_w))
            inner_z = _depress_shoulder(inner_pt.x, inner_pt.y, center.z - 0.04)
            outer_z = _depress_shoulder(outer_pt.x, outer_pt.y, center.z - 0.14)
            v_coord = dist / 4.0

            vertices.append((inner_pt.x, inner_pt.y, inner_z))
            uvs.append((0.0, v_coord))
            vertices.append((outer_pt.x, outer_pt.y, outer_z))
            uvs.append((shoulder_w / safe_shoulder, v_coord))

        for i in range(len(points) - 1):
            a = base_v + i * 2
            b = a + 1
            d = base_v + (i + 1) * 2
            c = d + 1
            if side_sign > 0:
                faces.append((a, b, c, d))
            else:
                faces.append((b, a, d, c))

    _add_strip(-1.0)
    _add_strip(1.0)

    mat = _get_or_create_material(
        GRAVEL_MATERIAL_NAME,
        base_color=(0.42, 0.36, 0.28, 1.0),
        roughness=0.92,
        specular=0.10,
    )
    return _build_mesh_object(SHOULDER_MESH_NAME, vertices, faces, uvs, mat)


def build_road_mesh(
    points: list[dict[str, float]],
    rights: list[Vector],
    road_width: float,
) -> list[bpy.types.Object]:
    """Build variable-width drivable asphalt ribbon mesh(es) grouped by lane count.

    Always guarantees a mesh named ``1ROAD_asphalt`` exists (holding 2-lane quads,
    or the dominant lane count when zero 2-lane segments are present). Non-2-lane
    segments emit ``1ROAD_asphalt_1lane``, ``1ROAD_asphalt_3lane``, and/or
    ``1ROAD_asphalt_4lane``.
    """
    n_pts = len(points)
    left_pts: list[tuple[float, float, float]] = []
    right_pts: list[tuple[float, float, float]] = []
    v_coords: list[float] = []
    widths: list[float] = [_station_width(p, road_width) for p in points]

    running_v = 0.0
    for i, (p, right) in enumerate(zip(points, rights)):
        w_i = widths[i]
        half_w = w_i * 0.5
        center = Vector((p["x"], p["y"], p["z"]))
        left_pt = center - right * half_w
        right_pt = center + right * half_w
        left_pts.append((left_pt.x, left_pt.y, left_pt.z))
        right_pts.append((right_pt.x, right_pt.y, right_pt.z))
        if i == 0:
            running_v = p["distance"] / max(w_i, 0.5)
        else:
            ds = max(p["distance"] - points[i - 1]["distance"], 0.0)
            avg_w = max(0.5 * (widths[i - 1] + w_i), 0.5)
            running_v += ds / avg_w
        v_coords.append(running_v)

    segments_by_lanes: dict[int, list[int]] = {}
    for seg_i in range(n_pts - 1):
        lanes = _station_lanes(points[seg_i])
        segments_by_lanes.setdefault(lanes, []).append(seg_i)

    if not segments_by_lanes:
        return []

    # Always ensure 1ROAD_asphalt exists (prefer 2-lane group, else dominant lane count).
    primary_lanes = (
        2
        if 2 in segments_by_lanes
        else max(segments_by_lanes.keys(), key=lambda l: (len(segments_by_lanes[l]), -abs(l - 2)))
    )

    ordered_lanes = [primary_lanes] + sorted(l for l in segments_by_lanes.keys() if l != primary_lanes)
    created_objs: list[bpy.types.Object] = []

    for lanes in ordered_lanes:
        seg_indices = segments_by_lanes[lanes]
        default_mesh_name, mat_name = LANE_MESH_AND_MATERIAL.get(
            lanes, (ROAD_MESH_NAME, ROAD_MATERIAL_NAME)
        )
        mesh_name = ROAD_MESH_NAME if lanes == primary_lanes else default_mesh_name

        vertices: list[tuple[float, float, float]] = []
        uvs: list[tuple[float, float]] = []
        faces: list[tuple[int, int, int, int]] = []
        station_pair_cache: dict[int, tuple[int, int]] = {}

        def _get_station_pair(idx: int) -> tuple[int, int]:
            pair = station_pair_cache.get(idx)
            if pair is not None:
                return pair
            l_idx = len(vertices)
            r_idx = l_idx + 1
            vertices.append(left_pts[idx])
            uvs.append((0.0, v_coords[idx]))
            vertices.append(right_pts[idx])
            uvs.append((1.0, v_coords[idx]))
            station_pair_cache[idx] = (l_idx, r_idx)
            return (l_idx, r_idx)

        # Build quad faces with upward-pointing (+Z) normals (CCW when viewed from above).
        for seg_i in seg_indices:
            l0, r0 = _get_station_pair(seg_i)
            l1, r1 = _get_station_pair(seg_i + 1)
            faces.append((l0, r0, r1, l1))

        mat = _get_or_create_material(
            mat_name,
            base_color=(0.11, 0.115, 0.125, 1.0),
            roughness=0.78,
            specular=0.22,
        )
        created_objs.append(_build_mesh_object(mesh_name, vertices, faces, uvs, mat))

    return created_objs


def _terrain_undulation(distance: float, lateral_abs: float, side_sign: float) -> float:
    """Deterministic gentle natural undulation for outer perimeter terrain."""
    if lateral_abs <= 0.0:
        return 0.0
    wave_a = math.sin(distance * 0.045 + side_sign * 0.9)
    wave_b = math.cos(distance * 0.019 - side_sign * 1.4)
    return (0.45 * wave_a + 0.35 * wave_b) * min(lateral_abs / 25.0, 1.0)


def _depress_for_roundabouts(
    x: float,
    y: float,
    z: float,
    roundabouts: list[dict[str, float]] | None,
) -> float:
    """Lower terrain vertices inside/around any roundabout footprint to avoid clipping."""
    if not roundabouts:
        return z
    out_z = z
    for rb in roundabouts:
        dx = x - rb["center_x"]
        dy = y - rb["center_y"]
        if dx * dx + dy * dy <= (rb["outer_radius"] + 1.5) ** 2:
            out_z = min(out_z, rb["z"] - 0.40)
    return out_z


def _normalize_roundabouts(raw_roundabouts: Any) -> list[dict[str, float]]:
    """Normalize roundabout spec dicts into clean numeric records."""
    if not isinstance(raw_roundabouts, list):
        return []
    result: list[dict[str, float]] = []
    for rb in raw_roundabouts:
        if not isinstance(rb, dict):
            continue
        cx = float(rb["center_x"])
        cy = float(rb["center_y"])
        rz = float(rb.get("z", 0.0))
        radius = float(rb.get("radius", 12.0))
        rb_width = max(float(rb.get("road_width", 7.0)), 2.0)
        inner_r = float(rb.get("inner_radius", max(radius - rb_width * 0.5, 1.5)))
        outer_r = float(rb.get("outer_radius", max(radius + rb_width * 0.5, inner_r + 2.0)))
        if outer_r <= inner_r + 0.5:
            outer_r = inner_r + max(rb_width, 2.0)
        result.append(
            {
                "center_x": cx,
                "center_y": cy,
                "z": rz,
                "radius": radius,
                "road_width": rb_width,
                "inner_radius": inner_r,
                "outer_radius": outer_r,
            }
        )
    return result


def build_roundabout_meshes(
    raw_roundabouts: Any,
    segments: int = ROUNDABOUT_SEGMENTS,
) -> list[str]:
    """Build 3D asphalt ring, beveled curb, and crowned grass island per roundabout."""
    roundabouts = _normalize_roundabouts(raw_roundabouts)
    if not roundabouts:
        return []

    rb_road_mat = create_principled_material(
        ROAD_ROUNDABOUT_MATERIAL_NAME,
        base_color=(0.11, 0.115, 0.125, 1.0),
        roughness=0.78,
        specular=0.22,
    )
    kerb_mat = create_principled_material(
        KERB_MATERIAL_NAME,
        base_color=(0.75, 0.16, 0.14, 1.0),
        roughness=0.65,
        specular=0.28,
    )
    grass_mat = _get_or_create_material(
        GRASS_ISLAND_MATERIAL_NAME,
        base_color=(0.18, 0.28, 0.12, 1.0),
        roughness=0.92,
        specular=0.10,
    )

    created_names: list[str] = []
    segs = max(int(segments), 24)
    two_pi = 2.0 * math.pi

    for idx, rb in enumerate(roundabouts):
        cx = rb["center_x"]
        cy = rb["center_y"]
        rz = rb["z"]
        r_in = rb["inner_radius"]
        r_out = rb["outer_radius"]
        r_mid = 0.5 * (r_in + r_out)
        safe_width = max(r_out - r_in, 1.0)
        circumference = two_pi * r_mid

        # 1. Asphalt ring: 1ROAD_roundabout_<i> (sits slightly above base z to avoid z-fighting)
        road_z = rz + 0.008
        r_verts: list[tuple[float, float, float]] = []
        r_uvs: list[tuple[float, float]] = []
        r_faces: list[tuple[int, int, int, int]] = []
        for s in range(segs + 1):
            t = s / float(segs)
            angle = t * two_pi
            ca = math.cos(angle)
            sa = math.sin(angle)
            v_coord = (t * circumference) / safe_width
            r_verts.append((cx + r_in * ca, cy + r_in * sa, road_z))
            r_uvs.append((0.0, v_coord))
            r_verts.append((cx + r_out * ca, cy + r_out * sa, road_z))
            r_uvs.append((1.0, v_coord))

        for s in range(segs):
            i0 = s * 2
            o0 = i0 + 1
            i1 = (s + 1) * 2
            o1 = i1 + 1
            # CCW in XY viewed from +Z -> upward (+Z) normal.
            r_faces.append((i0, o0, o1, i1))

        road_rb_name = f"1ROAD_roundabout_{idx}"
        _build_mesh_object(road_rb_name, r_verts, r_faces, r_uvs, rb_road_mat)
        created_names.append(road_rb_name)

        # 2. Beveled concrete curb: 1KERB_island_<i>
        k_inner = max(0.30, r_in - 0.65)
        k_top = max(k_inner + 0.15, r_in - 0.25)
        k_bevel = max(k_top + 0.08, r_in - 0.08)
        k_outer = max(k_bevel + 0.05, r_in + 0.05)
        kerb_profile = [
            (k_inner, rz + 0.12, 0.0),
            (k_top, rz + 0.12, 0.45),
            (k_bevel, rz + 0.075, 0.78),
            (k_outer, road_z, 1.0),
        ]
        k_cols = len(kerb_profile)
        k_circumference = two_pi * max(r_in - 0.25, 0.5)
        k_verts: list[tuple[float, float, float]] = []
        k_uvs: list[tuple[float, float]] = []
        k_faces: list[tuple[int, int, int, int]] = []
        for s in range(segs + 1):
            t = s / float(segs)
            angle = t * two_pi
            ca = math.cos(angle)
            sa = math.sin(angle)
            v_coord = (t * k_circumference) / 2.0
            for rad, pz, u_coord in kerb_profile:
                k_verts.append((cx + rad * ca, cy + rad * sa, pz))
                k_uvs.append((u_coord, v_coord))

        for s in range(segs):
            row0 = s * k_cols
            row1 = (s + 1) * k_cols
            for k in range(k_cols - 1):
                a = row0 + k
                b = row0 + k + 1
                c = row1 + k + 1
                d = row1 + k
                k_faces.append((a, b, c, d))

        kerb_name = f"1KERB_island_{idx}"
        _build_mesh_object(kerb_name, k_verts, k_faces, k_uvs, kerb_mat)
        created_names.append(kerb_name)

        # 3. Crowned grass island: 1GRASS_island_<i>
        dome_radius = max(0.25, r_in - 0.55)
        dome_rings = 4
        dome_edge_z = rz + 0.10
        dome_crown_h = 0.25  # Peak at rz + 0.35 m
        g_verts: list[tuple[float, float, float]] = [(cx, cy, dome_edge_z + dome_crown_h)]
        g_uvs: list[tuple[float, float]] = [(0.0, 0.0)]
        g_faces: list[tuple[int, ...]] = []
        grass_uv_scale = 8.0

        ring_offsets: list[int] = []
        for ring_i in range(1, dome_rings + 1):
            frac = ring_i / float(dome_rings)
            rad = dome_radius * frac
            # Smooth dome profile peaking at center.
            pz = dome_edge_z + dome_crown_h * (1.0 - frac * frac)
            ring_offsets.append(len(g_verts))
            for s in range(segs):
                angle = (s / float(segs)) * two_pi
                dx = rad * math.cos(angle)
                dy = rad * math.sin(angle)
                g_verts.append((cx + dx, cy + dy, pz))
                g_uvs.append((dx / grass_uv_scale, dy / grass_uv_scale))

        # Center cap triangles (CCW from above -> +Z normal).
        r0_start = ring_offsets[0]
        for s in range(segs):
            s_next = (s + 1) % segs
            g_faces.append((0, r0_start + s, r0_start + s_next))

        # Concentric outer quad bands.
        for ring_i in range(dome_rings - 1):
            inner_base = ring_offsets[ring_i]
            outer_base = ring_offsets[ring_i + 1]
            for s in range(segs):
                s_next = (s + 1) % segs
                a = inner_base + s
                b = outer_base + s
                c = outer_base + s_next
                d = inner_base + s_next
                g_faces.append((a, b, c, d))

        grass_island_name = f"1GRASS_island_{idx}"
        _build_mesh_object(grass_island_name, g_verts, g_faces, g_uvs, grass_mat)
        created_names.append(grass_island_name)

    return created_names


def _is_valid_terrain_grid(terrain_grid: Any) -> bool:
    if not isinstance(terrain_grid, dict):
        return False
    elevs = terrain_grid.get("elevations")
    if not isinstance(elevs, list) or len(elevs) < 2:
        return False
    first_row = elevs[0]
    if not isinstance(first_row, list) or len(first_row) < 2:
        return False
    try:
        w = float(terrain_grid["width_m"])
        h = float(terrain_grid["height_m"])
        float(terrain_grid["origin_x"])
        float(terrain_grid["origin_y"])
    except (KeyError, TypeError, ValueError):
        return False
    return w > 1.0 and h > 1.0


def _build_road_spatial_index(
    points: list[dict[str, float]],
    cell_size: float = 32.0,
) -> tuple[dict[tuple[int, int], list[int]], float]:
    """Spatial hash bucket index over road segment indices for fast distance queries."""
    buckets: dict[tuple[int, int], list[int]] = {}
    for seg_i in range(len(points) - 1):
        p0 = points[seg_i]
        p1 = points[seg_i + 1]
        min_cx = int(math.floor(min(p0["x"], p1["x"]) / cell_size))
        max_cx = int(math.floor(max(p0["x"], p1["x"]) / cell_size))
        min_cy = int(math.floor(min(p0["y"], p1["y"]) / cell_size))
        max_cy = int(math.floor(max(p0["y"], p1["y"]) / cell_size))
        for cx in range(min_cx, max_cx + 1):
            for cy in range(min_cy, max_cy + 1):
                buckets.setdefault((cx, cy), []).append(seg_i)
    return buckets, cell_size


def _nearest_road_info(
    x: float,
    y: float,
    points: list[dict[str, float]],
    buckets: dict[tuple[int, int], list[int]],
    cell_size: float,
    default_road_width: float = 7.0,
    max_search_m: float = 200.0,
) -> tuple[float, float, float]:
    """Return (horizontal_dist_m, interpolated_road_z, interpolated_width_m) to nearest segment."""
    cx0 = int(math.floor(x / cell_size))
    cy0 = int(math.floor(y / cell_size))
    max_ring = int(math.ceil(max_search_m / cell_size))
    best_d2 = float("inf")
    best_z = points[0]["z"]
    best_w = _station_width(points[0], default_road_width)
    seen_segs: set[int] = set()

    for ring in range(max_ring + 1):
        found_in_ring = False
        for dx_c in range(-ring, ring + 1):
            for dy_c in range(-ring, ring + 1):
                if ring > 0 and abs(dx_c) != ring and abs(dy_c) != ring:
                    continue
                seg_list = buckets.get((cx0 + dx_c, cy0 + dy_c))
                if not seg_list:
                    continue
                for seg_i in seg_list:
                    if seg_i in seen_segs:
                        continue
                    seen_segs.add(seg_i)
                    found_in_ring = True
                    p0 = points[seg_i]
                    p1 = points[seg_i + 1]
                    sx = p1["x"] - p0["x"]
                    sy = p1["y"] - p0["y"]
                    seg_len2 = sx * sx + sy * sy
                    if seg_len2 > 1e-8:
                        t = ((x - p0["x"]) * sx + (y - p0["y"]) * sy) / seg_len2
                        if t < 0.0:
                            t = 0.0
                        elif t > 1.0:
                            t = 1.0
                    else:
                        t = 0.0
                    px = p0["x"] + t * sx
                    py = p0["y"] + t * sy
                    d2 = (x - px) ** 2 + (y - py) ** 2
                    if d2 < best_d2:
                        best_d2 = d2
                        best_z = p0["z"] + t * (p1["z"] - p0["z"])
                        w0 = _station_width(p0, default_road_width)
                        w1 = _station_width(p1, default_road_width)
                        best_w = w0 + t * (w1 - w0)
        if found_in_ring and math.sqrt(best_d2) <= max(0.0, (ring - 0.5) * cell_size):
            break

    if not math.isfinite(best_d2):
        # Fallback full scan if point sits beyond max_search_m.
        for p in points:
            d2 = (x - p["x"]) ** 2 + (y - p["y"]) ** 2
            if d2 < best_d2:
                best_d2 = d2
                best_z = p["z"]
                best_w = _station_width(p, default_road_width)
    return math.sqrt(best_d2), best_z, best_w


def _nearest_road_distance_and_z(
    x: float,
    y: float,
    points: list[dict[str, float]],
    buckets: dict[tuple[int, int], list[int]],
    cell_size: float,
    max_search_m: float = 200.0,
) -> tuple[float, float]:
    """Return (horizontal_dist_m, interpolated_road_z) to nearest centerline segment."""
    dist, z_val, _ = _nearest_road_info(
        x, y, points, buckets, cell_size, default_road_width=7.0, max_search_m=max_search_m
    )
    return dist, z_val


def _sample_terrain_grid_bilinear(
    terrain_grid: dict[str, Any],
    x: float,
    y: float,
    fallback_z: float,
) -> float:
    """Bilinearly sample terrain_grid['elevations'] at world (x, y) in meters."""
    elevs = terrain_grid["elevations"]
    rows = len(elevs)
    cols = len(elevs[0])
    origin_x = float(terrain_grid["origin_x"])
    origin_y = float(terrain_grid["origin_y"])
    width_m = float(terrain_grid["width_m"])
    height_m = float(terrain_grid["height_m"])

    fx = max(0.0, min(1.0, (x - origin_x) / width_m)) * float(cols - 1)
    fy = max(0.0, min(1.0, (y - origin_y) / height_m)) * float(rows - 1)
    c0 = min(int(math.floor(fx)), cols - 2)
    r0 = min(int(math.floor(fy)), rows - 2)
    c1 = c0 + 1
    r1 = r0 + 1
    tx = fx - c0
    ty = fy - r0

    def _cell(r: int, c: int) -> float:
        row = elevs[r]
        if not isinstance(row, list) or c >= len(row):
            return fallback_z
        val = float(row[c])
        return val if math.isfinite(val) else fallback_z

    z00 = _cell(r0, c0)
    z10 = _cell(r0, c1)
    z01 = _cell(r1, c0)
    z11 = _cell(r1, c1)

    z0 = z00 + (z10 - z00) * tx
    z1 = z01 + (z11 - z01) * tx
    return z0 + (z1 - z0) * ty


def _build_near_terrain_ribbon(
    terrain_grid: dict[str, Any],
    points: list[dict[str, float]],
    rights: list[Vector],
    road_width: float,
    shoulder_width: float,
    roundabouts: list[dict[str, float]] | None = None,
    buckets: dict[tuple[int, int], list[int]] | None = None,
    cell_size: float = 32.0,
) -> bpy.types.Object:
    """Build Zone 1 high-res road-conforming terrain ribbon named 1GRASS_terrain."""
    origin_x = float(terrain_grid["origin_x"])
    origin_y = float(terrain_grid["origin_y"])
    width_m = float(terrain_grid["width_m"])
    height_m = float(terrain_grid["height_m"])

    shoulder_w = max(shoulder_width, 0.5)
    max_half_w = max(_station_width(p, road_width) * 0.5 for p in points)
    max_safety_r = max_half_w + shoulder_w + 1.5
    rb_list = roundabouts or []

    if buckets is None:
        buckets, cell_size = _build_road_spatial_index(points, cell_size=cell_size)

    _, outer_rights, _ = compute_frames(points, smooth_window=5)
    ring_count = len(NEAR_TERRAIN_OFFSETS)
    max_search_m = max(48.0, max_safety_r + 16.0)

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []

    def _add_side_strip(side_sign: float) -> None:
        base_v = len(vertices)
        for i, p in enumerate(points):
            center = Vector((p["x"], p["y"], p["z"]))
            z_road = p["z"]
            base_lat = _station_width(p, road_width) * 0.5 + shoulder_w
            r_inner = rights[i]
            r_outer = outer_rights[i]

            for off in NEAR_TERRAIN_OFFSETS:
                lat_mag = base_lat + off
                # Exact flush alignment at off == 0.0; gently smooth outer normal on bends.
                normal_blend = 0.0 if off <= 0.0 else min(off / 30.0, 1.0) * 0.65
                blended = r_inner.lerp(r_outer, normal_blend)
                if blended.length > 1e-6:
                    blended.normalize()
                else:
                    blended = r_inner
                pos = center + blended * (side_sign * lat_mag)

                if off <= 0.0:
                    vz = z_road - 0.14
                else:
                    z_lidar = _sample_terrain_grid_bilinear(terrain_grid, pos.x, pos.y, z_road - 0.14)
                    if off < NEAR_TERRAIN_BLEND_M:
                        t = off / NEAR_TERRAIN_BLEND_M
                        w = 0.5 * (1.0 - math.cos(math.pi * t))
                        vz = (z_road - 0.14) * (1.0 - w) + z_lidar * w
                    else:
                        vz = z_lidar

                # Safety clamp against folding back near any road segment (using exact per-segment width).
                d_near, z_near, w_near = _nearest_road_info(
                    pos.x,
                    pos.y,
                    points,
                    buckets,
                    cell_size,
                    default_road_width=road_width,
                    max_search_m=max_search_m,
                )
                safety_road_r_near = w_near * 0.5 + shoulder_w + 1.5
                if off <= 0.0:
                    # Keep ring 0 flush with shoulder outer edge, never above road centerline.
                    if d_near <= safety_road_r_near:
                        vz = min(vz, z_near - 0.14)
                elif d_near <= safety_road_r_near:
                    vz = min(vz, z_near - 0.35)

                # Safety clamp against any roundabout footprint.
                for rb in rb_list:
                    rdx = pos.x - rb["center_x"]
                    rdy = pos.y - rb["center_y"]
                    if rdx * rdx + rdy * rdy <= (rb["outer_radius"] + 1.5) ** 2:
                        vz = min(vz, rb["z"] - 0.45)

                u = max(0.0, min(1.0, (pos.x - origin_x) / width_m))
                v = max(0.0, min(1.0, (pos.y - origin_y) / height_m))
                vertices.append((pos.x, pos.y, vz))
                uvs.append((u, v))

        for i in range(len(points) - 1):
            row0 = base_v + i * ring_count
            row1 = base_v + (i + 1) * ring_count
            for k in range(ring_count - 1):
                a = row0 + k
                b = row0 + k + 1
                c = row1 + k + 1
                d = row1 + k
                if side_sign > 0:
                    faces.append((a, b, c, d))
                else:
                    faces.append((b, a, d, c))

    _add_side_strip(-1.0)
    _add_side_strip(1.0)

    mat = _get_or_create_material(
        TERRAIN_MATERIAL_NAME,
        base_color=(0.18, 0.28, 0.12, 1.0),
        roughness=0.92,
        specular=0.10,
    )
    return _build_mesh_object(TERRAIN_MESH_NAME, vertices, faces, uvs, mat)


def _build_terrain_far_grid_mesh(
    terrain_grid: dict[str, Any],
    points: list[dict[str, float]],
    roundabouts: list[dict[str, float]] | None = None,
    corridor_radius_m: float = FAR_CORRIDOR_RADIUS_M,
    road_cutout_m: float = FAR_ROAD_CUTOUT_M,
    roundabout_cutout_pad_m: float = FAR_ROUNDABOUT_CUTOUT_PAD_M,
    boundary_dip_m: float = FAR_BOUNDARY_DIP_M,
    buckets: dict[tuple[int, int], list[int]] | None = None,
    cell_size: float = 32.0,
    road_width: float = 7.0,
    shoulder_width: float = 2.5,
) -> bpy.types.Object | None:
    """Build Zone 2 far background LiDAR mesh (1GRASS_terrain_far) cutting out the road corridor."""
    elevs = terrain_grid["elevations"]
    rows = len(elevs)
    cols = len(elevs[0])
    origin_x = float(terrain_grid["origin_x"])
    origin_y = float(terrain_grid["origin_y"])
    width_m = float(terrain_grid["width_m"])
    height_m = float(terrain_grid["height_m"])
    dx = width_m / float(cols - 1)
    dy = height_m / float(rows - 1)

    shoulder_w = max(shoulder_width, 0.5)
    max_half_w = max(_station_width(p, road_width) * 0.5 for p in points)
    max_cutout_m = max(road_cutout_m, max_half_w + shoulder_w + 30.0)

    rb_list = roundabouts or []
    if buckets is None:
        buckets, cell_size = _build_road_spatial_index(points, cell_size=cell_size)

    corridor_r2 = corridor_radius_m * corridor_radius_m
    cell_search = int(math.ceil(corridor_radius_m / cell_size))

    keep_vert = [[False] * cols for _ in range(rows)]
    cutout_vert = [[False] * cols for _ in range(rows)]

    def _in_cutout_zone(
        px: float,
        py: float,
        d_road: float | None = None,
        w_near: float | None = None,
    ) -> bool:
        for rb in rb_list:
            rdx = px - rb["center_x"]
            rdy = py - rb["center_y"]
            if rdx * rdx + rdy * rdy <= (rb["outer_radius"] + roundabout_cutout_pad_m) ** 2:
                return True
        if d_road is None or w_near is None:
            d_road, _, w_near = _nearest_road_info(
                px,
                py,
                points,
                buckets,
                cell_size,
                default_road_width=road_width,
                max_search_m=max_cutout_m + 32.0,
            )
        local_cutout_m = max(road_cutout_m, w_near * 0.5 + shoulder_w + 30.0)
        return d_road <= local_cutout_m

    for r in range(rows):
        vy = origin_y + r * dy
        row_data = elevs[r]
        if not isinstance(row_data, list) or len(row_data) < cols:
            continue
        for c in range(cols):
            vx = origin_x + c * dx
            near_rb = False
            for rb in rb_list:
                rdx = vx - rb["center_x"]
                rdy = vy - rb["center_y"]
                if rdx * rdx + rdy * rdy <= (rb["outer_radius"] + corridor_radius_m) ** 2:
                    near_rb = True
                    break
            if not near_rb:
                cx_b = int(math.floor(vx / cell_size))
                cy_b = int(math.floor(vy / cell_size))
                has_nearby_bucket = False
                for ox in range(-cell_search, cell_search + 1):
                    for oy in range(-cell_search, cell_search + 1):
                        if (cx_b + ox, cy_b + oy) in buckets:
                            has_nearby_bucket = True
                            break
                    if has_nearby_bucket:
                        break
                if not has_nearby_bucket:
                    continue

            d_road, _, w_near = _nearest_road_info(
                vx,
                vy,
                points,
                buckets,
                cell_size,
                default_road_width=road_width,
                max_search_m=corridor_radius_m + 40.0,
            )
            if near_rb or d_road * d_road <= corridor_r2:
                keep_vert[r][c] = True
                if _in_cutout_zone(vx, vy, d_road=d_road, w_near=w_near):
                    cutout_vert[r][c] = True

    kept_quads: list[tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]] = []
    cutout_quad_verts: set[tuple[int, int]] = set()
    used_verts: set[tuple[int, int]] = set()

    for r in range(rows - 1):
        for c in range(cols - 1):
            quad = ((r, c), (r, c + 1), (r + 1, c + 1), (r + 1, c))
            if not any(keep_vert[qr][qc] for qr, qc in quad):
                continue

            # Omit if any corner is inside cutout zone.
            if any(cutout_vert[qr][qc] for qr, qc in quad):
                cutout_quad_verts.update(quad)
                continue

            # Omit if quad center lies inside cutout zone (protects against coarse grid cells).
            qcx = origin_x + (c + 0.5) * dx
            qcy = origin_y + (r + 0.5) * dy
            if _in_cutout_zone(qcx, qcy):
                cutout_quad_verts.update(quad)
                continue

            kept_quads.append(quad)
            used_verts.update(quad)

    if not kept_quads:
        return None

    # Any kept vertex bordering an omitted cutout quad dips beneath Zone 1's outer rim.
    inner_boundary_verts = used_verts.intersection(cutout_quad_verts)

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    vert_index_map: dict[tuple[int, int], int] = {}

    for r, c in sorted(used_verts):
        vx = origin_x + c * dx
        vy = origin_y + r * dy
        z_raw = float(elevs[r][c])
        if not math.isfinite(z_raw):
            z_raw = points[0]["z"]
        vz = z_raw - boundary_dip_m if (r, c) in inner_boundary_verts else z_raw

        u = max(0.0, min(1.0, (vx - origin_x) / width_m))
        v = max(0.0, min(1.0, (vy - origin_y) / height_m))

        vert_index_map[(r, c)] = len(vertices)
        vertices.append((vx, vy, vz))
        uvs.append((u, v))

    # CCW in XY viewed from +Z -> upward (+Z) normal.
    faces = [
        (
            vert_index_map[q0],
            vert_index_map[q1],
            vert_index_map[q2],
            vert_index_map[q3],
        )
        for q0, q1, q2, q3 in kept_quads
    ]

    mat = _get_or_create_material(
        TERRAIN_MATERIAL_NAME,
        base_color=(0.18, 0.28, 0.12, 1.0),
        roughness=0.92,
        specular=0.10,
    )
    return _build_mesh_object(TERRAIN_FAR_MESH_NAME, vertices, faces, uvs, mat)


def build_terrain_mesh(
    points: list[dict[str, float]],
    tangents_xy: list[Vector],
    rights: list[Vector],
    road_width: float,
    shoulder_width: float,
    terrain_margin: float,
    roundabouts: list[dict[str, float]] | None = None,
    terrain_grid: dict[str, Any] | None = None,
) -> tuple[bpy.types.Object, bpy.types.Object | None, str]:
    """Build two-zone road-conforming terrain (when grid present) or V2 skirt fallback."""
    if _is_valid_terrain_grid(terrain_grid):
        buckets, cell_size = _build_road_spatial_index(points, cell_size=32.0)
        near_obj = _build_near_terrain_ribbon(
            terrain_grid,  # type: ignore[arg-type]
            points,
            rights,
            road_width,
            shoulder_width,
            roundabouts=roundabouts,
            buckets=buckets,
            cell_size=cell_size,
        )
        far_obj = _build_terrain_far_grid_mesh(
            terrain_grid,  # type: ignore[arg-type]
            points,
            roundabouts=roundabouts,
            buckets=buckets,
            cell_size=cell_size,
            road_width=road_width,
            shoulder_width=shoulder_width,
        )
        return near_obj, far_obj, "grid"

    shoulder_w = max(shoulder_width, 0.5)
    margin_w = max(terrain_margin, 5.0)
    mid_drop = -min(margin_w * 0.045, 2.0)
    outer_drop = -min(margin_w * 0.12, 5.5)
    skirt_drop = outer_drop - 5.0
    uv_scale = 10.0

    # Use slightly wider smoothing for outer rings so tight bends flare cleanly.
    _, outer_rights, _ = compute_frames(points, smooth_window=5)

    # Profile points from inner road edge outward: (offset_from_road_edge, dz, blend_outer_normal)
    side_profile = [
        (0.0, -0.08, 0.0),
        (shoulder_w, -0.14, 0.15),
        (shoulder_w + margin_w * 0.45, mid_drop, 0.65),
        (shoulder_w + margin_w, outer_drop, 1.0),
        (shoulder_w + margin_w + 3.0, skirt_drop, 1.0),
    ]
    ring_count = len(side_profile)

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []

    def add_side_strip(side_sign: float) -> None:
        base_v = len(vertices)
        # side_sign = -1.0 (left), +1.0 (right)
        for i, p in enumerate(points):
            half_w_i = _station_width(p, road_width) * 0.5
            center = Vector((p["x"], p["y"], p["z"]))
            dist = p["distance"]
            r_inner = rights[i]
            r_outer = outer_rights[i]

            for offset_from_edge, dz, blend in side_profile:
                lat_mag = half_w_i + offset_from_edge
                blended = r_inner.lerp(r_outer, blend)
                if blended.length > 1e-6:
                    blended.normalize()
                else:
                    blended = r_inner
                pos = center + blended * (side_sign * lat_mag)
                undul = (
                    _terrain_undulation(dist, offset_from_edge - shoulder_w, side_sign)
                    if offset_from_edge > shoulder_w
                    else 0.0
                )
                vz = _depress_for_roundabouts(
                    pos.x, pos.y, center.z + dz + undul, roundabouts
                )
                vertices.append((pos.x, pos.y, vz))
                uvs.append(((side_sign * lat_mag) / uv_scale, dist / uv_scale))

        for i in range(len(points) - 1):
            row0 = base_v + i * ring_count
            row1 = base_v + (i + 1) * ring_count
            for k in range(ring_count - 1):
                a = row0 + k
                b = row0 + k + 1
                c = row1 + k + 1
                d = row1 + k
                if side_sign > 0:
                    faces.append((a, b, c, d))
                else:
                    faces.append((b, a, d, c))

    add_side_strip(-1.0)
    add_side_strip(1.0)

    # Subtle end-cap skirts at start and finish so the road ends don't float over void.
    full_dz = [outer_drop, -0.14, -0.08, -0.08, -0.14, outer_drop]

    def add_end_cap(point_idx: int, outward_sign: float) -> None:
        p = points[point_idx]
        half_w_end = _station_width(p, road_width) * 0.5
        full_offsets = [
            -(half_w_end + shoulder_w + margin_w),
            -(half_w_end + shoulder_w),
            -half_w_end,
            half_w_end,
            half_w_end + shoulder_w,
            half_w_end + shoulder_w + margin_w,
        ]
        center = Vector((p["x"], p["y"], p["z"]))
        tan = tangents_xy[point_idx] * outward_sign
        right = rights[point_idx]
        dist = p["distance"]

        row_lengths = [(0.0, 0.0), (4.0, -0.2), (10.0, -3.5)]
        base_v = len(vertices)
        cols = len(full_offsets)

        for extend_m, drop_m in row_lengths:
            row_center = center + tan * extend_m
            for lat_off, base_z in zip(full_offsets, full_dz):
                pos = row_center + right * lat_off
                vz = _depress_for_roundabouts(
                    pos.x, pos.y, center.z + base_z + drop_m, roundabouts
                )
                vertices.append((pos.x, pos.y, vz))
                uvs.append((lat_off / uv_scale, (dist + outward_sign * extend_m) / uv_scale))

        for r in range(len(row_lengths) - 1):
            row0 = base_v + r * cols
            row1 = base_v + (r + 1) * cols
            for c in range(cols - 1):
                a = row0 + c
                b = row0 + c + 1
                c_idx = row1 + c + 1
                d = row1 + c
                if outward_sign > 0:
                    faces.append((a, b, c_idx, d))
                else:
                    faces.append((a, d, c_idx, b))

    add_end_cap(0, -1.0)
    add_end_cap(len(points) - 1, 1.0)

    mat = _get_or_create_material(
        TERRAIN_MATERIAL_NAME,
        base_color=(0.18, 0.28, 0.12, 1.0),
        roughness=0.92,
        specular=0.10,
    )
    return _build_mesh_object(TERRAIN_MESH_NAME, vertices, faces, uvs, mat), None, "skirt"


# ---------------------------------------------------------------------------
# 3D Scenery builders (guardrails, buildings, trees, chevrons, lamps, gantries)
# ---------------------------------------------------------------------------


def _append_box(
    vertices: list[tuple[float, float, float]],
    uvs: list[tuple[float, float]],
    faces: list[tuple[int, int, int, int]],
    center: Vector,
    axis_x: Vector,
    axis_y: Vector,
    axis_z: Vector,
    half_x: float,
    half_y: float,
    half_z: float,
    uv_scale: float = 1.0,
) -> None:
    """Append an oriented 3D box with outward normals and clean per-face UVs."""
    corners = [
        center - axis_x * half_x - axis_y * half_y - axis_z * half_z,  # 0
        center + axis_x * half_x - axis_y * half_y - axis_z * half_z,  # 1
        center + axis_x * half_x + axis_y * half_y - axis_z * half_z,  # 2
        center - axis_x * half_x + axis_y * half_y - axis_z * half_z,  # 3
        center - axis_x * half_x - axis_y * half_y + axis_z * half_z,  # 4
        center + axis_x * half_x - axis_y * half_y + axis_z * half_z,  # 5
        center + axis_x * half_x + axis_y * half_y + axis_z * half_z,  # 6
        center - axis_x * half_x + axis_y * half_y + axis_z * half_z,  # 7
    ]
    # Face definitions ordered CCW when viewed from outside.
    quad_specs = (
        ((0, 1, 5, 4), 2.0 * half_x, 2.0 * half_z),  # -Y face
        ((2, 3, 7, 6), 2.0 * half_x, 2.0 * half_z),  # +Y face
        ((1, 2, 6, 5), 2.0 * half_y, 2.0 * half_z),  # +X face
        ((3, 0, 4, 7), 2.0 * half_y, 2.0 * half_z),  # -X face
        ((4, 5, 6, 7), 2.0 * half_x, 2.0 * half_y),  # +Z top
        ((3, 2, 1, 0), 2.0 * half_x, 2.0 * half_y),  # -Z bottom
    )
    for idxs, w_m, h_m in quad_specs:
        base_i = len(vertices)
        su = w_m / uv_scale
        sv = h_m / uv_scale
        for ci, uv in zip(idxs, ((0.0, 0.0), (su, 0.0), (su, sv), (0.0, sv))):
            p = corners[ci]
            vertices.append((p.x, p.y, p.z))
            uvs.append(uv)
        faces.append((base_i, base_i + 1, base_i + 2, base_i + 3))


def _append_unit_panel(
    vertices: list[tuple[float, float, float]],
    uvs: list[tuple[float, float]],
    faces: list[tuple[int, int, int, int]],
    center: Vector,
    right: Vector,
    forward: Vector,
    up: Vector,
    width: float,
    height: float,
    thickness: float,
    flip_u_front: bool = False,
) -> None:
    """Append a thin double-sided panel with (0..1, 0..1) UVs on front & back faces."""
    hx = width * 0.5
    hy = thickness * 0.5
    hz = height * 0.5
    u0, u1 = (1.0, 0.0) if flip_u_front else (0.0, 1.0)

    def _add_face(p0: Vector, p1: Vector, p2: Vector, p3: Vector, f_uvs: tuple[tuple[float, float], ...]) -> None:
        base_i = len(vertices)
        for p, uv in zip((p0, p1, p2, p3), f_uvs):
            vertices.append((p.x, p.y, p.z))
            uvs.append(uv)
        faces.append((base_i, base_i + 1, base_i + 2, base_i + 3))

    # Front face (+forward normal)
    fc = center + forward * hy
    _add_face(
        fc - right * hx - up * hz,
        fc + right * hx - up * hz,
        fc + right * hx + up * hz,
        fc - right * hx + up * hz,
        ((u0, 0.0), (u1, 0.0), (u1, 1.0), (u0, 1.0)),
    )
    # Back face (-forward normal)
    bc = center - forward * hy
    _add_face(
        bc + right * hx - up * hz,
        bc - right * hx - up * hz,
        bc - right * hx + up * hz,
        bc + right * hx + up * hz,
        ((u0, 0.0), (u1, 0.0), (u1, 1.0), (u0, 1.0)),
    )
    # Top edge
    _add_face(
        fc - right * hx + up * hz,
        fc + right * hx + up * hz,
        bc + right * hx + up * hz,
        bc - right * hx + up * hz,
        ((0.0, 0.95), (1.0, 0.95), (1.0, 1.0), (0.0, 1.0)),
    )
    # Bottom edge
    _add_face(
        bc - right * hx - up * hz,
        bc + right * hx - up * hz,
        fc + right * hx - up * hz,
        fc - right * hx - up * hz,
        ((0.0, 0.0), (1.0, 0.0), (1.0, 0.05), (0.0, 0.05)),
    )


def _polygon_signed_area_2d(pts: list[tuple[float, float]]) -> float:
    area = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        area += x0 * y1 - x1 * y0
    return 0.5 * area


def _point_in_tri_2d(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
) -> bool:
    def _cross(u: tuple[float, float], v: tuple[float, float], w: tuple[float, float]) -> float:
        return (v[0] - u[0]) * (w[1] - u[1]) - (v[1] - u[1]) * (w[0] - u[0])

    c1 = _cross(a, b, p)
    c2 = _cross(b, c, p)
    c3 = _cross(c, a, p)
    return c1 >= -1e-9 and c2 >= -1e-9 and c3 >= -1e-9


def _triangulate_ccw_polygon(pts: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Simple ear-clipping triangulation for a CCW 2D polygon (handles concave footprints)."""
    n = len(pts)
    if n < 3:
        return []
    if n == 3:
        return [(0, 1, 2)]

    indices = list(range(n))
    tris: list[tuple[int, int, int]] = []
    guard = n * n + 10
    steps = 0
    while len(indices) > 3 and steps < guard:
        steps += 1
        clipped = False
        m = len(indices)
        for i in range(m):
            i_prev = indices[(i - 1) % m]
            i_curr = indices[i]
            i_next = indices[(i + 1) % m]
            a, b, c = pts[i_prev], pts[i_curr], pts[i_next]
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if cross <= 1e-8:
                continue
            has_inside = False
            for j in indices:
                if j in (i_prev, i_curr, i_next):
                    continue
                if _point_in_tri_2d(pts[j], a, b, c):
                    has_inside = True
                    break
            if not has_inside:
                tris.append((i_prev, i_curr, i_next))
                indices.pop(i)
                clipped = True
                break
        if not clipped:
            # Degenerate polygon fallback: fan from vertex 0.
            for i in range(1, len(indices) - 1):
                tris.append((indices[0], indices[i], indices[i + 1]))
            return tris

    if len(indices) == 3:
        tris.append((indices[0], indices[1], indices[2]))
    return tris


def _extract_xy_pair(item: Any) -> tuple[float, float] | None:
    if isinstance(item, dict) and "x" in item and "y" in item:
        try:
            return (float(item["x"]), float(item["y"]))
        except (TypeError, ValueError):
            return None
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        try:
            return (float(item[0]), float(item[1]))
        except (TypeError, ValueError):
            return None
    return None


def _extract_xyz_triple(item: Any, fallback_z: float = 0.0) -> tuple[float, float, float] | None:
    if isinstance(item, dict) and "x" in item and "y" in item:
        try:
            return (float(item["x"]), float(item["y"]), float(item.get("z", fallback_z)))
        except (TypeError, ValueError):
            return None
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        try:
            z_val = float(item[2]) if len(item) >= 3 else fallback_z
            return (float(item[0]), float(item[1]), z_val)
        except (TypeError, ValueError):
            return None
    return None


def build_guardrail_mesh(raw_guardrails: Any) -> str | None:
    """Build collidable W-beam steel guardrail + posts named 1WALL_guardrail."""
    if not isinstance(raw_guardrails, list) or not raw_guardrails:
        return None

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []
    up = Vector((0.0, 0.0, 1.0))

    rail_bot = 0.44
    rail_top = 0.78
    rail_half_t = 0.055
    post_spacing = 4.0

    for entry in raw_guardrails:
        if isinstance(entry, dict):
            raw_pts = entry.get("points") or []
        elif isinstance(entry, list):
            raw_pts = entry
        else:
            continue

        poly: list[Vector] = []
        for rp in raw_pts:
            xyz = _extract_xyz_triple(rp)
            if xyz is not None:
                v = Vector(xyz)
                if not poly or (v - poly[-1]).length > 0.25:
                    poly.append(v)
        if len(poly) < 2:
            continue

        cum_dist = 0.0
        next_post_d = 0.0
        for i in range(len(poly) - 1):
            p0 = poly[i]
            p1 = poly[i + 1]
            seg = p1 - p0
            seg_len = seg.length
            if seg_len < 1e-4:
                continue
            tan = seg / seg_len
            right_xy = Vector((tan.y, -tan.x, 0.0))
            if right_xy.length < 1e-5:
                right_xy = Vector((1.0, 0.0, 0.0))
            else:
                right_xy.normalize()

            # Rail beam box segment.
            u0 = cum_dist / 3.0
            u1 = (cum_dist + seg_len) / 3.0
            off = right_xy * rail_half_t
            b0_l = p0 - off + up * rail_bot
            b0_r = p0 + off + up * rail_bot
            t0_r = p0 + off + up * rail_top
            t0_l = p0 - off + up * rail_top
            b1_l = p1 - off + up * rail_bot
            b1_r = p1 + off + up * rail_bot
            t1_r = p1 + off + up * rail_top
            t1_l = p1 - off + up * rail_top

            for quad, q_uvs in (
                ((b0_r, b1_r, t1_r, t0_r), ((u0, 0.0), (u1, 0.0), (u1, 1.0), (u0, 1.0))),
                ((b1_l, b0_l, t0_l, t1_l), ((u1, 0.0), (u0, 0.0), (u0, 1.0), (u1, 1.0))),
                ((t0_r, t1_r, t1_l, t0_l), ((u0, 0.9), (u1, 0.9), (u1, 1.0), (u0, 1.0))),
                ((b0_l, b1_l, b1_r, b0_r), ((u0, 0.0), (u1, 0.0), (u1, 0.1), (u0, 0.1))),
            ):
                base_i = len(vertices)
                for pt, uv in zip(quad, q_uvs):
                    vertices.append((pt.x, pt.y, pt.z))
                    uvs.append(uv)
                faces.append((base_i, base_i + 1, base_i + 2, base_i + 3))

            # Steel posts spaced ~4 m along the polyline.
            while next_post_d <= cum_dist + seg_len + 1e-4:
                frac = max(0.0, min(1.0, (next_post_d - cum_dist) / seg_len))
                post_base = p0.lerp(p1, frac)
                post_center = post_base + up * ((rail_top - 0.35) * 0.5)
                post_half_h = (rail_top + 0.35) * 0.5
                _append_box(
                    vertices, uvs, faces,
                    post_center, tan, right_xy, up,
                    0.055, 0.055, post_half_h, uv_scale=1.0,
                )
                next_post_d += post_spacing

            cum_dist += seg_len

    if not faces:
        return None

    mat = _get_or_create_material(
        GUARDRAIL_MATERIAL_NAME,
        base_color=(0.64, 0.66, 0.68, 1.0),
        roughness=0.45,
        specular=0.55,
    )
    _build_mesh_object(GUARDRAIL_MESH_NAME, vertices, faces, uvs, mat, smooth=False)
    return GUARDRAIL_MESH_NAME


def build_building_meshes(raw_buildings: Any, fallback_z: float = 0.0) -> list[str]:
    """Build 3-style collidable building walls and visual roof caps with -2.5 m foundation skirt."""
    if not isinstance(raw_buildings, list) or not raw_buildings:
        return []

    buckets: dict[str, dict[str, list[Any]]] = {}
    for style_key in BUILDING_STYLE_SPECS:
        buckets[style_key] = {
            "w_verts": [],
            "w_uvs": [],
            "w_faces": [],
            "r_verts": [],
            "r_uvs": [],
            "r_faces": [],
        }

    for b in raw_buildings:
        if not isinstance(b, dict):
            continue
        raw_fp = b.get("footprint")
        if not isinstance(raw_fp, list) or len(raw_fp) < 3:
            continue

        poly_2d: list[tuple[float, float]] = []
        for item in raw_fp:
            xy = _extract_xy_pair(item)
            if xy is None:
                continue
            if not poly_2d or math.hypot(xy[0] - poly_2d[-1][0], xy[1] - poly_2d[-1][1]) > 0.15:
                poly_2d.append(xy)
        if len(poly_2d) >= 2 and math.hypot(poly_2d[0][0] - poly_2d[-1][0], poly_2d[0][1] - poly_2d[-1][1]) < 0.15:
            poly_2d.pop()
        if len(poly_2d) < 3:
            continue

        area = _polygon_signed_area_2d(poly_2d)
        if abs(area) < 1.0:
            continue
        if area < 0.0:
            poly_2d.reverse()

        style = str(b.get("style") or "canarian_white").strip().lower()
        if style not in buckets:
            style = "canarian_white"
        acc = buckets[style]
        w_verts = acc["w_verts"]
        w_uvs = acc["w_uvs"]
        w_faces = acc["w_faces"]
        r_verts = acc["r_verts"]
        r_uvs = acc["r_uvs"]
        r_faces = acc["r_faces"]

        base_z = float(b.get("base_z", b.get("z", fallback_z)))
        height_m = max(float(b.get("height_m", b.get("height", 6.5))), 2.5)
        z_bot = base_z - 2.5
        z_top = base_z + height_m
        v_top = (z_top - z_bot) / 6.0

        # Extruded outward-facing walls (CCW polygon -> (b0, b1, t1, t0) faces outward).
        edge_acc = 0.0
        n_pts = len(poly_2d)
        for i in range(n_pts):
            x0, y0 = poly_2d[i]
            x1, y1 = poly_2d[(i + 1) % n_pts]
            elen = math.hypot(x1 - x0, y1 - y0)
            if elen < 0.05:
                continue
            u0 = edge_acc / 6.0
            u1 = (edge_acc + elen) / 6.0
            base_i = len(w_verts)
            w_verts.extend(
                [
                    (x0, y0, z_bot),
                    (x1, y1, z_bot),
                    (x1, y1, z_top),
                    (x0, y0, z_top),
                ]
            )
            w_uvs.extend([(u0, 0.0), (u1, 0.0), (u1, v_top), (u0, v_top)])
            w_faces.append((base_i, base_i + 1, base_i + 2, base_i + 3))
            edge_acc += elen

        # Flat roof cap with upward (+Z) normal.
        tris = _triangulate_ccw_polygon(poly_2d)
        if tris:
            r_base = len(r_verts)
            for px, py in poly_2d:
                r_verts.append((px, py, z_top))
                r_uvs.append((px / 4.0, py / 4.0))
            for i0, i1, i2 in tris:
                r_faces.append((r_base + i0, r_base + i1, r_base + i2))

    created: list[str] = []
    for style_key, (w_mesh, w_mat_name, w_col, r_mesh, r_mat_name, r_col) in BUILDING_STYLE_SPECS.items():
        acc = buckets[style_key]
        if acc["w_faces"]:
            wall_mat = _get_or_create_material(
                w_mat_name,
                base_color=w_col,
                roughness=0.88 if style_key != "industrial_slate" else 0.70,
                specular=0.12 if style_key != "industrial_slate" else 0.30,
            )
            _build_mesh_object(w_mesh, acc["w_verts"], acc["w_faces"], acc["w_uvs"], wall_mat, smooth=False)
            created.append(w_mesh)

        if acc["r_faces"]:
            roof_mat = _get_or_create_material(
                r_mat_name,
                base_color=r_col,
                roughness=0.86 if style_key != "industrial_slate" else 0.62,
                specular=0.14 if style_key != "industrial_slate" else 0.35,
            )
            _build_mesh_object(r_mesh, acc["r_verts"], acc["r_faces"], acc["r_uvs"], roof_mat, smooth=False)
            created.append(r_mesh)

    return created


def _append_foliage_cluster(
    vertices: list[tuple[float, float, float]],
    uvs: list[tuple[float, float]],
    faces: list[tuple[int, ...]],
    cx: float,
    cy: float,
    cz: float,
    rx: float,
    ry: float,
    rz: float,
    yaw: float,
    seed: int,
    sides: int = 8,
) -> None:
    """Append an organic low-poly 8-sided rounded foliage dome with outward normals."""
    two_pi = 2.0 * math.pi
    bot_pole = len(vertices)
    vertices.append((cx, cy, cz - rz * 0.72))
    uvs.append((0.5, 0.0))

    top_pole = len(vertices)
    vertices.append((cx, cy, cz + rz * 0.96))
    uvs.append((0.5, 1.0))

    def _wobble(ring_id: int, s: int) -> float:
        raw = math.sin(seed * 3.17 + ring_id * 1.91 + s * 2.43)
        return 1.0 + 0.11 * raw

    lower_ring = len(vertices)
    for s in range(sides):
        ang = yaw + (s / float(sides)) * two_pi
        w = _wobble(0, s)
        z_j = math.sin(seed * 1.7 + s * 2.9) * rz * 0.08
        vertices.append(
            (
                cx + rx * 0.94 * w * math.cos(ang),
                cy + ry * 0.94 * w * math.sin(ang),
                cz - rz * 0.30 + z_j,
            )
        )
        uvs.append((s / float(sides), 0.30))

    upper_ring = len(vertices)
    half_step = math.pi / float(sides)
    for s in range(sides):
        ang = yaw + half_step + (s / float(sides)) * two_pi
        w = _wobble(1, s)
        z_j = math.cos(seed * 2.3 + s * 2.1) * rz * 0.08
        vertices.append(
            (
                cx + rx * 0.76 * w * math.cos(ang),
                cy + ry * 0.76 * w * math.sin(ang),
                cz + rz * 0.44 + z_j,
            )
        )
        uvs.append(((s + 0.5) / float(sides), 0.72))

    for s in range(sides):
        s_next = (s + 1) % sides
        l0 = lower_ring + s
        l1 = lower_ring + s_next
        u0 = upper_ring + s
        u1 = upper_ring + s_next
        # Bottom cap (outward -Z normal).
        faces.append((bot_pole, l1, l0))
        # Mid skirt split into 2 tris following the staggered ring cleanly.
        faces.append((l0, l1, u0))
        faces.append((l1, u1, u0))
        # Top cap (outward +Z normal).
        faces.append((u0, u1, top_pole))


def build_tree_meshes(raw_trees: Any, fallback_z: float = 0.0) -> list[str]:
    """Build organic multi-cluster TREE_trunks (6-sided) and TREE_canopies (3 rounded domes)."""
    if not isinstance(raw_trees, list) or not raw_trees:
        return []

    t_verts: list[tuple[float, float, float]] = []
    t_uvs: list[tuple[float, float]] = []
    t_faces: list[tuple[int, ...]] = []

    c_verts: list[tuple[float, float, float]] = []
    c_uvs: list[tuple[float, float]] = []
    c_faces: list[tuple[int, ...]] = []

    sides = 6
    two_pi = 2.0 * math.pi

    for idx, tr in enumerate(raw_trees):
        if not isinstance(tr, dict) or "x" not in tr or "y" not in tr:
            continue
        tx = float(tr["x"])
        ty = float(tr["y"])
        tz = float(tr.get("z", tr.get("base_z", fallback_z)))
        height_m = max(float(tr.get("height_m", tr.get("height", 8.0))), 3.0)
        radius = max(float(tr.get("radius_m", tr.get("radius", tr.get("canopy_radius", height_m * 0.34)))), 1.0)
        rot_offset = (idx * 0.73) % two_pi

        # 6-sided tapered trunk seated -0.45 m into terrain up to ~0.58 * height_m.
        z_bot = tz - 0.45
        z_top = tz + height_m * 0.58
        r_bot = max(0.18, radius * 0.14)
        r_top = max(0.10, radius * 0.08)
        base_v = len(t_verts)
        for s in range(sides):
            ang = rot_offset + (s / float(sides)) * two_pi
            ca, sa = math.cos(ang), math.sin(ang)
            t_verts.append((tx + r_bot * ca, ty + r_bot * sa, z_bot))
            t_uvs.append((s / float(sides), 0.0))
            t_verts.append((tx + r_top * ca, ty + r_top * sa, z_top))
            t_uvs.append((s / float(sides), 1.5))

        for s in range(sides):
            s_next = (s + 1) % sides
            b0 = base_v + s * 2
            t0 = b0 + 1
            b1 = base_v + s_next * 2
            t1 = b1 + 1
            # Outward radial winding.
            t_faces.append((b0, b1, t1, t0))

        # 3 overlapping, slightly offset organic rounded foliage clusters.
        a1 = rot_offset + 0.45
        a2 = rot_offset + 2.75
        clusters = (
            (tx, ty, tz + height_m * 0.72, radius * 0.96, radius * 0.90, height_m * 0.30, rot_offset, idx * 3 + 1),
            (
                tx + math.cos(a1) * radius * 0.42,
                ty + math.sin(a1) * radius * 0.42,
                tz + height_m * 0.62,
                radius * 0.76,
                radius * 0.70,
                height_m * 0.25,
                a1,
                idx * 3 + 2,
            ),
            (
                tx + math.cos(a2) * radius * 0.38,
                ty + math.sin(a2) * radius * 0.38,
                tz + height_m * 0.78,
                radius * 0.68,
                radius * 0.64,
                height_m * 0.24,
                a2,
                idx * 3 + 3,
            ),
        )
        for cx, cy, cz, rx, ry, rz, yaw, seed in clusters:
            _append_foliage_cluster(c_verts, c_uvs, c_faces, cx, cy, cz, rx, ry, rz, yaw, seed, sides=8)

    created: list[str] = []
    if t_faces:
        bark_mat = _get_or_create_material(
            TREE_TRUNK_MATERIAL_NAME,
            base_color=(0.30, 0.22, 0.16, 1.0),
            roughness=0.95,
            specular=0.05,
        )
        _build_mesh_object(TREE_TRUNK_MESH_NAME, t_verts, t_faces, t_uvs, bark_mat, smooth=True)
        created.append(TREE_TRUNK_MESH_NAME)

    if c_faces:
        foliage_mat = _get_or_create_material(
            TREE_CANOPY_MATERIAL_NAME,
            base_color=(0.18, 0.30, 0.14, 1.0),
            roughness=0.90,
            specular=0.06,
        )
        _build_mesh_object(TREE_CANOPY_MESH_NAME, c_verts, c_faces, c_uvs, foliage_mat, smooth=True)
        created.append(TREE_CANOPY_MESH_NAME)

    return created


def build_chevron_meshes(raw_chevrons: Any, fallback_z: float = 0.0) -> str | None:
    """Build angled warning chevron sign panels + posts named SIGN_chevrons (visual only)."""
    if not isinstance(raw_chevrons, list) or not raw_chevrons:
        return None

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []
    up = Vector((0.0, 0.0, 1.0))

    for ch in raw_chevrons:
        if not isinstance(ch, dict) or "x" not in ch or "y" not in ch:
            continue
        cx = float(ch["x"])
        cy = float(ch["y"])
        cz = float(ch.get("z", fallback_z))
        heading = float(ch.get("heading", 0.0))
        direction = str(ch.get("direction", "right")).lower()

        fwd = Vector((math.cos(heading), math.sin(heading), 0.0)).normalized()
        right = Vector((fwd.y, -fwd.x, 0.0)).normalized()
        base = Vector((cx, cy, cz))

        # Support post sunk -0.35 m below ground.
        _append_box(
            vertices, uvs, faces,
            base + up * 0.45, fwd, right, up,
            0.04, 0.04, 0.80, uv_scale=1.0,
        )
        # Double-sided warning panel facing approaching driver.
        _append_unit_panel(
            vertices, uvs, faces,
            center=base + up * 1.55,
            right=right,
            forward=fwd,
            up=up,
            width=1.20,
            height=0.75,
            thickness=0.06,
            flip_u_front=(direction == "left"),
        )

    if not faces:
        return None

    mat = _get_or_create_material(
        CHEVRON_MATERIAL_NAME,
        base_color=(0.95, 0.78, 0.08, 1.0),
        roughness=0.45,
        specular=0.40,
    )
    _build_mesh_object(CHEVRON_MESH_NAME, vertices, faces, uvs, mat, smooth=False)
    return CHEVRON_MESH_NAME


def build_lamp_meshes(raw_lamps: Any, fallback_z: float = 0.0) -> str | None:
    """Build street lamp poles + outward arms + luminaire heads named LAMP_posts (visual only)."""
    if not isinstance(raw_lamps, list) or not raw_lamps:
        return None

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []
    up = Vector((0.0, 0.0, 1.0))

    for lamp in raw_lamps:
        if not isinstance(lamp, dict) or "x" not in lamp or "y" not in lamp:
            continue
        lx = float(lamp["x"])
        ly = float(lamp["y"])
        lz = float(lamp.get("z", fallback_z))
        heading = float(lamp.get("heading", 0.0))
        pole_h = max(float(lamp.get("height_m", 7.2)), 4.0)
        arm_len = 1.6

        fwd = Vector((math.cos(heading), math.sin(heading), 0.0)).normalized()
        right = Vector((fwd.y, -fwd.x, 0.0)).normalized()
        base = Vector((lx, ly, lz))

        # Vertical pole sunk -0.35 m.
        _append_box(
            vertices, uvs, faces,
            base + up * ((pole_h - 0.35) * 0.5),
            fwd, right, up,
            0.09, 0.09, (pole_h + 0.35) * 0.5, uv_scale=1.0,
        )
        # Outward arm.
        _append_box(
            vertices, uvs, faces,
            base + fwd * (arm_len * 0.5) + up * (pole_h - 0.12),
            fwd, right, up,
            arm_len * 0.5, 0.06, 0.06, uv_scale=1.0,
        )
        # Luminaire head.
        _append_box(
            vertices, uvs, faces,
            base + fwd * arm_len + up * (pole_h - 0.18),
            fwd, right, up,
            0.28, 0.14, 0.08, uv_scale=1.0,
        )

    if not faces:
        return None

    mat = _get_or_create_material(
        LAMP_MATERIAL_NAME,
        base_color=(0.24, 0.26, 0.30, 1.0),
        roughness=0.52,
        specular=0.45,
    )
    _build_mesh_object(LAMP_MESH_NAME, vertices, faces, uvs, mat, smooth=False)
    return LAMP_MESH_NAME


def build_gantry_meshes(
    points: list[dict[str, float]],
    rights: list[Vector],
    tangents_3d: list[Vector],
    road_width: float,
) -> list[str]:
    """Build overhead timing arches GANTRY_start and GANTRY_finish (+ steel GANTRY_posts)."""
    total_len = max(points[-1]["distance"] - points[0]["distance"], 0.0)
    if total_len < 40.0:
        return []

    base_d = points[0]["distance"]
    time0_d = base_d + min(18.0, total_len * 0.18)
    time1_d = base_d + max(total_len - 10.0, total_len * 0.85)
    clearance_h = 5.4
    banner_h = 1.1
    banner_t = 0.45
    up = Vector((0.0, 0.0, 1.0))

    post_verts: list[tuple[float, float, float]] = []
    post_uvs: list[tuple[float, float]] = []
    post_faces: list[tuple[int, int, int, int]] = []

    banner_mat = _get_or_create_material(
        GANTRY_MATERIAL_NAME,
        base_color=(0.90, 0.90, 0.90, 1.0),
        roughness=0.55,
        specular=0.25,
    )

    created: list[str] = []
    for g_name, station_d in (
        (GANTRY_START_MESH_NAME, time0_d),
        (GANTRY_FINISH_MESH_NAME, time1_d),
    ):
        pos, right, tan3 = sample_track_frame(points, rights, tangents_3d, station_d)
        local_span_w = _sample_station_width(points, station_d, road_width) + 2.5
        local_half_span = local_span_w * 0.5
        fwd_xy = Vector((tan3.x, tan3.y, 0.0))
        if fwd_xy.length < 1e-5:
            fwd_xy = Vector((1.0, 0.0, 0.0))
        else:
            fwd_xy.normalize()
        right_xy = Vector((fwd_xy.y, -fwd_xy.x, 0.0)).normalized()

        # Steel support legs sunk -0.5 m into terrain up to top of banner.
        pillar_top = clearance_h + banner_h
        pillar_half_h = (pillar_top + 0.5) * 0.5
        pillar_center_z = (pillar_top - 0.5) * 0.5
        for side_sign in (-1.0, 1.0):
            p_pos = pos + right_xy * (side_sign * local_half_span) + up * pillar_center_z
            _append_box(
                post_verts, post_uvs, post_faces,
                p_pos, fwd_xy, right_xy, up,
                0.20, 0.20, pillar_half_h, uv_scale=1.0,
            )

        # Overhead checkered banner mesh.
        b_verts: list[tuple[float, float, float]] = []
        b_uvs: list[tuple[float, float]] = []
        b_faces: list[tuple[int, int, int, int]] = []
        _append_unit_panel(
            b_verts, b_uvs, b_faces,
            center=pos + up * (clearance_h + banner_h * 0.5),
            right=right_xy,
            forward=fwd_xy,
            up=up,
            width=local_span_w,
            height=banner_h,
            thickness=banner_t,
            flip_u_front=False,
        )
        _build_mesh_object(g_name, b_verts, b_faces, b_uvs, banner_mat, smooth=False)
        created.append(g_name)

    if post_faces:
        post_mat = _get_or_create_material(
            LAMP_MATERIAL_NAME,
            base_color=(0.24, 0.26, 0.30, 1.0),
            roughness=0.52,
            specular=0.45,
        )
        _build_mesh_object(GANTRY_POSTS_MESH_NAME, post_verts, post_faces, post_uvs, post_mat, smooth=False)
        created.append(GANTRY_POSTS_MESH_NAME)

    return created


def sample_track_frame(
    points: list[dict[str, float]],
    rights: list[Vector],
    tangents_3d: list[Vector],
    target_distance: float,
) -> tuple[Vector, Vector, Vector]:
    """Interpolate position, right normal, and 3D tangent at a target distance."""
    if target_distance <= points[0]["distance"]:
        p = points[0]
        return Vector((p["x"], p["y"], p["z"])), rights[0].copy(), tangents_3d[0].copy()

    if target_distance >= points[-1]["distance"]:
        p = points[-1]
        return Vector((p["x"], p["y"], p["z"])), rights[-1].copy(), tangents_3d[-1].copy()

    for i in range(len(points) - 1):
        d0 = points[i]["distance"]
        d1 = points[i + 1]["distance"]
        if d0 <= target_distance <= d1:
            span = max(d1 - d0, 1e-6)
            t = (target_distance - d0) / span
            p0 = Vector((points[i]["x"], points[i]["y"], points[i]["z"]))
            p1 = Vector((points[i + 1]["x"], points[i + 1]["y"], points[i + 1]["z"]))
            pos = p0.lerp(p1, t)
            right = rights[i].lerp(rights[i + 1], t)
            right = right.normalized() if right.length > 1e-6 else rights[i].copy()
            tan = tangents_3d[i].lerp(tangents_3d[i + 1], t)
            tan = tan.normalized() if tan.length > 1e-6 else tangents_3d[i].copy()
            return pos, right, tan

    p = points[-1]
    return Vector((p["x"], p["y"], p["z"])), rights[-1].copy(), tangents_3d[-1].copy()


def create_ac_empty(
    name: str,
    location: Vector,
    tangent_3d: Vector,
    display_size: float = 1.5,
) -> bpy.types.Object:
    """Create a plain-axes Assetto Corsa empty oriented along the track tangent.

    Assetto Corsa empties face along AC local +Z with AC local +Y pointing UP.
    Under convert_vec3(bx, by, bz) = (bx, bz, -by), Blender local -Y maps to
    AC local +Z, and Blender local +Z maps to AC local +Y.
    """
    empty = bpy.data.objects.new(name=name, object_data=None)
    empty.empty_display_type = "PLAIN_AXES"
    empty.empty_display_size = display_size
    empty.location = location
    empty.rotation_mode = "QUATERNION"
    empty.rotation_quaternion = tangent_3d.to_track_quat("-Y", "Z")
    bpy.context.scene.collection.objects.link(empty)
    return empty


def create_ac_empties(
    points: list[dict[str, float]],
    rights: list[Vector],
    tangents_3d: list[Vector],
    road_width: float,
    shoulder_width: float,
) -> list[str]:
    """Create mandatory AC_START, AC_PIT, AC_HOTLAP_START, and AC_TIME gate empties."""
    total_len = max(points[-1]["distance"] - points[0]["distance"], 0.0)
    base_d = points[0]["distance"]

    if total_len >= 30.0:
        pit_d = base_d + min(6.0, total_len * 0.05)
        start_d = base_d + min(12.0, total_len * 0.12)
        hotlap_d = base_d + min(15.0, total_len * 0.15)
        time0_d = base_d + min(18.0, total_len * 0.18)
        time1_d = base_d + max(total_len - 10.0, total_len * 0.85)
    else:
        pit_d = base_d + total_len * 0.10
        start_d = base_d + total_len * 0.22
        hotlap_d = base_d + total_len * 0.27
        time0_d = base_d + total_len * 0.32
        time1_d = base_d + total_len * 0.88

    # Offset AC_PIT_0 onto the right edge/shoulder so it does not overlap AC_START_0.
    half_w_pit = _sample_station_width(points, pit_d, road_width) * 0.5
    half_w_t0 = _sample_station_width(points, time0_d, road_width) * 0.5
    half_w_t1 = _sample_station_width(points, time1_d, road_width) * 0.5
    pit_lateral = half_w_pit + min(max(shoulder_width * 0.4, 0.5), 1.5)
    up_offset = Vector((0.0, 0.0, EMPTY_HEIGHT_ABOVE_ROAD))

    created: list[str] = []

    pos_start, _, tan_start = sample_track_frame(points, rights, tangents_3d, start_d)
    create_ac_empty("AC_START_0", pos_start + up_offset, tan_start)
    created.append("AC_START_0")

    pos_pit, right_pit, tan_pit = sample_track_frame(points, rights, tangents_3d, pit_d)
    create_ac_empty("AC_PIT_0", pos_pit + right_pit * pit_lateral + up_offset, tan_pit)
    created.append("AC_PIT_0")

    pos_hotlap, _, tan_hotlap = sample_track_frame(points, rights, tangents_3d, hotlap_d)
    create_ac_empty("AC_HOTLAP_START_0", pos_hotlap + up_offset, tan_hotlap)
    created.append("AC_HOTLAP_START_0")

    pos_t0, right_t0, tan_t0 = sample_track_frame(points, rights, tangents_3d, time0_d)
    create_ac_empty("AC_TIME_0_L", pos_t0 - right_t0 * half_w_t0 + up_offset, tan_t0)
    create_ac_empty("AC_TIME_0_R", pos_t0 + right_t0 * half_w_t0 + up_offset, tan_t0)
    created.extend(["AC_TIME_0_L", "AC_TIME_0_R"])

    pos_t1, right_t1, tan_t1 = sample_track_frame(points, rights, tangents_3d, time1_d)
    create_ac_empty("AC_TIME_1_L", pos_t1 - right_t1 * half_w_t1 + up_offset, tan_t1)
    create_ac_empty("AC_TIME_1_R", pos_t1 + right_t1 * half_w_t1 + up_offset, tan_t1)
    created.extend(["AC_TIME_1_L", "AC_TIME_1_R"])

    return created


def export_kn5_hook(output_dir: Path, slug: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Modular hook for optional community KN5 exporter integration.

    Checks AC_KN5_EXPORTER_SCRIPT env var first (expects a Python file exposing
    `export_kn5(output_dir: Path, slug: str, spec: dict) -> dict`), or an
    installed `io_scene_kn5` Blender add-on. Safely skips when neither is set.
    """
    script_env = os.getenv("AC_KN5_EXPORTER_SCRIPT", "").strip()
    if script_env:
        script_path = Path(script_env)
        if script_path.is_file():
            try:
                module_spec = importlib.util.spec_from_file_location(
                    "ac_kn5_exporter_hook", str(script_path)
                )
                if module_spec is None or module_spec.loader is None:
                    raise RuntimeError("Could not load module spec for KN5 exporter script.")
                module = importlib.util.module_from_spec(module_spec)
                module_spec.loader.exec_module(module)
                export_fn = getattr(module, "export_kn5", None)
                if callable(export_fn):
                    result = export_fn(output_dir, slug, spec)
                    if isinstance(result, dict):
                        return result
                    return {
                        "enabled": True,
                        "status": "ok",
                        "reason": "Executed AC_KN5_EXPORTER_SCRIPT successfully.",
                    }
                return {
                    "enabled": True,
                    "status": "skipped",
                    "reason": "AC_KN5_EXPORTER_SCRIPT does not define export_kn5(output_dir, slug, spec).",
                }
            except Exception as exc:  # pragma: no cover - defensive hook wrapper
                return {
                    "enabled": True,
                    "status": "error",
                    "reason": f"KN5 exporter hook failed: {exc}",
                }
        return {
            "enabled": False,
            "status": "skipped",
            "reason": f"AC_KN5_EXPORTER_SCRIPT file not found: {script_path.name}",
        }

    if importlib.util.find_spec("io_scene_kn5") is not None:
        return {
            "enabled": True,
            "status": "available",
            "reason": "Community io_scene_kn5 addon detected (FBX also exported for ksEditor).",
        }

    return {
        "enabled": True,
        "status": "builtin_ok",
        "reason": "Direct KN5 v5 exported automatically",
    }


def export_fbx(fbx_path: Path) -> None:
    """Export the full Blender scene as an Assetto Corsa / ksEditor-ready FBX."""
    bpy.ops.export_scene.fbx(
        filepath=str(fbx_path),
        use_selection=False,
        axis_forward="-Z",
        axis_up="Y",
        apply_scale_options="FBX_SCALE_ALL",
        mesh_smooth_type="FACE",
        bake_anim=False,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    input_path = Path(args.input).resolve()
    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    spec = load_spec(input_path)
    slug = str(spec.get("slug") or "track_generated")
    road_width = float(spec.get("road_width", 7.0))
    shoulder_width = float(spec.get("shoulder_width", 2.5))
    terrain_margin = float(spec.get("terrain_margin", 40.0))
    stats = spec.get("stats") or {}
    origin = spec.get("origin") or {}

    raw_roundabouts = spec.get("roundabouts") or []
    roundabouts = _normalize_roundabouts(raw_roundabouts)
    terrain_grid = spec.get("terrain_grid")
    scenery = spec.get("scenery") if isinstance(spec.get("scenery"), dict) else {}

    points = normalize_points(spec["points"])
    tangents_xy, rights, tangents_3d = compute_frames(points, smooth_window=2)

    clear_scene()
    road_objs = build_road_mesh(points, rights, road_width)
    shoulder_obj = build_shoulder_mesh(
        points, rights, road_width, shoulder_width, roundabouts=roundabouts
    )
    terrain_obj, terrain_far_obj, terrain_mode = build_terrain_mesh(
        points,
        tangents_xy,
        rights,
        road_width,
        shoulder_width,
        terrain_margin,
        roundabouts=roundabouts,
        terrain_grid=terrain_grid if isinstance(terrain_grid, dict) else None,
    )
    roundabout_meshes = build_roundabout_meshes(raw_roundabouts)

    # Optional V3 3D scenery builders.
    scenery_meshes: list[str] = []
    if scenery:
        fallback_z = points[0]["z"]
        gr_name = build_guardrail_mesh(scenery.get("guardrails"))
        if gr_name:
            scenery_meshes.append(gr_name)
        scenery_meshes.extend(build_building_meshes(scenery.get("buildings"), fallback_z=fallback_z))
        scenery_meshes.extend(build_tree_meshes(scenery.get("trees"), fallback_z=fallback_z))
        ch_name = build_chevron_meshes(scenery.get("chevrons"), fallback_z=fallback_z)
        if ch_name:
            scenery_meshes.append(ch_name)
        lm_name = build_lamp_meshes(scenery.get("street_lamps"), fallback_z=fallback_z)
        if lm_name:
            scenery_meshes.append(lm_name)
        scenery_meshes.extend(build_gantry_meshes(points, rights, tangents_3d, road_width))

    empties = create_ac_empties(points, rights, tangents_3d, road_width, shoulder_width)

    fbx_path = output_dir / f"{slug}.fbx"
    export_fbx(fbx_path)

    # Resolve optional external terrain orthophoto relative to input spec directory.
    external_textures: dict[str, Path] = {}
    if isinstance(terrain_grid, dict):
        ortho_rel = terrain_grid.get("ortho_image_path")
        if isinstance(ortho_rel, str) and ortho_rel.strip():
            candidate = (input_path.parent / ortho_rel.strip()).resolve()
            if candidate.is_file():
                external_textures["terrain_ortho.png"] = candidate

    kn5_path = output_dir / f"{slug}.kn5"
    kn5_result = export_scene_to_kn5(
        kn5_path,
        scene=bpy.context.scene,
        external_textures=external_textures or None,
    )

    hook_result = export_kn5_hook(output_dir, slug, spec)

    all_meshes = [obj.name for obj in road_objs] + [shoulder_obj.name, terrain_obj.name]
    if terrain_far_obj is not None:
        all_meshes.append(terrain_far_obj.name)
    all_meshes.extend(roundabout_meshes)
    all_meshes.extend(scenery_meshes)
    info = {
        "slug": slug,
        "fbx_path": fbx_path.name,
        "kn5_path": kn5_path.name,
        "kn5_info": kn5_result,
        "meshes": all_meshes,
        "roundabout_meshes": roundabout_meshes,
        "scenery_meshes": scenery_meshes,
        "terrain_mode": terrain_mode,
        "ortho_embedded": bool(kn5_result.get("ortho_embedded", False)),
        "empties": empties,
        "point_count": len(points),
        "length_m": float(stats.get("length_m", points[-1]["distance"] - points[0]["distance"])),
        "origin": origin,
        "empty_orientation": "local -Y along tangent, +Z up (AC local +Z forward, +Y up)",
        "kn5_hook_status": hook_result,
    }
    info_path = output_dir / "blender_export_info.json"
    with info_path.open("w", encoding="utf-8") as f:
        json.dump(info, f, indent=2, ensure_ascii=False)

    print(
        f"[generate_track] Exported {fbx_path.name} + {kn5_path.name} "
        f"(meshes={len(all_meshes)}, terrain_mode={terrain_mode}, ortho={info['ortho_embedded']}, "
        f"roundabouts={len(roundabouts)}, scenery={len(scenery_meshes)}, "
        f"empties={len(empties)}, points={len(points)}, kn5_bytes={kn5_result['size_bytes']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
