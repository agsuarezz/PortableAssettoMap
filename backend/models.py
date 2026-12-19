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


class GenerateRequest(BaseModel):
    """Payload to start asynchronous track generation."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=80)
    points: list[LatLonPoint] = Field(default_factory=list)
    road_width: float = Field(default=7.0, ge=4.0, le=15.0)
    elevation_smoothing: float = Field(default=0.5, ge=0.0, le=1.0)
    offline_demo: bool = Field(default=False)

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def _validate_points(self) -> "GenerateRequest":
        if not self.offline_demo and len(self.points) < 2:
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
    error: str | None = None
    download_url: str | None = None
