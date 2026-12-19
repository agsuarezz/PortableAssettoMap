"""GIS, elevation retrieval, resampling, and spline-smoothing pipeline."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import requests
from scipy.interpolate import CubicSpline, PchipInterpolator, make_smoothing_spline

EARTH_RADIUS_M = 6_371_000.0
DEFAULT_SPACING_M = 5.0
MIN_RESAMPLED_POINTS = 20
DEFAULT_BASE_ELEVATION_M = 1200.0
DEFAULT_HTTP_TIMEOUT_S = 6.0
ELEVATION_BATCH_SIZE = 100

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"
OPEN_METEO_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
OPEN_ELEVATION_URL = "https://api.open-elevation.com/api/v1/lookup"
HTTP_USER_AGENT = "PortableAssettoMap/1.0 (local-desktop-track-generator)"

OSRM_TIMEOUT_S = 8.0
OVERPASS_ROUNDABOUT_TIMEOUT_S = 6.0
MAX_ROUNDABOUT_BBOX_DEG = 0.35
MIN_ROUNDABOUT_RADIUS_M = 6.0
MAX_ROUNDABOUT_RADIUS_M = 60.0
DEFAULT_ROUNDABOUT_RADIUS_M = 14.0
ROUNDABOUT_RING_POINTS = 36
ROUNDABOUT_DEDUP_DIST_M = 12.0
ROUNDABOUT_ROAD_WIDTH_MIN_M = 7.5
ROUNDABOUT_BLEND_MARGIN_M = 28.0
OSRM_ROUNDABOUT_MANEUVER_TYPES = ("roundabout", "rotary", "roundabout turn")

# Deterministic winding mountain touge (~2.1 km ascent, Sierra de Guadarrama area).
DEMO_TOUGE_POINTS: list[tuple[float, float]] = [
    (40.78500, -4.00100),
    (40.78560, -4.00010),
    (40.78630, -3.99930),
    (40.78710, -3.99980),
    (40.78785, -3.99910),
    (40.78825, -3.99790),
    (40.78885, -3.99680),
    (40.78970, -3.99640),
    (40.79050, -3.99710),
    (40.79125, -3.99630),
    (40.79175, -3.99500),
    (40.79245, -3.99420),
    (40.79325, -3.99480),
    (40.79400, -3.99400),
    (40.79445, -3.99270),
    (40.79515, -3.99180),
    (40.79595, -3.99110),
    (40.79665, -3.99010),
    (40.79720, -3.98900),
]


def _extract_lat_lon(point: Any) -> tuple[float, float]:
    """Extract (lat, lon) float pair from a dict, tuple/list, or model object."""
    if isinstance(point, dict):
        return float(point["lat"]), float(point["lon"])
    if hasattr(point, "lat") and hasattr(point, "lon"):
        return float(point.lat), float(point.lon)
    if isinstance(point, (tuple, list)) and len(point) >= 2:
        return float(point[0]), float(point[1])
    raise ValueError(f"Formato de punto inválido: {point!r}")


def _haversine_distance_m(
    p1: tuple[float, float], p2: tuple[float, float]
) -> float:
    """Compute great-circle distance in meters between two (lat, lon) points."""
    lat1, lon1 = math.radians(p1[0]), math.radians(p1[1])
    lat2, lon2 = math.radians(p2[0]), math.radians(p2[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_M * c


def _cumulative_distances_latlon(
    points: Sequence[tuple[float, float]],
) -> np.ndarray:
    """Compute cumulative distance in meters along a sequence of (lat, lon) pairs."""
    if not points:
        return np.array([], dtype=float)
    dists = [0.0]
    for i in range(1, len(points)):
        dists.append(dists[-1] + _haversine_distance_m(points[i - 1], points[i]))
    return np.asarray(dists, dtype=float)


def _deterministic_mountain_elevation(
    distances_m: np.ndarray, base_elevation: float = DEFAULT_BASE_ELEVATION_M
) -> np.ndarray:
    """Generate a smooth, deterministic mountain ascent elevation profile."""
    if distances_m.size == 0:
        return np.array([], dtype=float)
    s = distances_m - distances_m[0]
    # Steady ~5.2% climb with realistic rolling undulations (zero offset at s=0).
    wave = (
        6.5 * np.sin(s / 210.0)
        + 3.0 * np.sin(s / 85.0)
        + 1.8 * (1.0 - np.cos(s / 140.0))
    )
    return base_elevation + 0.052 * s + wave


def slugify_name(name: str) -> str:
    """Convert an arbitrary track name into a lowercase ASCII slug matching ^[a-z0-9_]+$."""
    normalized = unicodedata.normalize("NFKD", str(name or ""))
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_text)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or "custom_track"


def project_latlon_to_local_meters(
    points: Sequence[Any],
) -> tuple[list[tuple[float, float]], dict[str, float]]:
    """Project (lat, lon) points to a local equirectangular ENU plane centered on points[0].

    Returns ``(xy_meters, {"lat": lat0, "lon": lon0})`` where ``x`` is East (m),
    ``y`` is North (m), and ``xy_meters[0] == (0.0, 0.0)``.
    """
    if not points:
        raise ValueError("Se requiere al menos un punto para proyectar coordenadas.")

    parsed = [_extract_lat_lon(p) for p in points]
    lat0, lon0 = parsed[0]
    cos_lat0 = math.cos(math.radians(lat0))

    xy_meters: list[tuple[float, float]] = [(0.0, 0.0)]
    for lat, lon in parsed[1:]:
        dlat_rad = math.radians(lat - lat0)
        dlon_rad = math.radians(lon - lon0)
        x = EARTH_RADIUS_M * dlon_rad * cos_lat0
        y = EARTH_RADIUS_M * dlat_rad
        xy_meters.append((float(x), float(y)))

    return xy_meters, {"lat": float(lat0), "lon": float(lon0)}


def _nearest_index(
    target: tuple[float, float], candidates: Sequence[tuple[float, float]]
) -> tuple[int, float]:
    """Return index and distance (m) of the closest candidate point to target."""
    best_idx = 0
    best_dist = float("inf")
    for idx, cand in enumerate(candidates):
        d = _haversine_distance_m(target, cand)
        if d < best_dist:
            best_dist = d
            best_idx = idx
    return best_idx, best_dist


def fetch_osm_road_geometry(
    points: Sequence[Any], timeout: float = DEFAULT_HTTP_TIMEOUT_S
) -> list[tuple[float, float]]:
    """Optionally densify a user polyline with nearby OSM highway geometry via Overpass API.

    Always catches network, timeout, and parsing errors and falls back to the
    original polyline without raising.
    """
    fallback = [_extract_lat_lon(p) for p in points]
    if len(fallback) < 2:
        return fallback

    try:
        lats = [p[0] for p in fallback]
        lons = [p[1] for p in fallback]
        margin = 0.0025
        south = max(-90.0, min(lats) - margin)
        north = min(90.0, max(lats) + margin)
        west = max(-180.0, min(lons) - margin)
        east = min(180.0, max(lons) + margin)

        # Avoid overly huge Overpass bounding boxes on accidental long clicks.
        if (north - south) > 0.25 or (east - west) > 0.25:
            return fallback

        query = (
            "[out:json][timeout:5];"
            f'way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|service|track)$"]'
            f"({south:.6f},{west:.6f},{north:.6f},{east:.6f});"
            "out geom;"
        )
        response = requests.post(
            OVERPASS_URL,
            data={"data": query},
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        elements = payload.get("elements", [])
        if not elements:
            return fallback

        # Extract candidate way polylines.
        ways: list[list[tuple[float, float]]] = []
        for elem in elements:
            geom = elem.get("geometry")
            if isinstance(geom, list) and len(geom) >= 2:
                way_pts = [(float(n["lat"]), float(n["lon"])) for n in geom]
                ways.append(way_pts)

        if not ways:
            return fallback

        # Densify only when a single contiguous highway way closely follows start & end.
        start_pt = fallback[0]
        end_pt = fallback[-1]
        best_slice: list[tuple[float, float]] | None = None
        best_score = float("inf")
        max_snap_m = 60.0

        for way in ways:
            i_start, d_start = _nearest_index(start_pt, way)
            i_end, d_end = _nearest_index(end_pt, way)
            if d_start <= max_snap_m and d_end <= max_snap_m and i_start != i_end:
                score = d_start + d_end
                if score < best_score:
                    lo, hi = (i_start, i_end) if i_start < i_end else (i_end, i_start)
                    candidate = way[lo : hi + 1]
                    if i_start > i_end:
                        candidate.reverse()
                    if len(candidate) > len(fallback):
                        best_score = score
                        best_slice = candidate

        return best_slice if best_slice is not None else fallback
    except Exception:
        return fallback


def _fetch_open_meteo_elevations(
    points: Sequence[tuple[float, float]], timeout: float
) -> list[float]:
    """Fetch elevations in batches from the Open-Meteo Elevation API."""
    elevations: list[float] = []
    for start in range(0, len(points), ELEVATION_BATCH_SIZE):
        batch = points[start : start + ELEVATION_BATCH_SIZE]
        params = {
            "latitude": ",".join(f"{lat:.6f}" for lat, _ in batch),
            "longitude": ",".join(f"{lon:.6f}" for _, lon in batch),
        }
        response = requests.get(
            OPEN_METEO_ELEVATION_URL,
            params=params,
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        batch_elev = data.get("elevation")
        if not isinstance(batch_elev, list) or len(batch_elev) != len(batch):
            raise ValueError("Respuesta de Open-Meteo incompleta o inválida.")
        for val in batch_elev:
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError("Valor de elevación no finito recibido de Open-Meteo.")
            elevations.append(fval)
    return elevations


def _fetch_open_elevation_elevations(
    points: Sequence[tuple[float, float]], timeout: float
) -> list[float]:
    """Fetch elevations in batches from the Open-Elevation API."""
    elevations: list[float] = []
    for start in range(0, len(points), ELEVATION_BATCH_SIZE):
        batch = points[start : start + ELEVATION_BATCH_SIZE]
        body = {
            "locations": [
                {"latitude": round(lat, 6), "longitude": round(lon, 6)}
                for lat, lon in batch
            ]
        }
        response = requests.post(
            OPEN_ELEVATION_URL,
            json=body,
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(batch):
            raise ValueError("Respuesta de Open-Elevation incompleta o inválida.")
        for entry in results:
            fval = float(entry["elevation"])
            if not math.isfinite(fval):
                raise ValueError(
                    "Valor de elevación no finito recibido de Open-Elevation."
                )
            elevations.append(fval)
    return elevations


def fetch_elevations(
    latlon_points: Sequence[Any],
    offline_demo: bool = False,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
) -> tuple[list[float], bool]:
    """Retrieve elevation profile in meters for ``latlon_points``.

    Returns ``(elevations, used_fallback)``.
    - When ``offline_demo=True``, performs zero network calls and returns a
      deterministic mountain ascent curve with ``used_fallback=False``.
    - Otherwise tries Open-Meteo, then Open-Elevation, and falls back to the
      deterministic curve with ``used_fallback=True`` on any failure.
    """
    parsed = [_extract_lat_lon(p) for p in latlon_points]
    if not parsed:
        return [], False

    distances = _cumulative_distances_latlon(parsed)
    if offline_demo:
        return _deterministic_mountain_elevation(distances).tolist(), False

    try:
        return _fetch_open_meteo_elevations(parsed, timeout=timeout), False
    except Exception:
        pass

    try:
        return _fetch_open_elevation_elevations(parsed, timeout=timeout), False
    except Exception:
        pass

    return _deterministic_mountain_elevation(distances).tolist(), True


def _deduplicate_xy_z(
    xy_points: Sequence[tuple[float, float]],
    elevations: Sequence[float],
    min_step_m: float = 1e-4,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Remove consecutive duplicate XY vertices so cumulative distance is strictly increasing."""
    if len(xy_points) != len(elevations):
        raise ValueError("xy_points y elevations deben tener la misma longitud.")
    if len(xy_points) < 2:
        raise ValueError("Se requieren al menos 2 puntos para remuestrear el trazado.")

    xs = [float(xy_points[0][0])]
    ys = [float(xy_points[0][1])]
    zs = [float(elevations[0])]

    for i in range(1, len(xy_points)):
        x, y = float(xy_points[i][0]), float(xy_points[i][1])
        z = float(elevations[i])
        if math.hypot(x - xs[-1], y - ys[-1]) >= min_step_m:
            xs.append(x)
            ys.append(y)
            zs.append(z)

    if len(xs) < 2:
        raise ValueError("Los puntos proporcionados no definen un trazado con longitud.")

    return (
        np.asarray(xs, dtype=float),
        np.asarray(ys, dtype=float),
        np.asarray(zs, dtype=float),
    )


def _interpolate_1d(
    s_orig: np.ndarray, values: np.ndarray, s_new: np.ndarray, shape_preserving: bool
) -> np.ndarray:
    """Interpolate a 1D series onto s_new using SciPy splines where supported."""
    n = len(s_orig)
    if n >= 4:
        interpolator = (
            PchipInterpolator(s_orig, values)
            if shape_preserving
            else CubicSpline(s_orig, values, bc_type="natural")
        )
        return np.asarray(interpolator(s_new), dtype=float)
    if n == 3 and not shape_preserving:
        return np.asarray(
            CubicSpline(s_orig, values, bc_type="natural")(s_new), dtype=float
        )
    return np.asarray(np.interp(s_new, s_orig, values), dtype=float)


def _smooth_elevation_profile(
    s_new: np.ndarray, z_interp: np.ndarray, elevation_smoothing: float
) -> np.ndarray:
    """Apply natural cubic smoothing spline controlled by elevation_smoothing in [0, 1].

    Uses ``scipy.interpolate.make_smoothing_spline`` with a physically scaled
    penalty ``lam = (30 * sm)**4 / avg_ds`` (cutoff wavelength scale in meters).
    Natural boundary conditions prevent endpoint whip while preserving constant
    climbs exactly.
    """
    sm = max(0.0, min(1.0, float(elevation_smoothing)))
    n = len(s_new)
    if sm <= 0.0 or n < 5:
        return np.asarray(z_interp, dtype=float)

    diffs = np.diff(s_new)
    if diffs.size == 0 or not np.all(diffs > 0.0):
        return np.asarray(z_interp, dtype=float)

    avg_ds = float(np.mean(diffs))
    smoothing_length_m = 30.0 * sm
    lam = (smoothing_length_m**4) / max(avg_ds, 1e-3)

    try:
        spline = make_smoothing_spline(s_new, z_interp, lam=lam)
        z_smooth = np.asarray(spline(s_new), dtype=float)
        if np.all(np.isfinite(z_smooth)):
            return z_smooth
    except Exception:
        pass

    return np.asarray(z_interp, dtype=float)


def _finite_or_zero(value: float) -> float:
    """Return value as float if finite, otherwise 0.0."""
    fval = float(value)
    return fval if math.isfinite(fval) else 0.0


def smooth_and_resample_track(
    xy_points: Sequence[tuple[float, float]],
    raw_elevations: Sequence[float],
    spacing_m: float = DEFAULT_SPACING_M,
    min_points: int = MIN_RESAMPLED_POINTS,
    elevation_smoothing: float = 0.5,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Uniformly resample XY geometry and smooth the longitudinal elevation profile.

    Returns ``(x_new, y_new, z_smooth, dist, heading, grade)``.
    """
    xs, ys, zs = _deduplicate_xy_z(xy_points, raw_elevations)
    seg_lengths = np.hypot(np.diff(xs), np.diff(ys))
    s_orig = np.concatenate(([0.0], np.cumsum(seg_lengths)))
    total_length = float(s_orig[-1])

    if total_length <= 0.0:
        raise ValueError("La longitud total del trazado debe ser mayor que 0 m.")

    n_rough = max(int(min_points), int(round(total_length / spacing_m)) + 1)
    # Oversample the parametric curve first, then re-parameterize by true 2D arc length
    # so consecutive resampled stations maintain uniform spacing even around hairpins.
    n_dense = max(n_rough * 8, 250)
    t_dense = np.linspace(0.0, total_length, n_dense)

    x_dense = _interpolate_1d(s_orig, xs, t_dense, shape_preserving=True)
    y_dense = _interpolate_1d(s_orig, ys, t_dense, shape_preserving=True)
    z_dense = _interpolate_1d(s_orig, zs, t_dense, shape_preserving=False)

    dense_steps = np.hypot(np.diff(x_dense), np.diff(y_dense))
    s_dense = np.concatenate(([0.0], np.cumsum(dense_steps)))
    total_arc_length = float(s_dense[-1])

    if total_arc_length <= 0.0:
        raise ValueError("La longitud total del trazado debe ser mayor que 0 m.")

    n_samples = max(int(min_points), int(round(total_arc_length / spacing_m)) + 1)
    s_new = np.linspace(0.0, total_arc_length, n_samples)

    x_new = np.asarray(np.interp(s_new, s_dense, x_dense), dtype=float)
    y_new = np.asarray(np.interp(s_new, s_dense, y_dense), dtype=float)
    z_interp = np.asarray(np.interp(s_new, s_dense, z_dense), dtype=float)
    z_smooth = _smooth_elevation_profile(s_new, z_interp, elevation_smoothing)

    # Guarantee exact origin anchor at (0, 0).
    x_new[0] = 0.0
    y_new[0] = 0.0

    # Cumulative 2D arc length after resampling.
    dist_steps = np.hypot(np.diff(x_new), np.diff(y_new))
    dist = np.concatenate(([0.0], np.cumsum(dist_steps)))
    dist[0] = 0.0

    dx = np.gradient(x_new)
    dy = np.gradient(y_new)
    heading = np.arctan2(dy, dx)

    dz = np.gradient(z_smooth)
    ds = np.maximum(np.gradient(dist), 1e-6)
    grade = dz / ds

    return x_new, y_new, z_smooth, dist, heading, grade


def _generate_ring_latlon(
    center_lat: float,
    center_lon: float,
    radius_m: float,
    num_points: int = ROUNDABOUT_RING_POINTS,
) -> list[dict[str, float]]:
    """Generate a closed-loop circular ring of WGS84 points around a center."""
    r = max(1.0, float(radius_m))
    n = max(8, int(num_points))
    cos_lat0 = max(1e-6, math.cos(math.radians(center_lat)))
    ring: list[dict[str, float]] = []
    for i in range(n):
        angle = (2.0 * math.pi * i) / n
        dx = r * math.cos(angle)
        dy = r * math.sin(angle)
        lat = center_lat + math.degrees(dy / EARTH_RADIUS_M)
        lon = center_lon + math.degrees(dx / (EARTH_RADIUS_M * cos_lat0))
        ring.append({"lat": round(lat, 7), "lon": round(lon, 7)})
    return ring


def _project_point_to_local(
    lat: float, lon: float, origin_lat: float, origin_lon: float
) -> tuple[float, float]:
    """Project a single (lat, lon) coordinate into local ENU meters."""
    cos_lat0 = math.cos(math.radians(origin_lat))
    dlat_rad = math.radians(lat - origin_lat)
    dlon_rad = math.radians(lon - origin_lon)
    x = EARTH_RADIUS_M * dlon_rad * cos_lat0
    y = EARTH_RADIUS_M * dlat_rad
    return float(x), float(y)


def _min_distance_to_polyline_m(
    target: tuple[float, float], polyline: Sequence[tuple[float, float]]
) -> float:
    """Compute shortest planar distance (m) from target to a WGS84 polyline."""
    if not polyline:
        return float("inf")
    if len(polyline) == 1:
        return _haversine_distance_m(target, polyline[0])

    tlat, tlon = target
    best = float("inf")
    for i in range(len(polyline) - 1):
        a = polyline[i]
        b = polyline[i + 1]
        ax, ay = _project_point_to_local(a[0], a[1], tlat, tlon)
        bx, by = _project_point_to_local(b[0], b[1], tlat, tlon)
        dx = bx - ax
        dy = by - ay
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq <= 1e-12:
            d = math.hypot(ax, ay)
        else:
            t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg_len_sq))
            px = ax + t * dx
            py = ay + t * dy
            d = math.hypot(px, py)
        if d < best:
            best = d
    return best


def _clamp_roundabout_radius(radius_m: float) -> float:
    """Clamp roundabout radius in meters to a realistic drivable range."""
    if not math.isfinite(radius_m):
        return DEFAULT_ROUNDABOUT_RADIUS_M
    return max(MIN_ROUNDABOUT_RADIUS_M, min(MAX_ROUNDABOUT_RADIUS_M, float(radius_m)))


def _fit_circle_from_latlon(
    points: Sequence[tuple[float, float]], use_least_squares: bool = False
) -> tuple[float, float, float] | None:
    """Estimate (center_lat, center_lon, radius_m) from a ring or arc of points."""
    if len(points) < 2:
        return None

    # Drop duplicate closing vertex if present.
    pts = list(points)
    if len(pts) >= 3 and _haversine_distance_m(pts[0], pts[-1]) < 1.0:
        pts = pts[:-1]
    if len(pts) < 2:
        return None

    mean_lat = sum(p[0] for p in pts) / len(pts)
    mean_lon = sum(p[1] for p in pts) / len(pts)
    cos_lat = max(1e-6, math.cos(math.radians(mean_lat)))
    local_xy = np.asarray(
        [_project_point_to_local(lat, lon, mean_lat, mean_lon) for lat, lon in pts],
        dtype=float,
    )

    cx = float(np.mean(local_xy[:, 0]))
    cy = float(np.mean(local_xy[:, 1]))
    dists = np.hypot(local_xy[:, 0] - cx, local_xy[:, 1] - cy)
    radius = float(np.mean(dists))

    if use_least_squares and len(local_xy) >= 3:
        try:
            # Kåsa algebraic least-squares circle fit: 2*x*cx + 2*y*cy + c = x^2 + y^2
            xs = local_xy[:, 0]
            ys = local_xy[:, 1]
            a_mat = np.column_stack([2.0 * xs, 2.0 * ys, np.ones_like(xs)])
            b_vec = xs * xs + ys * ys
            sol, _, rank, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
            if rank == 3:
                fcx, fcy, fc = float(sol[0]), float(sol[1]), float(sol[2])
                rad_sq = fcx * fcx + fcy * fcy + fc
                if rad_sq > 0.0:
                    fr = math.sqrt(rad_sq)
                    spread = float(np.max(dists)) if dists.size else 0.0
                    center_shift = math.hypot(fcx - cx, fcy - cy)
                    if (
                        math.isfinite(fr)
                        and 4.0 <= fr <= 120.0
                        and center_shift <= max(3.5 * spread, 60.0)
                    ):
                        cx, cy, radius = fcx, fcy, fr
        except Exception:
            pass

    center_lat = mean_lat + math.degrees(cy / EARTH_RADIUS_M)
    center_lon = mean_lon + math.degrees(cx / (EARTH_RADIUS_M * cos_lat))
    return float(center_lat), float(center_lon), _clamp_roundabout_radius(radius)


def _normalize_roundabout_input(rb: Any, index: int) -> dict[str, Any]:
    """Normalize a roundabout dict or model object into a consistent WGS84 dict."""
    if isinstance(rb, dict):
        rb_id = str(rb.get("id") or f"rb_{index}")
        name = str(rb.get("name") or "")
        lat = float(rb["lat"])
        lon = float(rb["lon"])
        radius_m = float(rb.get("radius_m", 16.0))
        raw_ring = rb.get("ring_latlon") or []
    elif hasattr(rb, "lat") and hasattr(rb, "lon"):
        rb_id = str(getattr(rb, "id", "") or f"rb_{index}")
        name = str(getattr(rb, "name", "") or "")
        lat = float(rb.lat)
        lon = float(rb.lon)
        radius_m = float(getattr(rb, "radius_m", 16.0))
        raw_ring = getattr(rb, "ring_latlon", None) or []
    else:
        raise ValueError(f"Formato de rotonda inválido: {rb!r}")

    radius_m = max(4.0, min(120.0, radius_m))
    ring_latlon: list[dict[str, float]] = []
    for pt in raw_ring:
        plat, plon = _extract_lat_lon(pt)
        ring_latlon.append({"lat": round(plat, 7), "lon": round(plon, 7)})
    if not ring_latlon:
        ring_latlon = _generate_ring_latlon(lat, lon, radius_m, ROUNDABOUT_RING_POINTS)

    return {
        "id": rb_id,
        "name": name,
        "lat": round(lat, 7),
        "lon": round(lon, 7),
        "radius_m": round(radius_m, 2),
        "ring_latlon": ring_latlon,
    }


def _deduplicate_roundabouts(
    candidates: Sequence[dict[str, Any]], min_dist_m: float = ROUNDABOUT_DEDUP_DIST_M
) -> list[dict[str, Any]]:
    """Remove duplicate roundabouts whose centers are closer than ``min_dist_m``."""
    kept: list[dict[str, Any]] = []
    for cand in candidates:
        c_pt = (float(cand["lat"]), float(cand["lon"]))
        if any(
            _haversine_distance_m(c_pt, (float(prev["lat"]), float(prev["lon"])))
            < min_dist_m
            for prev in kept
        ):
            continue
        kept.append(cand)

    normalized: list[dict[str, Any]] = []
    for idx, rb in enumerate(kept):
        item = dict(rb)
        item["id"] = f"rb_{idx}"
        if not item.get("name"):
            item["name"] = f"Rotonda {idx + 1}"
        if not item.get("ring_latlon"):
            item["ring_latlon"] = _generate_ring_latlon(
                float(item["lat"]),
                float(item["lon"]),
                float(item["radius_m"]),
                ROUNDABOUT_RING_POINTS,
            )
        normalized.append(item)
    return normalized


# Deterministic demo roundabout placed directly along DEMO_TOUGE_POINTS midpoint.
_DEMO_RB_CENTER = DEMO_TOUGE_POINTS[9]
DEMO_ROUNDABOUTS: list[dict[str, Any]] = [
    {
        "id": "rb_0",
        "name": "Rotonda Sierra",
        "lat": round(_DEMO_RB_CENTER[0], 7),
        "lon": round(_DEMO_RB_CENTER[1], 7),
        "radius_m": 16.0,
        "ring_latlon": _generate_ring_latlon(
            _DEMO_RB_CENTER[0], _DEMO_RB_CENTER[1], 16.0, ROUNDABOUT_RING_POINTS
        ),
    }
]


def _clone_demo_roundabouts() -> list[dict[str, Any]]:
    """Return a deep copy of DEMO_ROUNDABOUTS so callers cannot mutate constants."""
    return [
        {
            "id": rb["id"],
            "name": rb["name"],
            "lat": rb["lat"],
            "lon": rb["lon"],
            "radius_m": rb["radius_m"],
            "ring_latlon": [dict(pt) for pt in rb["ring_latlon"]],
        }
        for rb in DEMO_ROUNDABOUTS
    ]


def _build_route_features(roundabouts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build RouteFeature dictionaries from detected roundabouts."""
    features: list[dict[str, Any]] = []
    for idx, rb in enumerate(roundabouts):
        features.append(
            {
                "type": "roundabout",
                "lat": float(rb["lat"]),
                "lon": float(rb["lon"]),
                "label": str(rb.get("name") or f"Rotonda {idx + 1}"),
            }
        )
    return features


def _geometry_changed(
    original: Sequence[tuple[float, float]], candidate: Sequence[tuple[float, float]]
) -> bool:
    """Return True when candidate geometry improved or altered the original polyline."""
    if len(candidate) != len(original):
        return len(candidate) >= 2
    for p_orig, p_cand in zip(original, candidate):
        if _haversine_distance_m(p_orig, p_cand) > 0.5:
            return True
    return False


def fetch_osrm_route(
    waypoints: Sequence[Any], timeout: float = OSRM_TIMEOUT_S
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]] | None:
    """Fetch a road-following driving route and roundabout steps from OSRM.

    Returns ``(route_latlon, roundabout_steps)`` or ``None`` on any failure.
    """
    try:
        parsed = [_extract_lat_lon(p) for p in waypoints]
        if len(parsed) < 2:
            return None

        # OSRM expects lon,lat order separated by semicolons.
        coords_str = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in parsed)
        url = f"{OSRM_ROUTE_URL}/{coords_str}"
        params = {
            "overview": "full",
            "geometries": "geojson",
            "steps": "true",
        }
        response = requests.get(
            url,
            params=params,
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        routes = payload.get("routes")
        if not isinstance(routes, list) or not routes:
            return None

        primary = routes[0]
        raw_coords = primary.get("geometry", {}).get("coordinates")
        if not isinstance(raw_coords, list) or len(raw_coords) < 2:
            return None

        # GeoJSON coordinates are [lon, lat].
        route_latlon: list[tuple[float, float]] = [
            (float(coord[1]), float(coord[0])) for coord in raw_coords
        ]

        roundabout_steps: list[dict[str, Any]] = []
        for leg in primary.get("legs") or []:
            for step in leg.get("steps") or []:
                maneuver = step.get("maneuver") or {}
                mtype = str(maneuver.get("type") or "").lower()
                if mtype in OSRM_ROUNDABOUT_MANEUVER_TYPES:
                    roundabout_steps.append(step)

        return route_latlon, roundabout_steps
    except Exception:
        return None


def _extract_roundabouts_from_osrm_steps(
    osrm_steps: Sequence[dict[str, Any]],
    route_points: Sequence[tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Fallback roundabout detector using circle fitting on OSRM step metadata."""
    candidates: list[dict[str, Any]] = []
    for idx, step in enumerate(osrm_steps):
        try:
            arc_latlon: list[tuple[float, float]] = []
            geom = step.get("geometry")
            if isinstance(geom, dict):
                raw_coords = geom.get("coordinates")
                if isinstance(raw_coords, list):
                    for coord in raw_coords:
                        if isinstance(coord, (list, tuple)) and len(coord) >= 2:
                            arc_latlon.append((float(coord[1]), float(coord[0])))

            fitted = (
                _fit_circle_from_latlon(arc_latlon, use_least_squares=True)
                if len(arc_latlon) >= 3
                else None
            )
            if fitted is not None:
                center_lat, center_lon, radius_m = fitted
            else:
                loc = (step.get("maneuver") or {}).get("location")
                if not isinstance(loc, (list, tuple)) or len(loc) < 2:
                    continue
                center_lon, center_lat = float(loc[0]), float(loc[1])
                radius_m = DEFAULT_ROUNDABOUT_RADIUS_M

            if route_points:
                dist_m = _min_distance_to_polyline_m(
                    (center_lat, center_lon), route_points
                )
                if dist_m > max(radius_m + 18.0, 32.0):
                    continue

            name = str(
                step.get("rotary_name") or step.get("name") or f"Rotonda {idx + 1}"
            ).strip()
            candidates.append(
                {
                    "id": f"rb_{idx}",
                    "name": name or f"Rotonda {idx + 1}",
                    "lat": round(center_lat, 7),
                    "lon": round(center_lon, 7),
                    "radius_m": round(radius_m, 2),
                    "ring_latlon": _generate_ring_latlon(
                        center_lat, center_lon, radius_m, ROUNDABOUT_RING_POINTS
                    ),
                }
            )
        except Exception:
            continue

    return _deduplicate_roundabouts(candidates)


def detect_roundabouts_overpass(
    route_points: Sequence[Any], timeout: float = OVERPASS_ROUNDABOUT_TIMEOUT_S
) -> list[dict[str, Any]]:
    """Detect OSM ``junction=roundabout`` ways near ``route_points`` via Overpass API.

    Catches all network/parsing errors and returns ``[]`` without raising.
    """
    try:
        parsed = [_extract_lat_lon(p) for p in route_points]
        if len(parsed) < 2:
            return []

        lats = [p[0] for p in parsed]
        lons = [p[1] for p in parsed]
        margin = 0.0025
        south = max(-90.0, min(lats) - margin)
        north = min(90.0, max(lats) + margin)
        west = max(-180.0, min(lons) - margin)
        east = min(180.0, max(lons) + margin)

        if (north - south) > MAX_ROUNDABOUT_BBOX_DEG or (
            east - west
        ) > MAX_ROUNDABOUT_BBOX_DEG:
            return []

        query = (
            "[out:json][timeout:5];"
            f'way["junction"="roundabout"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
            "out geom;"
        )
        response = requests.post(
            OVERPASS_URL,
            data={"data": query},
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        elements = payload.get("elements") or []
        if not isinstance(elements, list) or not elements:
            return []

        candidates: list[dict[str, Any]] = []
        for idx, elem in enumerate(elements):
            geom = elem.get("geometry")
            if not isinstance(geom, list) or len(geom) < 3:
                continue
            way_pts = [(float(n["lat"]), float(n["lon"])) for n in geom]
            fitted = _fit_circle_from_latlon(way_pts, use_least_squares=False)
            if fitted is None:
                continue
            center_lat, center_lon, radius_m = fitted
            dist_m = _min_distance_to_polyline_m((center_lat, center_lon), parsed)
            if dist_m > max(radius_m + 18.0, 32.0):
                continue

            tags = elem.get("tags") or {}
            name = str(tags.get("name") or tags.get("ref") or "").strip()
            candidates.append(
                {
                    "id": f"rb_{idx}",
                    "name": name,
                    "lat": round(center_lat, 7),
                    "lon": round(center_lon, 7),
                    "radius_m": round(radius_m, 2),
                    "ring_latlon": _generate_ring_latlon(
                        center_lat, center_lon, radius_m, ROUNDABOUT_RING_POINTS
                    ),
                }
            )

        return _deduplicate_roundabouts(candidates)
    except Exception:
        return []


def preview_route(
    waypoints: Sequence[Any],
    snap_to_road: bool = True,
    offline_demo: bool = False,
) -> dict[str, Any]:
    """Preview a road-snapped polyline and detected roundabouts along the route."""
    if offline_demo:
        geom = list(DEMO_TOUGE_POINTS)
        roundabouts = _clone_demo_roundabouts()
        distance_m = float(_cumulative_distances_latlon(geom)[-1])
        return {
            "geometry": [{"lat": round(lat, 7), "lon": round(lon, 7)} for lat, lon in geom],
            "distance_m": round(_finite_or_zero(distance_m), 2),
            "snapped": True,
            "routing_source": "offline_demo",
            "roundabouts": roundabouts,
            "features": _build_route_features(roundabouts),
            "suggested_road_width": 7.0,
        }

    parsed = [_extract_lat_lon(p) for p in waypoints]
    if len(parsed) < 2:
        raise ValueError(
            "Se requieren al menos 2 waypoints cuando offline_demo es False."
        )

    if not snap_to_road:
        distance_m = float(_cumulative_distances_latlon(parsed)[-1])
        return {
            "geometry": [
                {"lat": round(lat, 7), "lon": round(lon, 7)} for lat, lon in parsed
            ],
            "distance_m": round(_finite_or_zero(distance_m), 2),
            "snapped": False,
            "routing_source": "direct",
            "roundabouts": [],
            "features": [],
            "suggested_road_width": 7.0,
        }

    osrm_steps: list[dict[str, Any]] = []
    osrm_result = fetch_osrm_route(parsed)
    if osrm_result is not None and len(osrm_result[0]) >= 2:
        route_latlon, osrm_steps = osrm_result
        routing_source = "osrm"
        snapped = True
    else:
        osm_geom = fetch_osm_road_geometry(parsed)
        if _geometry_changed(parsed, osm_geom):
            route_latlon = osm_geom
            routing_source = "overpass"
            snapped = True
        else:
            route_latlon = parsed
            routing_source = "direct"
            snapped = False

    roundabouts = detect_roundabouts_overpass(route_latlon)
    if not roundabouts and osrm_steps:
        roundabouts = _extract_roundabouts_from_osrm_steps(osrm_steps, route_latlon)

    distance_m = float(_cumulative_distances_latlon(route_latlon)[-1])
    return {
        "geometry": [
            {"lat": round(lat, 7), "lon": round(lon, 7)} for lat, lon in route_latlon
        ],
        "distance_m": round(_finite_or_zero(distance_m), 2),
        "snapped": snapped,
        "routing_source": routing_source,
        "roundabouts": roundabouts,
        "features": _build_route_features(roundabouts),
        "suggested_road_width": 7.0,
    }


def _level_centerline_for_roundabout(
    x_new: np.ndarray,
    y_new: np.ndarray,
    z_abs: np.ndarray,
    center_x: float,
    center_y: float,
    z_rb: float,
    outer_radius: float,
    blend_margin: float = ROUNDABOUT_BLEND_MARGIN_M,
) -> np.ndarray:
    """Smoothly level centerline elevations toward a roundabout elevation."""
    z_out = np.array(z_abs, dtype=float, copy=True)
    flat_r = max(1.0, float(outer_radius))
    fade_r = flat_r + max(8.0, float(blend_margin))

    dists = np.hypot(x_new - center_x, y_new - center_y)
    inside = dists <= flat_r
    z_out[inside] = z_rb

    ring_mask = (dists > flat_r) & (dists < fade_r)
    if np.any(ring_mask):
        t = (dists[ring_mask] - flat_r) / (fade_r - flat_r)
        weights = 0.5 * (1.0 + np.cos(np.pi * t))
        z_out[ring_mask] = (1.0 - weights) * z_out[ring_mask] + weights * z_rb
    return z_out


def build_track_spec(
    name: str,
    points: Sequence[Any] | None = None,
    road_width: float = 7.0,
    elevation_smoothing: float = 0.5,
    offline_demo: bool = False,
    shoulder_width: float = 2.5,
    terrain_margin: float = 40.0,
    spacing_m: float = DEFAULT_SPACING_M,
    snap_to_road: bool = True,
    routed_points: Sequence[Any] | None = None,
    roundabouts: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Run the full GIS pipeline and produce a Contract B ``track_spec`` dictionary."""
    clean_name = str(name or "").strip() or "Custom Track"
    slug = slugify_name(clean_name)

    if offline_demo:
        latlon_points = list(DEMO_TOUGE_POINTS)
        raw_roundabouts = _clone_demo_roundabouts()
        routing_source = "offline_demo"
    elif routed_points is not None and len(routed_points) >= 2:
        latlon_points = [_extract_lat_lon(p) for p in routed_points]
        routing_source = "osrm" if snap_to_road else "direct"
        if roundabouts is not None:
            raw_roundabouts = [
                _normalize_roundabout_input(rb, idx)
                for idx, rb in enumerate(roundabouts)
            ]
        elif snap_to_road:
            raw_roundabouts = detect_roundabouts_overpass(latlon_points)
        else:
            raw_roundabouts = []
    elif snap_to_road:
        if not points or len(points) < 2:
            raise ValueError(
                "Se requieren al menos 2 puntos cuando offline_demo es False."
            )
        preview = preview_route(points, snap_to_road=True, offline_demo=False)
        latlon_points = [_extract_lat_lon(p) for p in preview["geometry"]]
        routing_source = str(preview["routing_source"])
        if roundabouts is not None:
            raw_roundabouts = [
                _normalize_roundabout_input(rb, idx)
                for idx, rb in enumerate(roundabouts)
            ]
        else:
            raw_roundabouts = preview["roundabouts"]
    else:
        if not points or len(points) < 2:
            raise ValueError(
                "Se requieren al menos 2 puntos cuando offline_demo es False."
            )
        latlon_points = [_extract_lat_lon(p) for p in points]
        routing_source = "direct"
        raw_roundabouts = (
            [
                _normalize_roundabout_input(rb, idx)
                for idx, rb in enumerate(roundabouts)
            ]
            if roundabouts is not None
            else []
        )

    elevations, used_fallback = fetch_elevations(
        latlon_points, offline_demo=offline_demo
    )
    xy_points, origin_ll = project_latlon_to_local_meters(latlon_points)

    x_new, y_new, z_abs, dist, heading, _ = smooth_and_resample_track(
        xy_points=xy_points,
        raw_elevations=elevations,
        spacing_m=spacing_m,
        min_points=MIN_RESAMPLED_POINTS,
        elevation_smoothing=elevation_smoothing,
    )

    # Project roundabouts into local ENU meters and smoothly level entry/exit ramps.
    rb_road_width = max(float(road_width), ROUNDABOUT_ROAD_WIDTH_MIN_M)
    staged_roundabouts: list[dict[str, Any]] = []
    for idx, rb in enumerate(raw_roundabouts):
        norm_rb = _normalize_roundabout_input(rb, idx)
        cx, cy = _project_point_to_local(
            norm_rb["lat"], norm_rb["lon"], origin_ll["lat"], origin_ll["lon"]
        )
        nearest_idx = int(np.argmin(np.hypot(x_new - cx, y_new - cy)))
        z_rb_abs = float(z_abs[nearest_idx])
        radius = float(norm_rb["radius_m"])
        inner_radius = max(1.0, radius - rb_road_width * 0.5)
        outer_radius = radius + rb_road_width * 0.5

        z_abs = _level_centerline_for_roundabout(
            x_new=x_new,
            y_new=y_new,
            z_abs=z_abs,
            center_x=cx,
            center_y=cy,
            z_rb=z_rb_abs,
            outer_radius=outer_radius,
            blend_margin=ROUNDABOUT_BLEND_MARGIN_M,
        )
        staged_roundabouts.append(
            {
                "id": norm_rb["id"],
                "name": norm_rb["name"],
                "center_x": cx,
                "center_y": cy,
                "z_abs": z_rb_abs,
                "radius": radius,
                "road_width": rb_road_width,
                "inner_radius": inner_radius,
                "outer_radius": outer_radius,
                "ring_latlon": norm_rb["ring_latlon"],
            }
        )

    origin_elevation = _finite_or_zero(float(z_abs[0]))
    z_rel = z_abs - origin_elevation
    z_rel[0] = 0.0

    dz = np.gradient(z_rel)
    ds = np.maximum(np.gradient(dist), 1e-6)
    grade = dz / ds

    projected_roundabouts: list[dict[str, Any]] = []
    for rb in staged_roundabouts:
        z_rb_rel = round(_finite_or_zero(rb["z_abs"] - origin_elevation), 4)
        ring_points: list[dict[str, float]] = []
        for rpt in rb["ring_latlon"]:
            rx, ry = _project_point_to_local(
                float(rpt["lat"]),
                float(rpt["lon"]),
                origin_ll["lat"],
                origin_ll["lon"],
            )
            ring_points.append(
                {
                    "x": round(_finite_or_zero(rx), 4),
                    "y": round(_finite_or_zero(ry), 4),
                    "z": z_rb_rel,
                }
            )
        projected_roundabouts.append(
            {
                "id": rb["id"],
                "name": rb["name"],
                "center_x": round(_finite_or_zero(rb["center_x"]), 4),
                "center_y": round(_finite_or_zero(rb["center_y"]), 4),
                "z": z_rb_rel,
                "radius": round(_finite_or_zero(rb["radius"]), 3),
                "road_width": round(_finite_or_zero(rb["road_width"]), 3),
                "inner_radius": round(_finite_or_zero(rb["inner_radius"]), 3),
                "outer_radius": round(_finite_or_zero(rb["outer_radius"]), 3),
                "ring_points": ring_points,
            }
        )

    point_dicts: list[dict[str, float]] = []
    for i in range(len(x_new)):
        point_dicts.append(
            {
                "x": 0.0 if i == 0 else round(_finite_or_zero(x_new[i]), 4),
                "y": 0.0 if i == 0 else round(_finite_or_zero(y_new[i]), 4),
                "z": 0.0 if i == 0 else round(_finite_or_zero(z_rel[i]), 4),
                "distance": 0.0 if i == 0 else round(_finite_or_zero(dist[i]), 4),
                "heading": round(_finite_or_zero(heading[i]), 6),
                "grade": round(_finite_or_zero(grade[i]), 6),
            }
        )

    dz_steps = np.diff(z_rel)
    elevation_gain = float(np.sum(dz_steps[dz_steps > 0.0]))
    stats = {
        "length_m": round(_finite_or_zero(float(dist[-1])), 2),
        "min_elevation_m": round(_finite_or_zero(float(np.min(z_rel))), 2),
        "max_elevation_m": round(_finite_or_zero(float(np.max(z_rel))), 2),
        "elevation_gain_m": round(_finite_or_zero(elevation_gain), 2),
        "max_grade_pct": round(_finite_or_zero(float(np.max(np.abs(grade)) * 100.0)), 2),
        "point_count": len(point_dicts),
        "roundabout_count": len(projected_roundabouts),
    }

    return {
        "version": "1.0",
        "name": clean_name,
        "slug": slug,
        "road_width": float(road_width),
        "shoulder_width": float(shoulder_width),
        "terrain_margin": float(terrain_margin),
        "elevation_smoothing": float(elevation_smoothing),
        "origin": {
            "lat": round(origin_ll["lat"], 7),
            "lon": round(origin_ll["lon"], 7),
            "elevation": round(origin_elevation, 2),
        },
        "stats": stats,
        "used_fallback": bool(used_fallback),
        "routing_source": routing_source,
        "roundabouts": projected_roundabouts,
        "points": point_dicts,
    }


def save_track_spec(spec: dict[str, Any], path: str | Path) -> Path:
    """Write a ``track_spec`` dictionary as formatted UTF-8 JSON."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return out_path
