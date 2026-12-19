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

# Canonical material definitions matching generate_track.py material names.
DEFAULT_MATERIALS: tuple[dict[str, Any], ...] = (
    {
        "name": "ROAD_asphalt",
        "shader": "ksPerPixel",
        "texture": "asphalt.png",
        "properties": (
            ("ksAmbient", 0.35, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksDiffuse", 0.55, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecular", 0.10, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecularEXP", 18.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksEmissive", 0.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ),
    },
    {
        "name": "ROAD_roundabout",
        "shader": "ksPerPixel",
        "texture": "asphalt_roundabout.png",
        "properties": (
            ("ksAmbient", 0.35, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksDiffuse", 0.55, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecular", 0.10, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecularEXP", 18.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksEmissive", 0.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ),
    },
    {
        "name": "GRASS_terrain",
        "shader": "ksPerPixel",
        "texture": "grass.png",
        "properties": (
            ("ksAmbient", 0.35, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksDiffuse", 0.50, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecular", 0.02, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecularEXP", 10.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksEmissive", 0.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ),
    },
    {
        "name": "KERB_roundabout",
        "shader": "ksPerPixel",
        "texture": "kerb.png",
        "properties": (
            ("ksAmbient", 0.40, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksDiffuse", 0.60, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecular", 0.08, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksSpecularEXP", 14.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
            ("ksEmissive", 0.0, (0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0)),
        ),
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


def _generate_asphalt_png(size: int = 256, with_centerline: bool = True) -> bytes:
    """Generate seamless tileable dark asphalt PNG with edge lines and optional dashes."""
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 3)
        dash_on = ((y // 32) % 2) == 0 if with_centerline else False
        for x in range(size):
            grain = _hash2d(x, y, size, seed=11) * 18.0 - 9.0
            macro = _tileable_value_noise(x, y, size, 32, seed=23) * 14.0 - 7.0
            micro = _tileable_value_noise(x, y, size, 8, seed=37) * 10.0 - 5.0

            # Subtle darker tire-track wear lanes on straight roads.
            lane_darken = 0.0
            if with_centerline:
                d_left = abs(x - 74)
                d_right = abs(x - 182)
                if d_left < 22:
                    lane_darken = max(lane_darken, (1.0 - d_left / 22.0) * 10.0)
                if d_right < 22:
                    lane_darken = max(lane_darken, (1.0 - d_right / 22.0) * 10.0)

            base = 54.0 + grain + macro + micro - lane_darken
            r = base
            g = base + 1.0
            b = base + 3.0

            # Crisp white edge lines.
            if (8 <= x <= 14) or (size - 15 <= x <= size - 9):
                paint_noise = _hash2d(x, y, size, seed=53) * 14.0
                r = 228.0 - paint_noise
                g = 228.0 - paint_noise
                b = 224.0 - paint_noise
            # Dashed white centerline.
            elif with_centerline and dash_on and (size // 2 - 3 <= x <= size // 2 + 2):
                paint_noise = _hash2d(x, y, size, seed=71) * 16.0
                r = 232.0 - paint_noise
                g = 230.0 - paint_noise
                b = 222.0 - paint_noise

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


def generate_default_textures(size: int = 256) -> dict[str, bytes]:
    """Generate all procedural PNG texture blobs keyed by KN5 texture filename."""
    return {
        "asphalt.png": _generate_asphalt_png(size=size, with_centerline=True),
        "asphalt_roundabout.png": _generate_asphalt_png(size=size, with_centerline=False),
        "grass.png": _generate_grass_png(size=size),
        "kerb.png": _generate_kerb_png(size=size),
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
    if "KERB" in name_upper and "KERB_roundabout" in mat_index_by_name:
        return mat_index_by_name["KERB_roundabout"]
    if "GRASS" in name_upper and "GRASS_terrain" in mat_index_by_name:
        return mat_index_by_name["GRASS_terrain"]
    if "ROUNDABOUT" in name_upper and "ROAD_roundabout" in mat_index_by_name:
        return mat_index_by_name["ROAD_roundabout"]
    return 0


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
                    v = float(-uv_raw[1]) if math.isfinite(uv_raw[1]) else 0.0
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


def export_scene_to_kn5(output_path: str | Path, scene: Any = None) -> dict[str, Any]:
    """Export the Blender scene directly into a valid Assetto Corsa KN5 v5 file.

    Returns a summary dictionary with exported metadata.
    """
    if not _HAS_BLENDER:
        raise RuntimeError("export_scene_to_kn5 requires Blender (bpy/bmesh/mathutils).")

    if scene is None:
        scene = bpy.context.scene

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    textures = generate_default_textures(size=256)
    materials = list(DEFAULT_MATERIALS)
    mat_index_by_name = {mat["name"]: idx for idx, mat in enumerate(materials)}

    mesh_objects = [
        obj for obj in scene.objects if obj.type == "MESH" and obj.data is not None and len(obj.data.polygons) > 0
    ]
    empty_objects = [obj for obj in scene.objects if obj.type == "EMPTY"]

    # Stable deterministic ordering.
    mesh_objects.sort(key=lambda o: o.name)
    empty_objects.sort(key=lambda o: o.name)

    buf = bytearray()

    # 1. Header
    buf.extend(KN5_MAGIC)
    buf.extend(struct.pack("<I", KN5_VERSION))

    # 2. Textures Block
    buf.extend(struct.pack("<i", len(textures)))
    for tex_name in DEFAULT_TEXTURES:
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
        "texture_count": len(textures),
        "material_count": len(materials),
        "mesh_count": len(exported_mesh_names),
        "empty_count": len(exported_empty_names),
        "meshes": exported_mesh_names,
        "empties": exported_empty_names,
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
        for _ in range(prop_count):
            prop_name = reader.read_string()
            reader.read_unpack("<10f")  # valueA (1) + valueB (2) + valueC (3) + valueD (4)
            props.append(prop_name)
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
