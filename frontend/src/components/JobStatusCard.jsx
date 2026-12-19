import React from "react";
import { ACTIVE_JOB_STATUSES, getDownloadUrl } from "../api.js";
import { formatDistance, formatElevation } from "../utils/geo.js";

const STATUS_LABELS = {
  queued: "En cola",
  processing_gis: "Procesando GIS",
  generating_3d: "Generando malla 3D",
  packaging: "Empaquetando",
  completed: "Completado",
  failed: "Error",
};

const ELEVATION_SOURCE_LABELS = {
  ign_mdt05: "IGN MDT05 (5m)",
  eudem25m: "EU-DEM (25m)",
  open_meteo: "Open-Meteo",
  open_elevation: "Open-Elevation",
  offline_demo: "Demo offline",
  fallback: "Fallback",
};

const ORTHO_SOURCE_LABELS = {
  ign_pnoa: "IGN PNOA",
  esri_world_imagery: "Esri Satélite",
  procedural: "Procedural",
};

const BUILDING_SOURCE_LABELS = {
  catastro_es: "Catastro España",
  overpass: "OpenStreetMap",
};

function getElevationSourceTone(source) {
  if (source === "ign_mdt05" || source === "eudem25m") return "text-ok";
  if (source === "open_meteo" || source === "open_elevation") return "text-info";
  if (source === "offline_demo" || source === "fallback") return "text-warn";
  return "";
}

function getOrthoSourceTone(source) {
  if (source === "ign_pnoa") return "text-ok";
  if (source === "esri_world_imagery") return "text-info";
  if (source === "procedural") return "text-warn";
  return "";
}

export default function JobStatusCard({ job }) {
  if (!job) return null;

  const isActive = ACTIVE_JOB_STATUSES.has(job.status);
  const isCompleted = job.status === "completed";
  const isFailed = job.status === "failed";
  const progress = Math.max(
    0,
    Math.min(100, Number.isFinite(Number(job.progress)) ? Number(job.progress) : 0)
  );
  const statusLabel = STATUS_LABELS[job.status] || job.status;
  const downloadHref = getDownloadUrl(job.download_url);
  const elevationLabel =
    ELEVATION_SOURCE_LABELS[job.elevation_source] ||
    (job.elevation_source ? String(job.elevation_source) : "—");
  const orthoLabel =
    ORTHO_SOURCE_LABELS[job.ortho_source] ||
    (job.ortho_source ? String(job.ortho_source) : "—");
  const buildingSourceLabel = BUILDING_SOURCE_LABELS[job.building_source] || "";
  const buildingCount = Number.isFinite(Number(job.building_count))
    ? Number(job.building_count)
    : 0;
  const treeCount = Number.isFinite(Number(job.tree_count))
    ? Number(job.tree_count)
    : 0;
  const hasScenery = buildingCount > 0 || treeCount > 0;

  return (
    <article
      className={`job-card job-card--${isCompleted ? "ok" : isFailed ? "err" : "active"}`}
      aria-live="polite"
    >
      <div className="job-card__header">
        <div className="job-card__title-group">
          <span className={`status-pill status-pill--${isCompleted ? "ok" : isFailed ? "err" : "active"}`}>
            {isActive && <span className="spinner" aria-hidden="true" />}
            {statusLabel}
          </span>
          {job.slug && (
            <code className="job-card__slug" title="Identificador del circuito">
              {job.slug}
            </code>
          )}
        </div>
        <span className="job-card__percent">{Math.round(progress)}%</span>
      </div>

      <p className="job-card__step">{job.step || "Preparando generación..."}</p>

      <div
        className="progress-track"
        role="progressbar"
        aria-valuenow={Math.round(progress)}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div
          className={`progress-fill ${isActive ? "is-animated" : ""}`}
          style={{ width: `${progress}%` }}
        />
      </div>

      {isCompleted && (
        <div className="job-card__results">
          <div className="stats-grid">
            <div className="stat-box">
              <span className="stat-box__label">Longitud real</span>
              <strong className="stat-box__value">
                {formatDistance(job.track_length_m)}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Desnivel positivo</span>
              <strong className="stat-box__value">
                {formatElevation(job.elevation_gain_m)}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Formato AC</span>
              <strong
                className={`stat-box__value ${
                  job.kn5_exported ? "text-ok" : "text-warn"
                }`}
              >
                {job.kn5_exported
                  ? "KN5 listo (CM)"
                  : job.blender_exported
                    ? "FBX (Blender)"
                    : "No exportado"}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Rotondas</span>
              <strong className="stat-box__value">
                {Number.isFinite(Number(job.roundabout_count))
                  ? Number(job.roundabout_count)
                  : 0}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Blender 3D</span>
              <strong
                className={`stat-box__value ${
                  job.blender_exported ? "text-ok" : "text-warn"
                }`}
              >
                {job.blender_exported ? "Exportado" : "No exportado"}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Fuente GIS</span>
              <strong
                className={`stat-box__value ${
                  job.used_fallback ? "text-warn" : "text-ok"
                }`}
              >
                {job.used_fallback ? "Fallback offline" : "Datos reales"}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Elevación</span>
              <strong
                className={`stat-box__value ${getElevationSourceTone(
                  job.elevation_source
                )}`}
              >
                {elevationLabel}
              </strong>
            </div>
            <div className="stat-box">
              <span className="stat-box__label">Ortofoto</span>
              <strong
                className={`stat-box__value ${getOrthoSourceTone(
                  job.ortho_source
                )}`}
              >
                {orthoLabel}
              </strong>
            </div>
          </div>

          {hasScenery && (
            <div className="scenery-badge" aria-label="Entorno 3D generado">
              <span className="scenery-badge__label">Entorno 3D</span>
              <div className="scenery-badge__counts">
                <span className="scenery-chip">
                  <strong>{buildingCount.toLocaleString("es-ES")}</strong>
                  <span>
                    {buildingCount === 1 ? "edificio" : "edificios"}
                    {buildingSourceLabel ? ` (${buildingSourceLabel})` : ""}
                  </span>
                </span>
                <span className="scenery-chip">
                  <strong>{treeCount.toLocaleString("es-ES")}</strong>
                  <span>{treeCount === 1 ? "árbol" : "árboles"}</span>
                </span>
              </div>
            </div>
          )}

          {downloadHref && (
            <a
              className="download-btn"
              href={downloadHref}
              download={`${job.slug || "track"}.zip`}
            >
              <svg
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                <polyline points="7 10 12 15 17 10" />
                <line x1="12" y1="15" x2="12" y2="3" />
              </svg>
              Descargar .ZIP listo para Content Manager
            </a>
          )}

          {job.kn5_exported && (
            <p className="job-card__cm-note">
              Arrastra este .zip directamente sobre Content Manager para
              instalarlo.
            </p>
          )}
        </div>
      )}

      {isFailed && job.error && (
        <p className="job-card__error">{job.error}</p>
      )}
    </article>
  );
}
