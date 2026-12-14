"""Capture client adapters (gRPC -> mushroom_AI Capture Service/MinIO, mock, and local)."""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass

import grpc

from app.grpc.generated import capture_pb2, capture_pb2_grpc
from app.hardware.camera import CameraCapture, CameraError
from app.repositories.scan_repository import ScanRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaptureOutcome:
    success: bool
    bucket: str | None = None
    object_key: str | None = None
    size_bytes: int | None = None
    etag: str | None = None
    image_path: str | None = None
    error: str | None = None
    mushroom_detected: bool | None = None
    detection_count: int | None = None
    timed_out: bool = False


@dataclass(frozen=True)
class CaptureHealth:
    target: str
    healthy: bool
    camera_ready: bool
    minio_ready: bool
    message: str


class CaptureClient(ABC):
    """Abstract capture interface so ScanService works cleanly with gRPC or local mode."""

    @abstractmethod
    def open(self) -> None:
        """Prepare capture client / underlying camera."""

    @abstractmethod
    def capture_step(
        self,
        scan_id: str,
        step_index: int,
        row: int,
        col: int,
        bucket: str,
        object_key: str,
        output_dir: str,
    ) -> CaptureOutcome:
        """Capture and persist one step image, returning success=True/False."""

    @abstractmethod
    def health_check(self) -> CaptureHealth:
        """Check readiness of capture pipeline."""

    @abstractmethod
    def close(self) -> None:
        """Release client resources."""


class GrpcCaptureClient(CaptureClient):
    """Calls standalone gRPC Capture Service which grabs camera frame and uploads to MinIO."""

    def __init__(
        self,
        target: str = "127.0.0.1:50051",
        timeout_seconds: float = 15.0,
        channel: grpc.Channel | None = None,
    ) -> None:
        self.target = target
        self.timeout_seconds = timeout_seconds
        self._owns_channel = channel is None
        self._channel = channel
        self._stub: capture_pb2_grpc.CaptureServiceStub | None = None

    def open(self) -> None:
        if self._channel is None:
            self._channel = grpc.insecure_channel(self.target)
        self._stub = capture_pb2_grpc.CaptureServiceStub(self._channel)

    def _get_stub(self) -> capture_pb2_grpc.CaptureServiceStub:
        if self._stub is None:
            self.open()
        assert self._stub is not None
        return self._stub

    def capture_step(
        self,
        scan_id: str,
        step_index: int,
        row: int,
        col: int,
        bucket: str,
        object_key: str,
        output_dir: str,
    ) -> CaptureOutcome:
        stub = self._get_stub()
        request = capture_pb2.CaptureRequest(
            scan_id=scan_id,
            step_index=step_index,
            row=row,
            col=col,
            bucket=bucket,
            object_key=object_key,
        )
        try:
            response = stub.CaptureAndUpload(request, timeout=self.timeout_seconds)
        except grpc.RpcError as exc:
            detail = exc.details() if hasattr(exc, "details") else str(exc)
            code = exc.code().name if hasattr(exc, "code") and exc.code() else "RPC_ERROR"
            return CaptureOutcome(
                success=False,
                bucket=bucket,
                object_key=object_key,
                error=f"gRPC {code} from {self.target}: {detail}",
            )

        if not response.success:
            return CaptureOutcome(
                success=False,
                bucket=response.bucket or bucket,
                object_key=response.object_key or object_key,
                error=response.error_message or "Capture Service returned success=False",
            )

        final_bucket = response.bucket or bucket
        final_key = response.object_key or object_key
        return CaptureOutcome(
            success=True,
            bucket=final_bucket,
            object_key=final_key,
            size_bytes=response.size_bytes,
            etag=response.etag or None,
            image_path=f"s3://{final_bucket}/{final_key}",
            mushroom_detected=response.mushroom_detected,
            detection_count=response.detection_count,
            timed_out=response.timed_out,
        )

    def health_check(self) -> CaptureHealth:
        stub = self._get_stub()
        try:
            res = stub.HealthCheck(
                capture_pb2.HealthCheckRequest(),
                timeout=min(5.0, self.timeout_seconds),
            )
            return CaptureHealth(
                target=self.target,
                healthy=res.healthy,
                camera_ready=res.camera_ready,
                minio_ready=res.minio_ready,
                message=res.message,
            )
        except grpc.RpcError as exc:
            detail = exc.details() if hasattr(exc, "details") else str(exc)
            return CaptureHealth(
                target=self.target,
                healthy=False,
                camera_ready=False,
                minio_ready=False,
                message=f"gRPC unreachable at {self.target}: {detail}",
            )

    def close(self) -> None:
        if self._owns_channel and self._channel is not None:
            self._channel.close()
            self._channel = None
        self._stub = None


class MockGrpcCaptureClient(CaptureClient):
    """Dry-run simulator for gRPC Capture Service + MinIO (no live server required)."""

    def __init__(self, target: str = "dry-run://grpc") -> None:
        self.target = target
        from app.hardware.camera import MockCameraCapture

        self._camera = MockCameraCapture()

    def open(self) -> None:
        self._camera.open()

    def capture_step(
        self,
        scan_id: str,
        step_index: int,
        row: int,
        col: int,
        bucket: str,
        object_key: str,
        output_dir: str,
    ) -> CaptureOutcome:
        label = f"{scan_id} | step {step_index} (r{row}, c{col})"
        jpeg_bytes = self._camera.capture_jpeg(flush_frames=0, label=label)
        etag = hashlib.md5(jpeg_bytes, usedforsecurity=False).hexdigest()
        return CaptureOutcome(
            success=True,
            bucket=bucket,
            object_key=object_key,
            size_bytes=len(jpeg_bytes),
            etag=etag,
            image_path=f"s3://{bucket}/{object_key}",
            mushroom_detected=True,
            detection_count=1,
            timed_out=False,
        )

    def health_check(self) -> CaptureHealth:
        return CaptureHealth(
            target=self.target,
            healthy=True,
            camera_ready=True,
            minio_ready=True,
            message="Dry-run gRPC capture simulator is ready",
        )

    def close(self) -> None:
        self._camera.close()


class LocalCaptureClient(CaptureClient):
    """Local camera -> disk JPEG fallback when `capture_mode='local'`."""

    def __init__(
        self,
        camera: CameraCapture,
        repository: ScanRepository,
        flush_frames: int = 4,
    ) -> None:
        self.camera = camera
        self.repository = repository
        self.flush_frames = flush_frames

    def open(self) -> None:
        self.camera.open()

    def capture_step(
        self,
        scan_id: str,
        step_index: int,
        row: int,
        col: int,
        bucket: str,
        object_key: str,
        output_dir: str,
    ) -> CaptureOutcome:
        label = f"{scan_id} | step {step_index} (r{row}, c{col})"
        filename = object_key.rsplit("/", 1)[-1]
        try:
            raw_frame = self.camera.grab_frame(label=label)
            jpeg_bytes = self.camera.encode_jpeg(raw_frame)
            saved_path = self.repository.save_image(output_dir, filename, jpeg_bytes)
            return CaptureOutcome(
                success=True,
                size_bytes=len(jpeg_bytes),
                image_path=saved_path,
            )
        except (CameraError, OSError) as exc:
            return CaptureOutcome(success=False, error=str(exc))

    def health_check(self) -> CaptureHealth:
        return CaptureHealth(
            target="local://opencv",
            healthy=True,
            camera_ready=True,
            minio_ready=False,
            message="Local camera mode active (MinIO disabled)",
        )

    def close(self) -> None:
        self.camera.close()
