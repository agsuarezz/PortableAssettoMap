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
OPEN_METEO_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
OPEN_ELEVATION_URL = "https://api.open-elevation.com/api/v1/lookup"
HTTP_USER_AGENT = "PortableAssettoMap/1.0 (local-desktop-track-generator)"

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


def build_track_spec(
    name: str,
    points: Sequence[Any] | None = None,
    road_width: float = 7.0,
    elevation_smoothing: float = 0.5,
    offline_demo: bool = False,
    shoulder_width: float = 2.5,
    terrain_margin: float = 40.0,
    spacing_m: float = DEFAULT_SPACING_M,
) -> dict[str, Any]:
    """Run the full GIS pipeline and produce a Contract B ``track_spec`` dictionary."""
    clean_name = str(name or "").strip() or "Custom Track"
    slug = slugify_name(clean_name)

    if offline_demo:
        latlon_points = list(DEMO_TOUGE_POINTS)
    else:
        if not points or len(points) < 2:
            raise ValueError(
                "Se requieren al menos 2 puntos cuando offline_demo es False."
            )
        latlon_points = [_extract_lat_lon(p) for p in points]
        latlon_points = fetch_osm_road_geometry(latlon_points)

    elevations, used_fallback = fetch_elevations(
        latlon_points, offline_demo=offline_demo
    )
    xy_points, origin_ll = project_latlon_to_local_meters(latlon_points)

    x_new, y_new, z_abs, dist, heading, grade = smooth_and_resample_track(
        xy_points=xy_points,
        raw_elevations=elevations,
        spacing_m=spacing_m,
        min_points=MIN_RESAMPLED_POINTS,
        elevation_smoothing=elevation_smoothing,
    )

    origin_elevation = _finite_or_zero(float(z_abs[0]))
    z_rel = z_abs - origin_elevation
    z_rel[0] = 0.0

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
