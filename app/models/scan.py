"""Domain entities for automated mushroom rack scanning (decoupled from HTTP schemas)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


def utc_now() -> datetime:
    return datetime.now(UTC)


class ScanStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class ScanStepStatus(StrEnum):
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"


@dataclass
class ScanStep:
    step_index: int
    row: int
    col: int
    x_cm: float
    y_cm: float
    status: ScanStepStatus
    attempts: int = 1
    bucket: str | None = None
    object_key: str | None = None
    size_bytes: int | None = None
    etag: str | None = None
    image_path: str | None = None
    mushroom_detected: bool | None = None
    detection_count: int | None = None
    timed_out: bool = False
    captured_at: datetime = field(default_factory=utc_now)
    error: str | None = None

    def to_manifest_dict(self) -> dict[str, object]:
        return {
            "step_index": self.step_index,
            "row": self.row,
            "col": self.col,
            "x_cm": self.x_cm,
            "y_cm": self.y_cm,
            "status": self.status.value,
            "attempts": self.attempts,
            "bucket": self.bucket,
            "object_key": self.object_key,
            "size_bytes": self.size_bytes,
            "etag": self.etag,
            "image_path": self.image_path,
            "mushroom_detected": self.mushroom_detected,
            "detection_count": self.detection_count,
            "timed_out": self.timed_out,
            "captured_at": self.captured_at.isoformat(),
            "error": self.error,
        }


@dataclass
class ScanSession:
    scan_id: str
    status: ScanStatus
    dry_run: bool
    rows: int
    cols: int
    step_x_cm: float
    step_y_cm: float
    settle_seconds: float
    feed_rate_mm_min: int
    output_dir: str
    total_steps: int
    start_y_cm: float = 0.0
    capture_mode: str = "grpc"
    capture_max_retries: int = 2
    on_capture_error: str = "continue"
    current_step: int = 0
    started_at: datetime = field(default_factory=utc_now)
    finished_at: datetime | None = None
    error: str | None = None
    steps: list[ScanStep] = field(default_factory=list)
    commands_sent: list[str] = field(default_factory=list)

    def to_manifest_dict(self) -> dict[str, object]:
        return {
            "scan_id": self.scan_id,
            "status": self.status.value,
            "dry_run": self.dry_run,
            "capture_mode": self.capture_mode,
            "capture_max_retries": self.capture_max_retries,
            "on_capture_error": self.on_capture_error,
            "rows": self.rows,
            "cols": self.cols,
            "step_x_cm": self.step_x_cm,
            "step_y_cm": self.step_y_cm,
            "start_y_cm": self.start_y_cm,
            "settle_seconds": self.settle_seconds,
            "feed_rate_mm_min": self.feed_rate_mm_min,
            "output_dir": self.output_dir,
            "total_steps": self.total_steps,
            "current_step": self.current_step,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "error": self.error,
            "steps": [step.to_manifest_dict() for step in self.steps],
            "commands_sent": list(self.commands_sent),
        }
