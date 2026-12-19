import React, { useEffect, useRef, useState } from "react";
import L from "leaflet";
import {
  DEFAULT_MAP_CENTER,
  DEFAULT_MAP_ZOOM,
  formatCoord,
  formatDistance,
} from "../utils/geo.js";

const TILE_LAYERS = {
  street: {
    label: "Mapa",
    url: "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
    options: {
      maxZoom: 19,
      attribution:
        '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap</a>',
    },
  },
  satellite: {
    label: "Satélite",
    url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    options: {
      maxZoom: 19,
      attribution:
        "Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics",
    },
  },
};

function createWaypointIcon(kind, label) {
  return L.divIcon({
    className: "ac-marker-wrapper",
    html: `<span class="ac-marker ac-marker--${kind}">${label}</span>`,
    iconSize: [28, 28],
    iconAnchor: [14, 14],
    tooltipAnchor: [0, -16],
  });
}

export default function TrackMap({
  points,
  distanceMeters,
  fitBoundsToken,
  isBusy,
  onAddPoint,
  onUndoPoint,
  onClearPoints,
  onLoadDemo,
}) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);
  const tileLayerRef = useRef(null);
  const routeLayerRef = useRef(null);
  const onAddPointRef = useRef(onAddPoint);
  const [baseLayer, setBaseLayer] = useState("street");

  useEffect(() => {
    onAddPointRef.current = onAddPoint;
  }, [onAddPoint]);

  // Initialize Leaflet map once
  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;

    const map = L.map(containerRef.current, {
      center: DEFAULT_MAP_CENTER,
      zoom: DEFAULT_MAP_ZOOM,
      zoomControl: false,
      preferCanvas: false,
    });

    L.control.zoom({ position: "bottomright" }).addTo(map);

    const routeGroup = L.layerGroup().addTo(map);
    const initialTileConfig = TILE_LAYERS.street;
    const tileLayer = L.tileLayer(
      initialTileConfig.url,
      initialTileConfig.options
    ).addTo(map);

    map.on("click", (event) => {
      onAddPointRef.current?.({
        lat: event.latlng.lat,
        lon: event.latlng.lng,
      });
    });

    mapRef.current = map;
    tileLayerRef.current = tileLayer;
    routeLayerRef.current = routeGroup;

    // Ensure proper layout calculation after flex/grid paint
    const resizeTimer = window.setTimeout(() => {
      map.invalidateSize();
    }, 100);

    return () => {
      window.clearTimeout(resizeTimer);
      map.remove();
      mapRef.current = null;
      tileLayerRef.current = null;
      routeLayerRef.current = null;
    };
  }, []);

  // Switch between OpenStreetMap and Esri World Imagery
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;

    if (tileLayerRef.current) {
      map.removeLayer(tileLayerRef.current);
    }

    const config = TILE_LAYERS[baseLayer] || TILE_LAYERS.street;
    const nextLayer = L.tileLayer(config.url, config.options).addTo(map);
    nextLayer.bringToBack();
    tileLayerRef.current = nextLayer;
  }, [baseLayer]);

  // Render markers and polyline whenever waypoints change
  useEffect(() => {
    const group = routeLayerRef.current;
    if (!group) return;

    group.clearLayers();

    if (points.length >= 2) {
      const latLngs = points.map((pt) => [pt.lat, pt.lon]);

      // Dark casing for high contrast over both satellite and street tiles
      L.polyline(latLngs, {
        color: "#090d14",
        weight: 8,
        opacity: 0.72,
        lineCap: "round",
        lineJoin: "round",
        interactive: false,
      }).addTo(group);

      // Foreground racing line
      L.polyline(latLngs, {
        color: "#f43f5e",
        weight: 4,
        opacity: 0.96,
        lineCap: "round",
        lineJoin: "round",
        interactive: false,
      }).addTo(group);
    }

    points.forEach((pt, idx) => {
      const isStart = idx === 0;
      const isEnd = points.length >= 2 && idx === points.length - 1;

      let kind = "mid";
      let badge = String(idx);
      let title = `Paso ${idx}`;

      if (isStart) {
        kind = "start";
        badge = "I";
        title = "Inicio";
      } else if (isEnd) {
        kind = "end";
        badge = "F";
        title = "Fin";
      }

      const marker = L.marker([pt.lat, pt.lon], {
        icon: createWaypointIcon(kind, badge),
        zIndexOffset: isStart || isEnd ? 500 : 100,
      });

      marker.bindTooltip(
        `<div class="ac-tooltip"><strong>${title}</strong><span>${formatCoord(
          pt.lat
        )}, ${formatCoord(pt.lon)}</span></div>`,
        {
          direction: "top",
          opacity: 0.96,
        }
      );

      marker.addTo(group);
    });
  }, [points]);

  // Fit bounds when explicitly requested (e.g. demo preset loaded)
  useEffect(() => {
    const map = mapRef.current;
    if (!map || fitBoundsToken === 0 || points.length === 0) return;

    const bounds = L.latLngBounds(points.map((pt) => [pt.lat, pt.lon]));
    map.fitBounds(bounds, {
      padding: [64, 64],
      maxZoom: 15,
      animate: true,
    });
  }, [fitBoundsToken]);

  const hintText =
    points.length === 0
      ? "Haz clic en el mapa para marcar el punto de Inicio."
      : points.length === 1
        ? "Añade al menos un punto más para definir el Fin del tramo."
        : "Sigue haciendo clic para añadir puntos intermedios o ajustar el final.";

  return (
    <section className="map-stage" aria-label="Mapa interactivo del tramo">
      <div ref={containerRef} className="map-canvas" />

      <div className="map-toolbar" role="toolbar" aria-label="Controles del mapa">
        <div className="layer-switch" role="group" aria-label="Capa del mapa">
          {Object.entries(TILE_LAYERS).map(([key, layer]) => (
            <button
              key={key}
              type="button"
              className={`layer-switch__btn ${
                baseLayer === key ? "is-active" : ""
              }`}
              onClick={() => setBaseLayer(key)}
              aria-pressed={baseLayer === key}
            >
              {layer.label}
            </button>
          ))}
        </div>

        <div className="toolbar-divider" aria-hidden="true" />

        <div className="toolbar-actions">
          <button
            type="button"
            className="map-btn"
            onClick={onUndoPoint}
            disabled={points.length === 0 || isBusy}
            title="Deshacer último punto"
          >
            Deshacer
          </button>
          <button
            type="button"
            className="map-btn"
            onClick={onClearPoints}
            disabled={points.length === 0 || isBusy}
            title="Limpiar todos los puntos"
          >
            Limpiar
          </button>
          <button
            type="button"
            className="map-btn map-btn--accent"
            onClick={onLoadDemo}
            disabled={isBusy}
            title="Cargar un tramo de montaña de demostración"
          >
            Cargar tramo demo (offline)
          </button>
        </div>
      </div>

      <div className="map-telemetry" aria-live="polite">
        <div className="telemetry-metrics">
          <div className="telemetry-chip">
            <span className="telemetry-chip__label">Puntos</span>
            <strong className="telemetry-chip__value">{points.length}</strong>
          </div>
          <div className="telemetry-chip">
            <span className="telemetry-chip__label">Distancia recta</span>
            <strong className="telemetry-chip__value">
              {formatDistance(distanceMeters)}
            </strong>
          </div>
          <div className="telemetry-legend" aria-hidden="true">
            <span className="legend-dot legend-dot--start">Inicio</span>
            <span className="legend-dot legend-dot--mid">Paso</span>
            <span className="legend-dot legend-dot--end">Fin</span>
          </div>
        </div>
        <p className="telemetry-hint">{hintText}</p>
      </div>
    </section>
  );
}
