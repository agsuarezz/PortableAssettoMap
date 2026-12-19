"""Integration test for headless Blender track generation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.conftest import resolve_blender_executable


def test_blender_generate_track_headless(
    tmp_path: Path,
    repo_root: Path,
    sample_track_spec: dict,
    sample_track_spec_json: Path,
) -> None:
    blender_exe = resolve_blender_executable()
    if not blender_exe:
        pytest.skip("Blender executable not found via BLENDER_PATH, backend/.env, or PATH")

    script_path = repo_root / "blender_scripts" / "generate_track.py"
    assert script_path.is_file(), f"Missing Blender script: {script_path}"

    out_dir = tmp_path / "blender_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        blender_exe,
        "--background",
        "--python",
        str(script_path),
        "--",
        "--input",
        str(sample_track_spec_json),
        "--output",
        str(out_dir),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, (
        f"Blender exited with code {proc.returncode}\n"
        f"STDOUT tail:\n{proc.stdout[-2000:]}\n"
        f"STDERR tail:\n{proc.stderr[-2000:]}"
    )

    slug = sample_track_spec["slug"]
    fbx_path = out_dir / f"{slug}.fbx"
    assert fbx_path.is_file(), f"Expected FBX not created: {fbx_path}"
    assert fbx_path.stat().st_size > 1000, f"FBX unexpectedly small: {fbx_path.stat().st_size} bytes"

    info_path = out_dir / "blender_export_info.json"
    assert info_path.is_file(), f"Missing export info JSON: {info_path}"
    info = json.loads(info_path.read_text(encoding="utf-8"))

    meshes = set(info.get("meshes", []))
    assert {"1ROAD_asphalt", "1GRASS_terrain"}.issubset(meshes), f"Unexpected meshes: {meshes}"

    empties = set(info.get("empties", []))
    required_empties = {"AC_START_0", "AC_PIT_0", "AC_TIME_0_L", "AC_TIME_0_R"}
    assert required_empties.issubset(empties), f"Missing required AC empties: {required_empties - empties}"

    assert "kn5_hook_status" in info
