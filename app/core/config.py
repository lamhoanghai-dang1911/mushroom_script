"""Application configuration. Values may be overridden by environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Mushroom Script API"
    app_env: Literal["development", "testing", "production"] = "development"
    log_level: str = "INFO"
    api_key: str = ""  # Optional demo write protection, not a replacement for real authentication.
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # ESP32-WEB (Grbl_ESP32 / MKS DLC32) gantry & auto-scan settings
    esp32_base_url: str = "http://mks_grbl.local"
    esp32_command_path: str = "/command"
    esp32_page_id: int = 0
    esp32_ws_port: int = Field(default=81, ge=1, le=65535)
    esp32_use_websocket: bool = True
    esp32_move_mode: Literal["jog", "gcode"] = "jog"
    esp32_request_timeout_seconds: float = Field(default=10.0, gt=0.5, le=120.0)
    esp32_move_timeout_seconds: float = Field(default=60.0, gt=1.0, le=300.0)
    esp32_poll_interval_seconds: float = Field(default=0.10, gt=0.02, le=5.0)
    esp32_home_fallback_seconds: float = Field(default=8.0, ge=0.0, le=120.0)
    esp32_dry_run: bool = False

    scan_rows: int = Field(default=3, ge=1, le=20)
    scan_cols: int = Field(default=5, ge=1, le=30)
    scan_step_x_cm: float = Field(default=16.5, gt=0.1, le=200.0)
    scan_step_y_cm: float = Field(default=17.0, gt=0.1, le=200.0)
    scan_start_y_cm: float = Field(default=0.0, ge=0.0, le=200.0)
    scan_settle_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    scan_use_esp32_speed: bool = True
    scan_feed_rate_mm_min: int = Field(default=3000, ge=100, le=300000)
    scan_feed_x_mm_min: int | None = Field(default=None, ge=100, le=300000)
    scan_feed_y_mm_min: int | None = Field(default=None, ge=100, le=300000)
    scan_validate_travel_limits: bool = True
    scan_camera_source: str = "0"
    scan_camera_flush_frames: int = Field(default=4, ge=0, le=30)
    scan_save_dir: str = "captures"

    # Capture Service (gRPC -> MinIO in mushroom_AI) integration
    scan_capture_mode: Literal["grpc", "local"] = "grpc"
    capture_grpc_target: str = "127.0.0.1:50051"
    capture_grpc_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)
    scan_capture_max_retries: int = Field(default=2, ge=0, le=5)
    scan_on_capture_error: Literal["continue", "stop"] = "continue"
    minio_bucket: str = "mushroom-images"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
