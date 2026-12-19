"""FastAPI backend orchestrating GIS processing, headless Blender, and AC packaging."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

try:
    from backend.gis_pipeline import (
        build_track_spec,
        preview_route,
        save_track_spec,
        slugify_name,
    )
    from backend.lidar_pipeline import inspect_lidar_file
    from backend.models import (
        GenerateRequest,
        HealthResponse,
        JobStatusResponse,
        LidarUploadResponse,
        RoutePreviewRequest,
        RoutePreviewResponse,
    )
except ImportError:
    from gis_pipeline import (
        build_track_spec,
        preview_route,
        save_track_spec,
        slugify_name,
    )
    from lidar_pipeline import inspect_lidar_file
    from models import (
        GenerateRequest,
        HealthResponse,
        JobStatusResponse,
        LidarUploadResponse,
        RoutePreviewRequest,
        RoutePreviewResponse,
    )

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
BLENDER_SCRIPT = PROJECT_ROOT / "blender_scripts" / "generate_track.py"

load_dotenv(BACKEND_DIR / ".env")

BLENDER_TIMEOUT_S = 180


def _resolve_jobs_dir() -> Path:
    """Resolve JOBS_DIR relative to backend/ unless explicitly set as absolute."""
    raw = os.getenv("JOBS_DIR", "jobs").strip() or "jobs"
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    return (BACKEND_DIR / candidate).resolve()


JOBS_DIR: Path = _resolve_jobs_dir()
LIDAR_UPLOAD_DIR: Path = JOBS_DIR / "lidar_uploads"
MAX_LIDAR_UPLOAD_BYTES = 500 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_SAFE_LIDAR_ID_RE = re.compile(r"^[a-fA-F0-9-]{8,64}$")


def _resolve_lidar_path(lidar_id: str | None, jobs_dir: Path) -> Path | None:
    """Safely resolve a validated lidar_id to a stored .laz/.las file."""
    if not lidar_id:
        return None
    clean_id = str(lidar_id).strip()
    if not _SAFE_LIDAR_ID_RE.match(clean_id):
        raise ValueError("Identificador lidar_id inválido.")
    upload_dir = (jobs_dir / "lidar_uploads").resolve()
    for ext in (".laz", ".las"):
        candidate = (upload_dir / f"{clean_id}{ext}").resolve()
        if candidate.parent == upload_dir and candidate.is_file():
            return candidate
    raise FileNotFoundError(f"No se encontró la nube LiDAR para lidar_id={clean_id}.")


def resolve_blender_path() -> str | None:
    """Locate the Blender executable via BLENDER_PATH env var or system PATH."""
    env_path = os.getenv("BLENDER_PATH", "").strip()
    if env_path:
        candidate = Path(env_path)
        if candidate.is_file():
            return str(candidate)
    return shutil.which("blender")


def _import_package_track():
    """Dynamically import ``package_track`` supporting root or backend cwd."""
    try:
        from backend.ac_packager import package_track
    except ImportError:
        from ac_packager import package_track
    return package_track


_jobs_lock = threading.Lock()
_jobs: dict[str, dict[str, Any]] = {}


def _build_status_response(record: dict[str, Any]) -> JobStatusResponse:
    """Build a public JobStatusResponse from an internal job record."""
    return JobStatusResponse(
        job_id=record["job_id"],
        status=record["status"],
        progress=record["progress"],
        step=record["step"],
        slug=record["slug"],
        track_length_m=record.get("track_length_m"),
        elevation_gain_m=record.get("elevation_gain_m"),
        used_fallback=bool(record.get("used_fallback", False)),
        blender_exported=bool(record.get("blender_exported", False)),
        kn5_exported=bool(record.get("kn5_exported", False)),
        roundabout_count=int(record.get("roundabout_count", 0)),
        elevation_source=record.get("elevation_source"),
        ortho_source=record.get("ortho_source"),
        building_source=record.get("building_source"),
        building_count=int(record.get("building_count", 0)),
        tree_count=int(record.get("tree_count", 0)),
        lidar_used=bool(record.get("lidar_used", False)),
        lidar_trees_count=int(record.get("lidar_trees_count", 0)),
        lidar_buildings_refined=int(record.get("lidar_buildings_refined", 0)),
        max_lanes=int(record.get("max_lanes", 2)),
        error=record.get("error"),
        download_url=record.get("download_url"),
    )


def _update_job(job_id: str, **fields: Any) -> None:
    """Update fields on an existing job record in a thread-safe manner."""
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)


def _run_generation_job(
    job_id: str,
    payload: GenerateRequest,
    slug: str,
    jobs_dir: Path,
) -> None:
    """Execute GIS -> Blender -> AC packaging pipeline in a background thread."""
    try:
        job_dir = jobs_dir / job_id
        blender_out_dir = job_dir / "blender"
        spec_path = job_dir / "track_spec.json"
        zip_path = job_dir / f"{slug}.zip"
        job_dir.mkdir(parents=True, exist_ok=True)
        blender_out_dir.mkdir(parents=True, exist_ok=True)

        # 1. GIS & elevation pipeline
        _update_job(
            job_id,
            status="processing_gis",
            progress=15,
            step="Procesando trazado y elevación...",
        )
        point_dicts = [{"lat": p.lat, "lon": p.lon} for p in payload.points]
        routed_dicts = (
            [{"lat": p.lat, "lon": p.lon} for p in payload.routed_points]
            if payload.routed_points
            else None
        )
        roundabout_dicts = (
            [rb.model_dump() for rb in payload.roundabouts]
            if payload.roundabouts is not None
            else None
        )
        lidar_path = _resolve_lidar_path(payload.lidar_id, jobs_dir)
        spec = build_track_spec(
            name=payload.name,
            points=point_dicts,
            road_width=payload.road_width,
            elevation_smoothing=payload.elevation_smoothing,
            offline_demo=payload.offline_demo,
            snap_to_road=payload.snap_to_road,
            routed_points=routed_dicts,
            roundabouts=roundabout_dicts,
            include_scenery=payload.include_scenery,
            include_ortho=payload.include_ortho,
            output_dir=job_dir,
            lidar_path=lidar_path,
        )
        save_track_spec(spec, spec_path)
        stats = spec.get("stats") or {}
        lidar_stats = spec.get("lidar_stats") or {}
        lane_profile = spec.get("lane_profile") or {}
        _update_job(
            job_id,
            slug=spec["slug"],
            track_length_m=stats["length_m"],
            elevation_gain_m=stats["elevation_gain_m"],
            used_fallback=bool(spec["used_fallback"]),
            roundabout_count=len(spec.get("roundabouts", [])),
            elevation_source=spec.get("elevation_source"),
            ortho_source=spec.get("ortho_source"),
            building_source=spec.get("building_source"),
            building_count=int(stats.get("building_count", 0)),
            tree_count=int(stats.get("tree_count", 0)),
            lidar_used=bool(lidar_stats.get("used", False)),
            lidar_trees_count=int(lidar_stats.get("trees_added", 0)),
            lidar_buildings_refined=int(lidar_stats.get("buildings_refined", 0)),
            max_lanes=int(lane_profile.get("max_lanes", 2)),
        )
        slug = spec["slug"]
        zip_path = job_dir / f"{slug}.zip"

        # 2. Headless Blender 3D generation
        _update_job(
            job_id,
            status="generating_3d",
            progress=50,
            step="Generando malla 3D en Blender...",
        )
        blender_path = resolve_blender_path()
        if not blender_path:
            raise RuntimeError(
                "Blender no está disponible. Instala Blender o configura BLENDER_PATH en backend/.env."
            )
        if not BLENDER_SCRIPT.is_file():
            raise FileNotFoundError(
                f"No se encontró el script de Blender: {BLENDER_SCRIPT.name}"
            )

        cmd = [
            blender_path,
            "--background",
            "--python",
            str(BLENDER_SCRIPT),
            "--",
            "--input",
            str(spec_path),
            "--output",
            str(blender_out_dir),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=BLENDER_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            tail = detail[-500:] if len(detail) > 500 else detail
            raise RuntimeError(
                f"Blender terminó con código de error {proc.returncode}: {tail}"
            )

        fbx_path = blender_out_dir / f"{slug}.fbx"
        kn5_path = blender_out_dir / f"{slug}.kn5"
        if not kn5_path.is_file() or kn5_path.stat().st_size == 0:
            raise RuntimeError(
                f"Blender finalizó pero no se generó el archivo KN5 esperado: {kn5_path.name}"
            )
        _update_job(job_id, blender_exported=True, kn5_exported=True)

        # 3. Assetto Corsa ZIP packaging
        _update_job(
            job_id,
            status="packaging",
            progress=85,
            step="Empaquetando circuito para Assetto Corsa...",
        )
        package_track = _import_package_track()
        package_track(
            track_spec=spec,
            fbx_path=fbx_path if (fbx_path.is_file() and fbx_path.stat().st_size > 0) else None,
            kn5_path=kn5_path,
            output_zip_path=zip_path,
        )
        if not zip_path.is_file() or zip_path.stat().st_size == 0:
            raise RuntimeError(
                f"El empaquetado finalizó sin generar el ZIP esperado: {zip_path.name}"
            )

        # 4. Done
        _update_job(
            job_id,
            status="completed",
            progress=100,
            step="Tramo listo para descargar",
            download_url=f"/jobs/{job_id}/download",
            zip_path=str(zip_path),
        )
    except Exception as exc:
        _update_job(
            job_id,
            status="failed",
            step="Error durante la generación",
            error=str(exc),
        )


app = FastAPI(
    title="Generador de tramos para Assetto Corsa",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Report API status and whether Blender is available locally."""
    blender_path = resolve_blender_path()
    return HealthResponse(
        status="ok",
        blender_available=blender_path is not None,
        blender_path=blender_path,
    )


@app.post("/route/preview", response_model=RoutePreviewResponse)
def route_preview(payload: RoutePreviewRequest) -> RoutePreviewResponse:
    """Snap waypoints to roads and detect roundabouts along the previewed route."""
    waypoint_dicts = [{"lat": p.lat, "lon": p.lon} for p in payload.waypoints]
    result = preview_route(
        waypoints=waypoint_dicts,
        snap_to_road=payload.snap_to_road,
        offline_demo=payload.offline_demo,
    )
    return RoutePreviewResponse(**result)


@app.post("/lidar/upload", response_model=LidarUploadResponse)
async def upload_lidar(
    request: Request,
    file: UploadFile = File(...),
    ref_lat: float | None = Form(None),
    ref_lon: float | None = Form(None),
) -> LidarUploadResponse:
    """Upload and inspect a LAS/LAZ point cloud file (up to 500 MB)."""
    raw_filename = Path(file.filename or "").name
    ext = Path(raw_filename).suffix.lower()
    if ext not in (".las", ".laz"):
        raise HTTPException(
            status_code=400,
            detail="Formato no soportado. Sube un archivo .las o .laz.",
        )

    # Allow ref_lat/ref_lon from either multipart form fields or query parameters.
    if ref_lat is None and "ref_lat" in request.query_params:
        try:
            ref_lat = float(request.query_params["ref_lat"])
        except ValueError:
            ref_lat = None
    if ref_lon is None and "ref_lon" in request.query_params:
        try:
            ref_lon = float(request.query_params["ref_lon"])
        except ValueError:
            ref_lon = None
    ref_latlon: tuple[float, float] | None = (
        (float(ref_lat), float(ref_lon))
        if ref_lat is not None and ref_lon is not None
        else None
    )

    # Resolve dynamically from JOBS_DIR so monkeypatching works hermetically in tests.
    upload_dir = JOBS_DIR / "lidar_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    lidar_id = str(uuid.uuid4())
    dest_path = upload_dir / f"{lidar_id}{ext}"

    total_bytes = 0
    try:
        with dest_path.open("wb") as out_fh:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_LIDAR_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="El archivo LiDAR supera el límite máximo de 500 MB.",
                    )
                out_fh.write(chunk)
    except HTTPException:
        dest_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail=f"Error al guardar el archivo LiDAR: {exc}",
        ) from exc
    finally:
        await file.close()

    if total_bytes == 0:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="El archivo LiDAR está vacío.")

    try:
        info = inspect_lidar_file(dest_path, ref_latlon=ref_latlon)
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail=f"Archivo LAS/LAZ inválido o corrupto: {exc}",
        ) from exc

    return LidarUploadResponse(
        lidar_id=lidar_id,
        filename=raw_filename,
        point_count=int(info["point_count"]),
        detected_crs=str(info["detected_crs"]),
        has_rgb=bool(info["has_rgb"]),
        classes=dict(info["classes"]),
        bounds_wgs84=dict(info["bounds_wgs84"]),
    )


@app.post("/generate", response_model=JobStatusResponse, status_code=202)
def generate_track(payload: GenerateRequest) -> JobStatusResponse:
    """Enqueue an asynchronous track-generation job and return its initial status."""
    job_id = str(uuid.uuid4())
    slug = slugify_name(payload.name)
    record: dict[str, Any] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "step": "En cola",
        "slug": slug,
        "track_length_m": None,
        "elevation_gain_m": None,
        "used_fallback": False,
        "blender_exported": False,
        "kn5_exported": False,
        "roundabout_count": 0,
        "elevation_source": None,
        "ortho_source": None,
        "building_source": None,
        "building_count": 0,
        "tree_count": 0,
        "lidar_used": False,
        "lidar_trees_count": 0,
        "lidar_buildings_refined": 0,
        "max_lanes": 2,
        "error": None,
        "download_url": None,
        "zip_path": None,
    }
    with _jobs_lock:
        _jobs[job_id] = record
        initial = _build_status_response(record)

    current_jobs_dir = JOBS_DIR
    worker = threading.Thread(
        target=_run_generation_job,
        args=(job_id, payload, slug, current_jobs_dir),
        daemon=True,
    )
    worker.start()
    return initial


@app.get("/jobs/{job_id}", response_model=JobStatusResponse)
def get_job_status(job_id: str) -> JobStatusResponse:
    """Return current progress and metadata for a generation job."""
    with _jobs_lock:
        record = _jobs.get(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        return _build_status_response(record)


@app.get("/jobs/{job_id}/download")
def download_job_zip(job_id: str) -> FileResponse:
    """Download the generated Assetto Corsa ZIP archive once completed."""
    with _jobs_lock:
        record = _jobs.get(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        status = record["status"]
        slug = record["slug"]
        zip_path_raw = record.get("zip_path")

    if status != "completed":
        raise HTTPException(
            status_code=409,
            detail=f"El trabajo aún no está completado (estado actual: {status}).",
        )
    if not zip_path_raw or not Path(zip_path_raw).is_file():
        raise HTTPException(
            status_code=404,
            detail="El archivo ZIP generado no está disponible en disco.",
        )

    return FileResponse(
        path=zip_path_raw,
        media_type="application/zip",
        filename=f"{slug}.zip",
    )
