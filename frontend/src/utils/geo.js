const EARTH_RADIUS_M = 6371000;

export const DEFAULT_MAP_CENTER = [40.7875, -3.9985];
export const DEFAULT_MAP_ZOOM = 14;

/**
 * Realistic winding mountain touge preset (Sierra de Guadarrama area).
 * Used for offline demo preview and deterministic testing.
 */
export const DEMO_ROUTE_NAME = "Tramo Sierra Ejemplo";
export const DEMO_ROUTE_POINTS = [
  { lat: 40.7832, lon: -4.0064 },
  { lat: 40.7848, lon: -4.0038 },
  { lat: 40.7861, lon: -4.0049 },
  { lat: 40.7875, lon: -4.0021 },
  { lat: 40.7889, lon: -4.0032 },
  { lat: 40.7902, lon: -4.0001 },
  { lat: 40.7916, lon: -3.9988 },
  { lat: 40.7931, lon: -3.9964 },
  { lat: 40.7945, lon: -3.9939 },
  { lat: 40.7960, lon: -3.9918 },
];

function toRadians(degrees) {
  return (degrees * Math.PI) / 180;
}

/**
 * Great-circle distance between two {lat, lon} coordinates in meters (Haversine).
 */
export function haversineDistanceMeters(a, b) {
  const dLat = toRadians(b.lat - a.lat);
  const dLon = toRadians(b.lon - a.lon);
  const lat1 = toRadians(a.lat);
  const lat2 = toRadians(b.lat);

  const sinDLat = Math.sin(dLat / 2);
  const sinDLon = Math.sin(dLon / 2);
  const h =
    sinDLat * sinDLat +
    Math.cos(lat1) * Math.cos(lat2) * sinDLon * sinDLon;

  return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1, Math.sqrt(h)));
}

/**
 * Total polyline straight-line distance across ordered waypoints in meters.
 */
export function calculateRouteDistanceMeters(points) {
  if (!Array.isArray(points) || points.length < 2) {
    return 0;
  }
  let total = 0;
  for (let i = 1; i < points.length; i += 1) {
    total += haversineDistanceMeters(points[i - 1], points[i]);
  }
  return total;
}

/**
 * Format distance cleanly in meters or kilometers for Spanish UI.
 */
export function formatDistance(meters) {
  if (!Number.isFinite(meters) || meters <= 0) {
    return "0 m";
  }
  if (meters < 1000) {
    return `${Math.round(meters).toLocaleString("es-ES")} m`;
  }
  return `${(meters / 1000).toLocaleString("es-ES", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} km`;
}

/**
 * Format elevation gain cleanly in meters.
 */
export function formatElevation(meters) {
  if (!Number.isFinite(meters)) {
    return "—";
  }
  return `${Math.round(meters).toLocaleString("es-ES")} m`;
}

/**
 * Format a coordinate to compact decimal degrees.
 */
export function formatCoord(value) {
  return Number(value).toFixed(5);
}

/**
 * UI metadata for routing_source values returned by POST /route/preview.
 */
export function getRoutingSourceMeta(source, isRouting = false) {
  if (isRouting) {
    return { key: "loading", label: "Calculando..." };
  }
  switch (source) {
    case "osrm":
      return { key: "osrm", label: "OSRM" };
    case "overpass":
      return { key: "overpass", label: "Overpass" };
    case "offline_demo":
      return { key: "offline_demo", label: "Demo offline" };
    case "direct":
      return { key: "direct", label: "Libre" };
    default:
      return { key: "direct", label: "Libre" };
  }
}
