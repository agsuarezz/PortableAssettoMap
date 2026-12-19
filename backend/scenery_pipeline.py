"""2D terrain grid, IGN PNOA/Esri orthophoto, and OSM + procedural 3D scenery pipeline."""

from __future__ import annotations

import io
import math
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np
import requests
from PIL import Image
from scipy.interpolate import RegularGridInterpolator

EARTH_RADIUS_M = 6_371_000.0
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CATASTRO_WFS_URL = "http://ovc.catastro.meh.es/INSPIRE/wfsBU.aspx"
PNOA_WMTS_URL_TEMPLATE = (
    "https://www.ign.es/wmts/pnoa-ma"
    "?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
    "&LAYER=OI.OrthoimageCoverage&STYLE=default"
    "&TILEMATRIXSET=GoogleMapsCompatible"
    "&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}&FORMAT=image/jpeg"
)
ESRI_TILE_URL_TEMPLATE = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/"
    "World_Imagery/MapServer/tile/{z}/{y}/{x}"
)
HTTP_USER_AGENT = "PortableAssettoMap/1.0 (local-desktop-track-generator)"

MAX_SCENERY_BBOX_DEG = 0.25
SCENERY_OVERPASS_TIMEOUT_S = 7.0
MAX_BUILDINGS = 350
MAX_TREES = 350
DEFAULT_BUILDING_HEIGHT_M = 6.5
MIN_BUILDING_HEIGHT_M = 3.5
MAX_BUILDING_HEIGHT_M = 36.0
BUILDING_MAX_DIST_M = 110.0

CATASTRO_MAX_CELLS = 12
CATASTRO_CELL_HALF_DEG = 0.00075
CATASTRO_WORKERS = 4
CATASTRO_TIMEOUT_S = 9.0
CATASTRO_MAX_DIST_M = 95.0
CATASTRO_ROAD_CLEARANCE_PAD_M = 3.5
CATASTRO_FLOOR_HEIGHT_M = 3.1
CATASTRO_MAX_BUILDING_HEIGHT_M = 32.0
CATASTRO_MIN_AREA_M2 = 12.0
CATASTRO_MIN_COMPACTNESS = 0.12
CATASTRO_MAX_FOOTPRINT_VERTS = 24
CATASTRO_MIN_EDGE_M = 0.4

GUARDRAIL_CURVATURE_THRESH = 0.008
GUARDRAIL_MIN_RUN_M = 20.0
CHEVRON_CURVATURE_THRESH = 0.015
CHEVRON_SPACING_M = 18.0
ROUNDABOUT_LAMP_COUNT = 6
URBAN_LAMP_SPACING_M = 40.0
URBAN_LAMP_BUILDING_RADIUS_M = 45.0

ORTHO_TILE_SIZE = 256
MAX_ORTHO_TILES = 80
MAX_ORTHO_DIM_PX = 2048
ORTHO_TILE_WORKERS = 8
ORTHO_TILE_TIMEOUT_S = 6.0
PROCEDURAL_ORTHO_SIZE = 1024


def _is_in_spain_or_canaries(lat: float, lon: float) -> bool:
    """Return True if (lat, lon) lies in mainland Spain, Balearics, or Canary Islands."""
    peninsula_balearics = 35.0 <= lat <= 44.0 and -10.0 <= lon <= 5.0
    canaries = 27.4 <= lat <= 29.6 and -18.5 <= lon <= -13.2
    return peninsula_balearics or canaries


def build_pnoa_wmts_url(z: int, x: int, y: int) -> str:
    """Build official IGN PNOA-MA WMTS GetTile URL (15-25 cm Spain & Canary Islands)."""
    return PNOA_WMTS_URL_TEMPLATE.format(z=int(z), x=int(x), y=int(y))


def build_esri_tile_url(z: int, x: int, y: int) -> str:
    """Build Esri World Imagery XYZ tile URL."""
    return ESRI_TILE_URL_TEMPLATE.format(z=int(z), x=int(x), y=int(y))


def _extract_xyz_arrays(
    points: Sequence[Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Extract (x, y, z, distance, heading) float arrays from track points."""
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    dists: list[float] = []
    headings: list[float] = []

    for pt in points:
        if isinstance(pt, dict):
            xs.append(float(pt["x"]))
            ys.append(float(pt["y"]))
            zs.append(float(pt.get("z", 0.0)))
            dists.append(float(pt.get("distance", float("nan"))))
            headings.append(float(pt.get("heading", float("nan"))))
        else:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
            zs.append(float(pt[2]) if len(pt) >= 3 else 0.0)
            dists.append(float("nan"))
            headings.append(float("nan"))

    x_arr = np.asarray(xs, dtype=float)
    y_arr = np.asarray(ys, dtype=float)
    z_arr = np.asarray(zs, dtype=float)

    if len(x_arr) >= 2:
        d_arr = np.asarray(dists, dtype=float)
        if not np.all(np.isfinite(d_arr)):
            steps = np.hypot(np.diff(x_arr), np.diff(y_arr))
            d_arr = np.concatenate(([0.0], np.cumsum(steps)))
        h_arr = np.asarray(headings, dtype=float)
        if not np.all(np.isfinite(h_arr)):
            h_arr = np.arctan2(np.gradient(y_arr), np.gradient(x_arr))
    elif len(x_arr) == 1:
        d_arr = np.array([0.0], dtype=float)
        h_arr = np.array([0.0], dtype=float)
    else:
        d_arr = np.array([], dtype=float)
        h_arr = np.array([], dtype=float)

    return x_arr, y_arr, z_arr, d_arr, h_arr


def _local_to_latlon(
    x: np.ndarray | float,
    y: np.ndarray | float,
    origin_lat: float,
    origin_lon: float,
) -> tuple[np.ndarray | float, np.ndarray | float]:
    """Convert local ENU meters (x East, y North) back to WGS84 (lat, lon)."""
    cos_lat0 = max(1e-6, math.cos(math.radians(origin_lat)))
    lat = origin_lat + np.degrees(np.asarray(y, dtype=float) / EARTH_RADIUS_M)
    lon = origin_lon + np.degrees(
        np.asarray(x, dtype=float) / (EARTH_RADIUS_M * cos_lat0)
    )
    if np.ndim(x) == 0 and np.ndim(y) == 0:
        return float(lat), float(lon)
    return lat, lon


def _latlon_to_local(
    lat: float, lon: float, origin_lat: float, origin_lon: float
) -> tuple[float, float]:
    """Project WGS84 (lat, lon) to local ENU meters (x East, y North)."""
    cos_lat0 = math.cos(math.radians(origin_lat))
    x = EARTH_RADIUS_M * math.radians(lon - origin_lon) * cos_lat0
    y = EARTH_RADIUS_M * math.radians(lat - origin_lat)
    return float(x), float(y)


def _min_dist_to_polyline_vec(
    qx: np.ndarray,
    qy: np.ndarray,
    lx: np.ndarray,
    ly: np.ndarray,
    lz: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute shortest 2D distance from arrays of query points to a polyline.

    Returns ``(min_dist, nearest_z, nearest_seg_idx)``.
    """
    n_q = qx.size
    min_d2 = np.full(n_q, np.inf, dtype=float)
    near_z = np.zeros(n_q, dtype=float)
    near_idx = np.zeros(n_q, dtype=int)

    if lx.size == 0 or n_q == 0:
        return min_d2, near_z, near_idx
    if lx.size == 1:
        d2 = (qx - lx[0]) ** 2 + (qy - ly[0]) ** 2
        return np.sqrt(d2), np.full(n_q, lz[0], dtype=float), near_idx

    ax = lx[:-1]
    ay = ly[:-1]
    dx = np.diff(lx)
    dy = np.diff(ly)
    seg_len_sq = np.maximum(dx * dx + dy * dy, 1e-12)
    az = lz[:-1]
    dz = np.diff(lz)

    # Chunk query points to keep peak memory small for dense terrain grids.
    chunk_size = 512
    for start in range(0, n_q, chunk_size):
        end = min(n_q, start + chunk_size)
        px = qx[start:end, None]
        py = qy[start:end, None]
        t = ((px - ax[None, :]) * dx[None, :] + (py - ay[None, :]) * dy[None, :]) / seg_len_sq[None, :]
        t = np.clip(t, 0.0, 1.0)
        proj_x = ax[None, :] + t * dx[None, :]
        proj_y = ay[None, :] + t * dy[None, :]
        d2 = (px - proj_x) ** 2 + (py - proj_y) ** 2
        best_seg = np.argmin(d2, axis=1)
        row_idx = np.arange(end - start)
        min_d2[start:end] = d2[row_idx, best_seg]
        near_idx[start:end] = best_seg
        near_z[start:end] = az[best_seg] + t[row_idx, best_seg] * dz[best_seg]

    return np.sqrt(min_d2), near_z, near_idx


def _idw_interpolate_grid(
    xx: np.ndarray,
    yy: np.ndarray,
    src_x: np.ndarray,
    src_y: np.ndarray,
    src_z: np.ndarray,
    add_synthetic_relief: bool = False,
) -> np.ndarray:
    """Smooth inverse-distance weighted elevation field from centerline stations."""
    flat_x = xx.ravel()
    flat_y = yy.ravel()

    # Subsample centerline for fast IDW on long routes while preserving shape.
    max_src = 120
    if src_x.size > max_src:
        idx = np.linspace(0, src_x.size - 1, max_src, dtype=int)
        sx, sy, sz = src_x[idx], src_y[idx], src_z[idx]
    else:
        sx, sy, sz = src_x, src_y, src_z

    out_z = np.empty_like(flat_x, dtype=float)
    eps_sq = 18.0 * 18.0
    chunk_size = 512
    for start in range(0, flat_x.size, chunk_size):
        end = min(flat_x.size, start + chunk_size)
        d2 = (flat_x[start:end, None] - sx[None, :]) ** 2 + (
            flat_y[start:end, None] - sy[None, :]
        ) ** 2
        weights = 1.0 / (d2 + eps_sq)
        wsum = np.sum(weights, axis=1)
        out_z[start:end] = np.sum(weights * sz[None, :], axis=1) / np.maximum(
            wsum, 1e-12
        )

    if add_synthetic_relief:
        min_d, _, _ = _min_dist_to_polyline_vec(flat_x, flat_y, src_x, src_y, src_z)
        # Smoothstep fade from 25 m to 95 m away from road so corridor stays true.
        u = np.clip((min_d - 25.0) / 70.0, 0.0, 1.0)
        fade = u * u * (3.0 - 2.0 * u)
        relief = (
            6.5 * np.sin(flat_x / 115.0 + 0.3) * np.cos(flat_y / 135.0 - 0.2)
            + 3.2 * np.sin((flat_x + flat_y) / 78.0)
            + 1.8 * np.cos((flat_x - flat_y) / 52.0)
        )
        out_z = out_z + fade * relief

    return out_z.reshape(xx.shape)


def _sample_mdt_grid(
    mdt_sampler: Any,
    lats: np.ndarray,
    lons: np.ndarray,
) -> np.ndarray | None:
    """Safely evaluate ``mdt_sampler`` over 2D (lats, lons) arrays."""
    try:
        vals = np.asarray(mdt_sampler(lats, lons), dtype=float)
        if vals.shape == lats.shape:
            return vals
    except Exception:
        pass

    try:
        flat_lats = lats.ravel()
        flat_lons = lons.ravel()
        out = np.empty(flat_lats.size, dtype=float)
        for i in range(flat_lats.size):
            out[i] = float(mdt_sampler(float(flat_lats[i]), float(flat_lons[i])))
        return out.reshape(lats.shape)
    except Exception:
        return None


def build_terrain_grid(
    points: Sequence[Any],
    origin_ll: dict[str, Any],
    margin_m: float = 150.0,
    max_grid_dim: int = 140,
    mdt_sampler: Any = None,
    offline_demo: bool = False,
) -> dict[str, Any]:
    """Build a 2D ENU terrain elevation grid around ``points`` in relative meters.

    Grid indexing: ``elevations[row][col]`` where row 0 is south (``origin_y``),
    row ``rows - 1`` is north (``origin_y + height_m``), col 0 is west
    (``origin_x``), and col ``cols - 1`` is east (``origin_x + width_m``).
    """
    x_arr, y_arr, z_arr, _, _ = _extract_xyz_arrays(points)
    if x_arr.size == 0:
        raise ValueError("Se requieren puntos para construir terrain_grid.")

    margin = max(20.0, float(margin_m))
    origin_x = float(np.min(x_arr)) - margin
    origin_y = float(np.min(y_arr)) - margin
    max_x = float(np.max(x_arr)) + margin
    max_y = float(np.max(y_arr)) + margin
    width_m = max(10.0, max_x - origin_x)
    height_m = max(10.0, max_y - origin_y)

    cap = max(12, int(max_grid_dim))
    longest = max(width_m, height_m)
    cell_m = max(8.0, longest / float(cap - 1))
    cols = min(cap, max(12, int(round(width_m / cell_m)) + 1))
    rows = min(cap, max(12, int(round(height_m / cell_m)) + 1))

    xs = np.linspace(origin_x, origin_x + width_m, cols)
    ys = np.linspace(origin_y, origin_y + height_m, rows)
    xx, yy = np.meshgrid(xs, ys)

    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    origin_elev = float(origin_ll.get("elevation", 0.0))

    zz: np.ndarray | None = None
    if mdt_sampler is not None and not offline_demo:
        lats, lons = _local_to_latlon(xx, yy, origin_lat, origin_lon)
        raw_abs = _sample_mdt_grid(mdt_sampler, np.asarray(lats), np.asarray(lons))
        if raw_abs is not None and np.any(np.isfinite(raw_abs)):
            z_rel = raw_abs - origin_elev
            if not np.all(np.isfinite(z_rel)):
                fallback_idw = _idw_interpolate_grid(
                    xx, yy, x_arr, y_arr, z_arr, add_synthetic_relief=False
                )
                z_rel = np.where(np.isfinite(z_rel), z_rel, fallback_idw)
            zz = z_rel

    if zz is None:
        zz = _idw_interpolate_grid(
            xx, yy, x_arr, y_arr, z_arr, add_synthetic_relief=True
        )

    return {
        "origin_x": round(origin_x, 3),
        "origin_y": round(origin_y, 3),
        "width_m": round(width_m, 3),
        "height_m": round(height_m, 3),
        "cols": int(cols),
        "rows": int(rows),
        "elevations": [
            [round(float(val), 3) if math.isfinite(float(val)) else 0.0 for val in row]
            for row in zz
        ],
        "ortho_image_path": None,
    }


def make_terrain_grid_sampler(
    terrain_grid: dict[str, Any],
) -> Callable[[float, float], float]:
    """Return a bilinear ``(x, y) -> z_rel`` sampler wrapping a ``terrain_grid`` dict."""
    origin_x = float(terrain_grid["origin_x"])
    origin_y = float(terrain_grid["origin_y"])
    width_m = float(terrain_grid["width_m"])
    height_m = float(terrain_grid["height_m"])
    cols = int(terrain_grid["cols"])
    rows = int(terrain_grid["rows"])
    elev = np.asarray(terrain_grid["elevations"], dtype=float)
    xs = np.linspace(origin_x, origin_x + width_m, cols)
    ys = np.linspace(origin_y, origin_y + height_m, rows)
    interp = RegularGridInterpolator(
        (ys, xs), elev, method="linear", bounds_error=False, fill_value=None
    )

    def _sample(x: float, y: float) -> float:
        return float(interp((float(y), float(x))))

    return _sample


def _latlon_to_mercator_px(lat: float, lon: float, z: int) -> tuple[float, float]:
    """Convert WGS84 (lat, lon) to global Web Mercator pixel coordinates at zoom ``z``."""
    lat_clamped = max(-85.05112878, min(85.05112878, float(lat)))
    scale = float(ORTHO_TILE_SIZE * (1 << z))
    px = (float(lon) + 180.0) / 360.0 * scale
    lat_rad = math.radians(lat_clamped)
    py = (
        (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi)
        * 0.5
        * scale
    )
    return px, py


def _generate_procedural_ortho(
    terrain_grid: dict[str, Any], output_path: Path, size: int = PROCEDURAL_ORTHO_SIZE
) -> None:
    """Synthesize a crisp hillshaded topographic PNG aligned with ``terrain_grid``.

    Row 0 corresponds to North (``y_max = origin_y + height_m``) and the bottom row
    corresponds to South (``y_min = origin_y``), matching Blender UV ``v = (y - origin_y) / height_m``.
    """
    elev = np.asarray(terrain_grid["elevations"], dtype=float)
    rows, cols = elev.shape
    width_m = max(1.0, float(terrain_grid["width_m"]))
    height_m = max(1.0, float(terrain_grid["height_m"]))

    # Upsample elevation grid smoothly to square target resolution using Pillow bilinear.
    e_min = float(np.nanmin(elev)) if np.any(np.isfinite(elev)) else 0.0
    e_max = float(np.nanmax(elev)) if np.any(np.isfinite(elev)) else e_min + 1.0
    e_span = max(e_max - e_min, 1.0)
    norm_src = np.clip((np.nan_to_num(elev, nan=e_min) - e_min) / e_span, 0.0, 1.0)

    # Flip vertically so row 0 of image is North (y_max).
    norm_north_up = np.flipud(norm_src)
    elev_img = Image.fromarray((norm_north_up * 255.0).astype(np.float32), mode="F")
    elev_resized = np.asarray(
        elev_img.resize((size, size), resample=Image.Resampling.BILINEAR),
        dtype=np.float32,
    ) / 255.0
    elev_m = e_min + elev_resized * e_span

    # Hillshade from NW sun.
    dx = width_m / float(size)
    dy = height_m / float(size)
    gy, gx = np.gradient(elev_m, dy, dx)
    nx_v = -gx
    ny_v = gy  # row index increases southward
    nz_v = np.ones_like(gx)
    nlen = np.sqrt(nx_v * nx_v + ny_v * ny_v + nz_v * nz_v)
    sun = np.array([-0.55, 0.50, 0.67], dtype=np.float32)
    sun /= np.linalg.norm(sun)
    shade = np.clip(
        (nx_v * sun[0] + ny_v * sun[1] + nz_v * sun[2]) / np.maximum(nlen, 1e-6),
        0.25,
        1.0,
    )
    shade = 0.62 + 0.52 * (shade - 0.5)

    # Mediterranean/Canarian earthy palette: olive dry grass -> scrub green -> highland rock.
    low_col = np.array([124.0, 118.0, 82.0], dtype=np.float32)
    mid_col = np.array([86.0, 108.0, 68.0], dtype=np.float32)
    high_col = np.array([122.0, 116.0, 104.0], dtype=np.float32)

    t = np.clip(elev_resized, 0.0, 1.0)[..., None]
    base_rgb = np.where(
        t < 0.55,
        low_col + (mid_col - low_col) * (t / 0.55),
        mid_col + (high_col - mid_col) * ((t - 0.55) / 0.45),
    )

    # Deterministic subtle multi-scale soil/foliage grain.
    rng = np.random.default_rng(42)
    coarse_noise = rng.normal(0.0, 1.0, (size // 8, size // 8)).astype(np.float32)
    coarse_img = Image.fromarray(coarse_noise, mode="F").resize(
        (size, size), resample=Image.Resampling.BILINEAR
    )
    fine_noise = rng.normal(0.0, 1.0, (size, size)).astype(np.float32)
    grain = np.asarray(coarse_img, dtype=np.float32) * 8.5 + fine_noise * 4.0

    # Subtle 10 m topographic contour tint for orientation readability.
    contour_phase = np.abs(((elev_m % 10.0) + 10.0) % 10.0)
    contour_mask = (contour_phase < 0.35).astype(np.float32)[..., None]

    rgb = base_rgb * shade[..., None] + grain[..., None]
    rgb = rgb * (1.0 - 0.14 * contour_mask) + np.array([58.0, 52.0, 40.0]) * (
        0.14 * contour_mask
    )
    rgb_u8 = np.clip(rgb, 0.0, 255.0).astype(np.uint8)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgb_u8, mode="RGB").save(output_path, format="PNG")


def _download_single_tile(url: str, timeout: float) -> Image.Image | None:
    """Fetch a single raster tile and decode it as an RGB Pillow Image."""
    try:
        resp = requests.get(
            url, headers={"User-Agent": HTTP_USER_AGENT}, timeout=timeout
        )
        if resp.status_code != 200 or not resp.content:
            return None
        with Image.open(io.BytesIO(resp.content)) as img:
            return img.convert("RGB")
    except Exception:
        return None


def _tone_map_orthoimage(image: Image.Image) -> Image.Image:
    """Grade stitched aerial imagery to prevent highlight clipping in AC Pure/Sol.

    Applies a C1-smooth highlight roll-off above 0.72 toward 0.90, gamma 1.18,
    a mild 1.12 saturation boost, and deterministic ±0.025 luminance micro-grain.
    """
    arr = np.asarray(image.convert("RGB"), dtype=np.float32) / 255.0

    # Smooth tanh shoulder compressing [0.72, 1.0] smoothly toward ~0.90.
    knee = 0.72
    ceiling = 0.90
    span = ceiling - knee
    excess = np.maximum(0.0, arr - knee)
    arr = np.where(arr > knee, knee + span * np.tanh(excess / span), arr)

    # Gentle gamma darkening so dry sunlit terrain stays rich and earthy.
    arr = np.power(np.clip(arr, 0.0, 1.0), 1.18)

    # Mild saturation lift.
    luma = (
        0.2126 * arr[..., 0] + 0.7152 * arr[..., 1] + 0.0722 * arr[..., 2]
    )[..., None]
    arr = luma + 1.12 * (arr - luma)

    # Deterministic subtle high-frequency luminance micro-grain (±0.025).
    rng = np.random.default_rng(202504)
    grain = np.clip(
        rng.normal(0.0, 0.011, size=(arr.shape[0], arr.shape[1])), -0.025, 0.025
    ).astype(np.float32)[..., None]
    arr = np.clip(arr + grain, 0.0, 1.0)

    rgb_u8 = np.rint(arr * 255.0).astype(np.uint8)
    return Image.fromarray(rgb_u8, mode="RGB")


def _try_fetch_tiled_ortho(
    south: float,
    north: float,
    west: float,
    east: float,
    url_builder: Callable[[int, int, int], str],
    output_path: Path,
) -> bool:
    """Download, stitch, crop (north-up), and save a Web Mercator orthophoto."""
    chosen_zoom: int | None = None
    tx_min = tx_max = ty_min = ty_max = 0
    px_w = px_e = py_n = py_s = 0.0

    for z in (17, 16, 15, 14):
        w_px, n_py = _latlon_to_mercator_px(north, west, z)
        e_px, s_py = _latlon_to_mercator_px(south, east, z)
        tmin_x = int(math.floor(w_px / ORTHO_TILE_SIZE))
        tmax_x = int(math.floor(max(w_px, e_px - 1e-6) / ORTHO_TILE_SIZE))
        tmin_y = int(math.floor(n_py / ORTHO_TILE_SIZE))
        tmax_y = int(math.floor(max(n_py, s_py - 1e-6) / ORTHO_TILE_SIZE))
        count = (tmax_x - tmin_x + 1) * (tmax_y - tmin_y + 1)
        if count <= MAX_ORTHO_TILES:
            chosen_zoom = z
            tx_min, tx_max, ty_min, ty_max = tmin_x, tmax_x, tmin_y, tmax_y
            px_w, px_e, py_n, py_s = w_px, e_px, n_py, s_py
            break

    if chosen_zoom is None:
        return False

    nx = tx_max - tx_min + 1
    ny = ty_max - ty_min + 1
    total_tiles = nx * ny
    if total_tiles <= 0:
        return False

    coords = [
        (tx, ty) for ty in range(ty_min, ty_max + 1) for tx in range(tx_min, tx_max + 1)
    ]
    fetched: dict[tuple[int, int], Image.Image] = {}
    with ThreadPoolExecutor(max_workers=ORTHO_TILE_WORKERS) as pool:
        future_map = {
            pool.submit(
                _download_single_tile,
                url_builder(chosen_zoom, tx, ty),
                ORTHO_TILE_TIMEOUT_S,
            ): (tx, ty)
            for tx, ty in coords
        }
        for fut in as_completed(future_map):
            key = future_map[fut]
            img = fut.result()
            if img is not None:
                fetched[key] = img

    if len(fetched) < max(1, int(math.ceil(0.85 * total_tiles))):
        return False

    # Compute mean RGB of fetched tiles to cleanly fill any isolated failed tile.
    mean_rgb = (108, 114, 92)
    sample_means = []
    for img in fetched.values():
        arr = np.asarray(img, dtype=np.float32)
        sample_means.append(arr.mean(axis=(0, 1)))
    if sample_means:
        avg = np.mean(sample_means, axis=0)
        mean_rgb = (int(avg[0]), int(avg[1]), int(avg[2]))

    canvas = Image.new("RGB", (nx * ORTHO_TILE_SIZE, ny * ORTHO_TILE_SIZE), mean_rgb)
    for (tx, ty), img in fetched.items():
        if img.size != (ORTHO_TILE_SIZE, ORTHO_TILE_SIZE):
            img = img.resize(
                (ORTHO_TILE_SIZE, ORTHO_TILE_SIZE), resample=Image.Resampling.BILINEAR
            )
        canvas.paste(img, ((tx - tx_min) * ORTHO_TILE_SIZE, (ty - ty_min) * ORTHO_TILE_SIZE))

    # Crop accurately to terrain_grid bounds (top = north = py_n, bottom = south = py_s).
    crop_left = max(0, int(round(px_w - tx_min * ORTHO_TILE_SIZE)))
    crop_top = max(0, int(round(py_n - ty_min * ORTHO_TILE_SIZE)))
    crop_right = min(canvas.width, int(round(px_e - tx_min * ORTHO_TILE_SIZE)))
    crop_bottom = min(canvas.height, int(round(py_s - ty_min * ORTHO_TILE_SIZE)))
    if crop_right <= crop_left + 8 or crop_bottom <= crop_top + 8:
        return False

    cropped = canvas.crop((crop_left, crop_top, crop_right, crop_bottom))
    max_dim = max(cropped.width, cropped.height)
    if max_dim > MAX_ORTHO_DIM_PX:
        scale = MAX_ORTHO_DIM_PX / float(max_dim)
        new_w = max(64, int(round(cropped.width * scale)))
        new_h = max(64, int(round(cropped.height * scale)))
        cropped = cropped.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)

    cropped = _tone_map_orthoimage(cropped)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(output_path, format="PNG")
    return True


def fetch_terrain_orthoimage(
    terrain_grid: dict[str, Any],
    origin_ll: dict[str, Any],
    output_path: str | Path,
    offline_demo: bool = False,
) -> str:
    """Download an aligned aerial orthophoto PNG for ``terrain_grid`` or synthesize one.

    Returns ``"ign_pnoa"``, ``"esri_world_imagery"``, or ``"procedural"``.
    Row 0 of the saved PNG corresponds to North (``origin_y + height_m``).
    """
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if offline_demo:
        _generate_procedural_ortho(terrain_grid, out_path)
        return "procedural"

    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    ox = float(terrain_grid["origin_x"])
    oy = float(terrain_grid["origin_y"])
    w = float(terrain_grid["width_m"])
    h = float(terrain_grid["height_m"])

    south, west = _local_to_latlon(ox, oy, origin_lat, origin_lon)
    north, east = _local_to_latlon(ox + w, oy + h, origin_lat, origin_lon)
    center_lat = 0.5 * (float(south) + float(north))
    center_lon = 0.5 * (float(west) + float(east))

    providers: list[tuple[str, Callable[[int, int, int], str]]] = []
    if _is_in_spain_or_canaries(center_lat, center_lon):
        providers.append(("ign_pnoa", build_pnoa_wmts_url))
    providers.append(("esri_world_imagery", build_esri_tile_url))

    for source_name, builder in providers:
        try:
            if _try_fetch_tiled_ortho(
                float(south), float(north), float(west), float(east), builder, out_path
            ):
                return source_name
        except Exception:
            continue

    _generate_procedural_ortho(terrain_grid, out_path)
    return "procedural"


def _parse_building_height(tags: dict[str, Any]) -> float:
    """Parse building height in meters from OSM ``height`` or ``building:levels``."""
    raw_h = str(tags.get("height") or "").strip().lower().replace(",", ".")
    if raw_h:
        cleaned = raw_h.rstrip("m").strip()
        try:
            val = float(cleaned)
            if math.isfinite(val) and val > 0.0:
                return max(MIN_BUILDING_HEIGHT_M, min(MAX_BUILDING_HEIGHT_M, val))
        except ValueError:
            pass

    raw_levels = str(tags.get("building:levels") or "").strip().replace(",", ".")
    if raw_levels:
        try:
            levels = float(raw_levels)
            if math.isfinite(levels) and levels > 0.0:
                return max(
                    MIN_BUILDING_HEIGHT_M,
                    min(MAX_BUILDING_HEIGHT_M, levels * 3.2),
                )
        except ValueError:
            pass

    return DEFAULT_BUILDING_HEIGHT_M


def _point_in_polygon_exact(x: float, y: float, poly: Sequence[tuple[float, float]]) -> bool:
    """Exact ray-casting point-in-polygon test."""
    inside = False
    n = len(poly)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        intersects = ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / (yj - yi) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def _signed_curvature(
    dists: np.ndarray, headings: np.ndarray
) -> np.ndarray:
    """Compute lightly smoothed signed curvature (rad/m) along the centerline."""
    n = headings.size
    if n < 3:
        return np.zeros(n, dtype=float)
    dh = np.diff(headings)
    dh = np.arctan2(np.sin(dh), np.cos(dh))
    ds = np.maximum(np.diff(dists), 1e-3)
    k_seg = dh / ds
    kappa = np.zeros(n, dtype=float)
    kappa[1:-1] = 0.5 * (k_seg[:-1] + k_seg[1:])
    kappa[0] = k_seg[0]
    kappa[-1] = k_seg[-1]
    if n >= 5:
        kernel = np.array([0.2, 0.6, 0.2], dtype=float)
        kappa = np.convolve(np.pad(kappa, 1, mode="edge"), kernel, mode="valid")
    return kappa


def _sample_z_safe(
    terrain_sampler: Callable[[float, float], float] | None,
    x: float,
    y: float,
    fallback_z: float,
) -> float:
    """Sample elevation at (x, y) falling back to ``fallback_z`` if missing/non-finite."""
    if terrain_sampler is None:
        return float(fallback_z)
    try:
        val = float(terrain_sampler(float(x), float(y)))
        return val if math.isfinite(val) else float(fallback_z)
    except Exception:
        return float(fallback_z)


def _inside_any_roundabout(
    x: float,
    y: float,
    roundabouts: Sequence[dict[str, float]],
    extra_margin: float,
) -> bool:
    """Return True if (x, y) falls inside any roundabout outer_radius + extra_margin."""
    for rb in roundabouts:
        if math.hypot(x - rb["center_x"], y - rb["center_y"]) <= (
            rb["outer_radius"] + extra_margin
        ):
            return True
    return False


def _point_near_building(
    x: float,
    y: float,
    building_boxes: Sequence[tuple[float, float, float, float, list[tuple[float, float]]]],
    pad: float = 2.5,
) -> bool:
    """Check if (x, y) falls inside or within ``pad`` m of any building footprint."""
    for min_x, max_x, min_y, max_y, poly in building_boxes:
        if (min_x - pad) <= x <= (max_x + pad) and (min_y - pad) <= y <= (max_y + pad):
            if _point_in_polygon_exact(x, y, poly):
                return True
            for bx, by in poly:
                if math.hypot(x - bx, y - by) <= pad:
                    return True
            cx = sum(p[0] for p in poly) / len(poly)
            cy = sum(p[1] for p in poly) / len(poly)
            if math.hypot(x - cx, y - cy) <= pad + 2.0:
                return True
    return False


def _fetch_overpass_scenery_raw(
    south: float, north: float, west: float, east: float, timeout: float
) -> list[dict[str, Any]]:
    """Query Overpass for buildings, trees, and forests/woods inside bbox."""
    if (north - south) > MAX_SCENERY_BBOX_DEG or (east - west) > MAX_SCENERY_BBOX_DEG:
        return []
    query = (
        "[out:json][timeout:6];("
        f'way["building"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
        f'node["natural"="tree"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
        f'way["natural"~"^(wood|scrub)$"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
        f'way["landuse"="forest"]({south:.6f},{west:.6f},{north:.6f},{east:.6f});'
        ");out geom;"
    )
    resp = requests.post(
        OVERPASS_URL,
        data={"data": query},
        headers={"User-Agent": HTTP_USER_AGENT},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    elements = payload.get("elements")
    return elements if isinstance(elements, list) else []


def _xml_local_name(tag: str) -> str:
    """Return the local tag or attribute name stripped of any XML namespace."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    if ":" in tag:
        return tag.rsplit(":", 1)[1]
    return tag


def _polygon_area_2d(poly: Sequence[tuple[float, float]]) -> float:
    """Return unsigned 2D area of a closed or open polygon via shoelace formula."""
    n = len(poly)
    if n < 3:
        return 0.0
    area2 = 0.0
    j = n - 1
    for i in range(n):
        area2 += poly[j][0] * poly[i][1] - poly[i][0] * poly[j][1]
        j = i
    return abs(0.5 * area2)


def _polygon_perimeter_2d(poly: Sequence[tuple[float, float]]) -> float:
    """Return 2D perimeter of a closed polygon."""
    n = len(poly)
    if n < 2:
        return 0.0
    perim = 0.0
    j = n - 1
    for i in range(n):
        perim += math.hypot(poly[i][0] - poly[j][0], poly[i][1] - poly[j][1])
        j = i
    return perim


def _simplify_footprint(
    poly: Sequence[tuple[float, float]],
    min_edge_m: float = CATASTRO_MIN_EDGE_M,
    max_verts: int = CATASTRO_MAX_FOOTPRINT_VERTS,
) -> list[tuple[float, float]]:
    """Drop ultra-short edges and cap vertex count while preserving building corners."""
    if len(poly) < 3:
        return list(poly)

    pts: list[tuple[float, float]] = [poly[0]]
    for vx, vy in poly[1:]:
        if math.hypot(vx - pts[-1][0], vy - pts[-1][1]) >= min_edge_m:
            pts.append((vx, vy))
    while len(pts) >= 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < min_edge_m:
        pts.pop()

    if len(pts) <= max_verts:
        return pts

    # Iteratively drop the vertex whose removal introduces the smallest triangle area.
    while len(pts) > max_verts and len(pts) > 3:
        n = len(pts)
        min_idx = 0
        min_cost = float("inf")
        for i in range(n):
            ax, ay = pts[(i - 1) % n]
            bx, by = pts[i]
            cx, cy = pts[(i + 1) % n]
            tri_area2 = abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay))
            if tri_area2 < min_cost:
                min_cost = tri_area2
                min_idx = i
        pts.pop(min_idx)
    return pts


def _extract_outer_poslist(part_elem: ET.Element) -> str | None:
    """Extract text from the exterior LinearRing posList of a BuildingPart element."""
    fallback_text: str | None = None
    in_exterior = False

    def _walk(elem: ET.Element, under_exterior: bool) -> str | None:
        nonlocal fallback_text
        lname = _xml_local_name(elem.tag)
        cur_ext = under_exterior or lname == "exterior"
        if lname == "posList" and elem.text and elem.text.strip():
            if cur_ext:
                return elem.text
            if fallback_text is None:
                fallback_text = elem.text
        for child in elem:
            found = _walk(child, cur_ext)
            if found is not None:
                return found
        return None

    text = _walk(part_elem, in_exterior)
    return text if text is not None else fallback_text


def parse_catastro_gml_buildings(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Parse Spanish D.G. del Catastro INSPIRE WFS ``bu:BuildingPart`` GML XML.

    Safely handles ISO-8859-1 and UTF-8 encodings using pure stdlib ElementTree.
    Returns ``[{"id": gml_id, "latlon": [(lat, lon), ...], "height_m": float}]``.
    Note: EPSG:4258 ``posList`` coordinate order is ``lat lon lat lon ...``.
    """
    if not xml_bytes:
        return []

    root: ET.Element | None = None
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        try:
            text = xml_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = xml_bytes.decode("iso-8859-1", errors="replace")
        text = text.lstrip("\ufeff")
        text = re.sub(r"<\?xml[^>]*\?>", "", text, count=1).strip()
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            return []

    buildings: list[dict[str, Any]] = []
    for idx, elem in enumerate(root.iter()):
        if _xml_local_name(elem.tag) != "BuildingPart":
            continue

        gml_id = ""
        for attr_k, attr_v in elem.attrib.items():
            if _xml_local_name(attr_k) == "id" and attr_v.strip():
                gml_id = attr_v.strip()
                break
        if not gml_id:
            for child in elem.iter():
                if _xml_local_name(child.tag) == "localId" and child.text and child.text.strip():
                    gml_id = child.text.strip()
                    break
        if not gml_id:
            gml_id = f"cat_{idx}"

        pos_text = _extract_outer_poslist(elem)
        if not pos_text:
            continue

        tokens = pos_text.split()
        pair_count = len(tokens) // 2
        if pair_count < 3:
            continue

        latlon: list[tuple[float, float]] = []
        valid = True
        for k in range(pair_count):
            try:
                lat = float(tokens[2 * k])
                lon = float(tokens[2 * k + 1])
            except ValueError:
                valid = False
                break
            if not (math.isfinite(lat) and math.isfinite(lon)):
                valid = False
                break
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                valid = False
                break
            latlon.append((lat, lon))
        if not valid:
            continue

        if (
            len(latlon) >= 3
            and abs(latlon[0][0] - latlon[-1][0]) < 1e-7
            and abs(latlon[0][1] - latlon[-1][1]) < 1e-7
        ):
            latlon = latlon[:-1]
        if len(latlon) < 3:
            continue

        skip_part = False
        for child in elem.iter():
            if _xml_local_name(child.tag) == "conditionOfConstruction":
                cond_text = (child.text or "").strip().lower()
                if "ruin" in cond_text or "demolished" in cond_text:
                    skip_part = True
                    break
        if skip_part:
            continue

        height_m = DEFAULT_BUILDING_HEIGHT_M
        for child in elem.iter():
            if _xml_local_name(child.tag) == "numberOfFloorsAboveGround":
                raw_floors = (child.text or "").strip().replace(",", ".")
                if raw_floors:
                    try:
                        floors = float(raw_floors)
                        if math.isfinite(floors):
                            if floors <= 0.0:
                                skip_part = True
                                break
                            height_m = max(
                                MIN_BUILDING_HEIGHT_M,
                                min(
                                    CATASTRO_MAX_BUILDING_HEIGHT_M,
                                    floors * CATASTRO_FLOOR_HEIGHT_M,
                                ),
                            )
                    except ValueError:
                        pass
                break
        if skip_part:
            continue

        buildings.append(
            {
                "id": gml_id,
                "latlon": latlon,
                "height_m": round(float(height_m), 2),
            }
        )

    return buildings


def _fetch_catastro_cell(
    south: float, west: float, north: float, east: float, timeout: float
) -> bytes:
    """Fetch one INSPIRE WFS BuildingPart tile from Spanish D.G. del Catastro."""
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "TYPENAMES": "bu:BuildingPart",
        "BBOX": f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}",
        "SRSNAME": "EPSG:4258",
    }
    resp = requests.get(
        CATASTRO_WFS_URL,
        params=params,
        headers={"User-Agent": HTTP_USER_AGENT},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.content or b""


def fetch_catastro_buildings(
    points: Sequence[Any],
    roundabouts: Sequence[dict[str, Any]] | None,
    origin_ll: dict[str, Any],
    terrain_sampler: Callable[[float, float], float] | None = None,
    road_width: float = 7.0,
    shoulder_width: float = 2.5,
    max_cells: int = CATASTRO_MAX_CELLS,
    timeout: float = CATASTRO_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Fetch real building footprints from Spanish D.G. del Catastro INSPIRE WFS.

    Queries up to ``max_cells`` (~160 m x 160 m) corridor bounding boxes spaced
    evenly along the route, deduplicates by ``id``, filters road/roundabout
    overlaps, seats ``base_z`` on ``terrain_sampler``, and caps at 350 closest.
    """
    x_arr, y_arr, z_arr, dist_arr, _ = _extract_xyz_arrays(points)
    if x_arr.size < 2:
        return []

    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    half_w = float(road_width) * 0.5
    shoulder_w = float(shoulder_width)
    road_bldg_clearance = half_w + shoulder_w + CATASTRO_ROAD_CLEARANCE_PAD_M

    rb_list: list[dict[str, float]] = []
    for rb in roundabouts or []:
        cx = float(rb.get("center_x", 0.0))
        cy = float(rb.get("center_y", 0.0))
        rb_z = float(rb.get("z", 0.0))
        outer_r = float(rb.get("outer_radius", float(rb.get("radius", 14.0)) + half_w))
        rb_list.append(
            {"center_x": cx, "center_y": cy, "z": rb_z, "outer_radius": outer_r}
        )

    total_len = float(dist_arr[-1])
    cell_cap = max(1, int(max_cells))
    approx_cell_spacing = 140.0
    n_cells = min(cell_cap, max(1, int(math.ceil(total_len / approx_cell_spacing)) + 1))
    sample_dists = (
        np.array([0.5 * total_len], dtype=float)
        if n_cells == 1
        else np.linspace(0.0, total_len, n_cells)
    )
    sample_xs = np.interp(sample_dists, dist_arr, x_arr)
    sample_ys = np.interp(sample_dists, dist_arr, y_arr)

    bboxes: list[tuple[float, float, float, float]] = []
    seen_centers: list[tuple[float, float]] = []
    for sx, sy in zip(sample_xs, sample_ys):
        clat, clon = _local_to_latlon(float(sx), float(sy), origin_lat, origin_lon)
        clat_f, clon_f = float(clat), float(clon)
        if any(
            abs(clat_f - pl) < 0.0004 and abs(clon_f - pn) < 0.0004
            for pl, pn in seen_centers
        ):
            continue
        seen_centers.append((clat_f, clon_f))
        bboxes.append(
            (
                max(-90.0, clat_f - CATASTRO_CELL_HALF_DEG),
                max(-180.0, clon_f - CATASTRO_CELL_HALF_DEG),
                min(90.0, clat_f + CATASTRO_CELL_HALF_DEG),
                min(180.0, clon_f + CATASTRO_CELL_HALF_DEG),
            )
        )
    if not bboxes:
        return []

    raw_by_id: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=CATASTRO_WORKERS) as pool:
        futures = [
            pool.submit(_fetch_catastro_cell, s, w, n, e, timeout)
            for (s, w, n, e) in bboxes
        ]
        for fut in as_completed(futures):
            try:
                xml_bytes = fut.result()
            except Exception:
                continue
            for item in parse_catastro_gml_buildings(xml_bytes):
                bid = item["id"]
                if bid not in raw_by_id:
                    raw_by_id[bid] = item

    if not raw_by_id:
        return []

    candidates: list[tuple[float, dict[str, Any]]] = []
    for bid, item in raw_by_id.items():
        poly_raw = [
            _latlon_to_local(lat, lon, origin_lat, origin_lon)
            for lat, lon in item["latlon"]
        ]
        poly = _simplify_footprint(
            poly_raw,
            min_edge_m=CATASTRO_MIN_EDGE_M,
            max_verts=CATASTRO_MAX_FOOTPRINT_VERTS,
        )
        if len(poly) < 3:
            continue
        area_m2 = _polygon_area_2d(poly)
        perim_m = _polygon_perimeter_2d(poly)
        if area_m2 < CATASTRO_MIN_AREA_M2 or perim_m <= 1e-6:
            continue
        compactness = (4.0 * math.pi * area_m2) / (perim_m * perim_m)
        if compactness < CATASTRO_MIN_COMPACTNESS:
            continue

        cx = sum(p[0] for p in poly) / len(poly)
        cy = sum(p[1] for p in poly) / len(poly)
        if _inside_any_roundabout(cx, cy, rb_list, 3.0):
            continue
        if any(_inside_any_roundabout(p[0], p[1], rb_list, 3.0) for p in poly):
            continue

        all_x = np.asarray([cx] + [p[0] for p in poly], dtype=float)
        all_y = np.asarray([cy] + [p[1] for p in poly], dtype=float)
        dists_to_road, near_zs, _ = _min_dist_to_polyline_vec(
            all_x, all_y, x_arr, y_arr, z_arr
        )
        centroid_dist = float(dists_to_road[0])
        if centroid_dist > CATASTRO_MAX_DIST_M:
            continue
        if float(np.min(dists_to_road)) < road_bldg_clearance:
            continue

        base_samples = [
            _sample_z_safe(terrain_sampler, float(ax), float(ay), float(nz))
            for ax, ay, nz in zip(all_x, all_y, near_zs)
        ]
        base_z = min(base_samples)
        candidates.append(
            (
                centroid_dist,
                {
                    "id": bid,
                    "footprint": [
                        {"x": round(p[0], 3), "y": round(p[1], 3)} for p in poly
                    ],
                    "base_z": round(base_z, 3),
                    "height_m": round(float(item["height_m"]), 2),
                },
            )
        )

    candidates.sort(key=lambda pair: pair[0])
    return [b_dict for _, b_dict in candidates[:MAX_BUILDINGS]]


def fetch_scenery_with_source(
    points: Sequence[Any],
    roundabouts: Sequence[dict[str, Any]] | None,
    origin_ll: dict[str, Any],
    terrain_sampler: Callable[[float, float], float] | None = None,
    road_width: float = 7.0,
    shoulder_width: float = 2.5,
    offline_demo: bool = False,
) -> tuple[dict[str, Any], str]:
    """Fetch buildings (Catastro ES -> Overpass fallback), trees, and procedural props.

    Returns ``(scenery_dict, building_source)`` where ``scenery_dict`` contains
    the exact 5 keys ``("buildings", "trees", "guardrails", "chevrons", "street_lamps")``
    and ``building_source`` is ``"catastro_es" | "overpass" | "none"``.
    """
    x_arr, y_arr, z_arr, dist_arr, heading_arr = _extract_xyz_arrays(points)
    if x_arr.size < 2:
        return (
            {
                "buildings": [],
                "trees": [],
                "guardrails": [],
                "chevrons": [],
                "street_lamps": [],
            },
            "none",
        )

    origin_lat = float(origin_ll["lat"])
    origin_lon = float(origin_ll["lon"])
    half_w = float(road_width) * 0.5
    shoulder_w = float(shoulder_width)
    road_bldg_clearance = half_w + shoulder_w + 4.0
    road_tree_clearance = half_w + shoulder_w + 6.0

    rb_list: list[dict[str, float]] = []
    for rb in roundabouts or []:
        cx = float(rb.get("center_x", 0.0))
        cy = float(rb.get("center_y", 0.0))
        rb_z = float(rb.get("z", 0.0))
        outer_r = float(rb.get("outer_radius", float(rb.get("radius", 14.0)) + half_w))
        rb_list.append(
            {"center_x": cx, "center_y": cy, "z": rb_z, "outer_radius": outer_r}
        )

    buildings: list[dict[str, Any]] = []
    building_source = "none"
    building_boxes: list[
        tuple[float, float, float, float, list[tuple[float, float]]]
    ] = []
    trees: list[dict[str, Any]] = []
    forest_polys: list[list[tuple[float, float]]] = []

    seed_val = int(abs(round(origin_lat * 1e4 + origin_lon * 1e4 + dist_arr[-1]))) % (
        2**31
    )
    rng = np.random.default_rng(seed_val or 1337)

    # 1. Real building footprints + Overpass trees/forests (disabled offline).
    if not offline_demo:
        mid_lat, mid_lon = _local_to_latlon(
            float(np.mean(x_arr)), float(np.mean(y_arr)), origin_lat, origin_lon
        )
        # 1a. Try official Spanish D.G. del Catastro INSPIRE WFS first inside Spain/Canaries.
        if _is_in_spain_or_canaries(float(mid_lat), float(mid_lon)) or _is_in_spain_or_canaries(
            origin_lat, origin_lon
        ):
            try:
                cat_buildings = fetch_catastro_buildings(
                    points=points,
                    roundabouts=roundabouts,
                    origin_ll=origin_ll,
                    terrain_sampler=terrain_sampler,
                    road_width=road_width,
                    shoulder_width=shoulder_width,
                )
            except Exception:
                cat_buildings = []
            if cat_buildings:
                buildings = cat_buildings
                building_source = "catastro_es"
                for b_dict in buildings:
                    poly = [(float(p["x"]), float(p["y"])) for p in b_dict["footprint"]]
                    xs_p = [p[0] for p in poly]
                    ys_p = [p[1] for p in poly]
                    building_boxes.append((min(xs_p), max(xs_p), min(ys_p), max(ys_p), poly))

        # 1b. Overpass corridor query for trees/forests (and fallback buildings if needed).
        margin_m = 100.0
        s_lat, w_lon = _local_to_latlon(
            float(np.min(x_arr)) - margin_m,
            float(np.min(y_arr)) - margin_m,
            origin_lat,
            origin_lon,
        )
        n_lat, e_lon = _local_to_latlon(
            float(np.max(x_arr)) + margin_m,
            float(np.max(y_arr)) + margin_m,
            origin_lat,
            origin_lon,
        )
        elements: list[dict[str, Any]] = []
        try:
            elements = _fetch_overpass_scenery_raw(
                float(s_lat),
                float(n_lat),
                float(w_lon),
                float(e_lon),
                timeout=SCENERY_OVERPASS_TIMEOUT_S,
            )
        except Exception:
            elements = []

        bldg_candidates: list[tuple[float, dict[str, Any], list[tuple[float, float]]]] = []
        raw_tree_nodes: list[tuple[float, float]] = []

        for elem in elements:
            etype = elem.get("type")
            tags = elem.get("tags") or {}

            if etype == "node" and tags.get("natural") == "tree":
                try:
                    tx, ty = _latlon_to_local(
                        float(elem["lat"]), float(elem["lon"]), origin_lat, origin_lon
                    )
                    raw_tree_nodes.append((tx, ty))
                except Exception:
                    continue
                continue

            if etype != "way":
                continue
            geom = elem.get("geometry")
            if not isinstance(geom, list) or len(geom) < 3:
                continue

            poly: list[tuple[float, float]] = []
            for n in geom:
                try:
                    px, py = _latlon_to_local(
                        float(n["lat"]), float(n["lon"]), origin_lat, origin_lon
                    )
                    poly.append((px, py))
                except Exception:
                    continue
            if len(poly) >= 3 and math.hypot(
                poly[0][0] - poly[-1][0], poly[0][1] - poly[-1][1]
            ) < 0.25:
                poly = poly[:-1]
            if len(poly) < 3:
                continue

            if "building" in tags and not buildings:
                cx = sum(p[0] for p in poly) / len(poly)
                cy = sum(p[1] for p in poly) / len(poly)
                if _inside_any_roundabout(cx, cy, rb_list, 3.0):
                    continue
                # Check centroid + all vertices against road & roundabout clearance.
                all_x = np.asarray([cx] + [p[0] for p in poly], dtype=float)
                all_y = np.asarray([cy] + [p[1] for p in poly], dtype=float)
                dists_to_road, near_zs, _ = _min_dist_to_polyline_vec(
                    all_x, all_y, x_arr, y_arr, z_arr
                )
                centroid_dist = float(dists_to_road[0])
                if centroid_dist > BUILDING_MAX_DIST_M:
                    continue
                if float(np.min(dists_to_road)) < road_bldg_clearance:
                    continue
                if any(
                    _inside_any_roundabout(p[0], p[1], rb_list, 3.0) for p in poly
                ):
                    continue

                base_samples = [
                    _sample_z_safe(terrain_sampler, float(ax), float(ay), float(nz))
                    for ax, ay, nz in zip(all_x, all_y, near_zs)
                ]
                base_z = min(base_samples)
                height_m = _parse_building_height(tags)
                b_dict = {
                    "id": f"b_{elem.get('id', len(bldg_candidates))}",
                    "footprint": [
                        {"x": round(p[0], 3), "y": round(p[1], 3)} for p in poly
                    ],
                    "base_z": round(base_z, 3),
                    "height_m": round(height_m, 2),
                }
                bldg_candidates.append((centroid_dist, b_dict, poly))

            elif tags.get("natural") in ("wood", "scrub") or (
                tags.get("landuse") == "forest"
            ):
                forest_polys.append(poly)

        if not buildings and bldg_candidates:
            bldg_candidates.sort(key=lambda item: item[0])
            for _, b_dict, poly in bldg_candidates[:MAX_BUILDINGS]:
                buildings.append(b_dict)
                xs_p = [p[0] for p in poly]
                ys_p = [p[1] for p in poly]
                building_boxes.append((min(xs_p), max(xs_p), min(ys_p), max(ys_p), poly))
            if buildings:
                building_source = "overpass"

        # Accept real OSM tree nodes within corridor & outside clearances.
        if raw_tree_nodes:
            tx_arr = np.asarray([t[0] for t in raw_tree_nodes], dtype=float)
            ty_arr = np.asarray([t[1] for t in raw_tree_nodes], dtype=float)
            td_arr, tz_arr, _ = _min_dist_to_polyline_vec(
                tx_arr, ty_arr, x_arr, y_arr, z_arr
            )
            for tx, ty, td, tz in zip(tx_arr, ty_arr, td_arr, tz_arr):
                if len(trees) >= MAX_TREES:
                    break
                if td < road_tree_clearance or td > BUILDING_MAX_DIST_M:
                    continue
                if _inside_any_roundabout(float(tx), float(ty), rb_list, 4.0):
                    continue
                if _point_near_building(float(tx), float(ty), building_boxes, 2.0):
                    continue
                h_m = float(rng.uniform(5.5, 11.5))
                r_m = float(rng.uniform(2.0, 3.6))
                trees.append(
                    {
                        "x": round(float(tx), 3),
                        "y": round(float(ty), 3),
                        "z": round(_sample_z_safe(terrain_sampler, float(tx), float(ty), float(tz)), 3),
                        "height_m": round(h_m, 2),
                        "radius_m": round(r_m, 2),
                    }
                )

        # Scatter deterministic trees inside forest/wood polygons.
        for poly in forest_polys:
            if len(trees) >= MAX_TREES:
                break
            xs_p = [p[0] for p in poly]
            ys_p = [p[1] for p in poly]
            min_x, max_x = min(xs_p), max(xs_p)
            min_y, max_y = min(ys_p), max(ys_p)
            area_approx = max(0.0, (max_x - min_x) * (max_y - min_y))
            n_try = min(35, max(4, int(area_approx / 280.0)))
            for _ in range(n_try):
                if len(trees) >= MAX_TREES:
                    break
                tx = float(rng.uniform(min_x, max_x))
                ty = float(rng.uniform(min_y, max_y))
                if not _point_in_polygon_exact(tx, ty, poly):
                    continue
                td, tz, _ = _min_dist_to_polyline_vec(
                    np.array([tx]), np.array([ty]), x_arr, y_arr, z_arr
                )
                if float(td[0]) < road_tree_clearance or float(td[0]) > BUILDING_MAX_DIST_M:
                    continue
                if _inside_any_roundabout(tx, ty, rb_list, 4.5):
                    continue
                if _point_near_building(tx, ty, building_boxes, 2.5):
                    continue
                trees.append(
                    {
                        "x": round(tx, 3),
                        "y": round(ty, 3),
                        "z": round(_sample_z_safe(terrain_sampler, tx, ty, float(tz[0])), 3),
                        "height_m": round(float(rng.uniform(6.0, 12.5)), 2),
                        "radius_m": round(float(rng.uniform(2.2, 3.8)), 2),
                    }
                )

    # 2. Procedural guardrails along curves on outer side.
    kappa = _signed_curvature(dist_arr, heading_arr)
    guardrail_offset = half_w + shoulder_w * 0.65
    guardrails: list[dict[str, Any]] = []

    for side in ("left", "right"):
        run_pts: list[dict[str, float]] = []
        run_start_d = 0.0

        def _flush_run() -> None:
            if len(run_pts) >= 2 and (run_last_d - run_start_d) >= GUARDRAIL_MIN_RUN_M:
                guardrails.append({"side": side, "points": list(run_pts)})

        run_last_d = 0.0
        for i in range(x_arr.size):
            # Left turn (kappa > 0) -> outer edge is right; right turn (kappa < 0) -> outer edge is left.
            is_outer = (
                kappa[i] > GUARDRAIL_CURVATURE_THRESH
                if side == "right"
                else kappa[i] < -GUARDRAIL_CURVATURE_THRESH
            )
            if not is_outer:
                _flush_run()
                run_pts = []
                continue

            h = float(heading_arr[i])
            nx_left, ny_left = -math.sin(h), math.cos(h)
            sign = 1.0 if side == "left" else -1.0
            gx = float(x_arr[i]) + sign * guardrail_offset * nx_left
            gy = float(y_arr[i]) + sign * guardrail_offset * ny_left
            if _inside_any_roundabout(gx, gy, rb_list, 6.0):
                _flush_run()
                run_pts = []
                continue

            gz = _sample_z_safe(terrain_sampler, gx, gy, float(z_arr[i]))
            if not run_pts:
                run_start_d = float(dist_arr[i])
            run_last_d = float(dist_arr[i])
            run_pts.append({"x": round(gx, 3), "y": round(gy, 3), "z": round(gz, 3)})
        _flush_run()

    # 3. Procedural warning chevrons on sharper curves (|kappa| > 0.015 rad/m).
    chevron_offset = half_w + shoulder_w * 0.85
    chevrons: list[dict[str, Any]] = []
    last_chevron_d = -CHEVRON_SPACING_M
    for i in range(x_arr.size):
        if abs(float(kappa[i])) <= CHEVRON_CURVATURE_THRESH:
            continue
        if (float(dist_arr[i]) - last_chevron_d) < CHEVRON_SPACING_M:
            continue
        h = float(heading_arr[i])
        nx_left, ny_left = -math.sin(h), math.cos(h)
        if kappa[i] > 0.0:
            # Left turn -> outer edge is right side.
            direction = "left"
            sign = -1.0
        else:
            direction = "right"
            sign = 1.0
        cx = float(x_arr[i]) + sign * chevron_offset * nx_left
        cy = float(y_arr[i]) + sign * chevron_offset * ny_left
        if _inside_any_roundabout(cx, cy, rb_list, 6.0):
            continue
        cz = _sample_z_safe(terrain_sampler, cx, cy, float(z_arr[i]))
        face_heading = math.atan2(math.sin(h + math.pi), math.cos(h + math.pi))
        chevrons.append(
            {
                "x": round(cx, 3),
                "y": round(cy, 3),
                "z": round(cz, 3),
                "heading": round(face_heading, 5),
                "direction": direction,
            }
        )
        last_chevron_d = float(dist_arr[i])

    # 4. Street lamps around every roundabout + urban sections near buildings.
    street_lamps: list[dict[str, Any]] = []
    for rb in rb_list:
        lamp_r = rb["outer_radius"] + 2.2
        for k in range(ROUNDABOUT_LAMP_COUNT):
            ang = (2.0 * math.pi * k) / ROUNDABOUT_LAMP_COUNT
            lx = rb["center_x"] + lamp_r * math.cos(ang)
            ly = rb["center_y"] + lamp_r * math.sin(ang)
            lz = _sample_z_safe(terrain_sampler, lx, ly, rb["z"])
            inward_heading = math.atan2(rb["center_y"] - ly, rb["center_x"] - lx)
            street_lamps.append(
                {
                    "x": round(lx, 3),
                    "y": round(ly, 3),
                    "z": round(lz, 3),
                    "heading": round(inward_heading, 5),
                }
            )

    if buildings:
        b_centroids = np.asarray(
            [
                [
                    sum(float(p["x"]) for p in b["footprint"]) / len(b["footprint"]),
                    sum(float(p["y"]) for p in b["footprint"]) / len(b["footprint"]),
                ]
                for b in buildings
            ],
            dtype=float,
        )
        lamp_offset = half_w + shoulder_w + 1.2
        last_lamp_d = -URBAN_LAMP_SPACING_M
        side_toggle = 1.0
        for i in range(x_arr.size):
            if (float(dist_arr[i]) - last_lamp_d) < URBAN_LAMP_SPACING_M:
                continue
            d_b = np.hypot(
                b_centroids[:, 0] - x_arr[i], b_centroids[:, 1] - y_arr[i]
            )
            if float(np.min(d_b)) > URBAN_LAMP_BUILDING_RADIUS_M:
                continue
            h = float(heading_arr[i])
            nx_left, ny_left = -math.sin(h), math.cos(h)
            lx = float(x_arr[i]) + side_toggle * lamp_offset * nx_left
            ly = float(y_arr[i]) + side_toggle * lamp_offset * ny_left
            if _inside_any_roundabout(lx, ly, rb_list, 5.0):
                continue
            lz = _sample_z_safe(terrain_sampler, lx, ly, float(z_arr[i]))
            inward_heading = math.atan2(y_arr[i] - ly, x_arr[i] - lx)
            street_lamps.append(
                {
                    "x": round(lx, 3),
                    "y": round(ly, 3),
                    "z": round(lz, 3),
                    "heading": round(inward_heading, 5),
                }
            )
            last_lamp_d = float(dist_arr[i])
            side_toggle = -side_toggle

    # 5. Deterministic roadside tree clusters when offline or OSM returned sparse trees.
    if offline_demo or len(trees) < 40:
        step = max(2, int(round(22.0 / max(1.0, float(dist_arr[-1]) / max(1, x_arr.size - 1)))))
        target_trees = min(MAX_TREES, 180 if offline_demo else 120)
        attempts = 0
        max_attempts = 900
        station_indices = list(range(1, x_arr.size - 1, step))
        while len(trees) < target_trees and attempts < max_attempts and station_indices:
            attempts += 1
            idx = int(station_indices[int(rng.integers(0, len(station_indices)))])
            h = float(heading_arr[idx])
            nx_left, ny_left = -math.sin(h), math.cos(h)
            side_sign = -1.0 if float(rng.random()) < 0.5 else 1.0
            lat_off = float(rng.uniform(half_w + shoulder_w + 7.5, half_w + shoulder_w + 48.0))
            along_jitter = float(rng.uniform(-8.0, 8.0))
            tx = float(x_arr[idx]) + side_sign * lat_off * nx_left + along_jitter * math.cos(h)
            ty = float(y_arr[idx]) + side_sign * lat_off * ny_left + along_jitter * math.sin(h)

            if _inside_any_roundabout(tx, ty, rb_list, 5.0):
                continue
            if _point_near_building(tx, ty, building_boxes, 2.5):
                continue
            td, tz, _ = _min_dist_to_polyline_vec(
                np.array([tx]), np.array([ty]), x_arr, y_arr, z_arr
            )
            if float(td[0]) < road_tree_clearance:
                continue
            if any(
                math.hypot(tx - prev["x"], ty - prev["y"]) < 4.5 for prev in trees[-40:]
            ):
                continue

            trees.append(
                {
                    "x": round(tx, 3),
                    "y": round(ty, 3),
                    "z": round(_sample_z_safe(terrain_sampler, tx, ty, float(tz[0])), 3),
                    "height_m": round(float(rng.uniform(5.8, 12.0)), 2),
                    "radius_m": round(float(rng.uniform(2.0, 3.6)), 2),
                }
            )

    scenery = {
        "buildings": buildings,
        "trees": trees[:MAX_TREES],
        "guardrails": guardrails,
        "chevrons": chevrons,
        "street_lamps": street_lamps,
    }
    return scenery, building_source


def assign_building_styles_from_ortho(
    buildings: Sequence[dict[str, Any]],
    terrain_grid: dict[str, Any] | None,
    ortho_image_path: str | Path | None,
) -> list[dict[str, Any]]:
    """Classify each building's roof/facade style from orthophoto median RGB + area.

    Styles: ``"industrial_slate"``, ``"terracotta_warm"``, or ``"canarian_white"``.
    Row 0 of ``ortho_image_path`` corresponds to North (``origin_y + height_m``).
    Falls back to deterministic area/id styling when no orthophoto is available.
    """
    if not buildings:
        return []

    ortho_arr: np.ndarray | None = None
    if ortho_image_path is not None and terrain_grid is not None:
        img_path = Path(ortho_image_path)
        if img_path.is_file():
            try:
                with Image.open(img_path) as im:
                    ortho_arr = np.asarray(im.convert("RGB"), dtype=np.float32)
            except Exception:
                ortho_arr = None

    has_grid = (
        ortho_arr is not None
        and ortho_arr.ndim == 3
        and ortho_arr.shape[0] > 0
        and ortho_arr.shape[1] > 0
        and terrain_grid is not None
    )
    if has_grid and terrain_grid is not None and ortho_arr is not None:
        ox = float(terrain_grid["origin_x"])
        oy = float(terrain_grid["origin_y"])
        grid_w = max(1e-6, float(terrain_grid["width_m"]))
        grid_h = max(1e-6, float(terrain_grid["height_m"]))
        img_h, img_w = ortho_arr.shape[0], ortho_arr.shape[1]

    styled: list[dict[str, Any]] = []
    for idx, bldg in enumerate(buildings):
        item = dict(bldg)
        fp = item.get("footprint") or []
        poly = [(float(p["x"]), float(p["y"])) for p in fp]
        area_m2 = _polygon_area_2d(poly) if len(poly) >= 3 else 0.0

        style = "canarian_white"
        if area_m2 > 380.0:
            style = "industrial_slate"
        elif has_grid and ortho_arr is not None and poly:
            cx = sum(p[0] for p in poly) / len(poly)
            cy = sum(p[1] for p in poly) / len(poly)
            col = int(round(((cx - ox) / grid_w) * float(img_w - 1)))
            row = int(round((1.0 - (cy - oy) / grid_h) * float(img_h - 1)))
            col = max(0, min(img_w - 1, col))
            row = max(0, min(img_h - 1, row))
            r0 = max(0, row - 2)
            r1 = min(img_h, row + 3)
            c0 = max(0, col - 2)
            c1 = min(img_w, col + 3)
            patch = ortho_arr[r0:r1, c0:c1, :].reshape(-1, 3)
            med_rgb = np.median(patch, axis=0)
            r_val, g_val, b_val = float(med_rgb[0]), float(med_rgb[1]), float(med_rgb[2])
            spread = max(r_val, g_val, b_val) - min(r_val, g_val, b_val)
            mean_val = (r_val + g_val + b_val) / 3.0
            if spread < 18.0 and 110.0 < mean_val < 195.0:
                style = "industrial_slate"
            elif r_val > b_val + 16.0:
                style = "terracotta_warm"
            else:
                style = "canarian_white"
        else:
            bid = str(item.get("id") or idx)
            digest = sum(ord(ch) for ch in bid) + idx
            style = "terracotta_warm" if (digest % 3 == 0) else "canarian_white"

        item["style"] = style
        styled.append(item)

    return styled


def fetch_osm_scenery(
    points: Sequence[Any],
    roundabouts: Sequence[dict[str, Any]] | None,
    origin_ll: dict[str, Any],
    terrain_sampler: Callable[[float, float], float] | None = None,
    road_width: float = 7.0,
    shoulder_width: float = 2.5,
    offline_demo: bool = False,
) -> dict[str, Any]:
    """Fetch real buildings (Catastro ES -> Overpass), trees, and procedural props.

    Returns ``{"buildings", "trees", "guardrails", "chevrons", "street_lamps"}``
    matching Shared Contract V3/V4 (backward-compatible 5-key dict).
    """
    scenery, _ = fetch_scenery_with_source(
        points=points,
        roundabouts=roundabouts,
        origin_ll=origin_ll,
        terrain_sampler=terrain_sampler,
        road_width=road_width,
        shoulder_width=shoulder_width,
        offline_demo=offline_demo,
    )
    return scenery
