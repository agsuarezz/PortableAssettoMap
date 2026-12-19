import React from "react";
import { API_BASE_URL } from "../api.js";
import { formatDistance } from "../utils/geo.js";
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

export default function ControlPanel({
  trackName,
  onTrackNameChange,
  roadWidth,
  onRoadWidthChange,
  elevationSmoothingPct,
  onElevationSmoothingPctChange,
  offlineDemo,
  onOfflineDemoChange,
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
  const smoothingFactor = (elevationSmoothingPct / 100).toFixed(2);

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

        <label className="toggle-card" htmlFor="offline-demo">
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

        <div className="route-summary">
          <div>
            <span className="route-summary__label">Waypoints</span>
            <strong className="route-summary__value tabular">
              {pointsCount}
            </strong>
          </div>
          <div className="route-summary__divider" aria-hidden="true" />
          <div>
            <span className="route-summary__label">Distancia aprox.</span>
            <strong className="route-summary__value tabular">
              {formatDistance(distanceMeters)}
            </strong>
          </div>
        </div>

        <button
          type="submit"
          className="submit-btn"
          disabled={!canSubmit || isBusy}
        >
          {isBusy ? (
            <>
              <span className="spinner spinner--light" aria-hidden="true" />
              Generando tramo...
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
        Mapas: OpenStreetMap y Esri World Imagery · Procesado 100% local
      </footer>
    </aside>
  );
}
