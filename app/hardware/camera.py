"""Camera capture adapters for optional local fallback mode (OpenCV background grabber + mock)."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from io import BytesIO
from threading import Event, Lock, Thread
from types import TracebackType
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw

logger = logging.getLogger(__name__)


class CameraError(RuntimeError):
    """Raised when camera initialization or frame capture fails."""


class CameraCapture(ABC):
    """Abstract camera interface splitting instant frame grab from CPU-bound JPEG encoding."""

    @abstractmethod
    def open(self) -> None:
        """Open camera stream."""

    def grab_frame(self, label: str = "") -> Any:
        """Grab the latest raw frame quickly (<few ms) without blocking on disk I/O."""
        return self.capture_jpeg(flush_frames=0, label=label)

    def encode_jpeg(self, frame: Any) -> bytes:
        """Encode a grabbed raw frame into JPEG bytes (safe to run in a background worker)."""
        if isinstance(frame, (bytes, bytearray)):
            return bytes(frame)
        raise CameraError(f"Unsupported frame type for JPEG encoding: {type(frame).__name__}")

    @abstractmethod
    def capture_jpeg(self, flush_frames: int = 4, label: str = "") -> bytes:
        """Capture and encode a fresh JPEG image synchronously."""

    @abstractmethod
    def close(self) -> None:
        """Release camera resources."""

    def __enter__(self) -> CameraCapture:
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class OpenCVCameraCapture(CameraCapture):
    """Background-grabbing OpenCV camera so `grab_frame()` returns the freshest frame in ~1-2ms."""

    def __init__(self, source: str = "0", jpeg_quality: int = 92) -> None:
        self.source = source
        self.jpeg_quality = jpeg_quality
        self._cap: cv2.VideoCapture | None = None
        self._frame_lock = Lock()
        self._has_frame = Event()
        self._stop_event = Event()
        self._latest_frame: np.ndarray | None = None
        self._last_error: str | None = None
        self._reader_thread: Thread | None = None

    def open(self) -> None:
        parsed_source: int | str = int(self.source) if self.source.isdigit() else self.source
        cap = cv2.VideoCapture(parsed_source)
        if not cap.isOpened():
            cap.release()
            raise CameraError(f"Could not open camera source: {self.source}")

        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        ok, initial_frame = cap.read()
        if not ok or initial_frame is None:
            cap.release()
            raise CameraError(f"Failed to read initial frame from camera source '{self.source}'")

        self._cap = cap
        self._latest_frame = initial_frame
        self._last_error = None
        self._has_frame.set()
        self._stop_event.clear()

        self._reader_thread = Thread(
            target=self._read_loop,
            name="camera-frame-grabber",
            daemon=True,
        )
        self._reader_thread.start()

    def _read_loop(self) -> None:
        consecutive_failures = 0
        while not self._stop_event.is_set():
            cap = self._cap
            if cap is None:
                break
            ok, frame = cap.read()
            if ok and frame is not None:
                consecutive_failures = 0
                with self._frame_lock:
                    self._latest_frame = frame
                    self._last_error = None
                self._has_frame.set()
            else:
                consecutive_failures += 1
                if consecutive_failures >= 15:
                    with self._frame_lock:
                        self._last_error = (
                            f"Lost frame stream from camera source '{self.source}'"
                        )
                    logger.warning(
                        "Camera source '%s' failed %d consecutive reads",
                        self.source,
                        consecutive_failures,
                    )
                time.sleep(0.02)

    def grab_frame(self, label: str = "") -> np.ndarray:
        if self._cap is None or not self._cap.isOpened():
            raise CameraError("Camera is not opened")
        if not self._has_frame.wait(timeout=1.5):
            raise CameraError(f"Timed out waiting for frame from camera source '{self.source}'")
        with self._frame_lock:
            if self._last_error is not None:
                raise CameraError(self._last_error)
            if self._latest_frame is None:
                raise CameraError(f"No frame available from camera source '{self.source}'")
            return self._latest_frame.copy()

    def encode_jpeg(self, frame: Any) -> bytes:
        if isinstance(frame, (bytes, bytearray)):
            return bytes(frame)
        encoded_ok, buffer = cv2.imencode(
            ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality]
        )
        if not encoded_ok:
            raise CameraError("Failed to encode captured frame as JPEG")
        return buffer.tobytes()

    def capture_jpeg(self, flush_frames: int = 4, label: str = "") -> bytes:
        frame = self.grab_frame(label=label)
        return self.encode_jpeg(frame)

    def close(self) -> None:
        self._stop_event.set()
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=1.5)
            self._reader_thread = None
        if self._cap is not None:
            self._cap.release()
            self._cap = None
        with self._frame_lock:
            self._latest_frame = None
        self._has_frame.clear()


class MockCameraCapture(CameraCapture):
    """Generate lightweight JPEG test frames for dry-run verification and unit tests."""

    def __init__(self, width: int = 640, height: int = 480) -> None:
        self.width = width
        self.height = height
        self._opened = False
        self._counter = 0

    def open(self) -> None:
        self._opened = True

    def capture_jpeg(self, flush_frames: int = 4, label: str = "") -> bytes:
        if not self._opened:
            raise CameraError("Mock camera is not opened")
        self._counter += 1
        img = Image.new("RGB", (self.width, self.height), color=(42, 64, 48))
        draw = ImageDraw.Draw(img)
        text = label or f"DRY-RUN FRAME #{self._counter}"
        draw.text((24, 24), text, fill=(240, 240, 240))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=88)
        return buf.getvalue()

    def close(self) -> None:
        self._opened = False
