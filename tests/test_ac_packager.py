"""Unit tests for backend.ac_packager."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from PIL import Image

from backend.ac_packager import package_track

REQUIRED_UI_KEYS = {
    "name",
    "description",
    "tags",
    "geotags",
    "country",
    "city",
    "length",
    "width",
    "pitboxes",
    "run",
    "author",
    "version",
}


def _assert_valid_png(raw_bytes: bytes, label: str) -> None:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        assert img.format == "PNG", f"{label} is not PNG (got {img.format})"
        assert img.width > 0 and img.height > 0


def _assert_common_zip_contract(
    zip_path: Path, slug: str, expect_fbx: bool, expect_kn5: bool = False
) -> None:
    assert zip_path.is_file()
    assert zip_path.stat().st_size > 0

    prefix = f"content/tracks/{slug}"
    required_entries = {
        f"{prefix}/map.png",
        f"{prefix}/data/map.ini",
        f"{prefix}/data/surfaces.ini",
        f"{prefix}/ui/ui_track.json",
        f"{prefix}/ui/preview.png",
        f"{prefix}/ui/outline.png",
        f"{prefix}/README_KSEDITOR.txt",
    }
    fbx_entry = f"{prefix}/{slug}.fbx"
    kn5_entry = f"{prefix}/{slug}.kn5"
    models_ini_entry = f"{prefix}/models.ini"

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        for name in names:
            assert "\\" not in name, f"Backslash found in ZIP member name: {name!r}"

        name_set = set(names)
        missing = required_entries - name_set
        assert not missing, f"Missing required ZIP entries: {sorted(missing)}"

        if expect_fbx:
            assert fbx_entry in name_set
            assert len(zf.read(fbx_entry)) > 0
        else:
            assert fbx_entry not in name_set

        if expect_kn5:
            assert kn5_entry in name_set, f"Missing KN5 entry {kn5_entry} in ZIP"
            assert len(zf.read(kn5_entry)) > 0
            assert models_ini_entry in name_set, f"Missing models.ini entry {models_ini_entry} in ZIP"
            models_ini = zf.read(models_ini_entry).decode("utf-8")
            assert f"FILE={slug}.kn5" in models_ini, (
                f"Expected FILE={slug}.kn5 in models.ini, got:\n{models_ini}"
            )
        else:
            assert kn5_entry not in name_set
            assert models_ini_entry not in name_set

        _assert_valid_png(zf.read(f"{prefix}/map.png"), "map.png")
        _assert_valid_png(zf.read(f"{prefix}/ui/preview.png"), "ui/preview.png")
        _assert_valid_png(zf.read(f"{prefix}/ui/outline.png"), "ui/outline.png")

        map_ini = zf.read(f"{prefix}/data/map.ini").decode("utf-8")
        for key in ("WIDTH=", "HEIGHT=", "SCALE_FACTOR=", "X_OFFSET=", "Z_OFFSET="):
            assert key in map_ini, f"Missing {key} in data/map.ini"

        surfaces_ini = zf.read(f"{prefix}/data/surfaces.ini").decode("utf-8")
        assert "KEY=ROAD" in surfaces_ini
        assert "KEY=GRASS" in surfaces_ini
        assert "KEY=KERB" in surfaces_ini
        assert "KEY=GRAVEL" in surfaces_ini
        assert "KEY=WALL" in surfaces_ini

        ui_track = json.loads(zf.read(f"{prefix}/ui/ui_track.json").decode("utf-8"))
        missing_ui_keys = REQUIRED_UI_KEYS - set(ui_track.keys())
        assert not missing_ui_keys, f"Missing required ui_track.json keys: {sorted(missing_ui_keys)}"

        readme_text = zf.read(f"{prefix}/README_KSEDITOR.txt").decode("utf-8").strip()
        assert len(readme_text) > 0
        assert "content manager" in readme_text.lower(), (
            "README_KSEDITOR.txt should mention Content Manager drag-and-drop installation"
        )


def test_package_track_with_fbx(
    tmp_path: Path, sample_track_spec: dict, dummy_fbx_path: Path
) -> None:
    out_zip = tmp_path / "out" / f"{sample_track_spec['slug']}.zip"
    result = package_track(
        track_spec=sample_track_spec,
        fbx_path=dummy_fbx_path,
        output_zip_path=out_zip,
    )
    assert Path(result) == out_zip
    _assert_common_zip_contract(out_zip, sample_track_spec["slug"], expect_fbx=True, expect_kn5=False)


def test_package_track_with_kn5_and_models_ini(
    tmp_path: Path,
    sample_track_spec: dict,
    dummy_fbx_path: Path,
    dummy_kn5_path: Path,
) -> None:
    out_zip = tmp_path / "out" / f"{sample_track_spec['slug']}_kn5.zip"
    result = package_track(
        track_spec=sample_track_spec,
        fbx_path=dummy_fbx_path,
        kn5_path=dummy_kn5_path,
        output_zip_path=out_zip,
    )
    assert Path(result) == out_zip
    _assert_common_zip_contract(out_zip, sample_track_spec["slug"], expect_fbx=True, expect_kn5=True)

    slug = sample_track_spec["slug"]
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert zf.read(f"content/tracks/{slug}/{slug}.kn5") == dummy_kn5_path.read_bytes()


def test_package_track_without_fbx(tmp_path: Path, sample_track_spec: dict) -> None:
    out_zip = tmp_path / f"{sample_track_spec['slug']}_nofbx.zip"
    result = package_track(
        track_spec=sample_track_spec,
        fbx_path=None,
        output_zip_path=out_zip,
    )
    assert Path(result) == out_zip
    _assert_common_zip_contract(out_zip, sample_track_spec["slug"], expect_fbx=False)


def test_package_track_includes_extra_files(tmp_path: Path, sample_track_spec: dict) -> None:
    extra_src = tmp_path / "notes.txt"
    extra_src.write_text("extra metadata", encoding="utf-8")
    out_zip = tmp_path / "with_extra.zip"

    package_track(
        track_spec=sample_track_spec,
        fbx_path=None,
        output_zip_path=out_zip,
        extra_files={"notes.txt": extra_src},
    )

    slug = sample_track_spec["slug"]
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
        assert all("\\" not in n for n in names)
        expected_candidates = {f"content/tracks/{slug}/notes.txt", "notes.txt"}
        assert expected_candidates & set(names), f"Extra file not found in ZIP: {names}"
