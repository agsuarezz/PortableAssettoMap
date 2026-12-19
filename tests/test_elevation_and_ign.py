"""Unit and regression tests for V3 elevation cascade and IGN MDT05 GeoTIFF parsing."""

from __future__ import annotations

import math
import socket
import struct
from typing import Any

import numpy as np
import pytest
import requests

from backend import gis_pipeline


class _FakeResponse:
    """Minimal mock mimicking requests.Response for JSON and binary endpoints."""

    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        content: bytes = b"",
        status_code: int = 200,
    ) -> None:
        self._payload = payload
        self.content = content
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("No JSON payload attached to fake response")
        return self._payload


def _build_synthetic_int16_geotiff(
    array_north_to_south: np.ndarray,
    west_lon: float,
    north_lat: float,
    scale_x_deg: float,
    scale_y_deg: float,
) -> bytes:
    """Build a valid uncompressed signed int16 GeoTIFF with tags 33550 and 33922."""
    arr = np.asarray(array_north_to_south, dtype="<i2")
    height, width = arr.shape
    pixel_bytes = arr.tobytes()

    num_entries = 12
    ifd_offset = 8
    ifd_size = 2 + num_entries * 12 + 4
    scale_offset = ifd_offset + ifd_size
    tie_offset = scale_offset + 24
    data_offset = tie_offset + 48

    def _entry(tag: int, field_type: int, count: int, value_or_offset: int) -> bytes:
        return struct.pack("<HHII", tag, field_type, count, value_or_offset)

    # Entries MUST be sorted ascending by TIFF tag number.
    entries = [
        _entry(256, 4, 1, width),            # ImageWidth (LONG)
        _entry(257, 4, 1, height),           # ImageLength (LONG)
        _entry(258, 3, 1, 16),               # BitsPerSample (SHORT)
        _entry(259, 3, 1, 1),                # Compression = uncompressed
        _entry(262, 3, 1, 1),                # PhotometricInterpretation = BlackIsZero
        _entry(273, 4, 1, data_offset),      # StripOffsets (LONG)
        _entry(277, 3, 1, 1),                # SamplesPerPixel (SHORT)
        _entry(278, 4, 1, height),           # RowsPerStrip (LONG)
        _entry(279, 4, 1, len(pixel_bytes)), # StripByteCounts (LONG)
        _entry(339, 3, 1, 2),                # SampleFormat = signed integer (int16)
        _entry(33550, 12, 3, scale_offset),  # ModelPixelScaleTag (DOUBLE[3])
        _entry(33922, 12, 6, tie_offset),    # ModelTiepointTag (DOUBLE[6])
    ]

    header = b"II" + struct.pack("<HI", 42, ifd_offset)
    ifd = struct.pack("<H", num_entries) + b"".join(entries) + struct.pack("<I", 0)
    scale_data = struct.pack("<3d", scale_x_deg, scale_y_deg, 0.0)
    tie_data = struct.pack("<6d", 0.0, 0.0, 0.0, west_lon, north_lat, 0.0)
    return header + ifd + scale_data + tie_data + pixel_bytes


def _eval_mdt_sampler(sampler: Any, lat: float, lon: float) -> float:
    """Evaluate an MDT sampler across standard callable conventions."""
    if hasattr(sampler, "sample") and callable(sampler.sample):
        return float(sampler.sample(lat, lon))
    try:
        val = sampler(lat, lon)
        return float(np.asarray(val).reshape(-1)[0])
    except TypeError:
        val = sampler([[lat, lon]])
        return float(np.asarray(val).reshape(-1)[0])


class TestIsInSpainOrCanaries:
    @pytest.mark.parametrize(
        "name,lat,lon,expected",
        [
            ("Gran Canaria", 27.911037, -15.405578, True),
            ("Tenerife", 28.2723, -16.6425, True),
            ("Madrid", 40.4168, -3.7038, True),
            ("Mallorca", 39.6953, 3.0176, True),
            ("Paris", 48.8566, 2.3522, False),
            ("New York", 40.7128, -74.0060, False),
        ],
    )
    def test_bounding_boxes(
        self, name: str, lat: float, lon: float, expected: bool
    ) -> None:
        result = gis_pipeline.is_in_spain_or_canaries(lat, lon)
        assert result is expected, f"{name} ({lat}, {lon}) expected {expected}, got {result}"


class TestFetchIgnMdt05Grid:
    def test_parses_synthetic_int16_geotiff_bilinear_and_nodata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        west_lon = -15.410
        north_lat = 27.915
        sx = 0.0001
        sy = 0.0001
        rows, cols = 10, 10
        south_lat = north_lat - (rows - 1) * sy
        east_lon = west_lon + (cols - 1) * sx

        grid = np.zeros((rows, cols), dtype=np.int16)
        for r in range(rows):
            for c in range(cols):
                grid[r, c] = 100 + 2 * r + 3 * c
        # Inject signed int16 nodata cells in the interior.
        grid[4, 4] = -32768
        grid[5, 5] = -9999

        tiff_bytes = _build_synthetic_int16_geotiff(
            array_north_to_south=grid,
            west_lon=west_lon,
            north_lat=north_lat,
            scale_x_deg=sx,
            scale_y_deg=sy,
        )

        requested_calls: list[str] = []

        def fake_get(url: str, *args, **kwargs):
            params = kwargs.get("params") or {}
            requested_calls.append(f"{url} {params}")
            return _FakeResponse(content=tiff_bytes, status_code=200)

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_get)

        sampler = gis_pipeline.fetch_ign_mdt05_grid(
            south=south_lat,
            north=north_lat,
            west=west_lon,
            east=east_lon,
            timeout=10.0,
        )
        assert sampler is not None, "Expected valid sampler from synthetic IGN MDT05 GeoTIFF"
        assert requested_calls, "Expected WCS HTTP GET request"
        assert any("Elevacion4258_5" in c for c in requested_calls)

        # Bilinear midpoint away from nodata: row=1.5, col=2.5 -> 100 + 3.0 + 7.5 = 110.5
        mid_lat = north_lat - 1.5 * sy
        mid_lon = west_lon + 2.5 * sx
        mid_elev = _eval_mdt_sampler(sampler, mid_lat, mid_lon)
        assert mid_elev == pytest.approx(110.5, abs=0.25)

        # Nodata cell (4, 4) should be filled with a finite plausible elevation (~120 m).
        nd_lat = north_lat - 4 * sy
        nd_lon = west_lon + 4 * sx
        nd_elev = _eval_mdt_sampler(sampler, nd_lat, nd_lon)
        assert math.isfinite(nd_elev), f"Nodata cell returned non-finite elevation: {nd_elev}"
        assert nd_elev > 0.0 and nd_elev < 500.0, (
            f"Nodata sentinel leaked into sampled elevation: {nd_elev}"
        )
        assert nd_elev == pytest.approx(120.0, abs=15.0)

    def test_returns_none_on_network_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail_get(url: str, *args, **kwargs):
            raise requests.RequestException("WCS offline")

        monkeypatch.setattr(gis_pipeline.requests, "get", fail_get)
        sampler = gis_pipeline.fetch_ign_mdt05_grid(27.90, 27.92, -15.42, -15.40, timeout=5.0)
        assert sampler is None


class TestFetchElevationsDetailedCascade:
    def test_offline_demo_makes_no_network_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden in offline_demo=True")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        pts = [(27.9110, -15.4055), (27.9120, -15.4045), (27.9130, -15.4035)]
        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=True
        )
        assert len(elevs) == len(pts)
        assert used_fallback is False
        assert source == "offline_demo"

    def test_cascade_ign_mdt05(self, monkeypatch: pytest.MonkeyPatch) -> None:
        west_lon, north_lat, sx, sy = -15.410, 27.916, 0.001, 0.001
        arr = np.full((6, 6), 42, dtype=np.int16)
        tiff_bytes = _build_synthetic_int16_geotiff(arr, west_lon, north_lat, sx, sy)

        monkeypatch.setattr(
            gis_pipeline.requests,
            "get",
            lambda url, *a, **kw: _FakeResponse(content=tiff_bytes, status_code=200),
        )
        sampler = gis_pipeline.fetch_ign_mdt05_grid(
            north_lat - 5 * sy, north_lat, west_lon, west_lon + 5 * sx
        )
        assert sampler is not None

        pts = [(27.912, -15.408), (27.913, -15.407), (27.914, -15.406)]
        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=False, mdt_sampler=sampler
        )
        assert used_fallback is False
        assert source == "ign_mdt05"
        assert len(elevs) == len(pts)
        assert all(v == pytest.approx(42.0, abs=0.5) for v in elevs)

    def test_cascade_eudem25m(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pts = [(48.8566, 2.3522), (48.8576, 2.3532), (48.8586, 2.3542)]
        monkeypatch.setattr(gis_pipeline, "fetch_ign_mdt05_grid", lambda *a, **kw: None)

        def fake_get(url: str, *args, **kwargs):
            if "eudem25m" in str(url):
                return _FakeResponse(
                    payload={
                        "status": "OK",
                        "results": [
                            {"elevation": 35.0},
                            {"elevation": 36.5},
                            {"elevation": 38.0},
                        ],
                    }
                )
            raise AssertionError(f"Unexpected fallback call to {url}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_get)

        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=False
        )
        assert used_fallback is False
        assert source == "eudem25m"
        assert elevs == [pytest.approx(35.0), pytest.approx(36.5), pytest.approx(38.0)]

    def test_cascade_open_meteo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pts = [(48.8566, 2.3522), (48.8576, 2.3532)]
        monkeypatch.setattr(gis_pipeline, "fetch_ign_mdt05_grid", lambda *a, **kw: None)

        def fake_get(url: str, *args, **kwargs):
            u = str(url)
            if "eudem25m" in u:
                return _FakeResponse(status_code=503)
            if "open-meteo" in u:
                return _FakeResponse(payload={"elevation": [50.0, 52.0]})
            raise AssertionError(f"Unexpected call to {url}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_get)

        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=False
        )
        assert used_fallback is False
        assert source == "open_meteo"
        assert elevs == [pytest.approx(50.0), pytest.approx(52.0)]

    def test_cascade_open_elevation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pts = [(48.8566, 2.3522), (48.8576, 2.3532)]
        monkeypatch.setattr(gis_pipeline, "fetch_ign_mdt05_grid", lambda *a, **kw: None)

        def fake_get(url: str, *args, **kwargs):
            return _FakeResponse(status_code=500)

        def fake_post(url: str, *args, **kwargs):
            if "open-elevation" in str(url):
                return _FakeResponse(
                    payload={"results": [{"elevation": 61.0}, {"elevation": 64.0}]}
                )
            raise AssertionError(f"Unexpected POST to {url}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_get)
        monkeypatch.setattr(gis_pipeline.requests, "post", fake_post)

        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=False
        )
        assert used_fallback is False
        assert source == "open_elevation"
        assert elevs == [pytest.approx(61.0), pytest.approx(64.0)]

    def test_cascade_fallback_when_all_providers_fail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pts = [(48.8566, 2.3522), (48.8576, 2.3532), (48.8586, 2.3542)]
        monkeypatch.setattr(gis_pipeline, "fetch_ign_mdt05_grid", lambda *a, **kw: None)

        def fail(*args, **kwargs):
            raise requests.RequestException("Network unavailable")

        monkeypatch.setattr(gis_pipeline.requests, "get", fail)
        monkeypatch.setattr(gis_pipeline.requests, "post", fail)

        elevs, used_fallback, source = gis_pipeline.fetch_elevations_detailed(
            pts, offline_demo=False
        )
        assert used_fallback is True
        assert source == "fallback"
        assert len(elevs) == len(pts)
        assert all(math.isfinite(v) for v in elevs)


class TestGranCanariaSixRoundaboutRegression:
    def test_six_roundabout_coastal_profile_has_no_grade_spikes_and_uniform_spacing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test mimicking Gran Canaria coastal corridor with 6 roundabouts."""
        origin_lat, origin_lon = 27.911037, -15.405578
        meters_per_deg_lat = 111194.9266
        meters_per_deg_lon = meters_per_deg_lat * math.cos(math.radians(origin_lat))

        # Build ~3.6 km corridor along an approximate coastal bearing with 6 roundabouts.
        total_len_m = 3600.0
        rb_stations = [400.0, 950.0, 1500.0, 2100.0, 2700.0, 3250.0]
        rb_radii = [15.0, 18.0, 14.0, 16.0, 17.0, 15.0]

        def _xy_to_ll(x_m: float, y_m: float) -> tuple[float, float]:
            return origin_lat + y_m / meters_per_deg_lat, origin_lon + x_m / meters_per_deg_lon

        # Construct realistic irregular OSRM-like vertices (dense arcs around roundabouts,
        # sparser straight segments between them).
        xy_vertices: list[tuple[float, float]] = []
        roundabouts_input: list[dict[str, Any]] = []
        s_cursor = 0.0
        for idx, (s_rb, radius) in enumerate(zip(rb_stations, rb_radii)):
            # Straight approach with ~35 m spacing
            while s_cursor < s_rb - radius - 8.0:
                y_off = 22.0 * math.sin(s_cursor / 420.0)
                xy_vertices.append((s_cursor, y_off))
                s_cursor += 35.0
            cx = s_rb
            cy = 22.0 * math.sin(s_rb / 420.0)
            # Tight roundabout arc with irregular ~3-6 m vertices
            for deg in (180, 155, 130, 100, 75, 50, 25, 0):
                ang = math.radians(deg)
                xy_vertices.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
            rb_lat, rb_lon = _xy_to_ll(cx, cy)
            ring_latlon = [
                {
                    "lat": _xy_to_ll(
                        cx + radius * math.cos(2.0 * math.pi * k / 24),
                        cy + radius * math.sin(2.0 * math.pi * k / 24),
                    )[0],
                    "lon": _xy_to_ll(
                        cx + radius * math.cos(2.0 * math.pi * k / 24),
                        cy + radius * math.sin(2.0 * math.pi * k / 24),
                    )[1],
                }
                for k in range(24)
            ]
            roundabouts_input.append(
                {
                    "id": f"rb_{idx}",
                    "name": f"Rotonda {idx + 1}",
                    "lat": rb_lat,
                    "lon": rb_lon,
                    "radius_m": radius,
                    "ring_latlon": ring_latlon,
                }
            )
            s_cursor = s_rb + radius + 12.0

        while s_cursor <= total_len_m:
            y_off = 22.0 * math.sin(s_cursor / 420.0)
            xy_vertices.append((s_cursor, y_off))
            s_cursor += 35.0

        latlon_points = [_xy_to_ll(x, y) for x, y in xy_vertices]

        # Deterministic slightly noisy coastal DEM (~2.8% average slope + undulating noise).
        def noisy_coastal_elevation(lat: float, lon: float) -> float:
            x_m = (lon - origin_lon) * meters_per_deg_lon
            y_m = (lat - origin_lat) * meters_per_deg_lat
            base = 18.0 + 0.028 * x_m + 3.5 * math.sin(x_m / 360.0)
            # Small DEM jitter that previously triggered CubicSpline / roundabout spikes.
            noise = 1.4 * math.sin(x_m * 0.13 + y_m * 0.07) + 0.8 * math.cos(x_m * 0.29)
            return base + noise

        # Build a synthetic MDT05 GeoTIFF covering the corridor so the full IGN path is exercised.
        lats = [p[0] for p in latlon_points]
        lons = [p[1] for p in latlon_points]
        west_lon = min(lons) - 0.002
        east_lon = max(lons) + 0.002
        south_lat = min(lats) - 0.002
        north_lat = max(lats) + 0.002
        cols, rows = 96, 40
        sx = (east_lon - west_lon) / (cols - 1)
        sy = (north_lat - south_lat) / (rows - 1)
        dem = np.zeros((rows, cols), dtype=np.int16)
        for r in range(rows):
            lat = north_lat - r * sy
            for c in range(cols):
                lon = west_lon + c * sx
                dem[r, c] = round(noisy_coastal_elevation(lat, lon))
        tiff_bytes = _build_synthetic_int16_geotiff(dem, west_lon, north_lat, sx, sy)

        def fake_get(url: str, *args, **kwargs):
            full = f"{url} {kwargs.get('params') or ''}"
            if "wcs-inspire/mdt" in full or "Elevacion4258_5" in full:
                return _FakeResponse(content=tiff_bytes, status_code=200)
            raise AssertionError(f"Unexpected HTTP GET in regression test: {full}")

        def fake_post(url: str, *args, **kwargs):
            raise AssertionError(f"Unexpected HTTP POST in regression test: {url}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_get)
        monkeypatch.setattr(gis_pipeline.requests, "post", fake_post)

        # Also provide fallback mock in case fetch_elevations_detailed is called with raw points.
        spec = gis_pipeline.build_track_spec(
            name="Gran Canaria 6 Rotondas Regression",
            routed_points=latlon_points,
            roundabouts=roundabouts_input,
            road_width=7.5,
            elevation_smoothing=0.5,
            snap_to_road=True,
            offline_demo=False,
            include_scenery=False,
            include_ortho=False,
        )

        assert spec["elevation_source"] == "ign_mdt05"
        assert spec["stats"]["roundabout_count"] == 6
        assert len(spec["roundabouts"]) == 6

        max_grade_pct = float(spec["stats"]["max_grade_pct"])
        assert max_grade_pct < 12.0, (
            f"Grade spike detected on 6-roundabout coastal profile: max_grade_pct={max_grade_pct:.2f}%"
        )

        pts = spec["points"]
        assert len(pts) > 500
        # Horizontal step spacing must be uniform ~5 m (no 2.1 m collapses).
        horiz_steps = [
            math.hypot(pts[i]["x"] - pts[i - 1]["x"], pts[i]["y"] - pts[i - 1]["y"])
            for i in range(1, len(pts))
        ]
        mean_ds = sum(horiz_steps) / len(horiz_steps)
        assert mean_ds == pytest.approx(5.0, abs=0.5)
        max_dev_ratio = max(abs(ds - mean_ds) / mean_ds for ds in horiz_steps)
        assert max_dev_ratio < 0.08, (
            f"Non-uniform spacing detected: mean={mean_ds:.3f} m, "
            f"min={min(horiz_steps):.3f} m, max={max(horiz_steps):.3f} m, "
            f"max_dev_ratio={max_dev_ratio:.4f}"
        )

        for pt in pts:
            assert math.isfinite(pt["x"])
            assert math.isfinite(pt["y"])
            assert math.isfinite(pt["z"])
            assert math.isfinite(pt["distance"])
            assert math.isfinite(pt["heading"])
            assert math.isfinite(pt["grade"])
