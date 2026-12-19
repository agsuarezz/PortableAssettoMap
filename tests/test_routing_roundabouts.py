"""Unit and API tests for road-snapped routing and roundabout detection (v2)."""

from __future__ import annotations

import math
import socket
from typing import Any

import pytest
import requests
from fastapi.testclient import TestClient

from backend import gis_pipeline
from backend import main as backend_main
from backend.gis_pipeline import build_track_spec, preview_route


class _FakeResponse:
    """Minimal mock mimicking requests.Response for JSON endpoints."""

    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


def _extract_latlon(pt: Any) -> tuple[float, float]:
    if isinstance(pt, dict):
        return float(pt["lat"]), float(pt["lon"])
    return float(pt[0]), float(pt[1])


@pytest.fixture
def api_client() -> TestClient:
    return TestClient(backend_main.app)


class TestPreviewRouteOfflineAndDirect:
    def test_preview_route_offline_demo_has_roundabout_and_no_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden when offline_demo=True")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        result = preview_route([], snap_to_road=True, offline_demo=True)

        for key in (
            "geometry",
            "distance_m",
            "snapped",
            "routing_source",
            "roundabouts",
            "features",
            "suggested_road_width",
        ):
            assert key in result, f"Missing preview_route key: {key!r}"

        assert result["routing_source"] == "offline_demo"
        assert len(result["roundabouts"]) >= 1
        assert result["distance_m"] > 0.0
        assert len(result["geometry"]) >= 2
        assert result["suggested_road_width"] > 0.0

    def test_preview_route_snap_false_returns_direct_without_roundabouts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access should not happen when snap_to_road=False")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        waypoints = [(40.7850, -4.0010), (40.7880, -3.9970)]
        result = preview_route(waypoints, snap_to_road=False, offline_demo=False)

        assert result["routing_source"] == "direct"
        assert result["snapped"] is False
        assert result["roundabouts"] == []
        assert result["distance_m"] > 0.0
        assert len(result["geometry"]) == 2


class TestPreviewRouteMockedOSRMAndOverpass:
    def test_osrm_lon_lat_order_and_overpass_roundabout_matching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wp1 = (40.7850, -4.0010)
        wp2 = (40.7875, -3.9985)
        rb_lat, rb_lon = 40.78625, -3.99975
        radius_deg_lat = 15.0 / 111194.9266
        radius_deg_lon = radius_deg_lat / math.cos(math.radians(rb_lat))

        # Curved road geometry (lon, lat order as required by GeoJSON / OSRM).
        curved_coords = [
            [wp1[1], wp1[0]],
            [-4.0005, 40.7855],
            [-4.0000, 40.7859],
            [rb_lon - radius_deg_lon, rb_lat],
            [rb_lon, rb_lat + radius_deg_lat],
            [rb_lon + radius_deg_lon, rb_lat],
            [-3.9992, 40.7869],
            [wp2[1], wp2[0]],
        ]

        osrm_payload = {
            "code": "Ok",
            "routes": [
                {
                    "distance": 420.5,
                    "geometry": {
                        "type": "LineString",
                        "coordinates": curved_coords,
                    },
                    "legs": [{"steps": []}],
                }
            ],
        }

        ring_count = 16
        rb_geom = [
            {
                "lat": rb_lat + radius_deg_lat * math.sin(2.0 * math.pi * i / ring_count),
                "lon": rb_lon + radius_deg_lon * math.cos(2.0 * math.pi * i / ring_count),
            }
            for i in range(ring_count + 1)
        ]
        overpass_payload = {
            "elements": [
                {
                    "type": "way",
                    "id": 999001,
                    "tags": {"junction": "roundabout", "highway": "secondary"},
                    "geometry": rb_geom,
                }
            ]
        }

        osrm_urls_seen: list[str] = []
        overpass_called = False

        def fake_request(url: str, *args, **kwargs):
            nonlocal overpass_called
            url_str = str(url)
            if "osrm" in url_str.lower() or "/route/v1/" in url_str:
                osrm_urls_seen.append(url_str)
                return _FakeResponse(osrm_payload)
            if "overpass" in url_str.lower():
                overpass_called = True
                return _FakeResponse(overpass_payload)
            raise AssertionError(f"Unexpected URL requested: {url_str}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_request)
        monkeypatch.setattr(gis_pipeline.requests, "post", fake_request)

        result = preview_route([wp1, wp2], snap_to_road=True, offline_demo=False)

        assert osrm_urls_seen, "Expected OSRM endpoint to be called"
        osrm_url = osrm_urls_seen[0]
        # Verify lon,lat ordering in the OSRM request URL (NOT lat,lon).
        # Extract coordinate pairs after '/driving/' so decimal formatting (e.g. .6f) matches numerically.
        assert "/driving/" in osrm_url, f"Unexpected OSRM URL format: {osrm_url}"
        coord_part = osrm_url.split("/driving/", 1)[1].split("?", 1)[0]
        url_pairs = [
            tuple(float(v) for v in pair.split(","))
            for pair in coord_part.split(";")
        ]
        assert len(url_pairs) == 2, f"Expected 2 coordinate pairs in OSRM URL: {osrm_url}"
        assert url_pairs[0][0] == pytest.approx(wp1[1], abs=1e-6), f"Expected lon first in {osrm_url}"
        assert url_pairs[0][1] == pytest.approx(wp1[0], abs=1e-6), f"Expected lat second in {osrm_url}"
        assert url_pairs[1][0] == pytest.approx(wp2[1], abs=1e-6), f"Expected lon first in {osrm_url}"
        assert url_pairs[1][1] == pytest.approx(wp2[0], abs=1e-6), f"Expected lat second in {osrm_url}"

        assert overpass_called, "Expected Overpass API to be queried for roundabouts"
        assert result["snapped"] is True
        assert result["distance_m"] > 0.0
        assert len(result["geometry"]) == len(curved_coords)

        first_lat, first_lon = _extract_latlon(result["geometry"][0])
        assert first_lat == pytest.approx(wp1[0], abs=1e-4)
        assert first_lon == pytest.approx(wp1[1], abs=1e-4)

        assert len(result["roundabouts"]) >= 1
        rb = result["roundabouts"][0]
        assert float(rb["radius_m"]) == pytest.approx(15.0, abs=4.0)
        if "lat" in rb and "lon" in rb:
            assert float(rb["lat"]) == pytest.approx(rb_lat, abs=0.0003)
            assert float(rb["lon"]) == pytest.approx(rb_lon, abs=0.0003)

    def test_osrm_roundabout_step_circle_fit_fallback_when_overpass_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wp1 = (40.7850, -4.0010)
        wp2 = (40.7875, -3.9985)
        rb_lat, rb_lon = 40.78625, -3.99975
        radius_m = 14.0
        r_lat = radius_m / 111194.9266
        r_lon = r_lat / math.cos(math.radians(rb_lat))

        arc_coords = [
            [
                rb_lon + r_lon * math.cos(angle),
                rb_lat + r_lat * math.sin(angle),
            ]
            for angle in (
                math.radians(deg) for deg in range(180, -1, -18)
            )
        ]

        osrm_payload = {
            "code": "Ok",
            "routes": [
                {
                    "distance": 410.0,
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[wp1[1], wp1[0]], *arc_coords, [wp2[1], wp2[0]]],
                    },
                    "legs": [
                        {
                            "steps": [
                                {
                                    "maneuver": {
                                        "type": "depart",
                                        "location": [wp1[1], wp1[0]],
                                    },
                                    "geometry": {
                                        "type": "LineString",
                                        "coordinates": [[wp1[1], wp1[0]], arc_coords[0]],
                                    },
                                },
                                {
                                    "maneuver": {
                                        "type": "roundabout",
                                        "location": [arc_coords[0][0], arc_coords[0][1]],
                                    },
                                    "geometry": {
                                        "type": "LineString",
                                        "coordinates": arc_coords,
                                    },
                                },
                                {
                                    "maneuver": {
                                        "type": "arrive",
                                        "location": [wp2[1], wp2[0]],
                                    },
                                    "geometry": {
                                        "type": "LineString",
                                        "coordinates": [arc_coords[-1], [wp2[1], wp2[0]]],
                                    },
                                },
                            ]
                        }
                    ],
                }
            ],
        }

        def fake_request(url: str, *args, **kwargs):
            url_str = str(url)
            if "osrm" in url_str.lower() or "/route/v1/" in url_str:
                return _FakeResponse(osrm_payload)
            if "overpass" in url_str.lower():
                raise requests.RequestException("Overpass temporarily unavailable")
            raise AssertionError(f"Unexpected URL requested: {url_str}")

        monkeypatch.setattr(gis_pipeline.requests, "get", fake_request)
        monkeypatch.setattr(gis_pipeline.requests, "post", fake_request)

        result = preview_route([wp1, wp2], snap_to_road=True, offline_demo=False)

        assert result["snapped"] is True
        assert result["distance_m"] > 0.0
        assert len(result["roundabouts"]) >= 1
        rb = result["roundabouts"][0]
        assert 5.0 <= float(rb["radius_m"]) <= 60.0
        if "lat" in rb and "lon" in rb:
            assert float(rb["lat"]) == pytest.approx(rb_lat, abs=0.0004)
            assert float(rb["lon"]) == pytest.approx(rb_lon, abs=0.0004)


class TestBuildTrackSpecV2Roundabouts:
    def test_build_track_spec_offline_demo_includes_enu_roundabouts_and_uniform_spacing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden in offline_demo=True mode")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        spec = build_track_spec(
            name="Puerto Rotonda Offline",
            points=[],
            road_width=7.0,
            elevation_smoothing=0.5,
            offline_demo=True,
        )

        assert "routing_source" in spec
        assert spec["routing_source"] == "offline_demo"
        assert "roundabouts" in spec
        roundabouts = spec["roundabouts"]
        assert len(roundabouts) >= 1
        assert spec["stats"]["roundabout_count"] == len(roundabouts)

        for rb in roundabouts:
            for key in (
                "center_x",
                "center_y",
                "z",
                "radius",
                "inner_radius",
                "outer_radius",
                "ring_points",
            ):
                assert key in rb, f"Missing roundabout key {key!r}: {rb}"
            assert math.isfinite(float(rb["center_x"]))
            assert math.isfinite(float(rb["center_y"]))
            assert math.isfinite(float(rb["z"]))
            assert float(rb["inner_radius"]) < float(rb["radius"]) < float(rb["outer_radius"])
            assert len(rb["ring_points"]) >= 8
            for rp in rb["ring_points"]:
                assert math.isfinite(float(rp["x"]))
                assert math.isfinite(float(rp["y"]))
                assert math.isfinite(float(rp["z"]))

        # Verify uniform point spacing
        points = spec["points"]
        step_distances = [
            points[i]["distance"] - points[i - 1]["distance"]
            for i in range(1, len(points))
        ]
        mean_ds = sum(step_distances) / len(step_distances)
        max_dev_ratio = max(abs(ds - mean_ds) / mean_ds for ds in step_distances)
        assert max_dev_ratio < 0.15, f"Spacing is not uniform: mean={mean_ds}, max_dev_ratio={max_dev_ratio}"


class TestRoutePreviewEndpoint:
    def test_route_preview_offline_demo_returns_200(self, api_client: TestClient) -> None:
        resp = api_client.post(
            "/route/preview",
            json={"waypoints": [], "snap_to_road": True, "offline_demo": True},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["routing_source"] == "offline_demo"
        assert data["distance_m"] > 0.0
        assert len(data["roundabouts"]) >= 1
        assert len(data["geometry"]) >= 2

    def test_route_preview_direct_returns_200(
        self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access should not happen when snap_to_road=False")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        resp = api_client.post(
            "/route/preview",
            json={
                "waypoints": [
                    {"lat": 40.7850, "lon": -4.0010},
                    {"lat": 40.7880, "lon": -3.9970},
                ],
                "snap_to_road": False,
                "offline_demo": False,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["routing_source"] == "direct"
        assert data["snapped"] is False
        assert data["roundabouts"] == []
        assert data["distance_m"] > 0.0

    @pytest.mark.parametrize(
        "waypoints",
        [
            [],
            [{"lat": 40.7850, "lon": -4.0010}],
        ],
    )
    def test_route_preview_fewer_than_two_points_returns_422(
        self, api_client: TestClient, waypoints: list[dict[str, float]]
    ) -> None:
        resp = api_client.post(
            "/route/preview",
            json={"waypoints": waypoints, "snap_to_road": True, "offline_demo": False},
        )
        assert resp.status_code == 422, f"Expected 422 for waypoints={waypoints}, got {resp.status_code}: {resp.text}"
