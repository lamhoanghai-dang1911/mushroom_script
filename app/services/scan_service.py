"""Business orchestration for automated XY mushroom rack scanning."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Literal
from uuid import uuid4

from app.core.config import Settings
from app.core.exceptions import AppError
from app.hardware.camera import CameraCapture, CameraError, MockCameraCapture, OpenCVCameraCapture
from app.grpc.client.capture_client import (
    CaptureClient,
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
    GrblSettings,
    compute_pull_off_machine_position,
    estimate_diagonal_move_duration_seconds,
    estimate_move_duration_seconds,
    format_machine_move_command,
    format_relative_move_command,
    sleep_interruptible,
)
from app.models.scan import ScanSession, ScanStatus, ScanStep, ScanStepStatus, utc_now
from app.repositories.scan_repository import ScanRepository
from app.schemas.scan import (
    CaptureHealthRead,
    Esp32SettingsRead,
    ScanJobPage,
    ScanJobRead,
    ScanStartRequest,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlannedWaypoint:
    """Single stop in the serpentine XY scan path.

    Coordinate convention:
    - row: 1 = highest (top) row, increasing downward to `rows` (lowest scanned row).
    - col: 1 = rightmost at Home, increasing right-to-left (X-) to `cols`.
    - Motion: starts at Home, moves up (Y+) to scan from lowest row (`rows`) up to top row (`1`).
    """

    step_index: int
    row: int
    col: int
    move_dx_cm: float
    move_dy_cm: float
    x_cm: float
    y_cm: float


@dataclass(frozen=True)
class ResolvedScanConfig:
    rows: int
    cols: int
    step_x_cm: float
    step_y_cm: float
    start_y_cm: float
    settle_seconds: float
    use_esp32_speed: bool
    feed_rate_mm_min: int
    explicit_feed_rate: bool
    feed_x_mm_min: int | None
    feed_y_mm_min: int | None
    esp32_base_url: str
    camera_source: str
    output_dir: str
    capture_mode: Literal["grpc", "local"]
    capture_grpc_target: str
    bucket: str
    capture_max_retries: int
    on_capture_error: Literal["continue", "stop"]
    dry_run: bool


GantryFactory = Callable[[ResolvedScanConfig], GantryController]
CameraFactory = Callable[[ResolvedScanConfig], CameraCapture]
CaptureClientFactory = Callable[[ResolvedScanConfig], CaptureClient]


def build_scan_plan(
    rows: int,
    cols: int,
    step_x_cm: float,
    step_y_cm: float,
    start_y_cm: float = 0.0,
) -> list[PlannedWaypoint]:
    """Generate serpentine XY waypoints starting at Home and moving bottom-to-top (Y+):
    - Row numbering: top-down (`row=1` is the highest row, `row=rows` is the lowest scanned row).
    - Column numbering: right-to-left (`col=1` is rightmost at Home, `col=cols` is leftmost).
    - Optional initial lift (Y+) by `start_y_cm` before the first scanned row (`row=rows`).
    - Pass 0, 2, ... (starting at c1): move left (X-) from c1 to cN.
    - Pass 1, 3, ... (starting at cN): move right (X+) from cN to c1.
    - Row transitions: move up (Y+) by `step_y_cm`.
    """
    waypoints: list[PlannedWaypoint] = []
    current_x = 0.0
    current_y = 0.0
    step_index = 0

    for pass_idx in range(rows):
        row = rows - pass_idx
        going_left = pass_idx % 2 == 0
        col_sequence = range(1, cols + 1) if going_left else range(cols, 0, -1)

        for idx_in_row, col in enumerate(col_sequence):
            step_index += 1
            if pass_idx == 0 and idx_in_row == 0:
                dx_cm, dy_cm = 0.0, start_y_cm
            elif idx_in_row == 0:
                dx_cm, dy_cm = 0.0, step_y_cm
            else:
                dx_cm = -step_x_cm if going_left else step_x_cm
                dy_cm = 0.0

            current_x = round(current_x + dx_cm, 3)
            current_y = round(current_y + dy_cm, 3)
            waypoints.append(
                PlannedWaypoint(
                    step_index=step_index,
                    row=row,
                    col=col,
                    move_dx_cm=dx_cm,
                    move_dy_cm=dy_cm,
                    x_cm=current_x,
                    y_cm=current_y,
                )
            )

    return waypoints


class ScanService:
    """Coordinates gantry homing, serpentine XY motion, gRPC capture, and session persistence."""

    def __init__(
        self,
        repository: ScanRepository,
        settings: Settings,
        gantry_factory: GantryFactory | None = None,
        camera_factory: CameraFactory | None = None,
        capture_client_factory: CaptureClientFactory | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self._gantry_factory = gantry_factory or self._default_gantry_factory
        self._explicit_camera_factory = camera_factory
        self._camera_factory = camera_factory or self._default_camera_factory
        self._capture_client_factory = (
            capture_client_factory or self._default_capture_client_factory
        )
        self._state_lock = Lock()
        self._active_scan_id: str | None = None
        self._cancel_event: Event | None = None
        self._worker_thread: Thread | None = None

    def _default_gantry_factory(self, cfg: ResolvedScanConfig) -> GantryController:
        if cfg.dry_run:
            return DryRunGantryClient(move_mode=self.settings.esp32_move_mode)
        return Esp32WebGantryClient(
            base_url=cfg.esp32_base_url,
            command_path=self.settings.esp32_command_path,
            page_id=self.settings.esp32_page_id,
            ws_port=self.settings.esp32_ws_port,
            use_websocket=self.settings.esp32_use_websocket,
            move_mode=self.settings.esp32_move_mode,
            request_timeout_seconds=self.settings.esp32_request_timeout_seconds,
            poll_interval_seconds=self.settings.esp32_poll_interval_seconds,
        )

    def _default_camera_factory(self, cfg: ResolvedScanConfig) -> CameraCapture:
        if cfg.dry_run:
            return MockCameraCapture()
        return OpenCVCameraCapture(source=cfg.camera_source)

    def _default_capture_client_factory(self, cfg: ResolvedScanConfig) -> CaptureClient:
        if self._explicit_camera_factory is not None or cfg.capture_mode == "local":
            camera = self._camera_factory(cfg)
            return LocalCaptureClient(
                camera=camera,
                repository=self.repository,
                flush_frames=self.settings.scan_camera_flush_frames,
            )
        if cfg.dry_run:
            return MockGrpcCaptureClient(target=cfg.capture_grpc_target)
        return GrpcCaptureClient(
            target=cfg.capture_grpc_target,
            timeout_seconds=self.settings.capture_grpc_timeout_seconds,
        )

    def _resolve_config(
        self, payload: ScanStartRequest | None, scan_id: str
    ) -> ResolvedScanConfig:
        req = payload or ScanStartRequest()
        base_dir = Path(req.output_dir or self.settings.scan_save_dir)
        run_dir = str(base_dir / scan_id)
        capture_mode = req.capture_mode or (
            "local" if self._explicit_camera_factory is not None else self.settings.scan_capture_mode
        )
        return ResolvedScanConfig(
            rows=req.rows if req.rows is not None else self.settings.scan_rows,
            cols=req.cols if req.cols is not None else self.settings.scan_cols,
            step_x_cm=(
                req.step_x_cm if req.step_x_cm is not None else self.settings.scan_step_x_cm
            ),
            step_y_cm=(
                req.step_y_cm if req.step_y_cm is not None else self.settings.scan_step_y_cm
            ),
            start_y_cm=(
                req.start_y_cm if req.start_y_cm is not None else self.settings.scan_start_y_cm
            ),
            settle_seconds=(
                req.settle_seconds
                if req.settle_seconds is not None
                else self.settings.scan_settle_seconds
            ),
            use_esp32_speed=(
                req.use_esp32_speed
                if req.use_esp32_speed is not None
                else self.settings.scan_use_esp32_speed
            ),
            feed_rate_mm_min=(
                req.feed_rate_mm_min
                if req.feed_rate_mm_min is not None
                else self.settings.scan_feed_rate_mm_min
            ),
            explicit_feed_rate=req.feed_rate_mm_min is not None,
            feed_x_mm_min=(
                req.feed_x_mm_min
                if req.feed_x_mm_min is not None
                else self.settings.scan_feed_x_mm_min
            ),
            feed_y_mm_min=(
                req.feed_y_mm_min
                if req.feed_y_mm_min is not None
                else self.settings.scan_feed_y_mm_min
            ),
            esp32_base_url=req.esp32_base_url or self.settings.esp32_base_url,
            camera_source=req.camera_source or self.settings.scan_camera_source,
            output_dir=run_dir,
            capture_mode=capture_mode,
            capture_grpc_target=req.capture_grpc_target or self.settings.capture_grpc_target,
            bucket=req.bucket or self.settings.minio_bucket,
            capture_max_retries=(
                req.capture_max_retries
                if req.capture_max_retries is not None
                else self.settings.scan_capture_max_retries
            ),
            on_capture_error=req.on_capture_error or self.settings.scan_on_capture_error,
            dry_run=req.dry_run if req.dry_run is not None else self.settings.esp32_dry_run,
        )

    def _allocate_session(
        self, payload: ScanStartRequest | None
    ) -> tuple[ScanSession, ResolvedScanConfig, Event]:
        with self._state_lock:
            if self._active_scan_id is not None:
                raise AppError(
                    409,
                    "SCAN_ALREADY_RUNNING",
                    f"A scan session ({self._active_scan_id}) is already running",
                )
            stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            scan_id = f"scan_{stamp}_{uuid4().hex[:6]}"
            cfg = self._resolve_config(payload, scan_id)
            session = ScanSession(
                scan_id=scan_id,
                status=ScanStatus.RUNNING,
                dry_run=cfg.dry_run,
                capture_mode=cfg.capture_mode,
                capture_max_retries=cfg.capture_max_retries,
                on_capture_error=cfg.on_capture_error,
                rows=cfg.rows,
                cols=cfg.cols,
                step_x_cm=cfg.step_x_cm,
                step_y_cm=cfg.step_y_cm,
                start_y_cm=cfg.start_y_cm,
                settle_seconds=cfg.settle_seconds,
                feed_rate_mm_min=cfg.feed_rate_mm_min,
                output_dir=cfg.output_dir,
                total_steps=cfg.rows * cfg.cols,
            )
            cancel_event = Event()
            self._active_scan_id = scan_id
            self._cancel_event = cancel_event

        self.repository.create(session)
        return session, cfg, cancel_event

    def start_scan(self, payload: ScanStartRequest | None = None) -> ScanSession:
        """Start a scan session in a background thread and return its initial state."""
        session, cfg, cancel_event = self._allocate_session(payload)
        worker = Thread(
            target=self._execute_session,
            args=(session, cfg, cancel_event),
            name=f"scan-{session.scan_id}",
            daemon=True,
        )
        with self._state_lock:
            self._worker_thread = worker
        worker.start()
        return self.repository.get(session.scan_id) or session

    def run_scan_sync(self, payload: ScanStartRequest | None = None) -> ScanSession:
        """Execute a scan session synchronously (used by CLI and deterministic tests)."""
        session, cfg, cancel_event = self._allocate_session(payload)
        self._execute_session(session, cfg, cancel_event)
        return self.repository.get(session.scan_id) or session

    def get(self, scan_id: str) -> ScanSession:
        session = self.repository.get(scan_id)
        if session is None:
            raise AppError(404, "SCAN_NOT_FOUND", f"Scan session '{scan_id}' does not exist")
        return session

    def get_current(self) -> ScanSession:
        with self._state_lock:
            active_id = self._active_scan_id
        session = (
            self.repository.get(active_id)
            if active_id is not None
            else self.repository.get_latest()
        )
        if session is None:
            raise AppError(404, "SCAN_NOT_FOUND", "No scan session has been started yet")
        return session

    def list_page(self, page: int = 1, size: int = 10) -> ScanJobPage:
        sessions, total = self.repository.list_page(page, size)
        return ScanJobPage(
            items=[ScanJobRead.model_validate(s) for s in sessions],
            total=total,
            page=page,
            size=size,
        )

    def cancel(self, scan_id: str) -> ScanSession:
        session = self.get(scan_id)
        with self._state_lock:
            if self._active_scan_id != scan_id or self._cancel_event is None:
                raise AppError(
                    409,
                    "SCAN_NOT_RUNNING",
                    f"Scan session '{scan_id}' is not currently running",
                )
            self._cancel_event.set()
        logger.info("Cancellation requested for scan session %s", scan_id)
        return session

    def wait_for_active(self, timeout: float | None = None) -> None:
        """Wait for the background scan thread to finish (helper for tests/shutdown)."""
        with self._state_lock:
            worker = self._worker_thread
        if worker is not None:
            worker.join(timeout=timeout)

    def get_esp32_settings(
        self,
        esp32_base_url: str | None = None,
        dry_run: bool | None = None,
    ) -> Esp32SettingsRead:
        """Query live GRBL `$$` settings from the ESP32-WEB controller (or dry-run simulator)."""
        resolved_dry_run = self.settings.esp32_dry_run if dry_run is None else dry_run
        resolved_url = esp32_base_url or self.settings.esp32_base_url
        cfg = ResolvedScanConfig(
            rows=self.settings.scan_rows,
            cols=self.settings.scan_cols,
            step_x_cm=self.settings.scan_step_x_cm,
            step_y_cm=self.settings.scan_step_y_cm,
            start_y_cm=self.settings.scan_start_y_cm,
            settle_seconds=self.settings.scan_settle_seconds,
            use_esp32_speed=self.settings.scan_use_esp32_speed,
            feed_rate_mm_min=self.settings.scan_feed_rate_mm_min,
            explicit_feed_rate=False,
            feed_x_mm_min=self.settings.scan_feed_x_mm_min,
            feed_y_mm_min=self.settings.scan_feed_y_mm_min,
            esp32_base_url=resolved_url,
            camera_source=self.settings.scan_camera_source,
            output_dir=self.settings.scan_save_dir,
            capture_mode=self.settings.scan_capture_mode,
            capture_grpc_target=self.settings.capture_grpc_target,
            bucket=self.settings.minio_bucket,
            capture_max_retries=self.settings.scan_capture_max_retries,
            on_capture_error=self.settings.scan_on_capture_error,
            dry_run=resolved_dry_run,
        )
        gantry = self._gantry_factory(cfg)
        try:
            grbl = gantry.get_settings()
        except GantryError as exc:
            raise AppError(502, "ESP32_UNREACHABLE", str(exc)) from exc
        finally:
            gantry.close()

        if grbl is None or not grbl.raw:
            raise AppError(
                502,
                "ESP32_SETTINGS_UNAVAILABLE",
                "ESP32 did not return GRBL settings (check WebSocket port 81 or ESP32 connection)",
            )
        pull_off_pos = compute_pull_off_machine_position(grbl)
        return Esp32SettingsRead(
            esp32_base_url=resolved_url,
            dry_run=resolved_dry_run,
            x_steps_per_mm=grbl.x_steps_per_mm,
            y_steps_per_mm=grbl.y_steps_per_mm,
            x_max_rate_mm_min=grbl.x_max_rate_mm_min,
            y_max_rate_mm_min=grbl.y_max_rate_mm_min,
            x_accel_mm_s2=grbl.x_accel_mm_s2,
            y_accel_mm_s2=grbl.y_accel_mm_s2,
            x_max_travel_mm=grbl.x_max_travel_mm,
            y_max_travel_mm=grbl.y_max_travel_mm,
            hard_limits_enabled=grbl.hard_limits_enabled,
            homing_enabled=grbl.homing_enabled,
            homing_dir_mask=grbl.homing_dir_mask,
            homing_pull_off_mm=grbl.homing_pull_off_mm,
            pull_off_position_mm=(
                {"x": pull_off_pos[0], "y": pull_off_pos[1]} if pull_off_pos else None
            ),
            raw=grbl.raw,
        )

    def get_capture_health(
        self,
        capture_grpc_target: str | None = None,
        dry_run: bool | None = None,
    ) -> CaptureHealthRead:
        """Check gRPC Capture Service + RTSP camera + MinIO readiness."""
        resolved_dry_run = self.settings.esp32_dry_run if dry_run is None else dry_run
        resolved_target = capture_grpc_target or self.settings.capture_grpc_target
        cfg = ResolvedScanConfig(
            rows=self.settings.scan_rows,
            cols=self.settings.scan_cols,
            step_x_cm=self.settings.scan_step_x_cm,
            step_y_cm=self.settings.scan_step_y_cm,
            start_y_cm=self.settings.scan_start_y_cm,
            settle_seconds=self.settings.scan_settle_seconds,
            use_esp32_speed=self.settings.scan_use_esp32_speed,
            feed_rate_mm_min=self.settings.scan_feed_rate_mm_min,
            explicit_feed_rate=False,
            feed_x_mm_min=self.settings.scan_feed_x_mm_min,
            feed_y_mm_min=self.settings.scan_feed_y_mm_min,
            esp32_base_url=self.settings.esp32_base_url,
            camera_source=self.settings.scan_camera_source,
            output_dir=self.settings.scan_save_dir,
            capture_mode="grpc",
            capture_grpc_target=resolved_target,
            bucket=self.settings.minio_bucket,
            capture_max_retries=self.settings.scan_capture_max_retries,
            on_capture_error=self.settings.scan_on_capture_error,
            dry_run=resolved_dry_run,
        )
        client = self._capture_client_factory(cfg)
        try:
            client.open()
            health = client.health_check()
        finally:
            client.close()
        return CaptureHealthRead(
            target=health.target,
            healthy=health.healthy,
            camera_ready=health.camera_ready,
            minio_ready=health.minio_ready,
            message=health.message,
        )

    def _validate_travel_limits(
        self, cfg: ResolvedScanConfig, grbl: GrblSettings | None
    ) -> None:
        if not self.settings.scan_validate_travel_limits or grbl is None:
            return
        pull_off = grbl.homing_pull_off_mm or 0.0
        total_x_mm = (cfg.cols - 1) * cfg.step_x_cm * 10.0
        total_y_mm = (cfg.start_y_cm + (cfg.rows - 1) * cfg.step_y_cm) * 10.0

        if grbl.x_max_travel_mm is not None and total_x_mm + pull_off > grbl.x_max_travel_mm:
            raise GantryError(
                f"Configured X scan span ({total_x_mm:.1f}mm + pull-off {pull_off:.1f}mm) "
                f"exceeds ESP32 $130 max travel ({grbl.x_max_travel_mm:.1f}mm)"
            )
        if grbl.y_max_travel_mm is not None and total_y_mm + pull_off > grbl.y_max_travel_mm:
            raise GantryError(
                f"Configured Y scan span ({total_y_mm:.1f}mm + pull-off {pull_off:.1f}mm) "
                f"exceeds ESP32 $131 max travel ({grbl.y_max_travel_mm:.1f}mm)"
            )

    def _resolve_axis_speeds(
        self,
        cfg: ResolvedScanConfig,
        grbl: GrblSettings | None,
    ) -> tuple[int, int]:
        """Determine (feed_x, feed_y) mm/min from overrides or live ESP32-WEB $110/$111."""
        if cfg.feed_x_mm_min is not None:
            feed_x = cfg.feed_x_mm_min
        elif cfg.explicit_feed_rate:
            feed_x = cfg.feed_rate_mm_min
        elif cfg.use_esp32_speed and grbl is not None and grbl.x_max_rate_mm_min is not None:
            feed_x = int(grbl.x_max_rate_mm_min)
        else:
            feed_x = cfg.feed_rate_mm_min

        if cfg.feed_y_mm_min is not None:
            feed_y = cfg.feed_y_mm_min
        elif cfg.explicit_feed_rate:
            feed_y = cfg.feed_rate_mm_min
        elif cfg.use_esp32_speed and grbl is not None and grbl.y_max_rate_mm_min is not None:
            feed_y = int(grbl.y_max_rate_mm_min)
        else:
            feed_y = cfg.feed_rate_mm_min

        if grbl is not None and grbl.x_max_rate_mm_min is not None:
            feed_x = min(feed_x, max(100, int(grbl.x_max_rate_mm_min)))
        if grbl is not None and grbl.y_max_rate_mm_min is not None:
            feed_y = min(feed_y, max(100, int(grbl.y_max_rate_mm_min)))

        return max(100, feed_x), max(100, feed_y)

    def _compute_combined_feed_rate(
        self,
        dx_mm: float,
        dy_mm: float,
        feed_x: int,
        feed_y: int,
    ) -> int:
        """Compute diagonal feed rate F so neither X exceeds `feed_x` nor Y exceeds `feed_y`."""
        dist = math.hypot(dx_mm, dy_mm)
        if dist <= 1e-6:
            return min(feed_x, feed_y)
        limit = float("inf")
        if abs(dx_mm) > 1e-6:
            limit = min(limit, feed_x * dist / abs(dx_mm))
        if abs(dy_mm) > 1e-6:
            limit = min(limit, feed_y * dist / abs(dy_mm))
        return max(100, int(limit))

    def _return_to_pull_off_position(
        self,
        gantry: GantryController,
        session: ScanSession,
        session_lock: Lock,
        grbl: GrblSettings | None,
        current_x_mm: float,
        current_y_mm: float,
        feed_x: int,
        feed_y: int,
    ) -> None:
        """Move X and Y simultaneously back to post-homing `$27` pull-off (no second `$H`)."""
        dx_back = -current_x_mm
        dy_back = -current_y_mm
        combined_feed = self._compute_combined_feed_rate(dx_back, dy_back, feed_x, feed_y)
        fallback_wait = estimate_diagonal_move_duration_seconds(
            dx_back,
            dy_back,
            combined_feed,
            x_max_rate_mm_min=(grbl.x_max_rate_mm_min if grbl else None),
            y_max_rate_mm_min=(grbl.y_max_rate_mm_min if grbl else None),
        )

        pull_off_pos = compute_pull_off_machine_position(grbl)
        if pull_off_pos is not None:
            target_x, target_y = pull_off_pos
            cmds = format_machine_move_command(
                x_mm=target_x,
                y_mm=target_y,
                feed_rate_mm_min=combined_feed,
                move_mode=self.settings.esp32_move_mode,
            )
            gantry.move_to_machine_position(
                x_mm=target_x,
                y_mm=target_y,
                feed_rate_mm_min=combined_feed,
            )
            with session_lock:
                session.commands_sent.extend(cmds)
            gantry.wait_until_idle(
                timeout_seconds=self.settings.esp32_move_timeout_seconds,
                fallback_wait_seconds=fallback_wait,
                cancel_event=None,
            )
            return

        if abs(dx_back) > 1e-6 or abs(dy_back) > 1e-6:
            cmds = format_relative_move_command(
                dx_mm=dx_back,
                dy_mm=dy_back,
                feed_rate_mm_min=combined_feed,
                move_mode=self.settings.esp32_move_mode,
            )
            gantry.move_relative(
                dx_mm=dx_back,
                dy_mm=dy_back,
                feed_rate_mm_min=combined_feed,
            )
            with session_lock:
                session.commands_sent.extend(cmds)
            gantry.wait_until_idle(
                timeout_seconds=self.settings.esp32_move_timeout_seconds,
                fallback_wait_seconds=fallback_wait,
                cancel_event=None,
            )

    def _run_hard_home(
        self,
        gantry: GantryController,
        session: ScanSession,
        session_lock: Lock,
        cancel_event: Event | None,
    ) -> None:
        gantry.hard_home()
        with session_lock:
            session.commands_sent.append("$H")
        gantry.wait_until_idle(
            timeout_seconds=self.settings.esp32_move_timeout_seconds,
            fallback_wait_seconds=self.settings.esp32_home_fallback_seconds,
            cancel_event=cancel_event,
        )

    def _persist_local_step_async(
        self,
        session: ScanSession,
        session_lock: Lock,
        wp: PlannedWaypoint,
        filename: str,
        camera: CameraCapture,
        raw_frame: Any,
        grab_error: str | None,
        attempts: int,
    ) -> None:
        """Encode JPEG and persist image + manifest on a background worker thread (local mode)."""
        if grab_error is not None:
            step = ScanStep(
                step_index=wp.step_index,
                row=wp.row,
                col=wp.col,
                x_cm=wp.x_cm,
                y_cm=wp.y_cm,
                status=ScanStepStatus.FAILED,
                attempts=attempts,
                error=grab_error,
            )
        else:
            try:
                jpeg_bytes = camera.encode_jpeg(raw_frame)
                saved_path = self.repository.save_image(session.output_dir, filename, jpeg_bytes)
                step = ScanStep(
                    step_index=wp.step_index,
                    row=wp.row,
                    col=wp.col,
                    x_cm=wp.x_cm,
                    y_cm=wp.y_cm,
                    status=ScanStepStatus.CAPTURED,
                    attempts=attempts,
                    size_bytes=len(jpeg_bytes),
                    image_path=saved_path,
                )
            except (CameraError, OSError) as exc:
                logger.error(
                    "Async encode/save failed at step %d (r%d, c%d): %s",
                    wp.step_index,
                    wp.row,
                    wp.col,
                    exc,
                )
                step = ScanStep(
                    step_index=wp.step_index,
                    row=wp.row,
                    col=wp.col,
                    x_cm=wp.x_cm,
                    y_cm=wp.y_cm,
                    status=ScanStepStatus.FAILED,
                    attempts=attempts,
                    error=str(exc),
                )

        with session_lock:
            session.steps.append(step)
            session.current_step = wp.step_index
            self.repository.save(session)

    def _record_step_and_save_manifest_async(
        self,
        session: ScanSession,
        session_lock: Lock,
        step: ScanStep,
    ) -> None:
        with session_lock:
            session.steps.append(step)
            session.current_step = step.step_index
            self.repository.save(session)

    def _capture_via_client_with_retry(
        self,
        client: CaptureClient,
        session: ScanSession,
        cfg: ResolvedScanConfig,
        wp: PlannedWaypoint,
        object_key: str,
        cancel_event: Event,
    ) -> tuple[CaptureOutcome, int]:
        """Call gRPC CaptureAndUpload (or custom CaptureClient) with configurable retries."""
        max_attempts = 1 + max(0, cfg.capture_max_retries)
        last_outcome = CaptureOutcome(success=False, error="No capture attempt executed")

        for attempt in range(1, max_attempts + 1):
            if cancel_event.is_set():
                return last_outcome, attempt - 1
            last_outcome = client.capture_step(
                scan_id=session.scan_id,
                step_index=wp.step_index,
                row=wp.row,
                col=wp.col,
                bucket=cfg.bucket,
                object_key=object_key,
                output_dir=session.output_dir,
            )
            if last_outcome.success:
                return last_outcome, attempt
            logger.warning(
                "Capture attempt %d/%d failed at step %02d (r%d, c%d): %s",
                attempt,
                max_attempts,
                wp.step_index,
                wp.row,
                wp.col,
                last_outcome.error,
            )
            if attempt < max_attempts:
                if sleep_interruptible(0.15, cancel_event):
                    return last_outcome, attempt

        return last_outcome, max_attempts

    def _flush_pending_saves(self, pending_saves: list[Future[None]]) -> None:
        for future in pending_saves:
            future.result()
        pending_saves.clear()

    def _execute_session(
        self,
        session: ScanSession,
        cfg: ResolvedScanConfig,
        cancel_event: Event,
    ) -> None:
        gantry: GantryController | None = None
        capture_client: CaptureClient | None = None
        session_lock = Lock()
        save_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scan-saver")
        pending_saves: list[Future[None]] = []
        aborted_on_capture_error = False
        try:
            gantry = self._gantry_factory(cfg)
            grbl_settings = gantry.get_settings()
            self._validate_travel_limits(cfg, grbl_settings)
            feed_x, feed_y = self._resolve_axis_speeds(cfg, grbl_settings)
            logger.info(
                "Resolved scan speeds: X=%d mm/min, Y=%d mm/min "
                "(use_esp32_speed=%s, capture_mode=%s, retries=%d, on_error=%s)",
                feed_x,
                feed_y,
                cfg.use_esp32_speed,
                cfg.capture_mode,
                cfg.capture_max_retries,
                cfg.on_capture_error,
            )

            capture_client = self._capture_client_factory(cfg)
            capture_client.open()

            # 1. Initial Hard Home before starting Row 1
            self._run_hard_home(gantry, session, session_lock, cancel_event)
            with session_lock:
                self.repository.save(session)

            waypoints = build_scan_plan(
                rows=cfg.rows,
                cols=cfg.cols,
                step_x_cm=cfg.step_x_cm,
                step_y_cm=cfg.step_y_cm,
                start_y_cm=cfg.start_y_cm,
            )

            current_x_mm = 0.0
            current_y_mm = 0.0

            for wp in waypoints:
                if cancel_event.is_set():
                    with session_lock:
                        session.status = ScanStatus.CANCELLED
                    break

                dx_mm = round(wp.move_dx_cm * 10.0, 3)
                dy_mm = round(wp.move_dy_cm * 10.0, 3)
                move_wait_s = 0.0
                if abs(dx_mm) > 1e-6 or abs(dy_mm) > 1e-6:
                    t_move = time.perf_counter()
                    effective_feed = self._compute_combined_feed_rate(
                        dx_mm, dy_mm, feed_x, feed_y
                    )
                    cmds = format_relative_move_command(
                        dx_mm=dx_mm,
                        dy_mm=dy_mm,
                        feed_rate_mm_min=effective_feed,
                        move_mode=self.settings.esp32_move_mode,
                    )
                    gantry.move_relative(
                        dx_mm=dx_mm,
                        dy_mm=dy_mm,
                        feed_rate_mm_min=effective_feed,
                    )
                    with session_lock:
                        session.commands_sent.extend(cmds)
                    current_x_mm = round(current_x_mm + dx_mm, 3)
                    current_y_mm = round(current_y_mm + dy_mm, 3)
                    gantry.wait_until_idle(
                        timeout_seconds=self.settings.esp32_move_timeout_seconds,
                        fallback_wait_seconds=estimate_move_duration_seconds(
                            max(abs(dx_mm), abs(dy_mm)),
                            effective_feed,
                        ),
                        cancel_event=cancel_event,
                    )
                    move_wait_s = time.perf_counter() - t_move

                if cancel_event.is_set():
                    with session_lock:
                        session.status = ScanStatus.CANCELLED
                    break

                # Pause to let camera stabilize before triggering capture
                t_settle = time.perf_counter()
                if sleep_interruptible(cfg.settle_seconds, cancel_event):
                    with session_lock:
                        session.status = ScanStatus.CANCELLED
                    break
                settle_s = time.perf_counter() - t_settle

                filename = f"step{wp.step_index:02d}_r{wp.row}_c{wp.col}.jpg"
                object_key = f"{session.scan_id}/{filename}"
                label = (
                    f"{session.scan_id} | step {wp.step_index}/{session.total_steps} "
                    f"(r{wp.row}, c{wp.col})"
                )

                if isinstance(capture_client, LocalCaptureClient):
                    t_grab = time.perf_counter()
                    raw_frame: Any = None
                    grab_error: str | None = None
                    max_attempts = 1 + max(0, cfg.capture_max_retries)
                    attempts = 0
                    for attempt in range(1, max_attempts + 1):
                        attempts = attempt
                        try:
                            raw_frame = capture_client.camera.grab_frame(label=label)
                            grab_error = None
                            break
                        except CameraError as exc:
                            grab_error = str(exc)
                            logger.warning(
                                "Local grab attempt %d/%d failed at step %d: %s",
                                attempt,
                                max_attempts,
                                wp.step_index,
                                exc,
                            )
                    grab_ms = (time.perf_counter() - t_grab) * 1000.0
                    pending_saves.append(
                        save_executor.submit(
                            self._persist_local_step_async,
                            session,
                            session_lock,
                            wp,
                            filename,
                            capture_client.camera,
                            raw_frame,
                            grab_error,
                            attempts,
                        )
                    )
                    logger.info(
                        "Step %02d/%d (r%d, c%d): move_wait=%.2fs | settle=%.2fs | "
                        "grab=%.1fms (local async)",
                        wp.step_index,
                        session.total_steps,
                        wp.row,
                        wp.col,
                        move_wait_s,
                        settle_s,
                        grab_ms,
                    )
                    if grab_error is not None and cfg.on_capture_error == "stop":
                        aborted_on_capture_error = True
                        with session_lock:
                            session.error = (
                                f"Step {wp.step_index} (r{wp.row}, c{wp.col}) failed after "
                                f"{attempts} attempts: {grab_error}"
                            )
                        break
                else:
                    t_cap = time.perf_counter()
                    outcome, attempts = self._capture_via_client_with_retry(
                        client=capture_client,
                        session=session,
                        cfg=cfg,
                        wp=wp,
                        object_key=object_key,
                        cancel_event=cancel_event,
                    )
                    cap_ms = (time.perf_counter() - t_cap) * 1000.0

                    step = ScanStep(
                        step_index=wp.step_index,
                        row=wp.row,
                        col=wp.col,
                        x_cm=wp.x_cm,
                        y_cm=wp.y_cm,
                        status=(
                            ScanStepStatus.CAPTURED
                            if outcome.success
                            else ScanStepStatus.FAILED
                        ),
                        attempts=attempts,
                        bucket=outcome.bucket,
                        object_key=outcome.object_key,
                        size_bytes=outcome.size_bytes,
                        etag=outcome.etag,
                        image_path=outcome.image_path,
                        mushroom_detected=outcome.mushroom_detected,
                        detection_count=outcome.detection_count,
                        timed_out=outcome.timed_out,
                        error=outcome.error,
                    )
                    pending_saves.append(
                        save_executor.submit(
                            self._record_step_and_save_manifest_async,
                            session,
                            session_lock,
                            step,
                        )
                    )
                    logger.info(
                        "Step %02d/%d (r%d, c%d): move_wait=%.2fs | settle=%.2fs | "
                        "grpc_capture=%.1fms | ok=%s | detected=%s (n=%s, timeout=%s) | "
                        "attempts=%d | key=%s",
                        wp.step_index,
                        session.total_steps,
                        wp.row,
                        wp.col,
                        move_wait_s,
                        settle_s,
                        cap_ms,
                        outcome.success,
                        outcome.mushroom_detected,
                        outcome.detection_count,
                        outcome.timed_out,
                        attempts,
                        outcome.object_key or "-",
                    )
                    if not outcome.success and cfg.on_capture_error == "stop":
                        aborted_on_capture_error = True
                        with session_lock:
                            session.error = (
                                f"Step {wp.step_index} (r{wp.row}, c{wp.col}) failed after "
                                f"{attempts} attempts: {outcome.error}"
                            )
                        break

            # Final return: move X & Y simultaneously to post-homing `$27` pull-off (no second $H)
            if session.status == ScanStatus.CANCELLED or aborted_on_capture_error:
                try:
                    self._return_to_pull_off_position(
                        gantry,
                        session,
                        session_lock,
                        grbl_settings,
                        current_x_mm,
                        current_y_mm,
                        feed_x,
                        feed_y,
                    )
                except GantryError as exc:
                    logger.warning("Return to pull-off position after abort failed: %s", exc)
            else:
                self._return_to_pull_off_position(
                    gantry,
                    session,
                    session_lock,
                    grbl_settings,
                    current_x_mm,
                    current_y_mm,
                    feed_x,
                    feed_y,
                )

            self._flush_pending_saves(pending_saves)
            with session_lock:
                if aborted_on_capture_error:
                    session.status = ScanStatus.FAILED
                elif session.status != ScanStatus.CANCELLED:
                    session.status = ScanStatus.COMPLETED

        except (GantryError, CameraError, OSError) as exc:
            logger.exception("Scan session %s failed: %s", session.scan_id, exc)
            with session_lock:
                session.status = ScanStatus.FAILED
                session.error = str(exc)
        except Exception as exc:  # pragma: no cover - defensive guard for background thread
            logger.exception("Unexpected error in scan session %s: %s", session.scan_id, exc)
            with session_lock:
                session.status = ScanStatus.FAILED
                session.error = str(exc)
        finally:
            try:
                self._flush_pending_saves(pending_saves)
            except Exception as exc:
                logger.warning("Failed flushing pending image saves: %s", exc)
            save_executor.shutdown(wait=True)
            if capture_client is not None:
                capture_client.close()
            if gantry is not None:
                gantry.close()
            with session_lock:
                session.finished_at = utc_now()
                self.repository.save(session)
            with self._state_lock:
                if self._active_scan_id == session.scan_id:
                    self._active_scan_id = None
                    self._cancel_event = None
                    self._worker_thread = None
