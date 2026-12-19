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
TERRAIN_MESH_NAME = "1GRASS_terrain"
ROAD_MATERIAL_NAME = "ROAD_asphalt"
ROAD_ROUNDABOUT_MATERIAL_NAME = "ROAD_roundabout"
TERRAIN_MATERIAL_NAME = "GRASS_terrain"
KERB_MATERIAL_NAME = "KERB_roundabout"
EMPTY_HEIGHT_ABOVE_ROAD = 0.8
ROUNDABOUT_SEGMENTS = 48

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


def normalize_points(raw_points: list[dict[str, Any]]) -> list[dict[str, float]]:
    """Normalize point dicts and fill optional derived fields."""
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

        pts.append(
            {
                "x": x,
                "y": y,
                "z": z,
                "distance": dist,
                "heading": heading if heading is not None else 0.0,
                "has_heading": 1.0 if heading is not None else 0.0,
                "grade": grade if grade is not None else 0.0,
                "has_grade": 1.0 if grade is not None else 0.0,
            }
        )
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
    faces: list[tuple[int, int, int, int]],
    uv_per_vertex: list[tuple[float, float]],
    material: bpy.types.Material,
) -> bpy.types.Object:
    """Create a smooth-shaded mesh object with a repeatable UVMap and material."""
    mesh = bpy.data.meshes.new(name=name)
    mesh.from_pydata(vertices, [], faces)
    mesh.update()

    # Smooth shading compatible with Blender 3.6, 4.x, and 5.3 (no use_auto_smooth).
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


def build_road_mesh(
    points: list[dict[str, float]],
    rights: list[Vector],
    road_width: float,
) -> bpy.types.Object:
    """Build the drivable asphalt ribbon mesh named 1ROAD_asphalt."""
    half_w = road_width * 0.5
    safe_width = max(road_width, 0.5)

    vertices: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int, int]] = []

    for p, right in zip(points, rights):
        center = Vector((p["x"], p["y"], p["z"]))
        left_pt = center - right * half_w
        right_pt = center + right * half_w
        v_coord = p["distance"] / safe_width

        vertices.append((left_pt.x, left_pt.y, left_pt.z))
        uvs.append((0.0, v_coord))

        vertices.append((right_pt.x, right_pt.y, right_pt.z))
        uvs.append((1.0, v_coord))

    # Build quad faces with upward-pointing (+Z) normals (CCW when viewed from above).
    for i in range(len(points) - 1):
        l0 = i * 2
        r0 = l0 + 1
        l1 = (i + 1) * 2
        r1 = l1 + 1
        faces.append((l0, r0, r1, l1))

    mat = create_principled_material(
        ROAD_MATERIAL_NAME,
        base_color=(0.11, 0.115, 0.125, 1.0),
        roughness=0.78,
        specular=0.22,
    )
    return _build_mesh_object(ROAD_MESH_NAME, vertices, faces, uvs, mat)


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
    grass_mat = bpy.data.materials.get(TERRAIN_MATERIAL_NAME) or create_principled_material(
        TERRAIN_MATERIAL_NAME,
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


def build_terrain_mesh(
    points: list[dict[str, float]],
    tangents_xy: list[Vector],
    rights: list[Vector],
    road_width: float,
    shoulder_width: float,
    terrain_margin: float,
    roundabouts: list[dict[str, float]] | None = None,
) -> bpy.types.Object:
    """Build shoulder + flanking perimeter terrain mesh named 1GRASS_terrain."""
    half_w = road_width * 0.5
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
            center = Vector((p["x"], p["y"], p["z"]))
            dist = p["distance"]
            r_inner = rights[i]
            r_outer = outer_rights[i]

            for offset_from_edge, dz, blend in side_profile:
                lat_mag = half_w + offset_from_edge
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
    full_offsets = [
        -(half_w + shoulder_w + margin_w),
        -(half_w + shoulder_w),
        -half_w,
        half_w,
        half_w + shoulder_w,
        half_w + shoulder_w + margin_w,
    ]
    full_dz = [outer_drop, -0.14, -0.08, -0.08, -0.14, outer_drop]

    def add_end_cap(point_idx: int, outward_sign: float) -> None:
        p = points[point_idx]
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

    mat = create_principled_material(
        TERRAIN_MATERIAL_NAME,
        base_color=(0.18, 0.28, 0.12, 1.0),
        roughness=0.92,
        specular=0.10,
    )
    return _build_mesh_object(TERRAIN_MESH_NAME, vertices, faces, uvs, mat)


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
    half_w = road_width * 0.5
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
    pit_lateral = half_w + min(max(shoulder_width * 0.4, 0.5), 1.5)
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
    create_ac_empty("AC_TIME_0_L", pos_t0 - right_t0 * half_w + up_offset, tan_t0)
    create_ac_empty("AC_TIME_0_R", pos_t0 + right_t0 * half_w + up_offset, tan_t0)
    created.extend(["AC_TIME_0_L", "AC_TIME_0_R"])

    pos_t1, right_t1, tan_t1 = sample_track_frame(points, rights, tangents_3d, time1_d)
    create_ac_empty("AC_TIME_1_L", pos_t1 - right_t1 * half_w + up_offset, tan_t1)
    create_ac_empty("AC_TIME_1_R", pos_t1 + right_t1 * half_w + up_offset, tan_t1)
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

    points = normalize_points(spec["points"])
    tangents_xy, rights, tangents_3d = compute_frames(points, smooth_window=2)

    clear_scene()
    road_obj = build_road_mesh(points, rights, road_width)
    terrain_obj = build_terrain_mesh(
        points,
        tangents_xy,
        rights,
        road_width,
        shoulder_width,
        terrain_margin,
        roundabouts=roundabouts,
    )
    roundabout_meshes = build_roundabout_meshes(raw_roundabouts)
    empties = create_ac_empties(points, rights, tangents_3d, road_width, shoulder_width)

    fbx_path = output_dir / f"{slug}.fbx"
    export_fbx(fbx_path)

    kn5_path = output_dir / f"{slug}.kn5"
    kn5_result = export_scene_to_kn5(kn5_path, scene=bpy.context.scene)

    hook_result = export_kn5_hook(output_dir, slug, spec)

    all_meshes = [road_obj.name, terrain_obj.name] + roundabout_meshes
    info = {
        "slug": slug,
        "fbx_path": fbx_path.name,
        "kn5_path": kn5_path.name,
        "kn5_info": kn5_result,
        "meshes": all_meshes,
        "roundabout_meshes": roundabout_meshes,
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
        f"(meshes={len(all_meshes)}, roundabouts={len(roundabouts)}, "
        f"empties={len(empties)}, points={len(points)}, kn5_bytes={kn5_result['size_bytes']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
