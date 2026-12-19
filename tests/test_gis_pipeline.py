"""Unit tests for backend.gis_pipeline."""

from __future__ import annotations

import json
import math
import re
import socket
from pathlib import Path

import pytest

from backend import gis_pipeline
from backend.gis_pipeline import (
    DEMO_TOUGE_POINTS,
    build_track_spec,
    project_latlon_to_local_meters,
    save_track_spec,
    slugify_name,
)

SLUG_PATTERN = re.compile(r"^[a-z0-9_]+$")

REQUIRED_CONTRACT_B_KEYS = {
    "version",
    "name",
    "slug",
    "road_width",
    "shoulder_width",
    "terrain_margin",
    "elevation_smoothing",
    "origin",
    "stats",
    "used_fallback",
    "points",
}

REQUIRED_POINT_KEYS = {"x", "y", "z", "distance", "heading", "grade"}
REQUIRED_ORIGIN_KEYS = {"lat", "lon", "elevation"}
REQUIRED_STATS_KEYS = {
    "length_m",
    "min_elevation_m",
    "max_elevation_m",
    "elevation_gain_m",
    "max_grade_pct",
    "point_count",
}


class TestSlugifyName:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Tramo Sierra Ejemplo", "tramo_sierra_ejemplo"),
            ("Puerto de Navacerrada — Ángel", "puerto_de_navacerrada_angel"),
            ("Col du Tourmalet (2115m)!", "col_du_tourmalet_2115m"),
            ("  Múltiples___espacios   y...puntos  ", "multiples_espacios_y_puntos"),
            ("Ñoño & Cía / #42", "nono_cia_42"),
        ],
    )
    def test_slugify_normalizes_accents_spaces_and_punctuation(self, raw: str, expected: str) -> None:
        slug = slugify_name(raw)
        assert slug == expected
        assert SLUG_PATTERN.fullmatch(slug)

    @pytest.mark.parametrize("raw", ["", "   ", "!!!---///", "😀🚗"])
    def test_slugify_fallback_for_empty_or_symbol_only_names(self, raw: str) -> None:
        slug = slugify_name(raw)
        assert len(slug) > 0
        assert SLUG_PATTERN.fullmatch(slug)
        assert slug == "custom_track"


class TestProjectLatLonToLocalMeters:
    def test_origin_is_exact_zero_and_metric_distances_are_accurate(self) -> None:
        lat0, lon0 = 40.7850, -4.0010
        dlat = 0.01  # ~1.112 km North
        dlon = 0.01  # ~0.842 km East at 40.785 deg latitude

        coords = [
            (lat0, lon0),
            (lat0 + dlat, lon0),
            (lat0, lon0 + dlon),
        ]
        xy, origin = project_latlon_to_local_meters(coords)

        assert xy[0] == (0.0, 0.0)
        assert origin["lat"] == pytest.approx(lat0)
        assert origin["lon"] == pytest.approx(lon0)

        # ~111.195 km per degree latitude
        expected_north = 111194.9266 * dlat
        assert xy[1][0] == pytest.approx(0.0, abs=1e-6)
        assert xy[1][1] == pytest.approx(expected_north, rel=0.01)

        # Cosine-adjusted longitude distance
        expected_east = 111194.9266 * dlon * math.cos(math.radians(lat0))
        assert xy[2][0] == pytest.approx(expected_east, rel=0.01)
        assert xy[2][1] == pytest.approx(0.0, abs=1e-6)

    def test_accepts_dict_points(self) -> None:
        coords = [
            {"lat": 40.7850, "lon": -4.0010},
            {"lat": 40.7860, "lon": -4.0000},
        ]
        xy, origin = project_latlon_to_local_meters(coords)
        assert len(xy) == 2
        assert xy[0] == (0.0, 0.0)
        assert xy[1][0] > 0.0
        assert xy[1][1] > 0.0
        assert origin["lat"] == pytest.approx(40.7850)
        assert origin["lon"] == pytest.approx(-4.0010)


class TestBuildTrackSpecOffline:
    def test_offline_demo_is_deterministic_and_makes_no_network_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbid_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden in offline_demo=True mode")

        monkeypatch.setattr(socket, "create_connection", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "get", forbid_network)
        monkeypatch.setattr(gis_pipeline.requests, "post", forbid_network)

        spec_a = build_track_spec(
            name="Puerto Demo Offline",
            points=[],
            road_width=7.0,
            elevation_smoothing=0.5,
            offline_demo=True,
        )
        spec_b = build_track_spec(
            name="Puerto Demo Offline",
            points=[],
            road_width=7.0,
            elevation_smoothing=0.5,
            offline_demo=True,
        )

        assert spec_a == spec_b
        assert REQUIRED_CONTRACT_B_KEYS.issubset(spec_a.keys())
        assert REQUIRED_ORIGIN_KEYS.issubset(spec_a["origin"].keys())
        assert REQUIRED_STATS_KEYS.issubset(spec_a["stats"].keys())
        assert SLUG_PATTERN.fullmatch(spec_a["slug"])

        points = spec_a["points"]
        assert len(points) >= 20
        assert spec_a["stats"]["point_count"] == len(points)
        assert spec_a["stats"]["length_m"] > 0.0

        # Start point anchored at local origin (0, 0, 0)
        p0 = points[0]
        assert p0["x"] == pytest.approx(0.0, abs=1e-6)
        assert p0["y"] == pytest.approx(0.0, abs=1e-6)
        assert p0["z"] == pytest.approx(0.0, abs=1e-6)
        assert p0["distance"] == pytest.approx(0.0, abs=1e-6)

        # Every point has required keys and finite values
        step_distances: list[float] = []
        for idx, pt in enumerate(points):
            assert REQUIRED_POINT_KEYS.issubset(pt.keys())
            for key in REQUIRED_POINT_KEYS:
                assert math.isfinite(pt[key]), f"Non-finite {key} at point {idx}: {pt[key]}"
            if idx > 0:
                ds = pt["distance"] - points[idx - 1]["distance"]
                assert ds > 0.0
                step_distances.append(ds)

        # Uniform resampling spacing check (low relative variance)
        mean_ds = sum(step_distances) / len(step_distances)
        assert mean_ds > 0.0
        max_dev_ratio = max(abs(ds - mean_ds) / mean_ds for ds in step_distances)
        assert max_dev_ratio < 0.15, f"Spacing is not uniform: mean={mean_ds}, max_dev_ratio={max_dev_ratio}"

        # All stats finite
        for key in REQUIRED_STATS_KEYS:
            assert math.isfinite(spec_a["stats"][key])

    def test_save_track_spec_roundtrips_json(self, tmp_path: Path) -> None:
        spec = build_track_spec(
            name="Guardado JSON",
            points=DEMO_TOUGE_POINTS,
            road_width=6.5,
            elevation_smoothing=0.4,
            offline_demo=True,
        )
        out_path = tmp_path / "subdir" / "track_spec.json"
        saved = save_track_spec(spec, out_path)
        assert Path(saved).is_file()
        loaded = json.loads(Path(saved).read_text(encoding="utf-8"))
        assert loaded == spec


class TestLongitudinalSplineSmoothing:
    def test_higher_smoothing_reduces_elevation_curvature_on_noisy_input(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Probe real fetch_elevations return shape once in offline mode so mocking matches.
        sample_ret = gis_pipeline.fetch_elevations(DEMO_TOUGE_POINTS, offline_demo=True)
        returns_tuple = isinstance(sample_ret, tuple)

        def noisy_elevations(latlon_points, offline_demo=False):
            n = len(latlon_points)
            values = [
                1000.0 + i * 2.5 + (6.0 if i % 2 == 0 else -6.0)
                for i in range(n)
            ]
            if returns_tuple:
                return values, False
            return values

        monkeypatch.setattr(gis_pipeline, "fetch_elevations", noisy_elevations)
        monkeypatch.setattr(
            gis_pipeline,
            "fetch_osm_road_geometry",
            lambda pts, timeout=6.0: pts,
        )

        # Build a dense 30-point noisy polyline spanning ~600m
        base_lat, base_lon = 40.7850, -4.0010
        raw_points = [
            (base_lat + i * 0.00018, base_lon + i * 0.00012)
            for i in range(30)
        ]

        low_smooth = build_track_spec(
            name="Noisy Low Smooth",
            points=raw_points,
            road_width=7.0,
            elevation_smoothing=0.0,
            offline_demo=False,
        )
        high_smooth = build_track_spec(
            name="Noisy High Smooth",
            points=raw_points,
            road_width=7.0,
            elevation_smoothing=1.0,
            offline_demo=False,
        )

        def mean_abs_second_diff(spec: dict) -> float:
            zs = [p["z"] for p in spec["points"]]
            diffs = [abs(zs[i + 1] - 2.0 * zs[i] + zs[i - 1]) for i in range(1, len(zs) - 1)]
            return sum(diffs) / len(diffs)

        def max_abs_grade_step(spec: dict) -> float:
            grades = [p["grade"] for p in spec["points"]]
            return max(abs(grades[i] - grades[i - 1]) for i in range(1, len(grades)))

        low_curv = mean_abs_second_diff(low_smooth)
        high_curv = mean_abs_second_diff(high_smooth)
        assert high_curv < low_curv, (
            f"Expected higher elevation_smoothing to yield smoother elevation profile "
            f"(high={high_curv:.6f} vs low={low_curv:.6f})"
        )

        # Verify no NaN/Inf or extreme abrupt jumps in high-smoothing result
        for pt in high_smooth["points"]:
            assert math.isfinite(pt["z"])
            assert math.isfinite(pt["grade"])
        assert max_abs_grade_step(high_smooth) <= max_abs_grade_step(low_smooth) + 1e-6
