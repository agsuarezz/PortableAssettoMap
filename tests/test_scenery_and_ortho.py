"""Unit tests for backend.scenery_pipeline (terrain grid, IGN PNOA ortho, OSM scenery)."""

from __future__ import annotations

import io
import math
import socket
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import requests
from PIL import Image

from backend import scenery_pipeline


class _FakeResponse:
    """Minimal mock mimicking requests.Response for JSON and image tiles."""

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


def _make_curved_points(count: int = 60, step_m: float = 5.0) -> list[dict[str, float]]:
    """Create a deterministic curved ENU centerline strong enough for guardrails & chevrons."""
    points: list[dict[str, float]] = []
    x, y, dist = 0.0, 0.0, 0.0
    for i in range(count):
        if i > 0:
            # S-bend with curvature |k| > 0.02 rad/m on peaks.
            ang = 0.75 * math.sin(i * 0.16)
            x += step_m * math.cos(ang)
            y += step_m * math.sin(ang)
            dist += step_m
        heading = 0.75 * math.sin(i * 0.16)
        points.append(
            {
                "x": round(x, 4),
                "y": round(y, 4),
                "z": round(0.03 * dist, 4),
                "distance": round(dist, 4),
                "heading": round(heading, 6),
                "grade": 0.03,
            }
        )
    return points


def _make_roundabout(cx: float, cy: float, z: float, radius: float = 14.0) -> dict[str, Any]:
    return {
        "id": "roundabout_0",
        "name": "Rotonda Test",
        "center_x": cx,
        "center_y": cy,
        "z": z,
        "radius": radius,
        "road_width": 7.5,
        "inner_radius": radius - 3.75,
        "outer_radius": radius + 3.75,
        "ring_points": [
            {
                "x": cx + radius * math.cos(2.0 * math.pi * k / 16),
                "y": cy + radius * math.sin(2.0 * math.pi * k / 16),
                "z": z,
            }
            for k in range(16)
        ],
    }


def _assert_valid_rgb_png(path: Path, max_dim: int | None = None) -> tuple[int, int]:
    assert path.is_file(), f"Expected PNG file at {path}"
    with Image.open(path) as img:
        img.verify()
    with Image.open(path) as img:
        assert img.format == "PNG", f"Expected PNG format, got {img.format}"
        assert img.mode == "RGB", f"Expected RGB mode, got {img.mode}"
        assert img.width > 0 and img.height > 0
        if max_dim is not None:
            assert img.width <= max_dim and img.height <= max_dim
        return img.width, img.height


class TestBuildTerrainGrid:
    def test_offline_synthetic_terrain_grid_schema(self) -> None:
        pts = _make_curved_points(40, 6.0)
        origin_ll = {"lat": 40.7850, "lon": -4.0010, "elevation": 1200.0}

        grid = scenery_pipeline.build_terrain_grid(
            points=pts,
            origin_ll=origin_ll,
            margin_m=150.0,
            max_grid_dim=96,
            mdt_sampler=None,
            offline_demo=True,
        )

        for key in (
            "origin_x",
            "origin_y",
            "width_m",
            "height_m",
            "cols",
            "rows",
            "elevations",
            "ortho_image_path",
        ):
            assert key in grid, f"Missing terrain_grid key: {key!r}"

        cols = int(grid["cols"])
        rows = int(grid["rows"])
        assert 2 <= cols <= 96
        assert 2 <= rows <= 96
        assert grid["width_m"] > 250.0
        assert grid["height_m"] > 250.0
        assert grid["ortho_image_path"] is None

        elevs = grid["elevations"]
        assert len(elevs) == rows
        for row in elevs:
            assert len(row) == cols
            for val in row:
                assert math.isfinite(float(val))

        xs = [p["x"] for p in pts]
        ys = [p["y"] for p in pts]
        assert grid["origin_x"] <= min(xs) - 140.0
        assert grid["origin_x"] + grid["width_m"] >= max(xs) + 140.0
        assert grid["origin_y"] <= min(ys) - 140.0
        assert grid["origin_y"] + grid["height_m"] >= max(ys) + 140.0

    def test_terrain_grid_uses_mocked_mdt_sampler_with_north_ascending(self) -> None:
        pts = _make_curved_points(20, 8.0)
        origin_ll = {"lat": 27.911037, "lon": -15.405578, "elevation": 100.0}

        def linear_north_sampler(lat: float, lon: float) -> float:
            # Increases by 1000 m per degree North -> strictly higher at north row.
            return 100.0 + (lat - origin_ll["lat"]) * 1000.0

        grid = scenery_pipeline.build_terrain_grid(
            points=pts,
            origin_ll=origin_ll,
            margin_m=100.0,
            max_grid_dim=32,
            mdt_sampler=linear_north_sampler,
            offline_demo=False,
        )

        elevs = np.asarray(grid["elevations"], dtype=float)
        # Row 0 is south (origin_y), row -1 is north (origin_y + height_m).
        assert np.mean(elevs[-1, :]) > np.mean(elevs[0, :]), (
            "Expected north row (row=-1) to have higher elevation than south row (row=0)"
        )
        # Relative elevation at origin latitude should be ~0 m.
        assert np.min(elevs) < 0.0 < np.max(elevs)


class TestPnoaWmtsAndOrthoimage:
    def test_build_pnoa_wmts_url_contains_required_tokens(self) -> None:
        concrete_url = scenery_pipeline.build_pnoa_wmts_url(16, 29972, 27503)
        for token in (
            "ign.es/wmts/pnoa-ma",
            "GoogleMapsCompatible",
            "OI.OrthoimageCoverage",
            "TILEMATRIX=16",
            "TILEROW=27503",
            "TILECOL=29972",
        ):
            assert token in concrete_url, f"Missing {token!r} in PNOA WMTS URL: {concrete_url}"

        template_url = scenery_pipeline.PNOA_WMTS_URL_TEMPLATE
        for placeholder in ("{z}", "{y}", "{x}"):
            assert placeholder in template_url, (
                f"Expected placeholder {placeholder!r} in PNOA WMTS template: {template_url}"
            )

    def test_fetch_terrain_orthoimage_offline_procedural_png(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden when offline_demo=True")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(scenery_pipeline.requests, "get", forbid_network)

        pts = _make_curved_points(20, 8.0)
        origin_ll = {"lat": 40.7850, "lon": -4.0010, "elevation": 1200.0}
        grid = scenery_pipeline.build_terrain_grid(
            pts, origin_ll, margin_m=120.0, max_grid_dim=24, offline_demo=True
        )
        out_png = tmp_path / "terrain_ortho_offline.png"

        source = scenery_pipeline.fetch_terrain_orthoimage(
            grid, origin_ll, out_png, offline_demo=True
        )
        assert source == "procedural"
        _assert_valid_rgb_png(out_png)

    def test_fetch_terrain_orthoimage_mocked_ign_pnoa_stitching(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin_ll = {"lat": 27.911037, "lon": -15.405578, "elevation": 40.0}
        pts = _make_curved_points(18, 10.0)
        grid = scenery_pipeline.build_terrain_grid(
            pts, origin_ll, margin_m=120.0, max_grid_dim=24, offline_demo=True
        )

        # Create a small valid 256x256 JPEG tile payload.
        buf = io.BytesIO()
        Image.new("RGB", (256, 256), color=(112, 134, 96)).save(buf, format="JPEG")
        tile_jpeg = buf.getvalue()

        pnoa_hits: list[str] = []

        def fake_get(url: str, *args, **kwargs):
            u = str(url)
            if "ign.es/wmts/pnoa-ma" in u:
                pnoa_hits.append(u)
                return _FakeResponse(content=tile_jpeg, status_code=200)
            raise AssertionError(f"Unexpected tile URL requested: {u}")

        monkeypatch.setattr(scenery_pipeline.requests, "get", fake_get)

        out_png = tmp_path / "terrain_ortho_pnoa.png"
        source = scenery_pipeline.fetch_terrain_orthoimage(
            grid, origin_ll, out_png, offline_demo=False
        )
        assert source == "ign_pnoa"
        assert pnoa_hits, "Expected IGN PNOA WMTS tile requests"
        _assert_valid_rgb_png(out_png, max_dim=1536)


class TestFetchOsmScenery:
    def test_offline_scenery_is_deterministic_with_infrastructure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden when offline_demo=True")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(scenery_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(scenery_pipeline.requests, "post", forbid_network)

        pts = _make_curved_points(60, 5.0)
        mid = pts[len(pts) // 2]
        roundabouts = [_make_roundabout(mid["x"], mid["y"], mid["z"], radius=14.0)]
        origin_ll = {"lat": 40.7850, "lon": -4.0010, "elevation": 1200.0}

        s1 = scenery_pipeline.fetch_osm_scenery(
            points=pts,
            roundabouts=roundabouts,
            origin_ll=origin_ll,
            road_width=7.0,
            shoulder_width=2.5,
            offline_demo=True,
        )
        s2 = scenery_pipeline.fetch_osm_scenery(
            points=pts,
            roundabouts=roundabouts,
            origin_ll=origin_ll,
            road_width=7.0,
            shoulder_width=2.5,
            offline_demo=True,
        )
        assert s1 == s2

        for key in ("buildings", "trees", "guardrails", "chevrons", "street_lamps"):
            assert key in s1, f"Missing scenery key {key!r}"

        assert len(s1["trees"]) > 0, "Expected deterministic offline trees"
        assert len(s1["guardrails"]) > 0, "Expected guardrails along curved road"
        assert len(s1["chevrons"]) > 0, "Expected chevrons on sharp curves"
        assert len(s1["street_lamps"]) >= 6, "Expected street lamps around roundabout"

    def test_mocked_overpass_extracts_valid_assets_and_excludes_road_overlaps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin_lat, origin_lon = 40.7850, -4.0010
        m_lat = 111194.9266
        m_lon = m_lat * math.cos(math.radians(origin_lat))

        def _xy_to_ll(x: float, y: float) -> dict[str, float]:
            return {"lat": origin_lat + y / m_lat, "lon": origin_lon + x / m_lon}

        # Simple straight road east along y=0 from x=0 to x=160 with one roundabout at x=80.
        pts = [
            {
                "x": float(i * 5),
                "y": 0.0,
                "z": 0.0,
                "distance": float(i * 5),
                "heading": 0.0,
                "grade": 0.0,
            }
            for i in range(33)
        ]
        rb = _make_roundabout(80.0, 0.0, 0.0, radius=14.0)
        origin_ll = {"lat": origin_lat, "lon": origin_lon, "elevation": 700.0}

        def _rect_geom(cx: float, cy: float, half_w: float = 4.0) -> list[dict[str, float]]:
            return [
                _xy_to_ll(cx - half_w, cy - half_w),
                _xy_to_ll(cx + half_w, cy - half_w),
                _xy_to_ll(cx + half_w, cy + half_w),
                _xy_to_ll(cx - half_w, cy + half_w),
                _xy_to_ll(cx - half_w, cy - half_w),
            ]

        overpass_payload = {
            "elements": [
                # MUST be excluded: sits on road centerline (x=25, y=0)
                {
                    "type": "way",
                    "id": 1001,
                    "tags": {"building": "yes"},
                    "geometry": _rect_geom(25.0, 0.0, 3.0),
                },
                # MUST be excluded: sits inside roundabout (x=80, y=5)
                {
                    "type": "way",
                    "id": 1002,
                    "tags": {"building": "yes"},
                    "geometry": _rect_geom(80.0, 5.0, 3.0),
                },
                # MUST be kept: 35 m north of road (x=30, y=35), 3 levels -> ~9.6 m tall
                {
                    "type": "way",
                    "id": 1003,
                    "tags": {"building": "residential", "building:levels": "3"},
                    "geometry": _rect_geom(30.0, 35.0, 5.0),
                },
                # MUST be excluded: tree on road centerline
                {
                    "type": "node",
                    "id": 2001,
                    "lat": _xy_to_ll(40.0, 0.0)["lat"],
                    "lon": _xy_to_ll(40.0, 0.0)["lon"],
                    "tags": {"natural": "tree"},
                },
                # MUST be kept: tree 28 m north of road
                {
                    "type": "node",
                    "id": 2002,
                    "lat": _xy_to_ll(45.0, 28.0)["lat"],
                    "lon": _xy_to_ll(45.0, 28.0)["lon"],
                    "tags": {"natural": "tree"},
                },
            ]
        }

        overpass_called = False

        def fake_get(url: str, *args, **kwargs):
            # Force live Catastro WFS to return empty/unavailable so this test
            # stays hermetic and exercises the mocked Overpass fallback path.
            return _FakeResponse(content=b"", status_code=503)

        def fake_post(url: str, *args, **kwargs):
            nonlocal overpass_called
            overpass_called = True
            return _FakeResponse(payload=overpass_payload, status_code=200)

        monkeypatch.setattr(scenery_pipeline.requests, "get", fake_get)
        monkeypatch.setattr(scenery_pipeline.requests, "post", fake_post)

        scenery = scenery_pipeline.fetch_osm_scenery(
            points=pts,
            roundabouts=[rb],
            origin_ll=origin_ll,
            road_width=7.0,
            shoulder_width=2.5,
            offline_demo=False,
        )
        assert overpass_called, "Expected Overpass POST query for OSM scenery"

        buildings = scenery["buildings"]
        assert len(buildings) == 1, f"Expected exactly 1 valid building kept, got {buildings}"
        b = buildings[0]
        assert float(b["height_m"]) == pytest.approx(9.6, abs=0.5)

        # Verify no building vertex falls inside road clearance or roundabout clearance.
        road_clear = 7.0 * 0.5 + 2.5 + 4.0
        rb_clear = rb["outer_radius"] + 3.0
        for vx, vy in ((float(v["x"]), float(v["y"])) for v in b["footprint"]):
            assert abs(vy) >= road_clear - 0.1
            assert math.hypot(vx - rb["center_x"], vy - rb["center_y"]) >= rb_clear - 0.1

        # Verify the real OSM tree near (45, 28) survived and the centerline tree at (40, 0) did not.
        trees = scenery["trees"]
        assert any(
            math.hypot(float(t["x"]) - 45.0, float(t["y"]) - 28.0) < 2.0 for t in trees
        ), "Expected kept OSM tree near (45, 28)"
        assert all(
            math.hypot(float(t["x"]) - 40.0, float(t["y"]) - 0.0) > 5.0 for t in trees
        ), "Road centerline tree should have been excluded"
