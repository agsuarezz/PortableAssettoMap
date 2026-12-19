"""LiDAR LAS/LAZ ingestion, pure-numpy UTM<->WGS84 conversion, and track refinement.

Zero pyproj/gdal dependency: Transverse Mercator conversion runs purely in NumPy
for Spanish/Canarian UTM Northern hemisphere zones 28, 29, 30, and 31.
"""

from __future__ import annotations

import math
import re
import struct
from pathlib import Path
from typing import Any, Sequence

import numpy as np

# WGS84 ellipsoid constants (EPSG:4326 / ETRS89 / REGCAN95 compatible to sub-meter).
WGS84_A = 6_378_137.0
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)
WGS84_E4 = WGS84_E2 * WGS84_E2
WGS84_E6 = WGS84_E4 * WGS84_E2
WGS84_EP2 = WGS84_E2 / (1.0 - WGS84_E2)
WGS84_E1 = (1.0 - math.sqrt(1.0 - WGS84_E2)) / (1.0 + math.sqrt(1.0 - WGS84_E2))
UTM_K0 = 0.9996
UTM_FALSE_EASTING = 500_000.0
EARTH_RADIUS_M = 6_371_000.0

INSPECT_CHUNK_SIZE = 250_000
INSPECT_SAMPLE_CAP = 2_000_000
PROCESS_CHUNK_SIZE = 250_000
PROCESS_MAX_POINTS = 350_000
PROCESS_ROUTE_MARGIN_M = 180.0

MIN_BUILDING_HEIGHT_M = 3.2
MAX_BUILDING_HEIGHT_M = 48.0
MIN_BUILDING_POINTS = 3

TREE_MIN_HAG_M = 2.5
TREE_MAX_HAG_M = 28.0
TREE_CELL_M = 5.0
TREE_MIN_SPACING_M = 6.0
TREE_MAX_COUNT = 300
TREE_MIN_REPLACE_COUNT = 10

UTM_ZONE_LABELS: dict[int, str] = {
    28: "EPSG:4083 (Canarias UTM 28N)",
    29: "EPSG:25829 (ETRS89 UTM 29N)",
    30: "EPSG:25830 (ETRS89 UTM 30N)",
    31: "EPSG:25831 (ETRS89 UTM 31N)",
}

EPSG_TO_ZONE: dict[int, int] = {
    4083: 28,
    32628: 28,
    25828: 28,
    25829: 29,
    32629: 29,
    25830: 30,
    32630: 30,
    25831: 31,
    32631: 31,
}

_EPSG_PATTERN = re.compile(
    r"(?:EPSG[\s:=\"',]*|\b)(4083|32628|25828|25829|32629|25830|32630|25831|32631)\b",
    re.IGNORECASE,
)
_ZONE_PATTERN = re.compile(
    r"\bUTM\s*(?:zone\s*)?(28|29|30|31)\s*N?\b|\bzone\s*(28|29|30|31)\s*N?\b",
    re.IGNORECASE,
)

# Meridional arc coefficients for WGS84.
_M0 = 1.0 - WGS84_E2 / 4.0 - 3.0 * WGS84_E4 / 64.0 - 5.0 * WGS84_E6 / 256.0
_M2 = 3.0 * WGS84_E2 / 8.0 + 3.0 * WGS84_E4 / 32.0 + 45.0 * WGS84_E6 / 1024.0
_M4 = 15.0 * WGS84_E4 / 256.0 + 45.0 * WGS84_E6 / 1024.0
_M6 = 35.0 * WGS84_E6 / 3072.0

# Footpoint latitude coefficients for inverse Transverse Mercator.
_E1_2 = WGS84_E1 * WGS84_E1
_E1_3 = _E1_2 * WGS84_E1
_E1_4 = _E1_2 * _E1_2
_FP1 = 3.0 * WGS84_E1 / 2.0 - 27.0 * _E1_3 / 32.0
_FP2 = 21.0 * _E1_2 / 16.0 - 55.0 * _E1_4 / 32.0
_FP3 = 151.0 * _E1_3 / 96.0
_FP4 = 1097.0 * _E1_4 / 512.0


def wgs84_to_utm(
    lat: float | np.ndarray,
    lon: float | np.ndarray,
    zone: int,
) -> tuple[float | np.ndarray, float | np.ndarray]:
    """Convert WGS84 (lat, lon) degrees to UTM Northern hemisphere (easting, northing) meters."""
    is_scalar = np.ndim(lat) == 0 and np.ndim(lon) == 0
    phi = np.radians(np.asarray(lat, dtype=np.float64))
    lam = np.radians(np.asarray(lon, dtype=np.float64))
    lam0 = math.radians((int(zone) - 1) * 6.0 - 180.0 + 3.0)

    sin_phi = np.sin(phi)
    cos_phi = np.cos(phi)
    tan_phi = np.tan(phi)

    n_val = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_phi * sin_phi)
    t_val = tan_phi * tan_phi
    c_val = WGS84_EP2 * cos_phi * cos_phi
    a_val = (lam - lam0) * cos_phi
    a2 = a_val * a_val
    a3 = a2 * a_val
    a4 = a2 * a2
    a5 = a4 * a_val
    a6 = a4 * a2

    m_arc = WGS84_A * (
        _M0 * phi
        - _M2 * np.sin(2.0 * phi)
        + _M4 * np.sin(4.0 * phi)
        - _M6 * np.sin(6.0 * phi)
    )

    easting = UTM_FALSE_EASTING + UTM_K0 * n_val * (
        a_val
        + (1.0 - t_val + c_val) * a3 / 6.0
        + (5.0 - 18.0 * t_val + t_val * t_val + 72.0 * c_val - 58.0 * WGS84_EP2)
        * a5
        / 120.0
    )
    northing = UTM_K0 * (
        m_arc
        + n_val
        * tan_phi
        * (
            a2 / 2.0
            + (5.0 - t_val + 9.0 * c_val + 4.0 * c_val * c_val) * a4 / 24.0
            + (
                61.0
                - 58.0 * t_val
                + t_val * t_val
                + 600.0 * c_val
                - 330.0 * WGS84_EP2
            )
            * a6
            / 720.0
        )
    )

    if is_scalar:
        return float(easting), float(northing)
    return easting, northing


def utm_to_wgs84(
    easting: float | np.ndarray,
    northing: float | np.ndarray,
    zone: int,
) -> tuple[float | np.ndarray, float | np.ndarray]:
    """Convert UTM Northern hemisphere (easting, northing) meters to WGS84 (lat, lon) degrees."""
    is_scalar = np.ndim(easting) == 0 and np.ndim(northing) == 0
    x = np.asarray(easting, dtype=np.float64) - UTM_FALSE_EASTING
    y = np.asarray(northing, dtype=np.float64)
    lam0 = math.radians((int(zone) - 1) * 6.0 - 180.0 + 3.0)

    m_arc = y / UTM_K0
    mu = m_arc / (WGS84_A * _M0)

    phi1 = (
        mu
        + _FP1 * np.sin(2.0 * mu)
        + _FP2 * np.sin(4.0 * mu)
        + _FP3 * np.sin(6.0 * mu)
        + _FP4 * np.sin(8.0 * mu)
    )

    sin_phi1 = np.sin(phi1)
    cos_phi1 = np.cos(phi1)
    tan_phi1 = np.tan(phi1)
    sin2 = sin_phi1 * sin_phi1
    denom = 1.0 - WGS84_E2 * sin2

    n1 = WGS84_A / np.sqrt(denom)
    r1 = WGS84_A * (1.0 - WGS84_E2) / np.power(denom, 1.5)
    t1 = tan_phi1 * tan_phi1
    c1 = WGS84_EP2 * cos_phi1 * cos_phi1
    d_val = x / (n1 * UTM_K0)
    d2 = d_val * d_val
    d3 = d2 * d_val
    d4 = d2 * d2
    d5 = d4 * d_val
    d6 = d4 * d2

    lat_rad = phi1 - (n1 * tan_phi1 / r1) * (
        d2 / 2.0
        - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 * c1 - 9.0 * WGS84_EP2) * d4 / 24.0
        + (
            61.0
            + 90.0 * t1
            + 298.0 * c1
            + 45.0 * t1 * t1
            - 252.0 * WGS84_EP2
            - 3.0 * c1 * c1
        )
        * d6
        / 720.0
    )

    lon_rad = lam0 + (
        d_val
        - (1.0 + 2.0 * t1 + c1) * d3 / 6.0
        + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 * c1 + 8.0 * WGS84_EP2 + 24.0 * t1 * t1)
        * d5
        / 120.0
    ) / np.maximum(np.abs(cos_phi1), 1e-12)

    lat_deg = np.degrees(lat_rad)
    lon_deg = np.degrees(lon_rad)

    if is_scalar:
        return float(lat_deg), float(lon_deg)
    return lat_deg, lon_deg


def _extract_geokey_epsg(raw_bytes: bytes) -> int | None:
    """Parse GeoKeyDirectoryTag (record_id=34735) for ProjectedCSTypeGeoKey (3072)."""
    if len(raw_bytes) < 8:
        return None
    try:
        key_count = len(raw_bytes) // 2
        values = struct.unpack(f"<{key_count}H", raw_bytes[: key_count * 2])
        num_keys = values[3]
        for idx in range(num_keys):
            base = 4 + idx * 4
            if base + 3 >= len(values):
                break
            key_id, tiff_tag_loc, count, val_offset = values[base : base + 4]
            if key_id == 3072 and tiff_tag_loc == 0 and count == 1:
                if val_offset in EPSG_TO_ZONE:
                    return int(val_offset)
    except Exception:
        return None
    return None


def _zone_from_text(text: str) -> int | None:
    """Detect Spanish/Canarian UTM zone from WKT or projection description text."""
    if not text:
        return None
    for match in _EPSG_PATTERN.finditer(text):
        code = int(match.group(1))
        if code in EPSG_TO_ZONE:
            return EPSG_TO_ZONE[code]
    upper = text.upper()
    if "REGCAN" in upper or "CANARIAS" in upper:
        return 28
    z_match = _ZONE_PATTERN.search(text)
    if z_match:
        z_str = z_match.group(1) or z_match.group(2)
        if z_str:
            zone = int(z_str)
            if zone in UTM_ZONE_LABELS:
                return zone
    return None


def detect_utm_zone(
    header: Any | None,
    mid_x: float,
    mid_y: float,
    ref_latlon: tuple[float, float] | None = None,
) -> tuple[int, str]:
    """Auto-detect Spanish/Canarian UTM zone (28..31) from LAS header VLRs or coords."""
    if header is not None:
        # 1. Inspect raw VLRs (works without pyproj installed).
        vlrs = getattr(header, "vlrs", None) or []
        for vlr in vlrs:
            user_id = str(getattr(vlr, "user_id", "") or "").strip()
            record_id = getattr(vlr, "record_id", None)
            if user_id == "LASF_Projection" and record_id == 34735:
                raw_data = getattr(vlr, "record_data", b"") or b""
                if isinstance(raw_data, (bytes, bytearray)):
                    epsg = _extract_geokey_epsg(bytes(raw_data))
                    if epsg is not None:
                        zone = EPSG_TO_ZONE[epsg]
                        return zone, UTM_ZONE_LABELS[zone]
            for attr in ("string", "wkt", "description"):
                val = getattr(vlr, attr, None)
                if isinstance(val, str) and val:
                    zone = _zone_from_text(val)
                    if zone is not None:
                        return zone, UTM_ZONE_LABELS[zone]
            raw_data = getattr(vlr, "record_data", None)
            if isinstance(raw_data, (bytes, bytearray)) and raw_data:
                try:
                    decoded = raw_data.decode("utf-8", errors="ignore")
                except Exception:
                    decoded = ""
                zone = _zone_from_text(decoded)
                if zone is not None:
                    return zone, UTM_ZONE_LABELS[zone]

        # 2. Try laspy's parse_crs() helper if available (swallow missing-pyproj errors).
        parse_crs = getattr(header, "parse_crs", None)
        if callable(parse_crs):
            try:
                crs = parse_crs()
                if crs is not None:
                    epsg = None
                    to_epsg = getattr(crs, "to_epsg", None)
                    if callable(to_epsg):
                        epsg = to_epsg()
                    if epsg in EPSG_TO_ZONE:
                        zone = EPSG_TO_ZONE[int(epsg)]
                        return zone, UTM_ZONE_LABELS[zone]
                    zone = _zone_from_text(str(crs))
                    if zone is not None:
                        return zone, UTM_ZONE_LABELS[zone]
            except Exception:
                pass

    # 3. Coordinate-range heuristic (Canary Islands latitudes ~27.5-29.5 N -> Y < 3.4M m).
    if math.isfinite(mid_y) and mid_y < 3_400_000.0:
        return 28, UTM_ZONE_LABELS[28]

    # 4. Reference WGS84 longitude fallback for mainland Spain/Balearics.
    if ref_latlon is not None and len(ref_latlon) >= 2:
        ref_lon = float(ref_latlon[1])
        if math.isfinite(ref_lon):
            zone = max(29, min(31, int(math.floor((ref_lon + 180.0) / 6.0)) + 1))
            return zone, UTM_ZONE_LABELS[zone]

    # 5. Default central Spain UTM 30N.
    return 30, UTM_ZONE_LABELS[30]


def _latlon_to_local_vec(
    lats: np.ndarray,
    lons: np.ndarray,
    origin_lat: float,
    origin_lon: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Project WGS84 arrays to local ENU meters centered on (origin_lat, origin_lon)."""
    cos_lat0 = math.cos(math.radians(origin_lat))
    lx = EARTH_RADIUS_M * np.radians(lons - origin_lon) * cos_lat0
    ly = EARTH_RADIUS_M * np.radians(lats - origin_lat)
    return lx, ly


def _point_in_polygon_exact(
    x: float, y: float, poly: Sequence[tuple[float, float]]
) -> bool:
    """Ray-casting point-in-polygon test."""
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


def _min_dist_to_polyline_vec(
    qx: np.ndarray,
    qy: np.ndarray,
    lx: np.ndarray,
    ly: np.ndarray,
    lz: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (min_dist_2d, nearest_z) from query points to a polyline."""
    n_q = qx.size
    min_d2 = np.full(n_q, np.inf, dtype=np.float64)
    near_z = np.zeros(n_q, dtype=np.float64)
    if lx.size == 0 or n_q == 0:
        return min_d2, near_z
    if lx.size == 1:
        d2 = (qx - lx[0]) ** 2 + (qy - ly[0]) ** 2
        return np.sqrt(d2), np.full(n_q, lz[0], dtype=np.float64)

    ax = lx[:-1]
    ay = ly[:-1]
    dx = np.diff(lx)
    dy = np.diff(ly)
    seg_len_sq = np.maximum(dx * dx + dy * dy, 1e-12)
    az = lz[:-1]
    dz = np.diff(lz)

    chunk_size = 512
    for start in range(0, n_q, chunk_size):
        end = min(n_q, start + chunk_size)
        px = qx[start:end, None]
        py = qy[start:end, None]
        t = (
            (px - ax[None, :]) * dx[None, :] + (py - ay[None, :]) * dy[None, :]
        ) / seg_len_sq[None, :]
        t = np.clip(t, 0.0, 1.0)
        proj_x = ax[None, :] + t * dx[None, :]
        proj_y = ay[None, :] + t * dy[None, :]
        d2 = (px - proj_x) ** 2 + (py - proj_y) ** 2
        best_seg = np.argmin(d2, axis=1)
        row_idx = np.arange(end - start)
        min_d2[start:end] = d2[row_idx, best_seg]
        near_z[start:end] = az[best_seg] + t[row_idx, best_seg] * dz[best_seg]

    return np.sqrt(min_d2), near_z


def _bilinear_sample_grid(
    qx: np.ndarray,
    qy: np.ndarray,
    terrain_grid: dict[str, Any],
    fallback_z: np.ndarray,
) -> np.ndarray:
    """Vectorized bilinear sample of terrain_grid elevations at (qx, qy)."""
    ox = float(terrain_grid["origin_x"])
    oy = float(terrain_grid["origin_y"])
    w = max(1e-6, float(terrain_grid["width_m"]))
    h = max(1e-6, float(terrain_grid["height_m"]))
    cols = int(terrain_grid["cols"])
    rows = int(terrain_grid["rows"])
    elev = np.asarray(terrain_grid["elevations"], dtype=np.float64)

    if cols < 2 or rows < 2 or elev.shape != (rows, cols):
        return fallback_z.copy()

    fx = (qx - ox) / w * float(cols - 1)
    fy = (qy - oy) / h * float(rows - 1)
    inside = (fx >= 0.0) & (fx <= float(cols - 1)) & (fy >= 0.0) & (fy <= float(rows - 1))

    out = fallback_z.copy()
    if not np.any(inside):
        return out

    fxi = fx[inside]
    fyi = fy[inside]
    c0 = np.clip(np.floor(fxi).astype(int), 0, cols - 2)
    r0 = np.clip(np.floor(fyi).astype(int), 0, rows - 2)
    tx = fxi - c0
    ty = fyi - r0

    v00 = elev[r0, c0]
    v10 = elev[r0, c0 + 1]
    v01 = elev[r0 + 1, c0]
    v11 = elev[r0 + 1, c0 + 1]
    sampled = (
        (1.0 - tx) * (1.0 - ty) * v00
        + tx * (1.0 - ty) * v10
        + (1.0 - tx) * ty * v01
        + tx * ty * v11
    )
    out[inside] = np.where(np.isfinite(sampled), sampled, out[inside])
    return out


def _binned_median_grid_update(
    grid: dict[str, Any],
    gx: np.ndarray,
    gy: np.ndarray,
    gz_rel: np.ndarray,
) -> dict[str, Any]:
    """Update terrain_grid cells with binned median elevation of Class 2 ground returns."""
    ox = float(grid["origin_x"])
    oy = float(grid["origin_y"])
    w = max(1e-6, float(grid["width_m"]))
    h = max(1e-6, float(grid["height_m"]))
    cols = int(grid["cols"])
    rows = int(grid["rows"])
    elev = np.array(grid["elevations"], dtype=np.float64, copy=True)

    if cols < 2 or rows < 2 or elev.shape != (rows, cols) or gx.size == 0:
        return dict(grid)

    cell_dx = w / float(cols - 1)
    cell_dy = h / float(rows - 1)
    ci = np.rint((gx - ox) / cell_dx).astype(int)
    ri = np.rint((gy - oy) / cell_dy).astype(int)
    valid = (ci >= 0) & (ci < cols) & (ri >= 0) & (ri < rows) & np.isfinite(gz_rel)
    if not np.any(valid):
        return dict(grid)

    flat_idx = ri[valid] * cols + ci[valid]
    z_vals = gz_rel[valid]

    order = np.argsort(flat_idx, kind="mergesort")
    flat_sorted = flat_idx[order]
    z_sorted = z_vals[order]
    unique_cells, start_idx, counts = np.unique(
        flat_sorted, return_index=True, return_counts=True
    )

    for cell_id, start, cnt in zip(unique_cells, start_idx, counts):
        med = float(np.median(z_sorted[start : start + cnt]))
        if math.isfinite(med):
            r = int(cell_id // cols)
            c = int(cell_id % cols)
            elev[r, c] = med

    updated = dict(grid)
    updated["elevations"] = [
        [round(float(val), 3) if math.isfinite(float(val)) else 0.0 for val in row]
        for row in elev
    ]
    return updated


def inspect_lidar_file(
    path: str | Path,
    ref_latlon: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Inspect a LAS/LAZ point cloud header and sample ASPRS class counts."""
    import laspy

    lidar_path = Path(path)
    if not lidar_path.is_file():
        raise FileNotFoundError(f"Archivo LiDAR no encontrado: {lidar_path}")

    with laspy.open(str(lidar_path)) as reader:
        header = reader.header
        point_count = int(getattr(header, "point_count", 0))
        mins = getattr(header, "mins", (0.0, 0.0, 0.0))
        maxs = getattr(header, "maxs", (0.0, 0.0, 0.0))
        min_x, min_y = float(mins[0]), float(mins[1])
        max_x, max_y = float(maxs[0]), float(maxs[1])

        dim_names = {
            str(d.name).lower()
            for d in getattr(header.point_format, "dimensions", [])
        }
        has_rgb = {"red", "green", "blue"}.issubset(dim_names)

        mid_x = 0.5 * (min_x + max_x)
        mid_y = 0.5 * (min_y + max_y)
        zone, detected_crs = detect_utm_zone(
            header=header,
            mid_x=mid_x,
            mid_y=mid_y,
            ref_latlon=ref_latlon,
        )

        # Convert all 4 bbox corners to WGS84 for accurate lat/lon envelope.
        corner_e = np.array([min_x, max_x, min_x, max_x], dtype=np.float64)
        corner_n = np.array([min_y, min_y, max_y, max_y], dtype=np.float64)
        c_lats, c_lons = utm_to_wgs84(corner_e, corner_n, zone)
        bounds_wgs84 = {
            "south": round(float(np.min(c_lats)), 7),
            "north": round(float(np.max(c_lats)), 7),
            "west": round(float(np.min(c_lons)), 7),
            "east": round(float(np.max(c_lons)), 7),
        }

        ground_cnt = 0
        veg_cnt = 0
        bld_cnt = 0
        sampled_cnt = 0

        if point_count > 0:
            for chunk in reader.chunk_iterator(INSPECT_CHUNK_SIZE):
                try:
                    cls = np.asarray(chunk.classification, dtype=np.uint8)
                except Exception:
                    break
                if cls.size == 0:
                    continue
                remaining = INSPECT_SAMPLE_CAP - sampled_cnt
                if remaining <= 0:
                    break
                if cls.size > remaining:
                    cls = cls[:remaining]
                sampled_cnt += int(cls.size)
                ground_cnt += int(np.count_nonzero(cls == 2))
                veg_cnt += int(np.count_nonzero((cls == 3) | (cls == 4) | (cls == 5)))
                bld_cnt += int(np.count_nonzero(cls == 6))
                if sampled_cnt >= INSPECT_SAMPLE_CAP:
                    break

        if sampled_cnt > 0 and point_count > sampled_cnt:
            scale = float(point_count) / float(sampled_cnt)
            ground_cnt = int(round(ground_cnt * scale))
            veg_cnt = int(round(veg_cnt * scale))
            bld_cnt = int(round(bld_cnt * scale))

    return {
        "filename": lidar_path.name,
        "point_count": point_count,
        "detected_crs": detected_crs,
        "has_rgb": bool(has_rgb),
        "classes": {
            "ground": ground_cnt,
            "vegetation": veg_cnt,
            "building": bld_cnt,
        },
        "bounds_wgs84": bounds_wgs84,
    }


def _extract_local_route_arrays(
    points: Sequence[Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract (x, y, z) float64 arrays from track centerline points."""
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    for pt in points:
        if isinstance(pt, dict):
            xs.append(float(pt["x"]))
            ys.append(float(pt["y"]))
            zs.append(float(pt.get("z", 0.0)))
        else:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
            zs.append(float(pt[2]) if len(pt) >= 3 else 0.0)
    return (
        np.asarray(xs, dtype=np.float64),
        np.asarray(ys, dtype=np.float64),
        np.asarray(zs, dtype=np.float64),
    )


def _point_near_any_building(
    x: float,
    y: float,
    building_boxes: Sequence[tuple[float, float, float, float, list[tuple[float, float]]]],
    pad: float = 2.0,
) -> bool:
    """Return True if (x, y) falls inside or within ``pad`` m of any building footprint."""
    for min_x, max_x, min_y, max_y, poly in building_boxes:
        if (min_x - pad) <= x <= (max_x + pad) and (min_y - pad) <= y <= (max_y + pad):
            if _point_in_polygon_exact(x, y, poly):
                return True
            for bx, by in poly:
                if math.hypot(x - bx, y - by) <= pad:
                    return True
    return False


def _extract_real_trees(
    vx: np.ndarray,
    vy: np.ndarray,
    vz_rel: np.ndarray,
    terrain_grid: dict[str, Any] | None,
    route_x: np.ndarray,
    route_y: np.ndarray,
    route_z: np.ndarray,
    roundabouts: Sequence[dict[str, float]],
    building_boxes: Sequence[tuple[float, float, float, float, list[tuple[float, float]]]],
    road_width: float,
    shoulder_width: float,
) -> list[dict[str, Any]]:
    """Extract spaced real canopy trees from ASPRS Class 5 vegetation returns."""
    if vx.size == 0 or route_x.size == 0:
        return []

    _, nearest_rz = _min_dist_to_polyline_vec(vx, vy, route_x, route_y, route_z)
    if terrain_grid is not None:
        ground_z = _bilinear_sample_grid(vx, vy, terrain_grid, nearest_rz)
    else:
        ground_z = nearest_rz

    hag = vz_rel - ground_z
    valid_hag = np.isfinite(hag) & (hag >= TREE_MIN_HAG_M) & (hag <= TREE_MAX_HAG_M)
    if not np.any(valid_hag):
        return []

    tx = vx[valid_hag]
    ty = vy[valid_hag]
    tz = ground_z[valid_hag]
    thag = hag[valid_hag]

    # Bin onto a 5 m grid and keep the local height maximum in each cell.
    ix = np.floor(tx / TREE_CELL_M).astype(np.int64)
    iy = np.floor(ty / TREE_CELL_M).astype(np.int64)
    cell_best: dict[tuple[int, int], tuple[float, float, float, float]] = {}
    for x_i, y_i, z_i, h_i, cx, cy in zip(
        tx.tolist(), ty.tolist(), tz.tolist(), thag.tolist(), ix.tolist(), iy.tolist()
    ):
        key = (cx, cy)
        prev = cell_best.get(key)
        if prev is None or h_i > prev[3]:
            cell_best[key] = (x_i, y_i, z_i, h_i)

    candidates = sorted(cell_best.values(), key=lambda item: item[3], reverse=True)
    if not candidates:
        return []

    cand_x = np.asarray([c[0] for c in candidates], dtype=np.float64)
    cand_y = np.asarray([c[1] for c in candidates], dtype=np.float64)
    road_dists, _ = _min_dist_to_polyline_vec(cand_x, cand_y, route_x, route_y, route_z)

    road_clearance = float(road_width) * 0.5 + float(shoulder_width) + 5.0
    accepted: list[dict[str, Any]] = []
    spatial_hash: dict[tuple[int, int], list[tuple[float, float]]] = {}
    min_sp_sq = TREE_MIN_SPACING_M * TREE_MIN_SPACING_M

    for (x_i, y_i, z_i, h_i), rd in zip(candidates, road_dists.tolist()):
        if len(accepted) >= TREE_MAX_COUNT:
            break
        if rd < road_clearance:
            continue
        if any(
            math.hypot(x_i - rb["center_x"], y_i - rb["center_y"])
            <= (rb["outer_radius"] + 4.0)
            for rb in roundabouts
        ):
            continue
        if _point_near_any_building(x_i, y_i, building_boxes, pad=2.0):
            continue

        hx = int(math.floor(x_i / TREE_MIN_SPACING_M))
        hy = int(math.floor(y_i / TREE_MIN_SPACING_M))
        too_close = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ax, ay in spatial_hash.get((hx + dx, hy + dy), ()):
                    if (x_i - ax) ** 2 + (y_i - ay) ** 2 < min_sp_sq:
                        too_close = True
                        break
                if too_close:
                    break
            if too_close:
                break
        if too_close:
            continue

        spatial_hash.setdefault((hx, hy), []).append((x_i, y_i))
        radius_m = max(1.8, min(5.5, h_i * 0.28))
        accepted.append(
            {
                "x": round(x_i, 3),
                "y": round(y_i, 3),
                "z": round(z_i, 3),
                "height_m": round(h_i, 2),
                "radius_m": round(radius_m, 2),
            }
        )

    return accepted


def process_lidar_for_track(
    laz_path: str | Path,
    points: Sequence[Any],
    origin_ll: dict[str, Any],
    terrain_grid: dict[str, Any] | None,
    buildings: Sequence[dict[str, Any]] | None,
    trees: Sequence[dict[str, Any]] | None,
    roundabouts: Sequence[dict[str, Any]] | None,
    road_width: float = 7.0,
    shoulder_width: float = 2.5,
) -> dict[str, Any]:
    """Refine terrain_grid, building heights, and trees using a real LAS/LAZ point cloud."""
    import laspy

    lidar_path = Path(laz_path)
    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    origin_elev = float(origin_ll.get("elevation", 0.0))

    route_x, route_y, route_z = _extract_local_route_arrays(points)
    if route_x.size == 0:
        return {
            "used": False,
            "detected_crs": None,
            "ground_points": 0,
            "buildings_refined": 0,
            "trees_added": 0,
            "terrain_grid": terrain_grid,
            "buildings": [dict(b) for b in (buildings or [])],
            "trees": [dict(t) for t in (trees or [])],
        }

    x_min = float(np.min(route_x)) - PROCESS_ROUTE_MARGIN_M
    x_max = float(np.max(route_x)) + PROCESS_ROUTE_MARGIN_M
    y_min = float(np.min(route_y)) - PROCESS_ROUTE_MARGIN_M
    y_max = float(np.max(route_y)) + PROCESS_ROUTE_MARGIN_M

    half_w = float(road_width) * 0.5
    rb_list: list[dict[str, float]] = []
    for rb in roundabouts or []:
        rb_list.append(
            {
                "center_x": float(rb.get("center_x", 0.0)),
                "center_y": float(rb.get("center_y", 0.0)),
                "outer_radius": float(
                    rb.get("outer_radius", float(rb.get("radius", 14.0)) + half_w)
                ),
            }
        )

    cos_lat0 = max(1e-6, math.cos(math.radians(origin_lat)))
    corner_lat = np.array(
        [
            origin_lat + math.degrees((y_min - 15.0) / EARTH_RADIUS_M),
            origin_lat + math.degrees((y_min - 15.0) / EARTH_RADIUS_M),
            origin_lat + math.degrees((y_max + 15.0) / EARTH_RADIUS_M),
            origin_lat + math.degrees((y_max + 15.0) / EARTH_RADIUS_M),
        ],
        dtype=np.float64,
    )
    corner_lon = np.array(
        [
            origin_lon + math.degrees((x_min - 15.0) / (EARTH_RADIUS_M * cos_lat0)),
            origin_lon + math.degrees((x_max + 15.0) / (EARTH_RADIUS_M * cos_lat0)),
            origin_lon + math.degrees((x_min - 15.0) / (EARTH_RADIUS_M * cos_lat0)),
            origin_lon + math.degrees((x_max + 15.0) / (EARTH_RADIUS_M * cos_lat0)),
        ],
        dtype=np.float64,
    )

    gx_parts: list[np.ndarray] = []
    gy_parts: list[np.ndarray] = []
    gz_parts: list[np.ndarray] = []
    bx_parts: list[np.ndarray] = []
    by_parts: list[np.ndarray] = []
    bz_parts: list[np.ndarray] = []
    vx_parts: list[np.ndarray] = []
    vy_parts: list[np.ndarray] = []
    vz_parts: list[np.ndarray] = []
    total_kept = 0

    with laspy.open(str(lidar_path)) as reader:
        header = reader.header
        point_count = int(getattr(header, "point_count", 0))
        mins = getattr(header, "mins", (0.0, 0.0, 0.0))
        maxs = getattr(header, "maxs", (0.0, 0.0, 0.0))
        mid_x = 0.5 * (float(mins[0]) + float(maxs[0]))
        mid_y = 0.5 * (float(mins[1]) + float(maxs[1]))
        zone, detected_crs = detect_utm_zone(
            header=header,
            mid_x=mid_x,
            mid_y=mid_y,
            ref_latlon=(origin_lat, origin_lon),
        )

        # Conservative UTM pre-filter bounding box for fast chunk rejection.
        utm_e_c, utm_n_c = wgs84_to_utm(corner_lat, corner_lon, zone)
        utm_e_min, utm_e_max = float(np.min(utm_e_c)), float(np.max(utm_e_c))
        utm_n_min, utm_n_max = float(np.min(utm_n_c)), float(np.max(utm_n_c))

        # Uniform stride when the file is huge ensures full corridor coverage.
        stride = max(1, int(math.ceil(point_count / 1_500_000))) if point_count > 1_500_000 else 1

        for chunk in reader.chunk_iterator(PROCESS_CHUNK_SIZE):
            remaining = PROCESS_MAX_POINTS - total_kept
            if remaining <= 0:
                break

            xs = np.asarray(chunk.x, dtype=np.float64)
            ys = np.asarray(chunk.y, dtype=np.float64)
            zs = np.asarray(chunk.z, dtype=np.float64)
            try:
                cls = np.asarray(chunk.classification, dtype=np.uint8)
            except Exception:
                continue

            if stride > 1:
                xs = xs[::stride]
                ys = ys[::stride]
                zs = zs[::stride]
                cls = cls[::stride]

            mask_cls = (cls == 2) | (cls == 5) | (cls == 6)
            if not np.any(mask_cls):
                continue

            mask_utm = (
                mask_cls
                & (xs >= utm_e_min)
                & (xs <= utm_e_max)
                & (ys >= utm_n_min)
                & (ys <= utm_n_max)
            )
            if not np.any(mask_utm):
                continue

            c_x = xs[mask_utm]
            c_y = ys[mask_utm]
            c_z = zs[mask_utm]
            c_cls = cls[mask_utm]

            lats, lons = utm_to_wgs84(c_x, c_y, zone)
            lx, ly = _latlon_to_local_vec(lats, lons, origin_lat, origin_lon)

            mask_local = (
                (lx >= x_min)
                & (lx <= x_max)
                & (ly >= y_min)
                & (ly <= y_max)
                & np.isfinite(c_z)
            )
            if not np.any(mask_local):
                continue

            lx = lx[mask_local]
            ly = ly[mask_local]
            lz = c_z[mask_local]
            lcls = c_cls[mask_local]

            if lx.size > remaining:
                lx = lx[:remaining]
                ly = ly[:remaining]
                lz = lz[:remaining]
                lcls = lcls[:remaining]

            total_kept += int(lx.size)

            g_m = lcls == 2
            if np.any(g_m):
                gx_parts.append(lx[g_m])
                gy_parts.append(ly[g_m])
                gz_parts.append(lz[g_m])
            b_m = lcls == 6
            if np.any(b_m):
                bx_parts.append(lx[b_m])
                by_parts.append(ly[b_m])
                bz_parts.append(lz[b_m])
            v_m = lcls == 5
            if np.any(v_m):
                vx_parts.append(lx[v_m])
                vy_parts.append(ly[v_m])
                vz_parts.append(lz[v_m])

    ground_x = np.concatenate(gx_parts) if gx_parts else np.empty(0, dtype=np.float64)
    ground_y = np.concatenate(gy_parts) if gy_parts else np.empty(0, dtype=np.float64)
    ground_z = np.concatenate(gz_parts) if gz_parts else np.empty(0, dtype=np.float64)

    bld_x = np.concatenate(bx_parts) if bx_parts else np.empty(0, dtype=np.float64)
    bld_y = np.concatenate(by_parts) if by_parts else np.empty(0, dtype=np.float64)
    bld_z = np.concatenate(bz_parts) if bz_parts else np.empty(0, dtype=np.float64)

    veg_x = np.concatenate(vx_parts) if vx_parts else np.empty(0, dtype=np.float64)
    veg_y = np.concatenate(vy_parts) if vy_parts else np.empty(0, dtype=np.float64)
    veg_z = np.concatenate(vz_parts) if vz_parts else np.empty(0, dtype=np.float64)

    # 1. Ground refinement (ASPRS Class 2 -> terrain_grid binned median).
    updated_grid = terrain_grid
    if terrain_grid is not None and ground_x.size > 0:
        updated_grid = _binned_median_grid_update(
            terrain_grid, ground_x, ground_y, ground_z - origin_elev
        )

    # 2. Building height refinement (ASPRS Class 6 -> p90 elevation above base_z).
    updated_buildings = [dict(b) for b in (buildings or [])]
    building_boxes: list[
        tuple[float, float, float, float, list[tuple[float, float]]]
    ] = []
    buildings_refined = 0
    bld_z_rel = bld_z - origin_elev

    for bldg in updated_buildings:
        fp = bldg.get("footprint") or []
        poly = [(float(p["x"]), float(p["y"])) for p in fp]
        if len(poly) < 3:
            continue
        xs_p = [p[0] for p in poly]
        ys_p = [p[1] for p in poly]
        b_min_x, b_max_x = min(xs_p), max(xs_p)
        b_min_y, b_max_y = min(ys_p), max(ys_p)
        building_boxes.append((b_min_x, b_max_x, b_min_y, b_max_y, poly))

        if bld_x.size == 0:
            continue
        box_mask = (
            (bld_x >= b_min_x)
            & (bld_x <= b_max_x)
            & (bld_y >= b_min_y)
            & (bld_y <= b_max_y)
        )
        if not np.any(box_mask):
            continue
        cand_bx = bld_x[box_mask]
        cand_by = bld_y[box_mask]
        cand_bz = bld_z_rel[box_mask]
        inside_z = [
            float(cz)
            for cx, cy, cz in zip(cand_bx.tolist(), cand_by.tolist(), cand_bz.tolist())
            if _point_in_polygon_exact(cx, cy, poly)
        ]
        if len(inside_z) >= MIN_BUILDING_POINTS:
            p90_z = float(np.percentile(inside_z, 90))
            base_z = float(bldg.get("base_z", 0.0))
            refined_h = max(
                MIN_BUILDING_HEIGHT_M,
                min(MAX_BUILDING_HEIGHT_M, p90_z - base_z),
            )
            bldg["height_m"] = round(refined_h, 2)
            buildings_refined += 1

    # 3. Real canopy tree extraction (ASPRS Class 5).
    updated_trees = [dict(t) for t in (trees or [])]
    trees_added = 0
    if veg_x.size > 0:
        lidar_trees = _extract_real_trees(
            vx=veg_x,
            vy=veg_y,
            vz_rel=veg_z - origin_elev,
            terrain_grid=updated_grid,
            route_x=route_x,
            route_y=route_y,
            route_z=route_z,
            roundabouts=rb_list,
            building_boxes=building_boxes,
            road_width=road_width,
            shoulder_width=shoulder_width,
        )
        if len(lidar_trees) >= TREE_MIN_REPLACE_COUNT:
            updated_trees = lidar_trees
            trees_added = len(lidar_trees)

    return {
        "used": True,
        "detected_crs": detected_crs,
        "ground_points": int(ground_x.size),
        "buildings_refined": int(buildings_refined),
        "trees_added": int(trees_added),
        "terrain_grid": updated_grid,
        "buildings": updated_buildings,
        "trees": updated_trees,
    }
