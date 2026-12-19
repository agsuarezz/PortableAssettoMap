"""Pydantic v2 request and response models for the track generator API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

JobStatus = Literal[
    "queued",
    "processing_gis",
    "generating_3d",
    "packaging",
    "completed",
    "failed",
]


class LatLonPoint(BaseModel):
    """Geographic coordinate in decimal degrees (WGS84)."""

    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)


class RoundaboutInput(BaseModel):
    """Detected or user-supplied roundabout metadata in WGS84 coordinates."""

    id: str = "rb_0"
    name: str = ""
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    radius_m: float = Field(default=16.0, ge=4.0, le=120.0)
    ring_latlon: list[LatLonPoint] = Field(default_factory=list)


class RouteFeature(BaseModel):
    """Notable map feature detected along a previewed route."""

    type: str
    lat: float
    lon: float
    label: str


class RoutePreviewRequest(BaseModel):
    """Payload to snap waypoints to real roads and detect route features."""

    waypoints: list[LatLonPoint] = Field(default_factory=list)
    snap_to_road: bool = True
    offline_demo: bool = False

    @model_validator(mode="after")
    def _validate_waypoints(self) -> "RoutePreviewRequest":
        if not self.offline_demo and len(self.waypoints) < 2:
            raise ValueError(
                "Se requieren al menos 2 waypoints cuando offline_demo es False."
            )
        return self


class RoutePreviewResponse(BaseModel):
    """Previewed road-following polyline and detected features."""

    geometry: list[LatLonPoint]
    distance_m: float
    snapped: bool
    routing_source: str
    roundabouts: list[RoundaboutInput]
    features: list[RouteFeature]
    suggested_road_width: float = 7.0


class GenerateRequest(BaseModel):
    """Payload to start asynchronous track generation."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=80)
    points: list[LatLonPoint] = Field(default_factory=list)
    road_width: float = Field(default=7.0, ge=4.0, le=15.0)
    elevation_smoothing: float = Field(default=0.5, ge=0.0, le=1.0)
    offline_demo: bool = Field(default=False)
    snap_to_road: bool = True
    routed_points: list[LatLonPoint] | None = None
    roundabouts: list[RoundaboutInput] | None = None
    include_scenery: bool = True
    include_ortho: bool = True
    lidar_id: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def _validate_points(self) -> "GenerateRequest":
        has_routed = self.routed_points is not None and len(self.routed_points) >= 2
        if not self.offline_demo and len(self.points) < 2 and not has_routed:
            raise ValueError(
                "Se requieren al menos 2 puntos cuando offline_demo es False."
            )
        return self


class HealthResponse(BaseModel):
    """Health check response describing Blender availability."""

    status: str
    blender_available: bool
    blender_path: str | None = None


class JobStatusResponse(BaseModel):
    """Current state and metadata of a background generation job."""

    job_id: str
    status: JobStatus
    progress: int = Field(..., ge=0, le=100)
    step: str
    slug: str
    track_length_m: float | None = None
    elevation_gain_m: float | None = None
    used_fallback: bool = False
    blender_exported: bool = False
    kn5_exported: bool = False
    roundabout_count: int = 0
    elevation_source: str | None = None
    ortho_source: str | None = None
    building_source: str | None = None
    building_count: int = 0
    tree_count: int = 0
    lidar_used: bool = False
    lidar_trees_count: int = 0
    lidar_buildings_refined: int = 0
    max_lanes: int = 2
    error: str | None = None
    download_url: str | None = None


class LidarUploadResponse(BaseModel):
    """Metadata returned after uploading and inspecting a LAS/LAZ point cloud."""

    lidar_id: str
    filename: str
    point_count: int
    detected_crs: str
    has_rgb: bool
    classes: dict[str, int]
    bounds_wgs84: dict[str, float]
