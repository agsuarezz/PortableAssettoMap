import React, { useRef } from "react";
import { API_BASE_URL } from "../api.js";
import { formatDistance, getRoutingSourceMeta } from "../utils/geo.js";
import JobStatusCard from "./JobStatusCard.jsx";

function HealthIndicator({ health, onRetry }) {
  if (health.loading) {
    return (
      <div className="health-bar health-bar--loading">
        <span className="health-dot" aria-hidden="true" />
        <span>Comprobando backend local...</span>
      </div>
    );
  }

  if (!health.ok) {
    return (
      <div className="health-bar health-bar--error">
        <div className="health-bar__main">
          <span className="health-dot" aria-hidden="true" />
          <div className="health-bar__text">
            <strong>Backend sin conexión</strong>
            <span>Inicia FastAPI en {API_BASE_URL}</span>
          </div>
        </div>
        <button type="button" className="health-retry" onClick={onRetry}>
          Reintentar
        </button>
      </div>
    );
  }

  return (
    <div
      className={`health-bar ${
        health.blenderAvailable ? "health-bar--ok" : "health-bar--warn"
      }`}
    >
      <span className="health-dot" aria-hidden="true" />
      <div className="health-bar__text">
        <strong>Backend activo</strong>
        <span>
          {health.blenderAvailable
            ? "Blender disponible para exportar 3D"
            : "Blender no detectado (modo limitado)"}
        </span>
      </div>
    </div>
  );
}

function formatCount(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return "0";
  return Math.round(num).toLocaleString("es-ES");
}

export default function ControlPanel({
  trackName,
  onTrackNameChange,
  roadWidth,
  onRoadWidthChange,
  elevationSmoothingPct,
  onElevationSmoothingPctChange,
  offlineDemo,
  onOfflineDemoChange,
  snapToRoad,
  onSnapToRoadChange,
  includeOrtho,
  onIncludeOrthoChange,
  includeScenery,
  onIncludeSceneryChange,
  lidarInfo = null,
  isUploadingLidar = false,
  lidarError = "",
  onUploadLidar,
  onClearLidar,
  routePreview,
  isRouting,
  routingHint,
  pointsCount,
  distanceMeters,
  health,
  onRetryHealth,
  isBusy,
  canSubmit,
  validationHint,
  errorMessage,
  onDismissError,
  job,
  onSubmit,
}) {
  const lidarInputRef = useRef(null);
  const smoothingFactor = (elevationSmoothingPct / 100).toFixed(2);
  const routingSource = snapToRoad ? routePreview?.routing_source : "direct";
  const routingMeta = getRoutingSourceMeta(routingSource, isRouting);
  const roundabouts = Array.isArray(routePreview?.roundabouts)
    ? routePreview.roundabouts
    : [];
  const isRoadDistance =
    pointsCount >= 2 &&
    Boolean(routePreview?.snapped) &&
    routePreview?.routing_source !== "direct";
  const lidarClasses = lidarInfo?.classes || {};

  const handleLidarFileChange = (event) => {
    const file = event.target.files?.[0];
    if (file) {
      onUploadLidar?.(file);
    }
    event.target.value = "";
  };

  const handleFormSubmit = (event) => {
    event.preventDefault();
    onSubmit();
  };

  return (
    <aside className="sidebar" aria-label="Panel de configuración del tramo">
      <header className="sidebar__header">
        <div className="brand-mark" aria-hidden="true">
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.3"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M4 19c3-8 7-2 10-9s5-5 6-5" />
            <circle cx="4" cy="19" r="2.2" fill="#10b981" stroke="#10b981" />
            <circle cx="20" cy="5" r="2.2" fill="#f43f5e" stroke="#f43f5e" />
          </svg>
        </div>
        <div>
          <h1 className="brand-title">AC Track Generator</h1>
          <p className="brand-subtitle">
            Tramos punto a punto para Assetto Corsa
          </p>
        </div>
      </header>

      <HealthIndicator health={health} onRetry={onRetryHealth} />

      <form className="config-form" onSubmit={handleFormSubmit} noValidate>
        <div className="field">
          <label className="field__label" htmlFor="track-name">
            Nombre del tramo
          </label>
          <input
            id="track-name"
            type="text"
            className="text-input"
            value={trackName}
            onChange={(e) => onTrackNameChange(e.target.value)}
            placeholder="Ej. Tramo Sierra Ejemplo"
            maxLength={80}
            required
            disabled={isBusy}
          />
          <div className="field__meta">
            <span>Se usará en ui_track.json y el nombre del .zip</span>
            <span className="tabular">{trackName.length}/80</span>
          </div>
        </div>

        <div className="field">
          <div className="field__label-row">
            <label className="field__label" htmlFor="road-width">
              Ancho de calzada
            </label>
            <span className="field__value-badge tabular">
              {roadWidth.toFixed(1)} m
            </span>
          </div>
          <input
            id="road-width"
            type="range"
            className="range-input"
            min="5"
            max="9"
            step="0.5"
            value={roadWidth}
            onChange={(e) => onRoadWidthChange(Number(e.target.value))}
            disabled={isBusy}
          />
          <div className="range-scale" aria-hidden="true">
            <span>5.0 m</span>
            <span>7.0 m</span>
            <span>9.0 m</span>
          </div>
        </div>

        <div className="field">
          <div className="field__label-row">
            <label className="field__label" htmlFor="elevation-smoothing">
              Suavizado de elevación
            </label>
            <span className="field__value-badge tabular">
              {elevationSmoothingPct}% ({smoothingFactor})
            </span>
          </div>
          <input
            id="elevation-smoothing"
            type="range"
            className="range-input"
            min="0"
            max="100"
            step="1"
            value={elevationSmoothingPct}
            onChange={(e) =>
              onElevationSmoothingPctChange(Number(e.target.value))
            }
            disabled={isBusy}
          />
          <div className="range-scale" aria-hidden="true">
            <span>0% fiel</span>
            <span>50%</span>
            <span>100% suave</span>
          </div>
        </div>

        <div className="toggle-group" role="group" aria-label="Opciones de generación">
          <label className="toggle-card toggle-card--compact" htmlFor="include-ortho">
            <input
              id="include-ortho"
              name="include_ortho"
              type="checkbox"
              className="toggle-input"
              checked={includeOrtho}
              onChange={(e) => onIncludeOrthoChange?.(e.target.checked)}
              disabled={isBusy}
            />
            <span className="toggle-switch" aria-hidden="true" />
            <span className="toggle-copy">
              <strong>Terreno 2D + Ortofoto satelital</strong>
              <span>
                Usa LiDAR IGN MDT05 (5 m) y ortofoto PNOA España/Canarias
              </span>
            </span>
          </label>

          <label className="toggle-card toggle-card--compact" htmlFor="include-scenery">
            <input
              id="include-scenery"
              name="include_scenery"
              type="checkbox"
              className="toggle-input"
              checked={includeScenery}
              onChange={(e) => onIncludeSceneryChange?.(e.target.checked)}
              disabled={isBusy}
            />
            <span className="toggle-switch" aria-hidden="true" />
            <span className="toggle-copy">
              <strong>Entorno 3D realista</strong>
              <span>
                Edificios reales (Catastro España / OSM), árboles, arcenes de grava, biondas, señales y pórticos
              </span>
            </span>
          </label>

          <label className="toggle-card toggle-card--compact" htmlFor="snap-to-road">
            <input
              id="snap-to-road"
              type="checkbox"
              className="toggle-input"
              checked={snapToRoad}
              onChange={(e) => onSnapToRoadChange?.(e.target.checked)}
              disabled={isBusy}
            />
            <span className="toggle-switch" aria-hidden="true" />
            <span className="toggle-copy">
              <strong>Seguir carreteras</strong>
              <span>
                Ajuste automático a carreteras y detección de rotondas
              </span>
            </span>
          </label>

          <label className="toggle-card toggle-card--compact" htmlFor="offline-demo">
            <input
              id="offline-demo"
              type="checkbox"
              className="toggle-input"
              checked={offlineDemo}
              onChange={(e) => onOfflineDemoChange(e.target.checked)}
              disabled={isBusy}
            />
            <span className="toggle-switch" aria-hidden="true" />
            <span className="toggle-copy">
              <strong>Modo demo offline</strong>
              <span>Usa el tramo de montaña determinista sin internet</span>
            </span>
          </label>
        </div>

        <section
          className={`lidar-card ${lidarInfo ? "lidar-card--loaded" : ""}`}
          aria-label="Nube de puntos PNOA-LiDAR"
        >
          <div className="lidar-card__header">
            <strong className="lidar-card__title">
              Nube de puntos PNOA-LiDAR (.laz / .las)
            </strong>
            <span
              className={`lidar-card__badge ${
                lidarInfo ? "lidar-card__badge--ok" : ""
              }`}
            >
              {lidarInfo ? "Cargado" : "Opcional"}
            </span>
          </div>

          <p className="lidar-card__hint">
            Opcional: descarga la tesela .laz del Centro de Descargas del CNIG
            para alturas de edificios, relieve y árboles reales.
          </p>

          <input
            ref={lidarInputRef}
            id="lidar-file-input"
            type="file"
            accept=".las,.laz"
            className="lidar-card__input"
            onChange={handleLidarFileChange}
            disabled={isBusy || isUploadingLidar}
          />

          {!lidarInfo ? (
            <button
              type="button"
              className="lidar-upload-btn"
              onClick={() => lidarInputRef.current?.click()}
              disabled={isBusy || isUploadingLidar}
            >
              {isUploadingLidar ? (
                <>
                  <span className="spinner spinner--xs" aria-hidden="true" />
                  Subiendo y analizando nube LiDAR...
                </>
              ) : (
                <>
                  <svg
                    width="15"
                    height="15"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.1"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                    <polyline points="17 8 12 3 7 8" />
                    <line x1="12" y1="3" x2="12" y2="15" />
                  </svg>
                  Seleccionar archivo .laz / .las
                </>
              )}
            </button>
          ) : (
            <div className="lidar-summary">
              <div className="lidar-summary__top">
                <code className="lidar-summary__file" title={lidarInfo.filename}>
                  {lidarInfo.filename}
                </code>
                <button
                  type="button"
                  className="lidar-remove-btn"
                  onClick={onClearLidar}
                  disabled={isBusy || isUploadingLidar}
                >
                  Quitar LiDAR
                </button>
              </div>

              <div className="lidar-summary__meta">
                <span className="lidar-summary__points tabular">
                  <strong>{formatCount(lidarInfo.point_count)}</strong> puntos
                </span>
                {lidarInfo.has_rgb && (
                  <span className="lidar-summary__rgb">RGB</span>
                )}
              </div>

              {lidarInfo.detected_crs && (
                <p className="lidar-summary__crs">{lidarInfo.detected_crs}</p>
              )}

              <div className="lidar-classes" aria-label="Clases de puntos LiDAR">
                <span className="lidar-class-chip lidar-class-chip--ground tabular">
                  Suelo <strong>{formatCount(lidarClasses.ground)}</strong>
                </span>
                <span className="lidar-class-chip lidar-class-chip--building tabular">
                  Edif. <strong>{formatCount(lidarClasses.building)}</strong>
                </span>
                <span className="lidar-class-chip lidar-class-chip--vegetation tabular">
                  Veg. <strong>{formatCount(lidarClasses.vegetation)}</strong>
                </span>
              </div>
            </div>
          )}

          {lidarError && (
            <p className="lidar-error" role="alert">
              {lidarError}
            </p>
          )}
        </section>

        <div className="route-summary-card">
          <div className="route-summary">
            <div>
              <span className="route-summary__label">Waypoints</span>
              <strong className="route-summary__value tabular">
                {pointsCount}
              </strong>
            </div>
            <div className="route-summary__divider" aria-hidden="true" />
            <div>
              <span className="route-summary__label">
                {isRoadDistance ? "Dist. carretera" : "Distancia aprox."}
              </span>
              <strong className="route-summary__value tabular">
                {formatDistance(distanceMeters)}
              </strong>
            </div>
          </div>

          {pointsCount >= 2 && (
            <div className="routing-meta">
              <span className={`routing-pill routing-pill--${routingMeta.key}`}>
                {isRouting && (
                  <span className="spinner spinner--xs" aria-hidden="true" />
                )}
                {routingMeta.label}
              </span>
              <span
                className={`roundabout-pill ${
                  roundabouts.length === 0 ? "roundabout-pill--muted" : ""
                }`}
              >
                &#x21bb; {roundabouts.length}{" "}
                {roundabouts.length === 1 ? "rotonda" : "rotondas"}
              </span>
            </div>
          )}

          {roundabouts.length > 0 && (
            <div className="roundabout-list" aria-label="Rotondas detectadas">
              {roundabouts.slice(0, 3).map((rb, idx) => (
                <span key={rb.id || `rb-${idx}`} className="roundabout-chip">
                  {rb.name || `Rotonda ${idx + 1}`}
                  {Number.isFinite(Number(rb.radius_m))
                    ? ` · ${Math.round(Number(rb.radius_m))} m`
                    : ""}
                </span>
              ))}
              {roundabouts.length > 3 && (
                <span className="roundabout-chip roundabout-chip--more">
                  +{roundabouts.length - 3} más
                </span>
              )}
            </div>
          )}

          {routingHint && <p className="routing-hint">{routingHint}</p>}
        </div>

        <button
          type="submit"
          className="submit-btn"
          disabled={!canSubmit || isBusy || isUploadingLidar}
        >
          {isBusy ? (
            <>
              <span className="spinner spinner--light" aria-hidden="true" />
              Generando tramo...
            </>
          ) : isUploadingLidar ? (
            <>
              <span className="spinner spinner--light" aria-hidden="true" />
              Procesando LiDAR...
            </>
          ) : (
            "Generar tramo para Assetto Corsa"
          )}
        </button>

        {validationHint && !isBusy && (
          <p className="validation-hint">{validationHint}</p>
        )}
      </form>

      {errorMessage && (
        <div className="error-banner" role="alert">
          <div className="error-banner__content">
            <strong>No se pudo completar la operación</strong>
            <p>{errorMessage}</p>
          </div>
          <button
            type="button"
            className="error-banner__close"
            onClick={onDismissError}
            aria-label="Cerrar error"
          >
            &times;
          </button>
        </div>
      )}

      <JobStatusCard job={job} />

      <footer className="sidebar__footer">
        Mapas: OSM, IGN PNOA y Esri · Procesado 100% local
      </footer>
    </aside>
  );
}
