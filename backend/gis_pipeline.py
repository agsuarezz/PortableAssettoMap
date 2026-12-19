"""GIS, elevation retrieval, resampling, and spline-smoothing pipeline."""

from __future__ import annotations

import io
import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import requests
from PIL import Image
from scipy.interpolate import (
    CubicSpline,
    PchipInterpolator,
    RegularGridInterpolator,
    make_smoothing_spline,
)

try:
    from backend.lidar_pipeline import process_lidar_for_track
    from backend.scenery_pipeline import (
        assign_building_styles_from_ortho,
        build_terrain_grid,
        fetch_osm_scenery,
        fetch_scenery_with_source,
        fetch_terrain_orthoimage,
        make_terrain_grid_sampler,
    )
except ImportError:
    from lidar_pipeline import process_lidar_for_track
    from scenery_pipeline import (
        assign_building_styles_from_ortho,
        build_terrain_grid,
        fetch_osm_scenery,
        fetch_scenery_with_source,
        fetch_terrain_orthoimage,
        make_terrain_grid_sampler,
    )

EARTH_RADIUS_M = 6_371_000.0
DEFAULT_SPACING_M = 5.0
MIN_RESAMPLED_POINTS = 20
DEFAULT_BASE_ELEVATION_M = 1200.0
DEFAULT_HTTP_TIMEOUT_S = 6.0
ELEVATION_BATCH_SIZE = 100

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"
IGN_MDT05_WCS_URL = "https://servicios.idee.es/wcs-inspire/mdt"
IGN_MDT05_COVERAGE_ID = "Elevacion4258_5"
IGN_MDT05_MAX_TILE_DEG = 0.035
EUDEM25M_URL = "https://api.opentopodata.org/v1/eudem25m"
OPEN_METEO_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
OPEN_ELEVATION_URL = "https://api.open-elevation.com/api/v1/lookup"
HTTP_USER_AGENT = "PortableAssettoMap/1.0 (local-desktop-track-generator)"

DEM_QUERY_SPACING_M = 22.0
OSRM_TIMEOUT_S = 8.0
OVERPASS_ROUNDABOUT_TIMEOUT_S = 6.0
MAX_ROUNDABOUT_BBOX_DEG = 0.35
MIN_ROUNDABOUT_RADIUS_M = 6.0
MAX_ROUNDABOUT_RADIUS_M = 60.0
DEFAULT_ROUNDABOUT_RADIUS_M = 14.0
ROUNDABOUT_RING_POINTS = 36
ROUNDABOUT_DEDUP_DIST_M = 12.0
ROUNDABOUT_ROAD_WIDTH_MIN_M = 7.5
ROUNDABOUT_BLEND_MARGIN_M = 45.0
ROUNDABOUT_MAX_RAMP_GRADE = 0.032
ROUNDABOUT_MAX_BLEND_M = 220.0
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


def is_in_spain_or_canaries(lat: float, lon: float) -> bool:
    """Return True if (lat, lon) lies in Spain (Peninsula/Balearics) or Canary Islands."""
    peninsula_balearics = 35.0 <= lat <= 44.0 and -10.0 <= lon <= 5.0
    canaries = 27.4 <= lat <= 29.6 and -18.5 <= lon <= -13.2
    return peninsula_balearics or canaries


class IGNMDT05Sampler:
    """Lightweight bilinear elevation sampler over an IGN MDT05 5m LiDAR grid."""

    def __init__(
        self,
        lats: np.ndarray,
        lons: np.ndarray,
        elev_array: np.ndarray,
    ) -> None:
        self.lats = np.asarray(lats, dtype=float)
        self.lons = np.asarray(lons, dtype=float)
        self.elev_array = np.asarray(elev_array, dtype=float)
        self.bounds = (
            float(self.lats[0]),
            float(self.lats[-1]),
            float(self.lons[0]),
            float(self.lons[-1]),
        )
        self._interpolator = RegularGridInterpolator(
            (self.lats, self.lons),
            self.elev_array,
            method="linear",
            bounds_error=False,
            fill_value=None,
        )

    def __call__(self, lats: Any, lons: Any) -> Any:
        """Sample orthometric elevation (m) for scalar or array-like (lat, lon)."""
        is_scalar = np.ndim(lats) == 0 and np.ndim(lons) == 0
        lat_arr = np.asarray(lats, dtype=float)
        lon_arr = np.asarray(lons, dtype=float)
        shape = lat_arr.shape
        pts = np.column_stack([lat_arr.ravel(), lon_arr.ravel()])
        vals = np.asarray(self._interpolator(pts), dtype=float)
        if is_scalar:
            return float(vals[0])
        return vals.reshape(shape)

    def sample_points(self, latlon_points: Sequence[tuple[float, float]]) -> list[float]:
        """Sample elevations for a sequence of (lat, lon) pairs, raising on non-finite values."""
        if not latlon_points:
            return []
        lats = np.asarray([p[0] for p in latlon_points], dtype=float)
        lons = np.asarray([p[1] for p in latlon_points], dtype=float)
        vals = np.asarray(self(lats, lons), dtype=float)
        if not np.all(np.isfinite(vals)):
            raise ValueError("Valores no finitos devueltos por IGN MDT05.")
        return vals.tolist()


def _fill_grid_nans(arr: np.ndarray) -> np.ndarray | None:
    """Replace NaN cells in a 2D elevation raster by nearest valid value."""
    finite_mask = np.isfinite(arr)
    if not np.any(finite_mask):
        return None
    if np.all(finite_mask):
        return arr

    try:
        from scipy.ndimage import distance_transform_edt

        _, indices = distance_transform_edt(~finite_mask, return_indices=True)
        return arr[tuple(indices)]
    except Exception:
        mean_val = float(np.mean(arr[finite_mask]))
        return np.where(finite_mask, arr, mean_val)


def _fetch_ign_mdt05_tile(
    south: float, north: float, west: float, east: float, timeout: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Fetch and parse a single uncompressed int16 GeoTIFF tile from IGN MDT05 WCS."""
    url = (
        f"{IGN_MDT05_WCS_URL}?SERVICE=WCS&VERSION=2.0.1&REQUEST=GetCoverage"
        f"&COVERAGEID={IGN_MDT05_COVERAGE_ID}"
        f"&SUBSET=Lat({south:.6f},{north:.6f})"
        f"&SUBSET=Long({west:.6f},{east:.6f})"
        "&FORMAT=image/tiff"
    )
    resp = requests.get(
        url, headers={"User-Agent": HTTP_USER_AGENT}, timeout=timeout
    )
    resp.raise_for_status()
    if not resp.content:
        return None

    with Image.open(io.BytesIO(resp.content)) as im:
        tags = getattr(im, "tag_v2", None)
        if tags is None:
            return None
        tie = tags.get(33922)
        scale = tags.get(33550)
        if not tie or len(tie) < 5 or not scale or len(scale) < 2:
            return None

        lon0 = float(tie[3])
        lat0 = float(tie[4])
        sx = abs(float(scale[0]))
        sy = abs(float(scale[1]))
        if sx <= 0.0 or sy <= 0.0:
            return None

        arr = np.array(im, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] < 2:
            return None

        # Handle Pillow signed int16 GeoTIFF quirk (SampleFormat=2, BitsPerSample=16).
        sample_fmt = tags.get(339)
        is_signed_16 = (
            sample_fmt == 2
            or (isinstance(sample_fmt, (tuple, list)) and len(sample_fmt) > 0 and sample_fmt[0] == 2)
        )
        if is_signed_16 and np.nanmax(arr) > 32767.0:
            arr = arr.astype(np.uint16).view(np.int16).astype(np.float64)

    arr[(arr < -500.0) | (arr > 9000.0) | (~np.isfinite(arr))] = np.nan
    filled = _fill_grid_nans(arr)
    if filled is None:
        return None

    h, w = filled.shape
    lons = lon0 + np.arange(w, dtype=float) * sx
    lats_desc = lat0 - np.arange(h, dtype=float) * sy
    # Reverse rows so latitude vector is strictly ascending for RegularGridInterpolator.
    lats_asc = lats_desc[::-1]
    elev_asc = filled[::-1, :]
    return lats_asc, lons, elev_asc


def fetch_ign_mdt05_grid(
    south: float,
    north: float,
    west: float,
    east: float,
    timeout: float = 10.0,
) -> IGNMDT05Sampler | None:
    """Fetch IGN MDT05 5m LiDAR elevation grid covering [south, north] x [west, east].

    Automatically splits spans larger than ``0.035 deg`` into tiles and stitches them.
    Returns ``None`` cleanly on any network, format, or parsing error.
    """
    try:
        s = float(south)
        n = float(north)
        w = float(west)
        e = float(east)
        if not (s < n and w < e):
            return None

        lat_span = n - s
        lon_span = e - w
        if lat_span <= IGN_MDT05_MAX_TILE_DEG and lon_span <= IGN_MDT05_MAX_TILE_DEG:
            tile = _fetch_ign_mdt05_tile(s, n, w, e, timeout=timeout)
            if tile is None:
                return None
            return IGNMDT05Sampler(*tile)

        # Tile into sub-chunks <= 0.035 deg and stitch onto a common regular grid.
        n_lat = max(1, int(math.ceil(lat_span / IGN_MDT05_MAX_TILE_DEG)))
        n_lon = max(1, int(math.ceil(lon_span / IGN_MDT05_MAX_TILE_DEG)))
        if n_lat * n_lon > 16:
            return None

        lat_edges = np.linspace(s, n, n_lat + 1)
        lon_edges = np.linspace(w, e, n_lon + 1)
        overlap = 0.0005
        tile_samplers: list[IGNMDT05Sampler] = []
        for i in range(n_lat):
            for j in range(n_lon):
                ts = max(-90.0, float(lat_edges[i]) - overlap)
                tn = min(90.0, float(lat_edges[i + 1]) + overlap)
                tw = max(-180.0, float(lon_edges[j]) - overlap)
                te = min(180.0, float(lon_edges[j + 1]) + overlap)
                tile = _fetch_ign_mdt05_tile(ts, tn, tw, te, timeout=timeout)
                if tile is None:
                    return None
                tile_samplers.append(IGNMDT05Sampler(*tile))

        # Build stitched uniform grid matching native ~5-10 m resolution (capped for memory).
        out_rows = min(512, max(32, int(round(lat_span / 0.00009)) + 1))
        out_cols = min(512, max(32, int(round(lon_span / 0.00009)) + 1))
        out_lats = np.linspace(s, n, out_rows)
        out_lons = np.linspace(w, e, out_cols)
        glon, glat = np.meshgrid(out_lons, out_lats)
        stitched = np.full((out_rows, out_cols), np.nan, dtype=float)
        for tsamp in tile_samplers:
            bs, bn, bw, be = tsamp.bounds
            mask = (glat >= bs) & (glat <= bn) & (glon >= bw) & (glon <= be)
            if np.any(mask):
                stitched[mask] = tsamp(glat[mask], glon[mask])

        filled = _fill_grid_nans(stitched)
        if filled is None:
            return None
        return IGNMDT05Sampler(out_lats, out_lons, filled)
    except Exception:
        return None


def _fetch_eudem25m_elevations(
    points: Sequence[tuple[float, float]], timeout: float = 8.0
) -> list[float]:
    """Fetch elevations in batches of 100 from OpenTopoData EU-DEM 25m."""
    elevations: list[float] = []
    for start in range(0, len(points), ELEVATION_BATCH_SIZE):
        batch = points[start : start + ELEVATION_BATCH_SIZE]
        locations = "|".join(f"{lat:.6f},{lon:.6f}" for lat, lon in batch)
        response = requests.get(
            EUDEM25M_URL,
            params={"locations": locations},
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(batch):
            raise ValueError("Respuesta de EU-DEM 25m incompleta o inválida.")
        for entry in results:
            raw_elev = entry.get("elevation") if isinstance(entry, dict) else None
            if raw_elev is None:
                raise ValueError("Elevación nula recibida de EU-DEM 25m.")
            fval = float(raw_elev)
            if not math.isfinite(fval):
                raise ValueError("Valor de elevación no finito recibido de EU-DEM 25m.")
            elevations.append(fval)
    return elevations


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


def fetch_elevations_detailed(
    latlon_points: Sequence[Any],
    offline_demo: bool = False,
    timeout: float = 8.0,
    mdt_sampler: Any = None,
) -> tuple[list[float], bool, str]:
    """Retrieve elevation profile in meters plus ``(used_fallback, elevation_source)``.

    Source cascade (when ``offline_demo=False``):
    1. ``ign_mdt05`` (provided ``mdt_sampler`` or auto-fetched inside Spain/Canaries)
    2. ``eudem25m`` (OpenTopoData EU-DEM 25m)
    3. ``open_meteo``
    4. ``open_elevation``
    5. ``fallback`` (deterministic curve with ``used_fallback=True``)
    """
    parsed = [_extract_lat_lon(p) for p in latlon_points]
    if not parsed:
        return [], False, "offline_demo" if offline_demo else "fallback"

    distances = _cumulative_distances_latlon(parsed)
    if offline_demo:
        return _deterministic_mountain_elevation(distances).tolist(), False, "offline_demo"

    # 1. IGN MDT05 5m LiDAR (Spain & Canary Islands).
    try:
        sampler = mdt_sampler
        if sampler is None:
            lats = [p[0] for p in parsed]
            lons = [p[1] for p in parsed]
            center_lat = 0.5 * (min(lats) + max(lats))
            center_lon = 0.5 * (min(lons) + max(lons))
            if is_in_spain_or_canaries(center_lat, center_lon):
                pad = 0.002
                sampler = fetch_ign_mdt05_grid(
                    south=max(-90.0, min(lats) - pad),
                    north=min(90.0, max(lats) + pad),
                    west=max(-180.0, min(lons) - pad),
                    east=min(180.0, max(lons) + pad),
                    timeout=max(timeout, 10.0),
                )
        if sampler is not None:
            if hasattr(sampler, "sample_points"):
                vals = sampler.sample_points(parsed)
            else:
                vals = [float(sampler(lat, lon)) for lat, lon in parsed]
            if len(vals) == len(parsed) and all(math.isfinite(float(v)) for v in vals):
                return [float(v) for v in vals], False, "ign_mdt05"
    except Exception:
        pass

    # 2. OpenTopoData EU-DEM 25m.
    try:
        return _fetch_eudem25m_elevations(parsed, timeout=timeout), False, "eudem25m"
    except Exception:
        pass

    # 3. Open-Meteo.
    try:
        return _fetch_open_meteo_elevations(parsed, timeout=timeout), False, "open_meteo"
    except Exception:
        pass

    # 4. Open-Elevation.
    try:
        return _fetch_open_elevation_elevations(parsed, timeout=timeout), False, "open_elevation"
    except Exception:
        pass

    # 5. Deterministic fallback.
    return _deterministic_mountain_elevation(distances).tolist(), True, "fallback"


def fetch_elevations(
    latlon_points: Sequence[Any],
    offline_demo: bool = False,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
) -> tuple[list[float], bool]:
    """Retrieve elevation profile in meters for ``latlon_points`` (backward-compatible).

    Delegates to :func:`fetch_elevations_detailed` and returns ``(elevations, used_fallback)``.
    """
    elevations, used_fallback, _ = fetch_elevations_detailed(
        latlon_points=latlon_points,
        offline_demo=offline_demo,
        timeout=timeout,
    )
    return elevations, used_fallback


_DEFAULT_FETCH_ELEVATIONS = fetch_elevations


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


def _bridge_narrow_dips(
    s_vals: np.ndarray,
    z_vals: np.ndarray,
    max_span_m: float = 150.0,
    min_dip_m: float = 2.0,
) -> np.ndarray:
    """Repair localized bare-earth LiDAR ravine/bridge cutouts by chord bridging.

    Detects narrow spans (30..``max_span_m`` m) where elevation drops sharply
    below the straight chord connecting left and right bridge approaches by at
    least ``min_dip_m`` and recovers with clear slope breaks at both shoulders.
    Steady climbs, constant descents, hill crests, and wide smooth valleys are
    left untouched.
    """
    s = np.asarray(s_vals, dtype=float)
    z = np.asarray(z_vals, dtype=float)
    out = z.copy()
    n = s.size
    if n < 5 or max_span_m <= 30.0:
        return out

    min_span_m = 30.0
    lifted = np.zeros(n, dtype=float)
    lifted[:] = z

    for left in range(n - 2):
        s_l = s[left]
        z_l = z[left]
        # Precompute incoming approach grade (up to ~30 m before left shoulder).
        has_in = left >= 2
        if has_in:
            in_idx = int(np.searchsorted(s, s_l - 30.0, side="left"))
            in_idx = min(in_idx, left - 1)
            ds_in = s_l - s[in_idx]
            g_in = (z_l - z[in_idx]) / ds_in if ds_in > 1e-3 else 0.0
        else:
            g_in = 0.0

        right_start = int(np.searchsorted(s, s_l + min_span_m, side="left"))
        right_end = int(np.searchsorted(s, s_l + max_span_m, side="right"))
        if right_start >= n:
            break
        right_end = min(n, right_end)

        for right in range(right_start, right_end):
            if right <= left + 1:
                continue
            span = s[right] - s_l
            if span < min_span_m or span > max_span_m:
                continue

            z_r = z[right]
            s_seg = s[left : right + 1]
            z_seg = z[left : right + 1]
            t = (s_seg - s_l) / span
            chord = z_l + (z_r - z_l) * t
            res = chord - z_seg

            # Only bridge interior dips that stay strictly below the chord.
            interior_res = res[1:-1]
            max_dip_rel = int(np.argmax(interior_res)) + 1
            dip = float(interior_res[max_dip_rel - 1])
            if dip < min_dip_m:
                continue
            if float(np.min(interior_res)) <= 0.0:
                continue

            g_chord = (z_r - z_l) / span
            m_idx = left + max_dip_rel
            ds_left = s[m_idx] - s_l
            ds_right = s[right] - s[m_idx]
            if ds_left < 3.0 or ds_right < 3.0:
                continue

            # Slopes descending into the dip and climbing out must be clearly steeper than chord.
            g_drop = (z[m_idx] - z_l) / ds_left
            g_rise = (z_r - z[m_idx]) / ds_right
            if g_drop > g_chord - 0.04 or g_rise < g_chord + 0.04:
                continue

            # Distinguish sharp bridge cutouts from wide smooth valleys via abutment slope break.
            if has_in and g_in < g_drop + 0.03:
                continue
            if right <= n - 3:
                out_idx = int(np.searchsorted(s, s[right] + 30.0, side="right")) - 1
                out_idx = max(out_idx, right + 1)
                out_idx = min(out_idx, n - 1)
                ds_out = s[out_idx] - s[right]
                if ds_out > 1e-3:
                    g_out = (z[out_idx] - z_r) / ds_out
                    if g_out > g_rise - 0.03:
                        continue

            # Require meaningful localized depth relative to span.
            if dip / span < 0.025:
                continue

            np.maximum(lifted[left : right + 1], chord, out=lifted[left : right + 1])

    # Only update points that were actually lifted; leave everything else exact.
    if np.any(lifted > z):
        out = lifted
    return out


def _smooth_elevation_profile(
    s_new: np.ndarray, z_interp: np.ndarray, elevation_smoothing: float
) -> np.ndarray:
    """Apply natural cubic smoothing spline controlled by elevation_smoothing in [0, 1].

    Uses ``scipy.interpolate.make_smoothing_spline`` with a physically scaled
    penalty ``lam = (55 * sm)**4 / avg_ds`` (cutoff wavelength scale in meters).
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
    smoothing_length_m = 55.0 * sm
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


def _resample_polyline_equal_chord(
    xs: np.ndarray,
    ys: np.ndarray,
    s_orig: np.ndarray,
    target_spacing_m: float,
    min_points: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Resample polyline onto equal-chord 2D stations strictly on the polyline.

    Eliminates both curve overshoot and collapsed corner steps around tight
    roundabouts. Returns ``(x_new, y_new, s_on_orig)`` where ``s_on_orig`` maps
    each station back linearly onto the original arc-length parameter.
    """
    total_len = float(s_orig[-1])
    n_pts = max(int(min_points), int(round(total_len / target_spacing_m)) + 1)
    n_segs = len(xs) - 1
    end_x, end_y = float(xs[-1]), float(ys[-1])

    def _walk(step: float) -> tuple[list[float], list[float], list[float], bool]:
        out_x = [float(xs[0])]
        out_y = [float(ys[0])]
        out_s = [0.0]
        seg = 0
        seg_x, seg_y = float(xs[0]), float(ys[0])
        seg_s = 0.0
        step_sq = step * step
        for _ in range(n_pts - 1):
            px, py = out_x[-1], out_y[-1]
            found = False
            while seg < n_segs:
                ex, ey = float(xs[seg + 1]), float(ys[seg + 1])
                dx_end, dy_end = ex - px, ey - py
                if (dx_end * dx_end + dy_end * dy_end) >= step_sq - 1e-12:
                    vx, vy = ex - seg_x, ey - seg_y
                    fx, fy = seg_x - px, seg_y - py
                    a = vx * vx + vy * vy
                    if a <= 1e-12:
                        seg += 1
                        if seg < n_segs:
                            seg_x, seg_y = float(xs[seg]), float(ys[seg])
                            seg_s = float(s_orig[seg])
                        continue
                    b = 2.0 * (fx * vx + fy * vy)
                    c = fx * fx + fy * fy - step_sq
                    disc = max(0.0, b * b - 4.0 * a * c)
                    t = (-b + math.sqrt(disc)) / (2.0 * a)
                    t = max(0.0, min(1.0, t))
                    nx = seg_x + t * vx
                    ny = seg_y + t * vy
                    ns = seg_s + t * (float(s_orig[seg + 1]) - seg_s)
                    out_x.append(nx)
                    out_y.append(ny)
                    out_s.append(ns)
                    seg_x, seg_y, seg_s = nx, ny, ns
                    found = True
                    break
                seg += 1
                if seg < n_segs:
                    seg_x, seg_y = float(xs[seg]), float(ys[seg])
                    seg_s = float(s_orig[seg])
            if not found:
                return out_x, out_y, out_s, False
        return out_x, out_y, out_s, True

    nominal = total_len / float(n_pts - 1)
    lo = 0.25 * nominal
    hi = 1.05 * nominal
    for _ in range(32):
        mid = 0.5 * (lo + hi)
        _, _, _, reached = _walk(mid)
        if reached:
            lo = mid
        else:
            hi = mid

    ox, oy, os_vals, reached = _walk(lo)
    if reached and len(ox) == n_pts:
        final_gap = math.hypot(end_x - ox[-1], end_y - oy[-1])
        if final_gap <= 0.15 * lo:
            ox[-1] = end_x
            oy[-1] = end_y
            os_vals[-1] = total_len
            return (
                np.asarray(ox, dtype=float),
                np.asarray(oy, dtype=float),
                np.asarray(os_vals, dtype=float),
            )

    s_new = np.linspace(0.0, total_len, n_pts)
    return (
        np.asarray(np.interp(s_new, s_orig, xs), dtype=float),
        np.asarray(np.interp(s_new, s_orig, ys), dtype=float),
        s_new,
    )


def smooth_and_resample_track(
    xy_points: Sequence[tuple[float, float]],
    raw_elevations: Sequence[float],
    spacing_m: float = DEFAULT_SPACING_M,
    min_points: int = MIN_RESAMPLED_POINTS,
    elevation_smoothing: float = 0.5,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Uniformly resample XY geometry and smooth the longitudinal elevation profile.

    - Dense road polylines (``len >= 8``) use piecewise-linear true 2D arc-length
      interpolation to eliminate curve overshoot and collapsed roundabout steps.
    - Sparse freehand lines (``4 <= len < 8``) use shape-preserving PCHIP
      reparameterized by exact arc length.
    - Elevations are ALWAYS linearly interpolated before smoothing spline filtering
      (never raw ``CubicSpline`` on irregular road vertices).

    Returns ``(x_new, y_new, z_smooth, dist, heading, grade)``.
    """
    xs, ys, zs = _deduplicate_xy_z(xy_points, raw_elevations)
    seg_lengths = np.hypot(np.diff(xs), np.diff(ys))
    s_orig = np.concatenate(([0.0], np.cumsum(seg_lengths)))
    total_length = float(s_orig[-1])

    if total_length <= 0.0:
        raise ValueError("La longitud total del trazado debe ser mayor que 0 m.")

    if 4 <= len(xs) < 8:
        n_rough = max(int(min_points), int(round(total_length / spacing_m)) + 1)
        n_dense = max(n_rough * 8, 250)
        t_dense = np.linspace(0.0, total_length, n_dense)
        x_dense = _interpolate_1d(s_orig, xs, t_dense, shape_preserving=True)
        y_dense = _interpolate_1d(s_orig, ys, t_dense, shape_preserving=True)
        dense_steps = np.hypot(np.diff(x_dense), np.diff(y_dense))
        s_dense = np.concatenate(([0.0], np.cumsum(dense_steps)))
        total_arc_length = float(s_dense[-1])
        if total_arc_length <= 0.0:
            raise ValueError("La longitud total del trazado debe ser mayor que 0 m.")
        n_samples = max(int(min_points), int(round(total_arc_length / spacing_m)) + 1)
        s_new = np.linspace(0.0, total_arc_length, n_samples)
        x_new = np.asarray(np.interp(s_new, s_dense, x_dense), dtype=float)
        y_new = np.asarray(np.interp(s_new, s_dense, y_dense), dtype=float)
        # Map true arc-length back linearly to original elevation stations.
        z_interp = np.asarray(np.interp(s_new, s_orig * (total_arc_length / total_length), zs), dtype=float)
    else:
        # Dense road polyline (or < 4 pts): exact equal-chord resampling on polyline.
        x_new, y_new, s_new = _resample_polyline_equal_chord(
            xs=xs,
            ys=ys,
            s_orig=s_orig,
            target_spacing_m=spacing_m,
            min_points=min_points,
        )
        z_interp = np.asarray(np.interp(s_new, s_orig, zs), dtype=float)

    z_smooth = _smooth_elevation_profile(s_new, z_interp, elevation_smoothing)

    # Guarantee exact origin anchor at (0, 0).
    x_new[0] = 0.0
    y_new[0] = 0.0

    # Cumulative 3D arc length after resampling (horizontal steps remain ~uniform).
    horiz_steps = np.hypot(np.diff(x_new), np.diff(y_new))
    dz_steps = np.diff(z_smooth)
    dist_steps_3d = np.hypot(horiz_steps, dz_steps)
    dist = np.concatenate(([0.0], np.cumsum(dist_steps_3d)))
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


_HIGHWAY_REF_MULTILANE_RE = re.compile(
    r"(?:^|[\s;/,])(?:GC-1|TF-1|AP-\d+|A-\d+|M-\d+)\b",
    re.IGNORECASE,
)
LANE_TRANSITION_HALF_WINDOW_M = 12.5


def _extract_osrm_step_lanes(step: dict[str, Any]) -> int:
    """Infer lane count in [1, 4] from an OSRM step's intersections, ref, or name."""
    max_inter_lanes = 0
    for inter in step.get("intersections") or []:
        if not isinstance(inter, dict):
            continue
        lanes_arr = inter.get("lanes")
        if isinstance(lanes_arr, list) and len(lanes_arr) > max_inter_lanes:
            max_inter_lanes = len(lanes_arr)
        classes = inter.get("classes") or []
        if isinstance(classes, list) and any(
            str(c).lower() in ("motorway", "trunk") for c in classes
        ):
            if max_inter_lanes == 0:
                max_inter_lanes = 3

    if max_inter_lanes > 0:
        return max(1, min(4, int(max_inter_lanes)))

    ref = str(step.get("ref") or "").strip()
    if ref and _HIGHWAY_REF_MULTILANE_RE.search(ref):
        return 3

    name = str(step.get("name") or "").strip().lower()
    if any(tok in name for tok in ("pista ", "camino ", "sendero ", "track", "service")):
        return 1

    return 2


def fetch_osrm_route_with_lanes(
    waypoints: Sequence[Any], timeout: float = OSRM_TIMEOUT_S
) -> tuple[
    list[tuple[float, float]],
    list[dict[str, Any]],
    list[dict[str, Any]],
] | None:
    """Fetch road-following route, roundabout steps, and per-step lane segments from OSRM.

    Returns ``(route_latlon, roundabout_steps, step_lane_segments)`` or ``None`` on failure.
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
        step_lane_segments: list[dict[str, Any]] = []
        for leg in primary.get("legs") or []:
            for step in leg.get("steps") or []:
                maneuver = step.get("maneuver") or {}
                mtype = str(maneuver.get("type") or "").lower()
                if mtype in OSRM_ROUNDABOUT_MANEUVER_TYPES:
                    roundabout_steps.append(step)

                lanes = _extract_osrm_step_lanes(step)
                step_pts: list[tuple[float, float]] = []
                geom = step.get("geometry")
                if isinstance(geom, dict):
                    s_coords = geom.get("coordinates")
                    if isinstance(s_coords, list):
                        for coord in s_coords:
                            if isinstance(coord, (list, tuple)) and len(coord) >= 2:
                                step_pts.append((float(coord[1]), float(coord[0])))
                if not step_pts:
                    loc = maneuver.get("location")
                    if isinstance(loc, (list, tuple)) and len(loc) >= 2:
                        step_pts.append((float(loc[1]), float(loc[0])))
                if step_pts:
                    step_lane_segments.append({"latlon": step_pts, "lanes": lanes})

        return route_latlon, roundabout_steps, step_lane_segments
    except Exception:
        return None


def fetch_osrm_route(
    waypoints: Sequence[Any], timeout: float = OSRM_TIMEOUT_S
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]] | None:
    """Fetch a road-following driving route and roundabout steps from OSRM.

    Returns ``(route_latlon, roundabout_steps)`` or ``None`` on any failure.
    """
    result = fetch_osrm_route_with_lanes(waypoints, timeout=timeout)
    if result is None:
        return None
    route_latlon, roundabout_steps, _ = result
    return route_latlon, roundabout_steps


_DEFAULT_FETCH_OSRM_ROUTE = fetch_osrm_route


def _target_width_for_lanes(lanes: int, base_road_width: float) -> float:
    """Map lane count (1..4) to target asphalt carriageway width in meters."""
    if lanes <= 1:
        return max(4.5, float(base_road_width) * 0.72)
    if lanes == 2:
        return float(base_road_width)
    if lanes == 3:
        return max(float(base_road_width), 10.5)
    return max(float(base_road_width), 13.5)


def _smooth_lane_widths(
    s_vals: np.ndarray,
    raw_widths: np.ndarray,
    half_window_m: float = LANE_TRANSITION_HALF_WINDOW_M,
) -> np.ndarray:
    """Apply C1-smooth Hann cosine ramp (~25 m total span) across width transitions."""
    n = raw_widths.size
    if n < 2 or half_window_m <= 0.0:
        return raw_widths.copy()
    if float(np.max(raw_widths) - np.min(raw_widths)) <= 1e-6:
        return raw_widths.copy()

    out = np.empty(n, dtype=float)
    for i in range(n):
        d = np.abs(s_vals - s_vals[i])
        mask = d < half_window_m
        if not np.any(mask):
            out[i] = raw_widths[i]
            continue
        w = 0.5 * (1.0 + np.cos(math.pi * d[mask] / half_window_m))
        w_sum = float(np.sum(w))
        out[i] = float(np.sum(w * raw_widths[mask]) / w_sum) if w_sum > 1e-12 else raw_widths[i]
    return out


def _map_lanes_and_widths_to_stations(
    x_new: np.ndarray,
    y_new: np.ndarray,
    s_horiz: np.ndarray,
    origin_ll: dict[str, float],
    lane_segments: Sequence[dict[str, Any]] | None,
    road_width: float,
) -> tuple[list[int], list[float]]:
    """Assign per-station lane counts (1..4) and cosine-ramped widths (m)."""
    n = len(x_new)
    if n == 0:
        return [], []

    if not lane_segments:
        lanes_arr = np.full(n, 2, dtype=int)
        widths = np.full(n, float(road_width), dtype=float)
        return lanes_arr.tolist(), widths.tolist()

    seg_xs: list[float] = []
    seg_ys: list[float] = []
    seg_lanes: list[int] = []
    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    for seg in lane_segments:
        l_val = max(1, min(4, int(seg.get("lanes", 2))))
        for lat, lon in seg.get("latlon") or []:
            px, py = _project_point_to_local(float(lat), float(lon), origin_lat, origin_lon)
            seg_xs.append(px)
            seg_ys.append(py)
            seg_lanes.append(l_val)

    if not seg_xs:
        lanes_arr = np.full(n, 2, dtype=int)
        widths = np.full(n, float(road_width), dtype=float)
        return lanes_arr.tolist(), widths.tolist()

    sx = np.asarray(seg_xs, dtype=float)
    sy = np.asarray(seg_ys, dtype=float)
    sl = np.asarray(seg_lanes, dtype=int)

    lanes_arr = np.full(n, 2, dtype=int)
    chunk_size = 256
    for start in range(0, n, chunk_size):
        end = min(n, start + chunk_size)
        d2 = (x_new[start:end, None] - sx[None, :]) ** 2 + (
            y_new[start:end, None] - sy[None, :]
        ) ** 2
        nearest = np.argmin(d2, axis=1)
        lanes_arr[start:end] = sl[nearest]

    raw_widths = np.asarray(
        [_target_width_for_lanes(int(lv), road_width) for lv in lanes_arr],
        dtype=float,
    )
    smooth_widths = _smooth_lane_widths(s_horiz, raw_widths, LANE_TRANSITION_HALF_WINDOW_M)
    return lanes_arr.tolist(), smooth_widths.tolist()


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


def _local_to_latlon_point(
    x: float, y: float, origin_lat: float, origin_lon: float
) -> tuple[float, float]:
    """Convert a single local ENU point (x East, y North) back to WGS84 (lat, lon)."""
    cos_lat0 = max(1e-6, math.cos(math.radians(origin_lat)))
    lat = origin_lat + math.degrees(y / EARTH_RADIUS_M)
    lon = origin_lon + math.degrees(x / (EARTH_RADIUS_M * cos_lat0))
    return float(lat), float(lon)


def _find_closest_roundabout_arc(
    x_new: np.ndarray,
    y_new: np.ndarray,
    center_x: float,
    center_y: float,
    threshold_r: float,
) -> tuple[int, int] | None:
    """Find the closest contiguous centerline index range within ``threshold_r`` of center."""
    dists_2d = np.hypot(x_new - center_x, y_new - center_y)
    matching = np.flatnonzero(dists_2d <= threshold_r)
    if matching.size == 0:
        return None

    # Split into contiguous index runs.
    best_run: tuple[int, int] | None = None
    best_min_d = float("inf")
    run_start = int(matching[0])
    run_end = run_start

    for idx in matching[1:]:
        idx_int = int(idx)
        if idx_int == run_end + 1:
            run_end = idx_int
        else:
            d_min = float(np.min(dists_2d[run_start : run_end + 1]))
            if d_min < best_min_d:
                best_min_d = d_min
                best_run = (run_start, run_end)
            run_start = idx_int
            run_end = idx_int

    d_min = float(np.min(dists_2d[run_start : run_end + 1]))
    if d_min < best_min_d:
        best_run = (run_start, run_end)
    return best_run


def _level_centerline_for_roundabout(
    x_new: np.ndarray,
    y_new: np.ndarray,
    z_abs: np.ndarray,
    center_x: float,
    center_y: float,
    z_rb: float | None,
    outer_radius: float,
    blend_margin: float = ROUNDABOUT_BLEND_MARGIN_M,
    dist: np.ndarray | None = None,
) -> tuple[np.ndarray, float]:
    """Level only the closest contiguous roundabout arc with arc-length cosine ramps.

    Uses mean elevation of the contiguous arc when ``z_rb is None``, and computes a
    dynamic station-distance blend length on both approach and exit sides so grades
    remain gentle (~<= 5-6%) even on steep or noisy terrain.
    """
    z_out = np.array(z_abs, dtype=float, copy=True)
    if dist is not None and len(dist) == len(x_new):
        s_arr = np.asarray(dist, dtype=float)
    else:
        steps = np.hypot(np.diff(x_new), np.diff(y_new))
        s_arr = np.concatenate(([0.0], np.cumsum(steps)))

    flat_r = max(1.0, float(outer_radius))
    arc = _find_closest_roundabout_arc(x_new, y_new, center_x, center_y, flat_r + 4.0)
    if arc is None:
        nearest_idx = int(np.argmin(np.hypot(x_new - center_x, y_new - center_y)))
        fallback_z = float(z_out[nearest_idx]) if z_rb is None else float(z_rb)
        return z_out, fallback_z

    i_start, i_end = arc
    z_level = (
        float(np.mean(z_out[i_start : i_end + 1])) if z_rb is None else float(z_rb)
    )
    z_out[i_start : i_end + 1] = z_level

    min_blend = max(45.0, float(blend_margin))
    s_start = float(s_arr[i_start])
    s_end = float(s_arr[i_end])

    # Dynamic arc-length blend on approach side (before i_start).
    # Use the worst-case elevation delta inside the probe window (and cosine pi/2 factor
    # via ROUNDABOUT_MAX_RAMP_GRADE=0.032) so waves/ripples cannot hide behind a trough.
    if i_start > 0 and s_start > s_arr[0]:
        blend_left = min_blend
        for _ in range(3):
            probe_lo = max(float(s_arr[0]), s_start - blend_left)
            win = (s_arr >= probe_lo) & (s_arr < s_start)
            max_dz = (
                float(np.max(np.abs(z_out[win] - z_level)))
                if np.any(win)
                else 0.0
            )
            needed = max(min_blend, max_dz / ROUNDABOUT_MAX_RAMP_GRADE)
            new_blend = min(ROUNDABOUT_MAX_BLEND_M, needed)
            if new_blend <= blend_left + 0.5:
                break
            blend_left = new_blend
        left_mask = (s_arr < s_start) & (s_arr > s_start - blend_left)
        if np.any(left_mask):
            t = (s_start - s_arr[left_mask]) / blend_left
            w = 0.5 * (1.0 + np.cos(np.pi * t))
            z_out[left_mask] = (1.0 - w) * z_out[left_mask] + w * z_level

    # Dynamic arc-length blend on exit side (after i_end).
    if i_end < len(s_arr) - 1 and s_end < s_arr[-1]:
        blend_right = min_blend
        for _ in range(3):
            probe_hi = min(float(s_arr[-1]), s_end + blend_right)
            win = (s_arr > s_end) & (s_arr <= probe_hi)
            max_dz = (
                float(np.max(np.abs(z_out[win] - z_level)))
                if np.any(win)
                else 0.0
            )
            needed = max(min_blend, max_dz / ROUNDABOUT_MAX_RAMP_GRADE)
            new_blend = min(ROUNDABOUT_MAX_BLEND_M, needed)
            if new_blend <= blend_right + 0.5:
                break
            blend_right = new_blend
        right_mask = (s_arr > s_end) & (s_arr < s_end + blend_right)
        if np.any(right_mask):
            t = (s_arr[right_mask] - s_end) / blend_right
            w = 0.5 * (1.0 + np.cos(np.pi * t))
            z_out[right_mask] = (1.0 - w) * z_out[right_mask] + w * z_level

    return z_out, z_level


def _sample_uniform_station_elevations(
    x_new: np.ndarray,
    y_new: np.ndarray,
    origin_ll: dict[str, float],
    offline_demo: bool,
    mdt_sampler: Any,
    query_spacing_m: float = DEM_QUERY_SPACING_M,
) -> tuple[np.ndarray, bool, str]:
    """Sample DEM elevations at uniform arc-length stations and linearly map onto x_new/y_new."""
    steps = np.hypot(np.diff(x_new), np.diff(y_new))
    s_new = np.concatenate(([0.0], np.cumsum(steps)))
    total_len = float(s_new[-1])

    if total_len <= query_spacing_m or len(x_new) <= 4:
        q_idx = np.arange(len(x_new), dtype=int)
    else:
        n_q = max(3, int(round(total_len / query_spacing_m)) + 1)
        s_q = np.linspace(0.0, total_len, n_q)
        q_idx = np.unique(np.round(np.interp(s_q, s_new, np.arange(len(x_new)))).astype(int))
        if q_idx[0] != 0:
            q_idx = np.insert(q_idx, 0, 0)
        if q_idx[-1] != len(x_new) - 1:
            q_idx = np.append(q_idx, len(x_new) - 1)

    query_latlon = [
        _local_to_latlon_point(
            float(x_new[i]), float(y_new[i]), origin_ll["lat"], origin_ll["lon"]
        )
        for i in q_idx
    ]
    if fetch_elevations is not _DEFAULT_FETCH_ELEVATIONS:
        raw_vals, used_fallback = fetch_elevations(
            query_latlon, offline_demo=offline_demo
        )
        elevation_source = "fallback" if used_fallback else "open_meteo"
    else:
        raw_vals, used_fallback, elevation_source = fetch_elevations_detailed(
            query_latlon, offline_demo=offline_demo, mdt_sampler=mdt_sampler
        )

    z_stations = np.interp(s_new, s_new[q_idx], np.asarray(raw_vals, dtype=float))
    return z_stations, used_fallback, elevation_source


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
    include_scenery: bool = True,
    include_ortho: bool = True,
    output_dir: str | Path | None = None,
    lidar_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the full GIS pipeline and produce a Contract V5 ``track_spec`` dictionary."""
    clean_name = str(name or "").strip() or "Custom Track"
    slug = slugify_name(clean_name)
    lane_segments: list[dict[str, Any]] = []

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
        if fetch_osrm_route is _DEFAULT_FETCH_OSRM_ROUTE:
            osrm_full = fetch_osrm_route_with_lanes(points)
            if osrm_full is not None and len(osrm_full[0]) >= 2:
                latlon_points, osrm_steps, lane_segments = osrm_full
                routing_source = "osrm"
                if roundabouts is not None:
                    raw_roundabouts = [
                        _normalize_roundabout_input(rb, idx)
                        for idx, rb in enumerate(roundabouts)
                    ]
                else:
                    raw_roundabouts = detect_roundabouts_overpass(latlon_points)
                    if not raw_roundabouts and osrm_steps:
                        raw_roundabouts = _extract_roundabouts_from_osrm_steps(
                            osrm_steps, latlon_points
                        )
            else:
                preview = preview_route(points, snap_to_road=True, offline_demo=False)
                latlon_points = [_extract_lat_lon(p) for p in preview["geometry"]]
                routing_source = str(preview["routing_source"])
                raw_roundabouts = (
                    [
                        _normalize_roundabout_input(rb, idx)
                        for idx, rb in enumerate(roundabouts)
                    ]
                    if roundabouts is not None
                    else preview["roundabouts"]
                )
        else:
            preview = preview_route(points, snap_to_road=True, offline_demo=False)
            latlon_points = [_extract_lat_lon(p) for p in preview["geometry"]]
            routing_source = str(preview["routing_source"])
            raw_roundabouts = (
                [
                    _normalize_roundabout_input(rb, idx)
                    for idx, rb in enumerate(roundabouts)
                ]
                if roundabouts is not None
                else preview["roundabouts"]
            )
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

    xy_points, origin_ll = project_latlon_to_local_meters(latlon_points)

    # Resample XY geometry first so DEM sampling occurs at uniform arc-length stations.
    x_new, y_new, _, _, heading, _ = smooth_and_resample_track(
        xy_points=xy_points,
        raw_elevations=[0.0] * len(xy_points),
        spacing_m=spacing_m,
        min_points=MIN_RESAMPLED_POINTS,
        elevation_smoothing=0.0,
    )

    # Fetch IGN MDT05 5m LiDAR grid once for Spain/Canaries corridor (shared by road & terrain_grid).
    mdt_sampler: IGNMDT05Sampler | None = None
    if (
        not offline_demo
        and fetch_elevations is _DEFAULT_FETCH_ELEVATIONS
    ):
        lats = [p[0] for p in latlon_points]
        lons = [p[1] for p in latlon_points]
        center_lat = 0.5 * (min(lats) + max(lats))
        center_lon = 0.5 * (min(lons) + max(lons))
        if is_in_spain_or_canaries(center_lat, center_lon):
            pad = 0.0025
            mdt_sampler = fetch_ign_mdt05_grid(
                south=max(-90.0, min(lats) - pad),
                north=min(90.0, max(lats) + pad),
                west=max(-180.0, min(lons) - pad),
                east=min(180.0, max(lons) + pad),
                timeout=10.0,
            )

    if offline_demo:
        z_raw_uniform, used_fallback, elevation_source = fetch_elevations_detailed(
            [
                _local_to_latlon_point(
                    float(x_new[i]), float(y_new[i]), origin_ll["lat"], origin_ll["lon"]
                )
                for i in range(len(x_new))
            ],
            offline_demo=True,
        )
        z_interp = np.asarray(z_raw_uniform, dtype=float)
    else:
        z_interp, used_fallback, elevation_source = _sample_uniform_station_elevations(
            x_new=x_new,
            y_new=y_new,
            origin_ll=origin_ll,
            offline_demo=False,
            mdt_sampler=mdt_sampler,
            query_spacing_m=DEM_QUERY_SPACING_M,
        )

    horiz_steps = np.hypot(np.diff(x_new), np.diff(y_new))
    s_horiz = np.concatenate(([0.0], np.cumsum(horiz_steps)))
    if not offline_demo:
        z_interp = _bridge_narrow_dips(s_horiz, z_interp)
    z_abs = _smooth_elevation_profile(s_horiz, z_interp, elevation_smoothing)

    # Project roundabouts into local ENU meters and smoothly level entry/exit ramps.
    rb_road_width = max(float(road_width), ROUNDABOUT_ROAD_WIDTH_MIN_M)
    staged_roundabouts: list[dict[str, Any]] = []
    for idx, rb in enumerate(raw_roundabouts):
        norm_rb = _normalize_roundabout_input(rb, idx)
        cx, cy = _project_point_to_local(
            norm_rb["lat"], norm_rb["lon"], origin_ll["lat"], origin_ll["lon"]
        )
        radius = float(norm_rb["radius_m"])
        inner_radius = max(1.0, radius - rb_road_width * 0.5)
        outer_radius = radius + rb_road_width * 0.5

        z_abs, z_rb_abs = _level_centerline_for_roundabout(
            x_new=x_new,
            y_new=y_new,
            z_abs=z_abs,
            center_x=cx,
            center_y=cy,
            z_rb=None,
            outer_radius=outer_radius,
            blend_margin=ROUNDABOUT_BLEND_MARGIN_M,
            dist=s_horiz,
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

    # Recompute exact 3D cumulative distance and grade after final elevation leveling.
    dist_steps_3d = np.hypot(horiz_steps, np.diff(z_rel))
    dist = np.concatenate(([0.0], np.cumsum(dist_steps_3d)))
    dist[0] = 0.0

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

    station_lanes, station_widths = _map_lanes_and_widths_to_stations(
        x_new=x_new,
        y_new=y_new,
        s_horiz=s_horiz,
        origin_ll=origin_ll,
        lane_segments=lane_segments,
        road_width=float(road_width),
    )
    if station_lanes:
        lane_counts = Counter(station_lanes)
        dominant_lanes = int(lane_counts.most_common(1)[0][0])
        lane_profile: dict[str, int] = {
            "min_lanes": int(min(station_lanes)),
            "max_lanes": int(max(station_lanes)),
            "dominant_lanes": dominant_lanes,
        }
    else:
        lane_profile = {"min_lanes": 2, "max_lanes": 2, "dominant_lanes": 2}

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
                "lanes": int(station_lanes[i]) if i < len(station_lanes) else 2,
                "width": round(
                    _finite_or_zero(
                        station_widths[i] if i < len(station_widths) else float(road_width)
                    ),
                    3,
                ),
            }
        )

    origin_full = {
        "lat": round(origin_ll["lat"], 7),
        "lon": round(origin_ll["lon"], 7),
        "elevation": round(origin_elevation, 2),
    }

    terrain_grid: dict[str, Any] | None = None
    ortho_source: str | None = None
    terrain_sampler = None

    if include_ortho or include_scenery:
        terrain_grid = build_terrain_grid(
            points=point_dicts,
            origin_ll=origin_full,
            margin_m=150.0,
            max_grid_dim=140,
            mdt_sampler=mdt_sampler,
            offline_demo=offline_demo,
        )
        terrain_sampler = make_terrain_grid_sampler(terrain_grid)

        if include_ortho and output_dir is not None:
            ortho_filename = "terrain_ortho.png"
            ortho_path = Path(output_dir) / ortho_filename
            ortho_source = fetch_terrain_orthoimage(
                terrain_grid=terrain_grid,
                origin_ll=origin_full,
                output_path=ortho_path,
                offline_demo=offline_demo,
            )
            terrain_grid["ortho_image_path"] = ortho_filename

    scenery: dict[str, Any] | None = None
    building_source = "none"
    if include_scenery:
        scenery, building_source = fetch_scenery_with_source(
            points=point_dicts,
            roundabouts=projected_roundabouts,
            origin_ll=origin_full,
            terrain_sampler=terrain_sampler,
            road_width=float(road_width),
            shoulder_width=float(shoulder_width),
            offline_demo=offline_demo,
        )

    lidar_stats: dict[str, Any] = {
        "used": False,
        "detected_crs": None,
        "ground_points": 0,
        "buildings_refined": 0,
        "trees_added": 0,
    }
    if lidar_path is not None and Path(lidar_path).is_file():
        lidar_result = process_lidar_for_track(
            laz_path=lidar_path,
            points=point_dicts,
            origin_ll=origin_full,
            terrain_grid=terrain_grid,
            buildings=scenery["buildings"] if scenery is not None else [],
            trees=scenery["trees"] if scenery is not None else [],
            roundabouts=projected_roundabouts,
            road_width=float(road_width),
            shoulder_width=float(shoulder_width),
        )
        if lidar_result.get("used"):
            terrain_grid = lidar_result["terrain_grid"]
            if scenery is not None:
                scenery["buildings"] = lidar_result["buildings"]
                scenery["trees"] = lidar_result["trees"]
            lidar_stats = {
                "used": True,
                "detected_crs": lidar_result.get("detected_crs"),
                "ground_points": int(lidar_result.get("ground_points", 0)),
                "buildings_refined": int(lidar_result.get("buildings_refined", 0)),
                "trees_added": int(lidar_result.get("trees_added", 0)),
            }

    if scenery is not None and scenery.get("buildings"):
        ortho_path_for_styles: Path | None = None
        if (
            output_dir is not None
            and terrain_grid is not None
            and terrain_grid.get("ortho_image_path")
        ):
            ortho_path_for_styles = Path(output_dir) / str(
                terrain_grid["ortho_image_path"]
            )
        scenery["buildings"] = assign_building_styles_from_ortho(
            buildings=scenery["buildings"],
            terrain_grid=terrain_grid,
            ortho_image_path=ortho_path_for_styles,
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
        "building_count": len(scenery["buildings"]) if scenery else 0,
        "tree_count": len(scenery["trees"]) if scenery else 0,
        "guardrail_count": len(scenery["guardrails"]) if scenery else 0,
    }

    spec: dict[str, Any] = {
        "version": "1.0",
        "name": clean_name,
        "slug": slug,
        "road_width": float(road_width),
        "shoulder_width": float(shoulder_width),
        "terrain_margin": float(terrain_margin),
        "elevation_smoothing": float(elevation_smoothing),
        "origin": origin_full,
        "stats": stats,
        "used_fallback": bool(used_fallback),
        "routing_source": routing_source,
        "elevation_source": elevation_source,
        "ortho_source": ortho_source,
        "building_source": building_source,
        "lane_profile": lane_profile,
        "lidar_stats": lidar_stats,
        "roundabouts": projected_roundabouts,
        "points": point_dicts,
    }
    if terrain_grid is not None:
        spec["terrain_grid"] = terrain_grid
    if scenery is not None:
        spec["scenery"] = scenery
    return spec


def save_track_spec(spec: dict[str, Any], path: str | Path) -> Path:
    """Write a ``track_spec`` dictionary as formatted UTF-8 JSON."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return out_path
