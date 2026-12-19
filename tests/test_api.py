"""Integration tests for the FastAPI backend (backend.main)."""

from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import main as backend_main


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Provide a TestClient with JOBS_DIR isolated to tmp_path."""
    isolated_jobs_dir = tmp_path / "jobs"
    isolated_jobs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backend_main, "JOBS_DIR", isolated_jobs_dir)
    return TestClient(backend_main.app)


def test_health_endpoint(api_client: TestClient) -> None:
    resp = api_client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert isinstance(data["blender_available"], bool)
    assert data["blender_path"] is None or isinstance(data["blender_path"], str)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "name": "Sin puntos suficientes",
            "points": [],
            "road_width": 7.0,
            "elevation_smoothing": 0.5,
            "offline_demo": False,
        },
        {
            "name": "Solo un punto",
            "points": [{"lat": 40.7850, "lon": -4.0010}],
            "road_width": 7.0,
            "elevation_smoothing": 0.5,
            "offline_demo": False,
        },
        {
            "name": "Ancho muy bajo",
            "points": [],
            "road_width": 2.0,
            "elevation_smoothing": 0.5,
            "offline_demo": True,
        },
        {
            "name": "Ancho muy alto",
            "points": [],
            "road_width": 25.0,
            "elevation_smoothing": 0.5,
            "offline_demo": True,
        },
        {
            "name": "",
            "points": [],
            "road_width": 7.0,
            "elevation_smoothing": 0.5,
            "offline_demo": True,
        },
        {
            "name": "   ",
            "points": [],
            "road_width": 7.0,
            "elevation_smoothing": 0.5,
            "offline_demo": True,
        },
    ],
)
def test_generate_validation_errors_return_422(api_client: TestClient, payload: dict) -> None:
    resp = api_client.post("/generate", json=payload)
    assert resp.status_code == 422, f"Expected 422 for payload {payload}, got {resp.status_code}: {resp.text}"


def test_get_nonexistent_job_returns_404(api_client: TestClient) -> None:
    resp = api_client.get("/jobs/nonexistent")
    assert resp.status_code == 404


def test_generate_offline_demo_happy_path_and_download(
    api_client: TestClient, tmp_path: Path
) -> None:
    health = api_client.get("/health").json()
    if not health.get("blender_available"):
        pytest.skip("Blender is not available; cannot run full 3D generation happy path")

    from blender_scripts.kn5_exporter import validate_kn5_file

    payload = {
        "name": "Tramo Demo API",
        "points": [],
        "road_width": 7.0,
        "elevation_smoothing": 0.5,
        "offline_demo": True,
        "include_scenery": True,
        "include_ortho": True,
    }
    create_resp = api_client.post("/generate", json=payload)
    assert create_resp.status_code == 202, create_resp.text
    created = create_resp.json()
    job_id = created["job_id"]
    slug = created["slug"]
    assert job_id
    assert created["status"] == "queued"

    deadline = time.monotonic() + 120.0
    job_data = created
    while time.monotonic() < deadline:
        poll_resp = api_client.get(f"/jobs/{job_id}")
        assert poll_resp.status_code == 200
        job_data = poll_resp.json()
        if job_data["status"] in ("completed", "failed"):
            break
        time.sleep(0.5)

    assert job_data["status"] == "completed", f"Job did not complete cleanly: {job_data}"
    assert job_data["track_length_m"] is not None and job_data["track_length_m"] > 0.0
    assert job_data["blender_exported"] is True
    assert job_data["kn5_exported"] is True
    assert job_data["roundabout_count"] >= 1
    assert job_data["elevation_source"] == "offline_demo"
    assert job_data["ortho_source"] == "procedural"
    assert isinstance(job_data["building_count"], int) and job_data["building_count"] >= 0
    assert isinstance(job_data["tree_count"], int) and job_data["tree_count"] > 0
    assert job_data["download_url"]

    dl_resp = api_client.get(job_data["download_url"])
    assert dl_resp.status_code == 200
    assert "application/zip" in dl_resp.headers.get("content-type", "")

    with zipfile.ZipFile(io.BytesIO(dl_resp.content), "r") as zf:
        names = zf.namelist()
        assert all("\\" not in n for n in names), f"Backslash in ZIP member names: {names}"
        name_set = set(names)
        prefix = f"content/tracks/{slug}"
        kn5_entry = f"{prefix}/{slug}.kn5"
        expected = {
            f"{prefix}/{slug}.fbx",
            kn5_entry,
            f"{prefix}/models.ini",
            f"{prefix}/ui/ui_track.json",
            f"{prefix}/data/surfaces.ini",
            f"{prefix}/map.png",
        }
        missing = expected - name_set
        assert not missing, f"Downloaded ZIP missing entries: {sorted(missing)}"

        surfaces_ini = zf.read(f"{prefix}/data/surfaces.ini").decode("utf-8")
        assert "KEY=GRAVEL" in surfaces_ini
        assert "KEY=WALL" in surfaces_ini

        extracted_kn5 = tmp_path / f"{slug}.kn5"
        extracted_kn5.write_bytes(zf.read(kn5_entry))
        report = validate_kn5_file(extracted_kn5)
        assert report["valid"] is True, f"Extracted KN5 failed validation: {report}"
        assert report["version"] == 5
        assert report["bytes_consumed"] == report["file_size"]
