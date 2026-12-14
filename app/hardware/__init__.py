"""Hardware adapters for ESP32-WEB gantry, local camera fallback, and gRPC capture client."""

from app.hardware.camera import CameraCapture, CameraError, MockCameraCapture, OpenCVCameraCapture
from app.grpc.client.capture_client import (
    CaptureClient,
    CaptureHealth,
    CaptureOutcome,
    GrpcCaptureClient,
    LocalCaptureClient,
    MockGrpcCaptureClient,
)
from app.hardware.gantry import (
    DryRunGantryClient,
    Esp32WebGantryClient,
    GantryController,
    GantryError,
    GantryStatus,
    GrblSettings,
    compute_pull_off_machine_position,
    derive_ws_url,
    parse_grbl_settings,
    parse_grbl_status,
    resolve_base_url_ipv4,
)

__all__ = [
    "CameraCapture",
    "CameraError",
    "CaptureClient",
    "CaptureHealth",
    "CaptureOutcome",
    "DryRunGantryClient",
    "Esp32WebGantryClient",
    "GantryController",
    "GantryError",
    "GantryStatus",
    "GrblSettings",
    "GrpcCaptureClient",
    "LocalCaptureClient",
    "MockCameraCapture",
    "MockGrpcCaptureClient",
    "OpenCVCameraCapture",
    "compute_pull_off_machine_position",
    "derive_ws_url",
    "parse_grbl_settings",
    "parse_grbl_status",
    "resolve_base_url_ipv4",
]
