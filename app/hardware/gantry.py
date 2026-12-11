"""ESP32-WEB (Grbl_ESP32 / MKS DLC32) gantry controller (HTTP + WebSocket port 81) & simulator."""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import socket
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Event, Lock, Thread
from typing import Any, Literal
from urllib.parse import urlparse, urlunparse

import httpx

logger = logging.getLogger(__name__)

_GRBL_STATUS_PATTERN = re.compile(r"<([A-Za-z]+)(?:[:|]([^>]*))?>")
_GRBL_MPOS_PATTERN = re.compile(
    r"MPos:([-+]?\d+(?:\.\d+)?),([-+]?\d+(?:\.\d+)?),([-+]?\d+(?:\.\d+)?)"
)
_GRBL_SETTING_PATTERN = re.compile(r"\$(\d+)=([-+]?\d+(?:\.\d+)?)")
_CURRENT_ID_PATTERN = re.compile(r"CURRENT_ID:(\d+)")

MoveMode = Literal["jog", "gcode"]
WsConnector = Callable[..., Any]


class GantryError(RuntimeError):
    """Raised when gantry communication, motion, or homing fails."""


@dataclass(frozen=True)
class GantryStatus:
    state: str | None
    raw: str
    mpos_x: float | None = None
    mpos_y: float | None = None


@dataclass(frozen=True)
class GrblSettings:
    """Parsed subset of GRBL `$$` settings relevant to XY mushroom rack scanning."""

    raw: dict[int, float] = field(default_factory=dict)
    x_steps_per_mm: float | None = None
    y_steps_per_mm: float | None = None
    x_max_rate_mm_min: float | None = None
    y_max_rate_mm_min: float | None = None
    x_accel_mm_s2: float | None = None
    y_accel_mm_s2: float | None = None
    x_max_travel_mm: float | None = None
    y_max_travel_mm: float | None = None
    hard_limits_enabled: bool | None = None
    homing_enabled: bool | None = None
    homing_dir_mask: int | None = None
    homing_pull_off_mm: float | None = None


def resolve_base_url_ipv4(
    base_url: str,
    resolver: Callable[[str], str] = socket.gethostbyname,
) -> str:
    """Resolve `.local` / DNS hostname to IPv4 once so Windows mDNS doesn't stall every request."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    host = parsed.hostname
    if not host:
        return cleaned
    try:
        ipaddress.ip_address(host)
        return cleaned
    except ValueError:
        pass
    try:
        ipv4 = resolver(host)
    except OSError as exc:
        logger.debug("Could not pre-resolve host %s to IPv4 (%s); keeping hostname.", host, exc)
        return cleaned
    netloc = f"{ipv4}:{parsed.port}" if parsed.port is not None else ipv4
    resolved = urlunparse(parsed._replace(netloc=netloc)).rstrip("/")
    logger.info("Resolved ESP32 host %s -> %s (eliminates repeated mDNS lookups)", host, ipv4)
    return resolved


def derive_ws_url(base_url: str, ws_port: int = 81) -> str:
    """Build MKS DLC32 WebSocket URL (`ws://<host>:81/`) from HTTP base URL."""
    parsed = urlparse(base_url.strip())
    scheme = "wss" if parsed.scheme == "https" else "ws"
    host = parsed.hostname or base_url.replace("http://", "").replace("https://", "").split("/")[0]
    return f"{scheme}://{host}:{ws_port}/"


def parse_grbl_status(response_text: str) -> GantryStatus:
    """Extract GRBL state (Idle, Run, Jog, Home, Alarm, ...) and MPos from a `?` response."""
    text = (response_text or "").strip()
    matches = list(_GRBL_STATUS_PATTERN.finditer(text))
    if not matches:
        return GantryStatus(state=None, raw=text)

    last = matches[-1]
    state = last.group(1)
    body = last.group(2) or ""
    mpos_x: float | None = None
    mpos_y: float | None = None
    mpos_match = _GRBL_MPOS_PATTERN.search(body)
    if mpos_match:
        mpos_x = float(mpos_match.group(1))
        mpos_y = float(mpos_match.group(2))
    return GantryStatus(state=state, raw=last.group(0), mpos_x=mpos_x, mpos_y=mpos_y)


def parse_grbl_settings(response_text: str) -> GrblSettings:
    """Parse GRBL `$$` output (`$110=35000.000`, `$130=800.000`, ...) even if glued to headers."""
    raw: dict[int, float] = {}
    for match in _GRBL_SETTING_PATTERN.finditer(response_text or ""):
        raw[int(match.group(1))] = float(match.group(2))

    return GrblSettings(
        raw=raw,
        x_steps_per_mm=raw.get(100),
        y_steps_per_mm=raw.get(101),
        x_max_rate_mm_min=raw.get(110),
        y_max_rate_mm_min=raw.get(111),
        x_accel_mm_s2=raw.get(120),
        y_accel_mm_s2=raw.get(121),
        x_max_travel_mm=raw.get(130),
        y_max_travel_mm=raw.get(131),
        hard_limits_enabled=(bool(int(raw[21])) if 21 in raw else None),
        homing_enabled=(bool(int(raw[22])) if 22 in raw else None),
        homing_dir_mask=(int(raw[23]) if 23 in raw else None),
        homing_pull_off_mm=raw.get(27),
    )


def compute_pull_off_machine_position(grbl: GrblSettings | None) -> tuple[float, float] | None:
    """Derive post-homing machine position (MX, MY) in mm from GRBL `$27` and `$23`."""
    if grbl is None or grbl.homing_pull_off_mm is None:
        return None
    pull_off = abs(float(grbl.homing_pull_off_mm))
    mask = grbl.homing_dir_mask if grbl.homing_dir_mask is not None else 2
    target_x = round(pull_off if (mask & 1) else -pull_off, 3)
    target_y = round(pull_off if (mask & 2) else -pull_off, 3)
    return (target_x, target_y)


def format_machine_move_command(
    x_mm: float | None = None,
    y_mm: float | None = None,
    feed_rate_mm_min: int = 3000,
    move_mode: MoveMode = "jog",
) -> list[str]:
    """Build XY-only machine-coordinate (`G53 G90`) move command(s) in mm (no Z axis)."""
    axis_parts: list[str] = []
    if x_mm is not None:
        axis_parts.append(f"X{x_mm:.3f}")
    if y_mm is not None:
        axis_parts.append(f"Y{y_mm:.3f}")
    if not axis_parts:
        return []

    axes_clause = " ".join(axis_parts)
    if move_mode == "jog":
        return [f"$J=G53 G90 G21 {axes_clause} F{feed_rate_mm_min}"]
    return ["G21", "G90", f"G53 G1 {axes_clause} F{feed_rate_mm_min}"]


def format_relative_move_command(
    dx_mm: float = 0.0,
    dy_mm: float = 0.0,
    feed_rate_mm_min: int = 3000,
    move_mode: MoveMode = "jog",
) -> list[str]:
    """Build XY-only relative movement command(s) in millimeters (Z axis is never used)."""
    axis_parts: list[str] = []
    if abs(dx_mm) > 1e-6:
        axis_parts.append(f"X{dx_mm:.3f}")
    if abs(dy_mm) > 1e-6:
        axis_parts.append(f"Y{dy_mm:.3f}")
    if not axis_parts:
        return []

    axes_clause = " ".join(axis_parts)
    if move_mode == "jog":
        return [f"$J=G91 G21 {axes_clause} F{feed_rate_mm_min}"]
    return ["G21", "G91", f"G1 {axes_clause} F{feed_rate_mm_min}", "G90"]


def estimate_move_duration_seconds(
    distance_mm: float,
    feed_rate_mm_min: int,
) -> float:
    """Estimate conservative fallback wait time for a 1-axis move."""
    speed_mm_per_sec = max(1.0, feed_rate_mm_min / 60.0)
    return abs(distance_mm) / speed_mm_per_sec + 0.8


def estimate_diagonal_move_duration_seconds(
    dx_mm: float,
    dy_mm: float,
    feed_rate_mm_min: int,
    x_max_rate_mm_min: float | None = None,
    y_max_rate_mm_min: float | None = None,
) -> float:
    """Estimate duration of a simultaneous XY linear move respecting per-axis GRBL limits."""
    dist = math.hypot(dx_mm, dy_mm)
    if dist <= 1e-6:
        return 0.0
    effective_rate = float(feed_rate_mm_min)
    if abs(dx_mm) > 1e-6 and x_max_rate_mm_min is not None and x_max_rate_mm_min > 0:
        effective_rate = min(effective_rate, x_max_rate_mm_min * dist / abs(dx_mm))
    if abs(dy_mm) > 1e-6 and y_max_rate_mm_min is not None and y_max_rate_mm_min > 0:
        effective_rate = min(effective_rate, y_max_rate_mm_min * dist / abs(dy_mm))
    return dist / max(1.0, effective_rate / 60.0) + 1.0


def sleep_interruptible(seconds: float, cancel_event: Event | None = None) -> bool:
    """Sleep up to `seconds`, waking early if `cancel_event` is set. Returns True if cancelled."""
    if seconds <= 0:
        return bool(cancel_event and cancel_event.is_set())
    if cancel_event is None:
        time.sleep(seconds)
        return False
    return cancel_event.wait(timeout=seconds)


def _decode_ws_frame(frame: bytes | str) -> str:
    if isinstance(frame, bytes):
        return frame.decode("utf-8", errors="ignore")
    return str(frame)


class _Esp32WebSocketChannel:
    """Background sync WebSocket reader for MKS DLC32 telemetry (`<Idle|...>`, `$$`, `CURRENT_ID`)."""

    def __init__(
        self,
        ws_url: str,
        open_timeout: float = 5.0,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.open_timeout = open_timeout
        self._ws_connector = ws_connector
        self._ws: Any = None
        self._stop = Event()
        self._reader_thread: Thread | None = None
        self._chunks: Queue[str] = Queue()
        self._status_lock = Lock()
        self._status_event = Event()
        self._latest_status: GantryStatus | None = None
        self.page_id: int | None = None

    def connect(self) -> None:
        connector = self._ws_connector
        if connector is None:
            from websockets.sync.client import connect as ws_connect

            connector = ws_connect
        self._ws = connector(self.ws_url, open_timeout=self.open_timeout)

        try:
            first_frame = self._ws.recv(timeout=1.5)
            first_text = _decode_ws_frame(first_frame)
            match = _CURRENT_ID_PATTERN.search(first_text)
            if match:
                self.page_id = int(match.group(1))
            self._handle_text(first_text)
        except TimeoutError:
            pass

        self._reader_thread = Thread(
            target=self._read_loop,
            name="esp32-ws-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def _handle_text(self, text: str) -> None:
        if not text:
            return
        match = _CURRENT_ID_PATTERN.search(text)
        if match and self.page_id is None:
            self.page_id = int(match.group(1))

        status = parse_grbl_status(text)
        if status.state is not None:
            with self._status_lock:
                self._latest_status = status
            self._status_event.set()
        self._chunks.put(text)

    def _read_loop(self) -> None:
        while not self._stop.is_set() and self._ws is not None:
            try:
                frame = self._ws.recv(timeout=0.2)
            except TimeoutError:
                continue
            except Exception as exc:
                if not self._stop.is_set():
                    logger.debug("ESP32 WebSocket reader stopped: %s", exc)
                break
            self._handle_text(_decode_ws_frame(frame))

    def clear_status_signal(self) -> None:
        self._status_event.clear()

    def wait_for_status(self, timeout: float = 0.35) -> GantryStatus | None:
        if self._status_event.wait(timeout=timeout):
            with self._status_lock:
                return self._latest_status
        return None

    def drain_chunks(self) -> None:
        while True:
            try:
                self._chunks.get_nowait()
            except Empty:
                return

    def collect_until_ok(self, timeout: float = 2.5) -> str:
        deadline = time.monotonic() + timeout
        collected: list[str] = []
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                chunk = self._chunks.get(timeout=min(0.2, remaining))
            except Empty:
                continue
            collected.append(chunk)
            joined = "".join(collected)
            if re.search(r"(?:^|\r|\n)ok(?:\r|\n|$)", joined):
                return joined
        return "".join(collected)

    def close(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=1.0)
            self._reader_thread = None


class GantryController(ABC):
    """Hardware abstraction for 2-axis (X/Y) gantry movement."""

    @abstractmethod
    def hard_home(self) -> None:
        """Trigger Hard Home (`$H`) using limit switches."""

    @abstractmethod
    def move_relative(
        self,
        dx_mm: float = 0.0,
        dy_mm: float = 0.0,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        """Move relative along X and/or Y in millimeters."""

    @abstractmethod
    def move_to_machine_position(
        self,
        x_mm: float | None = None,
        y_mm: float | None = None,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        """Move directly to absolute machine coordinates (`G53 G90`) in millimeters."""

    @abstractmethod
    def query_status(self) -> GantryStatus:
        """Query current GRBL controller status (`?`)."""

    @abstractmethod
    def get_settings(self) -> GrblSettings | None:
        """Read GRBL firmware settings (`$$`) when supported by the controller."""

    @abstractmethod
    def wait_until_idle(
        self,
        timeout_seconds: float = 60.0,
        fallback_wait_seconds: float = 0.0,
        cancel_event: Event | None = None,
    ) -> None:
        """Block until controller reaches Idle state (or safe fallback duration)."""

    @abstractmethod
    def emergency_stop(self) -> None:
        """Send feed-hold / jog-cancel to halt motion immediately."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying transport resources."""


class Esp32WebGantryClient(GantryController):
    """HTTP + WebSocket client for ESP32-WEB (`/command?commandText=...&PAGEID=<id>` + ws:81)."""

    def __init__(
        self,
        base_url: str,
        command_path: str = "/command",
        page_id: int = 0,
        ws_port: int = 81,
        use_websocket: bool | None = None,
        move_mode: MoveMode = "jog",
        request_timeout_seconds: float = 10.0,
        poll_interval_seconds: float = 0.10,
        client: httpx.Client | None = None,
        ws_connector: WsConnector | None = None,
    ) -> None:
        raw_base_url = base_url.rstrip("/")
        self.base_url = resolve_base_url_ipv4(raw_base_url) if client is None else raw_base_url
        self.command_path = (
            command_path if command_path.startswith("/") else f"/{command_path}"
        )
        self.page_id = page_id
        self.ws_port = ws_port
        self.use_websocket = (
            (client is None or ws_connector is not None)
            if use_websocket is None
            else use_websocket
        )
        self.move_mode: MoveMode = move_mode
        self.request_timeout_seconds = request_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=request_timeout_seconds)
        self._ws_connector = ws_connector
        self._ws_channel: _Esp32WebSocketChannel | None = None
        self._ws_attempted = False

    def _ensure_ws(self) -> _Esp32WebSocketChannel | None:
        if not self.use_websocket:
            return None
        if self._ws_channel is not None:
            return self._ws_channel
        if self._ws_attempted:
            return None

        self._ws_attempted = True
        ws_url = derive_ws_url(self.base_url, self.ws_port)
        channel = _Esp32WebSocketChannel(
            ws_url=ws_url,
            open_timeout=min(5.0, self.request_timeout_seconds),
            ws_connector=self._ws_connector,
        )
        try:
            channel.connect()
            if channel.page_id is not None:
                self.page_id = channel.page_id
            self._ws_channel = channel
            logger.info(
                "Connected to ESP32-WEB WebSocket %s (PAGEID=%d)",
                ws_url,
                self.page_id,
            )
            return channel
        except Exception as exc:
            logger.warning(
                "Could not connect to ESP32-WEB WebSocket %s (%s); falling back to HTTP-only mode.",
                ws_url,
                exc,
            )
            channel.close()
            return None

    def _send_command(self, command_text: str) -> str:
        url = f"{self.base_url}{self.command_path}"
        try:
            response = self._client.get(
                url,
                params={"commandText": command_text, "PAGEID": str(self.page_id)},
                timeout=self.request_timeout_seconds,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise GantryError(
                f"Failed to send ESP32 command '{command_text}' to {url}: {exc}"
            ) from exc
        return response.text

    def hard_home(self) -> None:
        self._ensure_ws()
        logger.info("Sending Hard Home ($H) to ESP32-WEB at %s", self.base_url)
        self._send_command("$H")

    def move_relative(
        self,
        dx_mm: float = 0.0,
        dy_mm: float = 0.0,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        self._ensure_ws()
        commands = format_relative_move_command(
            dx_mm=dx_mm,
            dy_mm=dy_mm,
            feed_rate_mm_min=feed_rate_mm_min,
            move_mode=self.move_mode,
        )
        for cmd in commands:
            logger.debug("Sending ESP32 move command: %s", cmd)
            self._send_command(cmd)

    def move_to_machine_position(
        self,
        x_mm: float | None = None,
        y_mm: float | None = None,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        self._ensure_ws()
        commands = format_machine_move_command(
            x_mm=x_mm,
            y_mm=y_mm,
            feed_rate_mm_min=feed_rate_mm_min,
            move_mode=self.move_mode,
        )
        for cmd in commands:
            logger.info("Sending ESP32 machine-coordinate move: %s", cmd)
            self._send_command(cmd)

    def query_status(self) -> GantryStatus:
        ws = self._ensure_ws()
        if ws is not None:
            ws.clear_status_signal()
        raw_http = self._send_command("?")
        http_status = parse_grbl_status(raw_http)
        if http_status.state is not None:
            return http_status
        if ws is not None:
            ws_status = ws.wait_for_status(timeout=0.35)
            if ws_status is not None:
                return ws_status
        return http_status

    def get_settings(self) -> GrblSettings | None:
        ws = self._ensure_ws()
        if ws is not None:
            ws.drain_chunks()
        raw_http = self._send_command("$$")
        http_parsed = parse_grbl_settings(raw_http)
        if http_parsed.raw:
            return http_parsed
        if ws is not None:
            ws_text = ws.collect_until_ok(timeout=2.5)
            ws_parsed = parse_grbl_settings(ws_text)
            if ws_parsed.raw:
                return ws_parsed
        return None

    def wait_until_idle(
        self,
        timeout_seconds: float = 60.0,
        fallback_wait_seconds: float = 0.0,
        cancel_event: Event | None = None,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        unparsed_polls = 0

        if sleep_interruptible(min(0.08, self.poll_interval_seconds), cancel_event):
            return

        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                return
            status = self.query_status()
            if status.state is not None:
                unparsed_polls = 0
                lowered = status.state.lower()
                if lowered == "alarm":
                    raise GantryError(f"ESP32 controller entered Alarm state: {status.raw}")
                if lowered == "idle":
                    return
            else:
                unparsed_polls += 1
                if unparsed_polls >= 2:
                    logger.warning(
                        "ESP32 '?' response did not contain GRBL state (raw=%r); "
                        "falling back to timed wait %.2fs.",
                        status.raw,
                        fallback_wait_seconds,
                    )
                    sleep_interruptible(fallback_wait_seconds, cancel_event)
                    return

            if sleep_interruptible(self.poll_interval_seconds, cancel_event):
                return

        raise GantryError(
            f"Timed out after {timeout_seconds:.1f}s waiting for ESP32 gantry to become Idle"
        )

    def emergency_stop(self) -> None:
        try:
            self._send_command("!")
        except GantryError as exc:
            logger.warning("Emergency stop command failed: %s", exc)

    def close(self) -> None:
        if self._ws_channel is not None:
            self._ws_channel.close()
            self._ws_channel = None
        if self._owns_client:
            self._client.close()


class DryRunGantryClient(GantryController):
    """In-memory gantry simulator for safe testing without physical hardware."""

    def __init__(
        self,
        move_mode: MoveMode = "jog",
        simulated_settings: GrblSettings | None = None,
    ) -> None:
        self.move_mode: MoveMode = move_mode
        self.x_mm: float = 0.0
        self.y_mm: float = 0.0
        self.command_log: list[str] = []
        self.stopped: bool = False
        self._settings = simulated_settings or GrblSettings(
            raw={
                21: 1.0,
                22: 1.0,
                23: 2.0,
                27: 7.0,
                100: 80.0,
                101: 400.0,
                110: 35000.0,
                111: 1800.0,
                120: 400.0,
                121: 600.0,
                130: 800.0,
                131: 550.0,
            },
            x_steps_per_mm=80.0,
            y_steps_per_mm=400.0,
            x_max_rate_mm_min=35000.0,
            y_max_rate_mm_min=1800.0,
            x_accel_mm_s2=400.0,
            y_accel_mm_s2=600.0,
            x_max_travel_mm=800.0,
            y_max_travel_mm=550.0,
            hard_limits_enabled=True,
            homing_enabled=True,
            homing_dir_mask=2,
            homing_pull_off_mm=7.0,
        )

    def hard_home(self) -> None:
        pull_off_pos = compute_pull_off_machine_position(self._settings)
        if pull_off_pos is not None:
            self.x_mm, self.y_mm = pull_off_pos
        else:
            self.x_mm, self.y_mm = 0.0, 0.0
        self.command_log.append("$H")
        logger.info("[DRY-RUN] Hard Home ($H) -> MPos X=%.1fmm, Y=%.1fmm", self.x_mm, self.y_mm)

    def move_relative(
        self,
        dx_mm: float = 0.0,
        dy_mm: float = 0.0,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        commands = format_relative_move_command(
            dx_mm=dx_mm,
            dy_mm=dy_mm,
            feed_rate_mm_min=feed_rate_mm_min,
            move_mode=self.move_mode,
        )
        self.x_mm = round(self.x_mm + dx_mm, 3)
        self.y_mm = round(self.y_mm + dy_mm, 3)
        self.command_log.extend(commands)
        logger.info(
            "[DRY-RUN] Move dx=%.1fmm dy=%.1fmm F%d -> MPos X=%.1fmm, Y=%.1fmm",
            dx_mm,
            dy_mm,
            feed_rate_mm_min,
            self.x_mm,
            self.y_mm,
        )

    def move_to_machine_position(
        self,
        x_mm: float | None = None,
        y_mm: float | None = None,
        feed_rate_mm_min: int = 3000,
    ) -> None:
        commands = format_machine_move_command(
            x_mm=x_mm,
            y_mm=y_mm,
            feed_rate_mm_min=feed_rate_mm_min,
            move_mode=self.move_mode,
        )
        if x_mm is not None:
            self.x_mm = round(x_mm, 3)
        if y_mm is not None:
            self.y_mm = round(y_mm, 3)
        self.command_log.extend(commands)
        logger.info(
            "[DRY-RUN] Return G53 X=%s Y=%s F%d -> MPos X=%.1fmm, Y=%.1fmm",
            f"{x_mm:.1f}" if x_mm is not None else "-",
            f"{y_mm:.1f}" if y_mm is not None else "-",
            feed_rate_mm_min,
            self.x_mm,
            self.y_mm,
        )

    def query_status(self) -> GantryStatus:
        raw = f"<Idle|MPos:{self.x_mm:.3f},{self.y_mm:.3f},0.000>"
        return GantryStatus(state="Idle", raw=raw, mpos_x=self.x_mm, mpos_y=self.y_mm)

    def get_settings(self) -> GrblSettings | None:
        return self._settings

    def wait_until_idle(
        self,
        timeout_seconds: float = 60.0,
        fallback_wait_seconds: float = 0.0,
        cancel_event: Event | None = None,
    ) -> None:
        return None

    def emergency_stop(self) -> None:
        self.stopped = True
        self.command_log.append("!")

    def close(self) -> None:
        return None
