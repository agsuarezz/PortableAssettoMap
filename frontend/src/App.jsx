import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ACTIVE_JOB_STATUSES,
  API_BASE_URL,
  fetchHealth,
  fetchJobStatus,
  fetchRoutePreview,
  submitGenerateJob,
  uploadLidarFile,
} from "./api.js";
import ControlPanel from "./components/ControlPanel.jsx";
import TrackMap from "./components/TrackMap.jsx";
import {
  DEMO_ROUTE_NAME,
  DEMO_ROUTE_POINTS,
  calculateRouteDistanceMeters,
} from "./utils/geo.js";

const POLL_INTERVAL_MS = 1500;
const MAX_CONSECUTIVE_POLL_ERRORS = 3;
const ROUTE_DEBOUNCE_MS = 250;

function buildDirectPreview(points) {
  return {
    geometry: points.map((pt) => ({ lat: pt.lat, lon: pt.lon })),
    distance_m: calculateRouteDistanceMeters(points),
    snapped: false,
    routing_source: "direct",
    roundabouts: [],
    features: [],
    suggested_road_width: null,
  };
}

export default function App() {
  const [trackName, setTrackName] = useState(DEMO_ROUTE_NAME);
  const [points, setPoints] = useState([]);
  const [roadWidth, setRoadWidth] = useState(7.0);
  const [elevationSmoothingPct, setElevationSmoothingPct] = useState(50);
  const [offlineDemo, setOfflineDemo] = useState(false);
  const [snapToRoad, setSnapToRoad] = useState(true);
  const [includeOrtho, setIncludeOrtho] = useState(true);
  const [includeScenery, setIncludeScenery] = useState(true);
  const [lidarInfo, setLidarInfo] = useState(null);
  const [isUploadingLidar, setIsUploadingLidar] = useState(false);
  const [lidarError, setLidarError] = useState("");
  const [routePreview, setRoutePreview] = useState(null);
  const [isRouting, setIsRouting] = useState(false);
  const [routingHint, setRoutingHint] = useState("");
  const [fitBoundsToken, setFitBoundsToken] = useState(0);

  const [health, setHealth] = useState({
    loading: true,
    ok: false,
    blenderAvailable: false,
    blenderPath: null,
  });

  const [job, setJob] = useState(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  const pollTimerRef = useRef(null);
  const pollAbortRef = useRef(null);
  const pollErrorsRef = useRef(0);
  const routeTimerRef = useRef(null);
  const routeAbortRef = useRef(null);

  const straightDistanceMeters = useMemo(
    () => calculateRouteDistanceMeters(points),
    [points]
  );

  const distanceMeters =
    points.length >= 2 &&
    routePreview &&
    Number.isFinite(Number(routePreview.distance_m))
      ? Number(routePreview.distance_m)
      : straightDistanceMeters;

  const isJobActive = Boolean(job && ACTIVE_JOB_STATUSES.has(job.status));
  const isBusy = isSubmitting || isJobActive;

  const trimmedName = trackName.trim();
  const hasValidName = trimmedName.length >= 1 && trimmedName.length <= 80;
  const hasValidRoute = offlineDemo || points.length >= 2;
  const canSubmit = hasValidName && hasValidRoute;

  let validationHint = "";
  if (!hasValidName) {
    validationHint = "Introduce un nombre para el tramo (1 a 80 caracteres).";
  } else if (!hasValidRoute) {
    validationHint =
      "Marca al menos 2 puntos en el mapa o activa el modo demo offline.";
  }

  const checkHealth = useCallback(async () => {
    setHealth((prev) => ({ ...prev, loading: true }));
    try {
      const data = await fetchHealth();
      setHealth({
        loading: false,
        ok: data?.status === "ok",
        blenderAvailable: Boolean(data?.blender_available),
        blenderPath: data?.blender_path || null,
      });
    } catch {
      setHealth({
        loading: false,
        ok: false,
        blenderAvailable: false,
        blenderPath: null,
      });
    }
  }, []);

  useEffect(() => {
    checkHealth();
  }, [checkHealth]);

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (pollAbortRef.current) {
      pollAbortRef.current.abort();
      pollAbortRef.current = null;
    }
  }, []);

  useEffect(() => () => stopPolling(), [stopPolling]);

  const pollJob = useCallback(
    (jobId) => {
      stopPolling();

      const runCheck = async () => {
        const controller = new AbortController();
        pollAbortRef.current = controller;

        try {
          const data = await fetchJobStatus(jobId, controller.signal);
          pollErrorsRef.current = 0;
          setJob(data);

          if (data.status === "failed") {
            setErrorMessage(
              data.error || "La generación del tramo falló en el backend."
            );
            return;
          }

          if (ACTIVE_JOB_STATUSES.has(data.status)) {
            pollTimerRef.current = window.setTimeout(runCheck, POLL_INTERVAL_MS);
          }
        } catch (err) {
          if (err?.name === "AbortError") return;

          pollErrorsRef.current += 1;
          if (pollErrorsRef.current >= MAX_CONSECUTIVE_POLL_ERRORS) {
            setErrorMessage(
              `Se perdió la conexión con el backend (${API_BASE_URL}) al consultar el progreso.`
            );
            return;
          }
          pollTimerRef.current = window.setTimeout(runCheck, POLL_INTERVAL_MS);
        }
      };

      pollTimerRef.current = window.setTimeout(runCheck, POLL_INTERVAL_MS);
    },
    [stopPolling]
  );

  useEffect(() => {
    if (routeTimerRef.current !== null) {
      window.clearTimeout(routeTimerRef.current);
      routeTimerRef.current = null;
    }
    if (routeAbortRef.current) {
      routeAbortRef.current.abort();
      routeAbortRef.current = null;
    }

    if (!snapToRoad) {
      setIsRouting(false);
      setRoutingHint("");
      setRoutePreview(points.length >= 2 ? buildDirectPreview(points) : null);
      return undefined;
    }

    if (points.length < 2) {
      setIsRouting(false);
      setRoutingHint("");
      setRoutePreview(null);
      return undefined;
    }

    setIsRouting(true);
    setRoutingHint("");

    const controller = new AbortController();
    routeAbortRef.current = controller;

    routeTimerRef.current = window.setTimeout(async () => {
      try {
        const preview = await fetchRoutePreview(
          {
            waypoints: points,
            snap_to_road: true,
            offline_demo: Boolean(offlineDemo),
          },
          controller.signal
        );
        if (controller.signal.aborted) return;
        setRoutePreview(preview);
        setRoutingHint("");
      } catch (err) {
        if (err?.name === "AbortError" || controller.signal.aborted) return;
        setRoutePreview(buildDirectPreview(points));
        setRoutingHint(
          "No se pudo ajustar a la carretera; usando trazado directo."
        );
      } finally {
        if (!controller.signal.aborted) {
          setIsRouting(false);
        }
      }
    }, ROUTE_DEBOUNCE_MS);

    return () => {
      if (routeTimerRef.current !== null) {
        window.clearTimeout(routeTimerRef.current);
        routeTimerRef.current = null;
      }
      controller.abort();
      if (routeAbortRef.current === controller) {
        routeAbortRef.current = null;
      }
    };
  }, [points, snapToRoad, offlineDemo]);

  const handleAddPoint = useCallback(
    (point) => {
      if (isBusy) return;
      setPoints((prev) => [...prev, point]);
    },
    [isBusy]
  );

  const handleMovePoint = useCallback(
    (index, nextPoint) => {
      if (isBusy) return;
      setPoints((prev) => {
        if (index < 0 || index >= prev.length) return prev;
        const updated = prev.slice();
        updated[index] = {
          lat: nextPoint.lat,
          lon: nextPoint.lon,
        };
        return updated;
      });
    },
    [isBusy]
  );

  const handleUndoPoint = useCallback(() => {
    if (isBusy) return;
    setPoints((prev) => prev.slice(0, -1));
  }, [isBusy]);

  const handleClearPoints = useCallback(() => {
    if (isBusy) return;
    setPoints([]);
    setRoutePreview(null);
    setRoutingHint("");
  }, [isBusy]);

  const handleLoadDemo = useCallback(() => {
    if (isBusy) return;
    setPoints(DEMO_ROUTE_POINTS.map((pt) => ({ ...pt })));
    setTrackName((prev) => (prev.trim() ? prev : DEMO_ROUTE_NAME));
    setOfflineDemo(true);
    setErrorMessage("");
    setFitBoundsToken((prev) => prev + 1);
  }, [isBusy]);

  const handleUploadLidar = useCallback(
    async (file) => {
      if (!file || isBusy || isUploadingLidar) return;
      const lowerName = (file.name || "").toLowerCase();
      if (!lowerName.endsWith(".las") && !lowerName.endsWith(".laz")) {
        setLidarError(
          "Formato no compatible. Selecciona un archivo .las o .laz."
        );
        return;
      }

      setLidarError("");
      setIsUploadingLidar(true);
      try {
        const refPoint = points.length > 0 ? points[0] : null;
        const data = await uploadLidarFile(file, refPoint);
        setLidarInfo(data);
      } catch (err) {
        const message =
          err instanceof TypeError
            ? `No se pudo conectar con el backend en ${API_BASE_URL} al subir el archivo LiDAR.`
            : err?.message || "No se pudo procesar la nube LiDAR.";
        setLidarError(message);
      } finally {
        setIsUploadingLidar(false);
      }
    },
    [isBusy, isUploadingLidar, points]
  );

  const handleClearLidar = useCallback(() => {
    if (isBusy || isUploadingLidar) return;
    setLidarInfo(null);
    setLidarError("");
  }, [isBusy, isUploadingLidar]);

  const handleSubmit = useCallback(async () => {
    if (!canSubmit || isBusy || isUploadingLidar) return;

    stopPolling();
    pollErrorsRef.current = 0;
    setErrorMessage("");
    setIsSubmitting(true);

    try {
      const response = await submitGenerateJob({
        name: trimmedName,
        points,
        road_width: Number(roadWidth),
        elevation_smoothing: Number((elevationSmoothingPct / 100).toFixed(2)),
        offline_demo: Boolean(offlineDemo),
        snap_to_road: Boolean(snapToRoad),
        routed_points: routePreview?.geometry?.length
          ? routePreview.geometry
          : null,
        roundabouts: routePreview?.roundabouts?.length
          ? routePreview.roundabouts
          : null,
        include_ortho: Boolean(includeOrtho),
        include_scenery: Boolean(includeScenery),
        lidar_id: lidarInfo?.lidar_id || null,
      });

      setJob(response);
      if (response?.job_id && ACTIVE_JOB_STATUSES.has(response.status)) {
        pollJob(response.job_id);
      }
    } catch (err) {
      const message =
        err instanceof TypeError
          ? `No se pudo conectar con el backend en ${API_BASE_URL}. Comprueba que FastAPI esté iniciado.`
          : err?.message || "No se pudo iniciar la generación del tramo.";
      setErrorMessage(message);
    } finally {
      setIsSubmitting(false);
    }
  }, [
    canSubmit,
    isBusy,
    stopPolling,
    trimmedName,
    points,
    roadWidth,
    elevationSmoothingPct,
    offlineDemo,
    snapToRoad,
    includeOrtho,
    includeScenery,
    lidarInfo,
    isUploadingLidar,
    routePreview,
    pollJob,
  ]);

  return (
    <main className="app-shell">
      <ControlPanel
        trackName={trackName}
        onTrackNameChange={setTrackName}
        roadWidth={roadWidth}
        onRoadWidthChange={setRoadWidth}
        elevationSmoothingPct={elevationSmoothingPct}
        onElevationSmoothingPctChange={setElevationSmoothingPct}
        offlineDemo={offlineDemo}
        onOfflineDemoChange={setOfflineDemo}
        snapToRoad={snapToRoad}
        onSnapToRoadChange={setSnapToRoad}
        includeOrtho={includeOrtho}
        onIncludeOrthoChange={setIncludeOrtho}
        includeScenery={includeScenery}
        onIncludeSceneryChange={setIncludeScenery}
        lidarInfo={lidarInfo}
        isUploadingLidar={isUploadingLidar}
        lidarError={lidarError}
        onUploadLidar={handleUploadLidar}
        onClearLidar={handleClearLidar}
        routePreview={routePreview}
        isRouting={isRouting}
        routingHint={routingHint}
        pointsCount={points.length}
        distanceMeters={distanceMeters}
        health={health}
        onRetryHealth={checkHealth}
        isBusy={isBusy}
        canSubmit={canSubmit}
        validationHint={validationHint}
        errorMessage={errorMessage}
        onDismissError={() => setErrorMessage("")}
        job={job}
        onSubmit={handleSubmit}
      />

      <TrackMap
        points={points}
        distanceMeters={distanceMeters}
        snapToRoad={snapToRoad}
        onSnapToRoadChange={setSnapToRoad}
        includeOrtho={includeOrtho}
        onIncludeOrthoChange={setIncludeOrtho}
        includeScenery={includeScenery}
        onIncludeSceneryChange={setIncludeScenery}
        lidarInfo={lidarInfo}
        isUploadingLidar={isUploadingLidar}
        lidarError={lidarError}
        onUploadLidar={handleUploadLidar}
        onClearLidar={handleClearLidar}
        routePreview={routePreview}
        isRouting={isRouting}
        routingHint={routingHint}
        fitBoundsToken={fitBoundsToken}
        isBusy={isBusy}
        onAddPoint={handleAddPoint}
        onMovePoint={handleMovePoint}
        onUndoPoint={handleUndoPoint}
        onClearPoints={handleClearPoints}
        onLoadDemo={handleLoadDemo}
      />
    </main>
  );
}
