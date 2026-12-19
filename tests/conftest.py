"""Shared pytest fixtures and helpers for the Assetto Corsa track generator suite."""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _read_dotenv_value(dotenv_path: Path, key: str) -> str | None:
    """Read a single KEY=VALUE entry from a .env file without external dependencies."""
    if not dotenv_path.is_file():
        return None
    for raw_line in dotenv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            value = v.strip().strip('"').strip("'")
            return value or None
    return None


def resolve_blender_executable() -> str | None:
    """Locate the Blender executable via BLENDER_PATH env, backend/.env, or PATH."""
    env_path = os.getenv("BLENDER_PATH")
    if env_path and Path(env_path).is_file():
        return env_path

    dotenv_path = _read_dotenv_value(REPO_ROOT / "backend" / ".env", "BLENDER_PATH")
    if dotenv_path and Path(dotenv_path).is_file():
        return dotenv_path

    which_path = shutil.which("blender")
    if which_path:
        return which_path

    return None


def make_sample_track_spec(
    name: str = "Tramo Sierra Test",
    slug: str = "tramo_sierra_test",
    point_count: int = 40,
    spacing_m: float = 10.0,
) -> dict:
    """Build a deterministic Contract B track specification for offline tests."""
    points: list[dict[str, float]] = []
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    dists: list[float] = []

    x = 0.0
    y = 0.0
    z = 0.0
    dist = 0.0

    for i in range(point_count):
        if i > 0:
            # Gentle S-curve touge heading with smooth climb.
            angle = 0.55 * math.sin(i * 0.22)
            x += spacing_m * math.cos(angle)
            y += spacing_m * math.sin(angle)
            z = 0.055 * (i * spacing_m) + 2.5 * math.sin(i * 0.18)
            dist += spacing_m
        xs.append(x)
        ys.append(y)
        zs.append(z)
        dists.append(dist)

    elevation_gain = 0.0
    max_grade_pct = 0.0
    for i in range(point_count):
        if i == 0:
            dx = xs[1] - xs[0]
            dy = ys[1] - ys[0]
            dz = zs[1] - zs[0]
            ds = max(math.hypot(dx, dy), 1e-6)
        elif i == point_count - 1:
            dx = xs[-1] - xs[-2]
            dy = ys[-1] - ys[-2]
            dz = zs[-1] - zs[-2]
            ds = max(math.hypot(dx, dy), 1e-6)
        else:
            dx = xs[i + 1] - xs[i - 1]
            dy = ys[i + 1] - ys[i - 1]
            dz = zs[i + 1] - zs[i - 1]
            ds = max(math.hypot(dx, dy), 1e-6)

        heading = math.atan2(dy, dx)
        grade = dz / ds
        max_grade_pct = max(max_grade_pct, abs(grade) * 100.0)
        if i > 0 and zs[i] > zs[i - 1]:
            elevation_gain += zs[i] - zs[i - 1]

        points.append(
            {
                "x": round(xs[i], 4),
                "y": round(ys[i], 4),
                "z": round(zs[i], 4),
                "distance": round(dists[i], 4),
                "heading": round(heading, 6),
                "grade": round(grade, 6),
            }
        )

    return {
        "version": "1.0",
        "name": name,
        "slug": slug,
        "road_width": 7.0,
        "shoulder_width": 2.5,
        "terrain_margin": 40.0,
        "elevation_smoothing": 0.5,
        "origin": {"lat": 40.7850, "lon": -4.0010, "elevation": 1200.0},
        "stats": {
            "length_m": round(dists[-1], 2),
            "min_elevation_m": round(min(zs), 2),
            "max_elevation_m": round(max(zs), 2),
            "elevation_gain_m": round(elevation_gain, 2),
            "max_grade_pct": round(max_grade_pct, 2),
            "point_count": len(points),
        },
        "used_fallback": False,
        "points": points,
    }


@pytest.fixture
def repo_root() -> Path:
    """Return the repository root directory."""
    return REPO_ROOT


@pytest.fixture
def sample_track_spec() -> dict:
    """Return a deterministic sample track_spec matching Contract B."""
    return make_sample_track_spec()


@pytest.fixture
def sample_track_spec_json(tmp_path: Path, sample_track_spec: dict) -> Path:
    """Write sample_track_spec to a temporary JSON file and return its path."""
    spec_path = tmp_path / "sample_track_spec.json"
    spec_path.write_text(json.dumps(sample_track_spec, indent=2), encoding="utf-8")
    return spec_path


@pytest.fixture
def dummy_fbx_path(tmp_path: Path, sample_track_spec: dict) -> Path:
    """Create a deterministic dummy .fbx binary file (>1000 bytes) for packager tests."""
    fbx_path = tmp_path / f"{sample_track_spec['slug']}.fbx"
    payload = b"Kaydara FBX Binary  \x00\x1a\x00" + (b"AC_TRACK_DATA_" * 120)
    fbx_path.write_bytes(payload)
    return fbx_path


@pytest.fixture
def dummy_kn5_path(tmp_path: Path, sample_track_spec: dict) -> Path:
    """Create a deterministic dummy .kn5 binary file for packager tests."""
    kn5_path = tmp_path / f"{sample_track_spec['slug']}.kn5"
    # sc6969 magic + version 5 (uint32 LE) + placeholder bytes
    payload = b"sc6969\x05\x00\x00\x00" + (b"KN5_TRACK_PAYLOAD_" * 64)
    kn5_path.write_bytes(payload)
    return kn5_path
