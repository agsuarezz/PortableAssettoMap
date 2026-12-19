import React, { useEffect, useRef, useState } from "react";
import L from "leaflet";
import {
  DEFAULT_MAP_CENTER,
  DEFAULT_MAP_ZOOM,
  formatCoord,
  formatDistance,
  getRoutingSourceMeta,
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
  pnoa: {
    label: "PNOA España",
    url: "https://www.ign.es/wmts/pnoa-ma?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0&LAYER=OI.OrthoimageCoverage&STYLE=default&TILEMATRIXSET=GoogleMapsCompatible&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}&FORMAT=image/jpeg",
    options: {
      maxZoom: 20,
      attribution:
        'Ortofoto CC-BY 4.0 <a href="https://www.ign.es" target="_blank" rel="noreferrer">IGN España</a>',
    },
  },
  satellite: {
    label: "Esri",
    url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    options: {
      maxZoom: 19,
      attribution:
        "Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics",
    },
  },
};

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function createWaypointIcon(kind, label) {
  return L.divIcon({
    className: "ac-marker-wrapper",
    html: `<span class="ac-marker ac-marker--${kind}">${label}</span>`,
    iconSize: [28, 28],
    iconAnchor: [14, 14],
    tooltipAnchor: [0, -16],
  });
}

function createRoundaboutIcon() {
  return L.divIcon({
    className: "ac-roundabout-wrapper",
    html: `<span class="ac-roundabout-marker" aria-label="Rotonda">&#x21bb;</span>`,
    iconSize: [24, 24],
    iconAnchor: [12, 12],
    tooltipAnchor: [0, -14],
  });
}

export default function TrackMap({
  points,
  distanceMeters,
  snapToRoad,
  onSnapToRoadChange,
  routePreview,
  isRouting,
  routingHint,
  fitBoundsToken,
  isBusy,
  onAddPoint,
  onMovePoint,
  onUndoPoint,
  onClearPoints,
  onLoadDemo,
}) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);
  const tileLayerRef = useRef(null);
  const routeLayerRef = useRef(null);
  const onAddPointRef = useRef(onAddPoint);
  const onMovePointRef = useRef(onMovePoint);
  const [baseLayer, setBaseLayer] = useState("street");

  useEffect(() => {
    onAddPointRef.current = onAddPoint;
  }, [onAddPoint]);

  useEffect(() => {
    onMovePointRef.current = onMovePoint;
  }, [onMovePoint]);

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

  // Switch between OpenStreetMap, IGN PNOA-MA, and Esri World Imagery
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

  // Render road-following polyline, roundabouts, and draggable markers
  useEffect(() => {
    const group = routeLayerRef.current;
    if (!group) return;

    group.clearLayers();

    const waypointLatLngs = points.map((pt) => [pt.lat, pt.lon]);
    const previewGeometry =
      Array.isArray(routePreview?.geometry) && routePreview.geometry.length >= 2
        ? routePreview.geometry.map((pt) => [pt.lat, pt.lon])
        : null;
    const isSnappedRoute =
      Boolean(previewGeometry) &&
      routePreview?.routing_source !== "direct" &&
      Boolean(routePreview?.snapped ?? true);

    if (points.length >= 2) {
      if (isSnappedRoute && previewGeometry) {
        // Subtle dashed ghost line between raw waypoints while re-routing
        if (isRouting) {
          L.polyline(waypointLatLngs, {
            color: "#e2e8f0",
            weight: 2,
            opacity: 0.42,
            dashArray: "6 7",
            lineCap: "round",
            lineJoin: "round",
            interactive: false,
          }).addTo(group);
        }

        // Dark casing for high contrast over both satellite and street tiles
        L.polyline(previewGeometry, {
          color: "#090d14",
          weight: 8,
          opacity: isRouting ? 0.5 : 0.75,
          lineCap: "round",
          lineJoin: "round",
          interactive: false,
        }).addTo(group);

        // Foreground road-following racing line
        L.polyline(previewGeometry, {
          color: "#f43f5e",
          weight: 4,
          opacity: isRouting ? 0.68 : 0.96,
          lineCap: "round",
          lineJoin: "round",
          interactive: false,
        }).addTo(group);
      } else {
        // Direct / fallback straight connector between waypoints
        L.polyline(waypointLatLngs, {
          color: "#090d14",
          weight: 6,
          opacity: 0.55,
          dashArray: "8 8",
          lineCap: "round",
          lineJoin: "round",
          interactive: false,
        }).addTo(group);

        L.polyline(waypointLatLngs, {
          color: isRouting ? "#94a3b8" : "#f43f5e",
          weight: 3.5,
          opacity: 0.85,
          dashArray: "8 8",
          lineCap: "round",
          lineJoin: "round",
          interactive: false,
        }).addTo(group);
      }
    }

    // Highlight detected roundabouts
    const roundabouts = Array.isArray(routePreview?.roundabouts)
      ? routePreview.roundabouts
      : [];

    roundabouts.forEach((rb) => {
      const hasRing =
        Array.isArray(rb?.ring_latlon) && rb.ring_latlon.length >= 3;
      const lat = Number(rb?.lat);
      const lon = Number(rb?.lon);
      const radiusM = Number(rb?.radius_m);

      if (hasRing) {
        const ringLatLngs = rb.ring_latlon.map((pt) => [pt.lat, pt.lon]);
        L.polygon(ringLatLngs, {
          color: "#090d14",
          weight: 6,
          opacity: 0.6,
          fill: false,
          interactive: false,
        }).addTo(group);

        L.polygon(ringLatLngs, {
          color: "#f59e0b",
          weight: 3,
          opacity: 0.95,
          fillColor: "#f59e0b",
          fillOpacity: 0.22,
          interactive: false,
        }).addTo(group);
      } else if (
        Number.isFinite(lat) &&
        Number.isFinite(lon) &&
        Number.isFinite(radiusM) &&
        radiusM > 0
      ) {
        L.circle([lat, lon], {
          radius: radiusM,
          color: "#f59e0b",
          weight: 3,
          opacity: 0.95,
          fillColor: "#f59e0b",
          fillOpacity: 0.22,
          interactive: false,
        }).addTo(group);
      }

      if (Number.isFinite(lat) && Number.isFinite(lon)) {
        const rbLabel = escapeHtml(rb?.name || "Rotonda");
        const radiusLabel = Number.isFinite(radiusM)
          ? `Radio: ${Math.round(radiusM)} m`
          : "Radio: —";

        const rbMarker = L.marker([lat, lon], {
          icon: createRoundaboutIcon(),
          zIndexOffset: 650,
        });

        rbMarker.bindTooltip(
          `<div class="ac-tooltip"><strong>${rbLabel}</strong><span>${radiusLabel}</span></div>`,
          {
            direction: "top",
            opacity: 0.96,
          }
        );

        rbMarker.addTo(group);
      }
    });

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
        draggable: !isBusy,
        zIndexOffset: isStart || isEnd ? 500 : 100,
      });

      marker.on("dragend", (event) => {
        const nextLatLng = event.target.getLatLng();
        onMovePointRef.current?.(idx, {
          lat: nextLatLng.lat,
          lon: nextLatLng.lng,
        });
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
  }, [points, routePreview, isRouting, isBusy]);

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

  const routingSource = snapToRoad ? routePreview?.routing_source : "direct";
  const routingMeta = getRoutingSourceMeta(routingSource, isRouting);
  const roundaboutCount = Array.isArray(routePreview?.roundabouts)
    ? routePreview.roundabouts.length
    : 0;
  const isRoadDistance =
    points.length >= 2 &&
    Boolean(routePreview?.snapped) &&
    routePreview?.routing_source !== "direct";

  const hintText =
    points.length === 0
      ? "Haz clic en el mapa para marcar el punto de Inicio."
      : points.length === 1
        ? "Añade al menos un punto más para definir el Fin del tramo."
        : "Haz clic para añadir puntos o arrástralos para ajustar el trazado.";

  return (
    <section className="map-stage" aria-label="Mapa interactivo del tramo">
      <div ref={containerRef} className="map-canvas" />

      <div className="map-toolbar" role="toolbar" aria-label="Controles del mapa">
        <div
          className="layer-switch layer-switch--triple"
          role="group"
          aria-label="Capa del mapa"
        >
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

        <div
          className="layer-switch routing-switch"
          role="group"
          aria-label="Modo de trazado"
        >
          <button
            type="button"
            className={`layer-switch__btn ${snapToRoad ? "is-active is-snap" : ""}`}
            onClick={() => onSnapToRoadChange?.(true)}
            disabled={isBusy}
            aria-pressed={snapToRoad}
          >
            Seguir carreteras
          </button>
          <button
            type="button"
            className={`layer-switch__btn ${!snapToRoad ? "is-active" : ""}`}
            onClick={() => onSnapToRoadChange?.(false)}
            disabled={isBusy}
            aria-pressed={!snapToRoad}
          >
            Trazado libre
          </button>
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
            <span className="telemetry-chip__label">
              {isRoadDistance ? "Distancia ruta" : "Distancia"}
            </span>
            <strong className="telemetry-chip__value">
              {formatDistance(distanceMeters)}
            </strong>
          </div>
          <span className={`routing-pill routing-pill--${routingMeta.key}`}>
            {isRouting && (
              <span className="spinner spinner--xs" aria-hidden="true" />
            )}
            {routingMeta.label}
          </span>
          {roundaboutCount > 0 && (
            <span
              className="roundabout-pill"
              title={`${roundaboutCount} rotonda(s) detectada(s)`}
            >
              &#x21bb; {roundaboutCount}
            </span>
          )}
          <div className="telemetry-legend" aria-hidden="true">
            <span className="legend-dot legend-dot--start">Inicio</span>
            <span className="legend-dot legend-dot--mid">Paso</span>
            <span className="legend-dot legend-dot--end">Fin</span>
            {roundaboutCount > 0 && (
              <span className="legend-dot legend-dot--roundabout">Rotonda</span>
            )}
          </div>
        </div>
        <p className="telemetry-hint">{hintText}</p>
        {routingHint && <p className="telemetry-hint--warn">{routingHint}</p>}
      </div>
    </section>
  );
}
