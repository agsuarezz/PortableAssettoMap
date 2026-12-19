"""Cross-module contract and hygiene checks."""

from __future__ import annotations

from pathlib import Path


def _forbidden_path_tokens() -> list[str]:
    """Construct forbidden hardcoded path tokens dynamically so this file stays clean."""
    users = "Us" + "ers"
    home = "ho" + "me"
    prog = "Program " + "Files"
    return [
        f"C:\\{users}\\",
        f"C:/{users}/",
        f"/{users}/",
        f"/{home}/",
        f"C:\\{prog}\\",
    ]


def test_frontend_references_api_endpoints_and_request_keys(repo_root: Path) -> None:
    frontend_src = repo_root / "frontend" / "src"
    assert frontend_src.is_dir(), f"Missing frontend source directory: {frontend_src}"

    source_files = [
        p
        for p in frontend_src.rglob("*")
        if p.is_file() and p.suffix.lower() in {".js", ".jsx", ".ts", ".tsx"}
    ]
    assert source_files, "No JS/TS source files found in frontend/src/"

    combined = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in source_files)

    for endpoint in ("/generate", "/jobs/", "/health", "/route/preview", "/lidar/upload"):
        assert endpoint in combined, f"Frontend src does not reference endpoint {endpoint!r}"

    for key in (
        "name",
        "points",
        "road_width",
        "elevation_smoothing",
        "offline_demo",
        "snap_to_road",
        "routed_points",
        "roundabouts",
        "kn5_exported",
        "ign.es/wmts/pnoa-ma",
        "include_ortho",
        "include_scenery",
        "elevation_source",
        "ortho_source",
        "building_source",
        "Catastro",
        "lidar_id",
        "lidar_used",
        "max_lanes",
    ):
        assert key in combined, f"Frontend src does not reference contract key {key!r}"


def test_track_spec_contract_keys_match_across_producer_and_consumers(repo_root: Path) -> None:
    gis_src = (repo_root / "backend" / "gis_pipeline.py").read_text(encoding="utf-8")
    blender_src = (repo_root / "blender_scripts" / "generate_track.py").read_text(encoding="utf-8")
    packager_src = (repo_root / "backend" / "ac_packager.py").read_text(encoding="utf-8")

    all_contract_keys = (
        "slug",
        "road_width",
        "shoulder_width",
        "terrain_margin",
        "points",
        "x",
        "y",
        "z",
        "distance",
        "heading",
        "stats",
        "origin",
    )

    for key in all_contract_keys:
        assert key in gis_src, f"gis_pipeline.py does not reference Contract B key {key!r}"

    blender_keys = ("slug", "road_width", "shoulder_width", "terrain_margin", "points", "x", "y", "z", "distance", "heading")
    for key in blender_keys:
        assert key in blender_src, f"generate_track.py does not reference Contract B key {key!r}"

    packager_keys = ("slug", "road_width", "points", "x", "y", "z", "stats", "origin")
    for key in packager_keys:
        assert key in packager_src, f"ac_packager.py does not reference Contract B key {key!r}"

    combined_consumers = blender_src + "\n" + packager_src
    for key in all_contract_keys:
        assert key in combined_consumers, f"Consumers do not cover Contract B key {key!r}"


def test_no_hardcoded_absolute_user_or_program_paths(repo_root: Path) -> None:
    candidates: list[Path] = []

    frontend_src = repo_root / "frontend" / "src"
    if frontend_src.is_dir():
        candidates.extend(
            p for p in frontend_src.rglob("*") if p.is_file() and p.suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".css", ".html"}
        )

    for folder in ("backend", "blender_scripts", "tests"):
        directory = repo_root / folder
        if directory.is_dir():
            candidates.extend(sorted(directory.glob("*.py")))

    assert candidates, "No source files found to scan"
    scanned_names = {p.name for p in candidates}
    assert "scenery_pipeline.py" in scanned_names, (
        "Expected backend/scenery_pipeline.py to be covered by hardcoded path scan"
    )
    assert "lidar_pipeline.py" in scanned_names, (
        "Expected backend/lidar_pipeline.py to be covered by hardcoded path scan"
    )

    tokens = [t.lower() for t in _forbidden_path_tokens()]
    offenders: list[str] = []

    for file_path in candidates:
        rel = file_path.relative_to(repo_root)
        for line_no, line in enumerate(
            file_path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1
        ):
            low = line.lower()
            for token in tokens:
                if token in low:
                    offenders.append(f"{rel}:{line_no}: contains forbidden path token {token!r}")

    assert not offenders, "Hardcoded absolute paths detected:\n" + "\n".join(offenders)
