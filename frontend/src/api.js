export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL || "http://localhost:8000"
).replace(/\/$/, "");

export const ACTIVE_JOB_STATUSES = new Set([
  "queued",
  "processing_gis",
  "generating_3d",
  "packaging",
]);

async function parseErrorDetail(response, fallbackMessage) {
  try {
    const data = await response.json();
    if (typeof data?.detail === "string" && data.detail.trim()) {
      return data.detail;
    }
    if (Array.isArray(data?.detail) && data.detail.length > 0) {
      return data.detail
        .map((item) => item?.msg || JSON.stringify(item))
        .join(" · ");
    }
    if (typeof data?.error === "string" && data.error.trim()) {
      return data.error;
    }
  } catch {
    // Ignore JSON parse errors and fall back to status text.
  }
  return fallbackMessage;
}

export async function fetchHealth(signal) {
  const response = await fetch(`${API_BASE_URL}/health`, {
    method: "GET",
    headers: { Accept: "application/json" },
    signal,
  });

  if (!response.ok) {
    throw new Error(
      await parseErrorDetail(
        response,
        `El backend respondió con estado HTTP ${response.status}.`
      )
    );
  }

  return response.json();
}

function normalizeLatLonList(list) {
  return list.map((pt) => ({
    lat: Number(pt.lat.toFixed(6)),
    lon: Number(pt.lon.toFixed(6)),
  }));
}

export async function fetchRoutePreview(
  { waypoints, snap_to_road = true, offline_demo = false },
  signal
) {
  const payload = {
    waypoints: normalizeLatLonList(waypoints),
    snap_to_road: Boolean(snap_to_road),
    offline_demo: Boolean(offline_demo),
  };

  const response = await fetch(`${API_BASE_URL}/route/preview`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
    },
    body: JSON.stringify(payload),
    signal,
  });

  if (!response.ok) {
    throw new Error(
      await parseErrorDetail(
        response,
        `No se pudo calcular la ruta (HTTP ${response.status}).`
      )
    );
  }

  return response.json();
}

export async function uploadLidarFile(file, refPoint = null) {
  const formData = new FormData();
  formData.append("file", file);

  const url = new URL(`${API_BASE_URL}/lidar/upload`);
  if (
    refPoint &&
    Number.isFinite(Number(refPoint.lat)) &&
    Number.isFinite(Number(refPoint.lon))
  ) {
    url.searchParams.set("ref_lat", String(Number(refPoint.lat).toFixed(6)));
    url.searchParams.set("ref_lon", String(Number(refPoint.lon).toFixed(6)));
  }

  const response = await fetch(url.toString(), {
    method: "POST",
    headers: { Accept: "application/json" },
    body: formData,
  });

  if (!response.ok) {
    throw new Error(
      await parseErrorDetail(
        response,
        `No se pudo subir la nube LiDAR (HTTP ${response.status}).`
      )
    );
  }

  return response.json();
}

export async function submitGenerateJob({
  name,
  points,
  road_width,
  elevation_smoothing,
  offline_demo,
  snap_to_road = true,
  routed_points = null,
  roundabouts = null,
  include_scenery = true,
  include_ortho = true,
  lidar_id = null,
}) {
  const payload = {
    name,
    points: normalizeLatLonList(points),
    road_width,
    elevation_smoothing,
    offline_demo,
    snap_to_road: Boolean(snap_to_road),
    routed_points:
      Array.isArray(routed_points) && routed_points.length >= 2
        ? normalizeLatLonList(routed_points)
        : null,
    roundabouts:
      Array.isArray(roundabouts) && roundabouts.length > 0 ? roundabouts : null,
    include_scenery: Boolean(include_scenery),
    include_ortho: Boolean(include_ortho),
    lidar_id: lidar_id || null,
  };

  const response = await fetch(`${API_BASE_URL}/generate`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
    },
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    throw new Error(
      await parseErrorDetail(
        response,
        `No se pudo iniciar la generación (HTTP ${response.status}).`
      )
    );
  }

  return response.json();
}

export async function fetchJobStatus(jobId, signal) {
  const response = await fetch(
    `${API_BASE_URL}/jobs/${encodeURIComponent(jobId)}`,
    {
      method: "GET",
      headers: { Accept: "application/json" },
      signal,
    }
  );

  if (!response.ok) {
    throw new Error(
      await parseErrorDetail(
        response,
        `No se pudo consultar el estado del trabajo (HTTP ${response.status}).`
      )
    );
  }

  return response.json();
}

export function getDownloadUrl(downloadPath) {
  if (!downloadPath) return null;
  if (/^https?:\/\//i.test(downloadPath)) {
    return downloadPath;
  }
  const normalizedPath = downloadPath.startsWith("/")
    ? downloadPath
    : `/${downloadPath}`;
  return `${API_BASE_URL}${normalizedPath}`;
}
