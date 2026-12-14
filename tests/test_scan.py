"""Unit and API controller tests for automated mushroom rack scanning."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from threading import Event

import grpc
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import Settings
from app.dependencies import get_scan_service
from app.grpc.client.capture_client import GrpcCaptureClient
from app.grpc.generated import capture_pb2, capture_pb2_grpc
from app.hardware.camera import MockCameraCapture
from app.hardware.gantry import (
    DryRunGantryClient,
    Esp32WebGantryClient,
    GantryError,
    GrblSettings,
    compute_pull_off_machine_position,
    derive_ws_url,
    parse_grbl_settings,
    parse_grbl_status,
    resolve_base_url_ipv4,
)
from app.main import app
from app.models.scan import ScanStatus, ScanStepStatus
from app.repositories.scan_repository import ScanRepository
from app.schemas.scan import ScanStartRequest
from app.services.scan_service import ScanService, build_scan_plan


class _FakeCaptureServicer(capture_pb2_grpc.CaptureServiceServicer):
    """Self-contained gRPC CaptureService stub for testing mushroom_script independently."""

    def __init__(self, fail_steps: set[int] | None = None, fail_once_step: int | None = None):
        self.fail_steps = fail_steps or set()
        self.fail_once_step = fail_once_step
        self.calls_by_step: dict[int, int] = {}
        self.uploaded: dict[tuple[str, str], bytes] = {}
        self._cam = MockCameraCapture()
        self._cam.open()

    def HealthCheck(
        self,
        request: capture_pb2.HealthCheckRequest,
        context: grpc.ServicerContext,
    ) -> capture_pb2.HealthCheckResponse:
        return capture_pb2.HealthCheckResponse(
            healthy=True,
            camera_ready=True,
            minio_ready=True,
            message="Fake gRPC CaptureService healthy",
        )

    def CaptureAndUpload(
        self,
        request: capture_pb2.CaptureRequest,
        context: grpc.ServicerContext,
    ) -> capture_pb2.CaptureResponse:
        step = request.step_index
        self.calls_by_step[step] = self.calls_by_step.get(step, 0) + 1
        bucket = request.bucket or "mushroom-images"
        key = request.object_key or f"{request.scan_id}/step{step:02d}_r{request.row}_c{request.col}.jpg"

        if step in self.fail_steps or (
            self.fail_once_step == step and self.calls_by_step[step] == 1
        ):
            return capture_pb2.CaptureResponse(
                success=False,
                bucket=bucket,
                object_key=key,
                error_message="Temporary RTSP frame glitch",
            )

        data = self._cam.capture_jpeg(flush_frames=0, label=f"{request.scan_id} step {step}")
        self.uploaded[(bucket, key)] = data
        etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
        return capture_pb2.CaptureResponse(
            success=True,
            bucket=bucket,
            object_key=key,
            size_bytes=len(data),
            etag=etag,
        )


def test_build_scan_plan_3x5_serpentine_coordinates() -> None:
    plan = build_scan_plan(rows=3, cols=5, step_x_cm=17.0, step_y_cm=17.0)
    assert len(plan) == 15

    # Bottom row is row=3 (rows numbered top-down: 1=highest, 3=lowest), cols right-to-left (1..5)
    bottom_row = plan[0:5]
    assert [(w.row, w.col) for w in bottom_row] == [(3, 1), (3, 2), (3, 3), (3, 4), (3, 5)]
    assert [(w.move_dx_cm, w.move_dy_cm) for w in bottom_row] == [
        (0.0, 0.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
    ]

    middle_row = plan[5:10]
    assert [(w.row, w.col) for w in middle_row] == [(2, 5), (2, 4), (2, 3), (2, 2), (2, 1)]
    assert [(w.move_dx_cm, w.move_dy_cm) for w in middle_row] == [
        (0.0, 17.0),
        (17.0, 0.0),
        (17.0, 0.0),
        (17.0, 0.0),
        (17.0, 0.0),
    ]

    top_row = plan[10:15]
    assert [(w.row, w.col) for w in top_row] == [(1, 1), (1, 2), (1, 3), (1, 4), (1, 5)]
    assert [(w.move_dx_cm, w.move_dy_cm) for w in top_row] == [
        (0.0, 17.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
        (-17.0, 0.0),
    ]


def test_build_scan_plan_2x5_with_start_y_offset() -> None:
    plan = build_scan_plan(
        rows=2,
        cols=5,
        step_x_cm=16.5,
        step_y_cm=19.5,
        start_y_cm=19.5,
    )
    assert len(plan) == 10

    # First scanned row (lower of top 2) is row=2; cols right-to-left (1..5)
    first_pass = plan[0:5]
    assert [(w.row, w.col) for w in first_pass] == [(2, 1), (2, 2), (2, 3), (2, 4), (2, 5)]
    assert [(w.move_dx_cm, w.move_dy_cm) for w in first_pass] == [
        (0.0, 19.5),
        (-16.5, 0.0),
        (-16.5, 0.0),
        (-16.5, 0.0),
        (-16.5, 0.0),
    ]
    assert [w.y_cm for w in first_pass] == [19.5] * 5

    # Second scanned row (highest/top row) is row=1; serpentine left-to-right (5..1)
    second_pass = plan[5:10]
    assert [(w.row, w.col) for w in second_pass] == [(1, 5), (1, 4), (1, 3), (1, 2), (1, 1)]
    assert [(w.move_dx_cm, w.move_dy_cm) for w in second_pass] == [
        (0.0, 19.5),
        (16.5, 0.0),
        (16.5, 0.0),
        (16.5, 0.0),
        (16.5, 0.0),
    ]
    assert [w.y_cm for w in second_pass] == [39.0] * 5


def test_scan_service_executes_top_two_rows_with_start_y_and_checks_y_travel(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        scan_save_dir=str(tmp_path),
        esp32_dry_run=True,
        scan_capture_mode="local",
        scan_rows=2,
        scan_cols=5,
        scan_step_x_cm=16.5,
        scan_step_y_cm=19.5,
        scan_start_y_cm=19.5,
    )
    service = ScanService(repository=ScanRepository(), settings=settings)

    session = service.run_scan_sync(ScanStartRequest(settle_seconds=0.0))

    assert session.status == ScanStatus.COMPLETED
    assert session.total_steps == 10
    assert session.start_y_cm == 19.5
    assert session.commands_sent == [
        "$H",
        "$J=G91 G21 Y195.000 F1800",
        "$J=G91 G21 X-165.000 F35000",
        "$J=G91 G21 X-165.000 F35000",
        "$J=G91 G21 X-165.000 F35000",
        "$J=G91 G21 X-165.000 F35000",
        "$J=G91 G21 Y195.000 F1800",
        "$J=G91 G21 X165.000 F35000",
        "$J=G91 G21 X165.000 F35000",
        "$J=G91 G21 X165.000 F35000",
        "$J=G91 G21 X165.000 F35000",
        "$J=G53 G90 G21 X-7.000 Y7.000 F1800",
    ]

    # Exceeding $131 (550mm) when start_y_cm is included should be blocked before moving
    over_limit = service.run_scan_sync(
        ScanStartRequest(rows=2, cols=5, step_y_cm=19.5, start_y_cm=36.0, settle_seconds=0.0)
    )
    assert over_limit.status == ScanStatus.FAILED
    assert over_limit.error is not None and "$131" in over_limit.error
    assert over_limit.commands_sent == []


def test_scan_service_executes_full_3x5_local_mode_and_pull_off_return(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        scan_save_dir=str(tmp_path),
        esp32_dry_run=True,
        scan_capture_mode="local",
        scan_step_x_cm=17.0,
        scan_step_y_cm=17.0,
    )
    service = ScanService(repository=ScanRepository(), settings=settings)

    session = service.run_scan_sync(ScanStartRequest(settle_seconds=0.0))

    assert session.status == ScanStatus.COMPLETED
    assert session.total_steps == 15
    assert session.current_step == 15
    assert len(session.steps) == 15
    assert all(step.status == ScanStepStatus.CAPTURED for step in session.steps)

    expected_commands = [
        "$H",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 Y170.000 F1800",
        "$J=G91 G21 X170.000 F35000",
        "$J=G91 G21 X170.000 F35000",
        "$J=G91 G21 X170.000 F35000",
        "$J=G91 G21 X170.000 F35000",
        "$J=G91 G21 Y170.000 F1800",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G91 G21 X-170.000 F35000",
        "$J=G53 G90 G21 X-7.000 Y7.000 F4024",
    ]
    assert session.commands_sent == expected_commands
    assert session.commands_sent.count("$H") == 1
    assert all("Z" not in cmd for cmd in session.commands_sent)

    output_dir = Path(session.output_dir)
    assert (output_dir / "manifest.json").is_file()
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "COMPLETED"
    assert len(manifest["steps"]) == 15

    for step in session.steps:
        assert step.image_path is not None
        with Image.open(Path(step.image_path)) as img:
            assert img.format == "JPEG"


def test_scan_service_allows_config_override(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, scan_save_dir=str(tmp_path), esp32_dry_run=True)
    service = ScanService(repository=ScanRepository(), settings=settings)

    session = service.run_scan_sync(
        ScanStartRequest(
            rows=2,
            cols=3,
            step_x_cm=12.5,
            step_y_cm=20.0,
            settle_seconds=0.0,
            feed_rate_mm_min=2400,
        )
    )

    assert session.status == ScanStatus.COMPLETED
    assert len(session.steps) == 6
    assert session.commands_sent == [
        "$H",
        "$J=G91 G21 X-125.000 F2400",
        "$J=G91 G21 X-125.000 F2400",
        "$J=G91 G21 Y200.000 F1800",
        "$J=G91 G21 X125.000 F2400",
        "$J=G91 G21 X125.000 F2400",
        "$J=G53 G90 G21 X-7.000 Y7.000 F1800",
    ]


def test_esp32_web_client_http_endpoints_and_status_polling() -> None:
    recorded_urls: list[tuple[str, dict[str, str]]] = []
    status_responses = iter(
        [
            "<Home|MPos:0.000,0.000,0.000|FS:0,0>",
            "<Idle|MPos:0.000,0.000,0.000|FS:0,0>",
            "<Jog|MPos:-50.000,0.000,0.000|FS:3000,0>",
            "<Idle|MPos:-170.000,0.000,0.000|FS:0,0>",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        recorded_urls.append((request.url.path, params))
        if params.get("commandText") == "?":
            return httpx.Response(200, text=next(status_responses))
        return httpx.Response(200, text="ok")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    gantry = Esp32WebGantryClient(
        base_url="http://192.168.4.1",
        poll_interval_seconds=0.01,
        client=http_client,
    )
    try:
        gantry.hard_home()
        gantry.wait_until_idle(timeout_seconds=2.0)
        gantry.move_relative(dx_mm=-170.0, dy_mm=0.0, feed_rate_mm_min=3000)
        gantry.wait_until_idle(timeout_seconds=2.0)
    finally:
        http_client.close()

    assert recorded_urls[0] == ("/command", {"commandText": "$H", "PAGEID": "0"})
    assert recorded_urls[1] == ("/command", {"commandText": "?", "PAGEID": "0"})
    assert recorded_urls[2] == ("/command", {"commandText": "?", "PAGEID": "0"})
    assert recorded_urls[3] == (
        "/command",
        {"commandText": "$J=G91 G21 X-170.000 F3000", "PAGEID": "0"},
    )


def test_esp32_web_client_raises_on_alarm_and_handles_ok_only_fallback() -> None:
    assert parse_grbl_status("<Idle|MPos:0,0,0>").state == "Idle"
    assert parse_grbl_status("ok").state is None

    alarm_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="<Alarm|MPos:0,0,0|Pn:X>")
        )
    )
    gantry_alarm = Esp32WebGantryClient(
        base_url="http://192.168.4.1",
        poll_interval_seconds=0.01,
        client=alarm_client,
    )
    with pytest.raises(GantryError, match="Alarm"):
        gantry_alarm.wait_until_idle(timeout_seconds=1.0)
    alarm_client.close()

    ok_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))
    )
    gantry_fallback = Esp32WebGantryClient(
        base_url="http://192.168.4.1",
        poll_interval_seconds=0.01,
        client=ok_client,
    )
    gantry_fallback.wait_until_idle(timeout_seconds=1.0, fallback_wait_seconds=0.01)
    ok_client.close()


def test_scan_api_controller_lifecycle_conflict_and_cancel(
    client: TestClient, tmp_path: Path
) -> None:
    settings = Settings(_env_file=None, scan_save_dir=str(tmp_path), esp32_dry_run=True)
    scan_service = ScanService(repository=ScanRepository(), settings=settings)
    app.dependency_overrides[get_scan_service] = lambda: scan_service

    start_res = client.post(
        "/api/v1/scans/start",
        json={"rows": 3, "cols": 5, "step_x_cm": 17.0, "step_y_cm": 17.0, "settle_seconds": 0.0},
    )
    assert start_res.status_code == 202, start_res.text
    scan_id = start_res.json()["scan_id"]
    scan_service.wait_for_active(timeout=5.0)

    detail_res = client.get(f"/api/v1/scans/{scan_id}")
    assert detail_res.status_code == 200
    body = detail_res.json()
    assert body["status"] == "COMPLETED"
    assert body["current_step"] == 15
    assert len(body["steps"]) == 15

    current_res = client.get("/api/v1/scans/current")
    assert current_res.status_code == 200
    assert current_res.json()["scan_id"] == scan_id

    list_res = client.get("/api/v1/scans")
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1

    assert client.get("/api/v1/scans/nonexistent").status_code == 404

    step_gate = Event()
    release_gate = Event()

    class BlockingCamera(MockCameraCapture):
        def capture_jpeg(self, flush_frames: int = 4, label: str = "") -> bytes:
            step_gate.set()
            release_gate.wait(timeout=3.0)
            return super().capture_jpeg(flush_frames=flush_frames, label=label)

    slow_service = ScanService(
        repository=ScanRepository(),
        settings=settings,
        gantry_factory=lambda cfg: DryRunGantryClient(),
        camera_factory=lambda cfg: BlockingCamera(),
    )
    app.dependency_overrides[get_scan_service] = lambda: slow_service

    r1 = client.post("/api/v1/scans/start", json={"rows": 2, "cols": 2, "settle_seconds": 0.0})
    assert r1.status_code == 202
    active_id = r1.json()["scan_id"]
    assert step_gate.wait(timeout=2.0)

    r2 = client.post("/api/v1/scans/start", json={"rows": 2, "cols": 2, "settle_seconds": 0.0})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "SCAN_ALREADY_RUNNING"

    cancel_res = client.post(f"/api/v1/scans/{active_id}/cancel")
    assert cancel_res.status_code == 200
    release_gate.set()
    slow_service.wait_for_active(timeout=5.0)

    final_res = client.get(f"/api/v1/scans/{active_id}").json()
    assert final_res["status"] == "CANCELLED"
    assert final_res["commands_sent"][-1].startswith("$J=G53 G90 G21 X-7.000 Y7.000 ")
    assert final_res["commands_sent"].count("$H") == 1

    settings_res = client.get("/api/v1/scans/esp32-settings")
    assert settings_res.status_code == 200
    settings_body = settings_res.json()
    assert settings_body["x_max_rate_mm_min"] == 35000.0
    assert settings_body["y_max_rate_mm_min"] == 1800.0
    assert settings_body["pull_off_position_mm"] == {"x": -7.0, "y": 7.0}

    health_res = client.get("/api/v1/scans/capture-health")
    assert health_res.status_code == 200
    assert health_res.json()["healthy"] is True


def test_parse_real_mks_dlc32_grbl_settings_and_websocket_channel() -> None:
    assert derive_ws_url("http://mks_grbl.local/", 81) == "ws://mks_grbl.local:81/"

    sample_dump = (
        "ACTIVE_ID:0$0=10\r\n"
        "$21=1\r\n$22=1\r\n$27=7.000\r\n"
        "$100=80.000\r\n$101=400.000\r\n"
        "$110=35000.000\r\n$111=1800.000\r\n"
        "$120=400.000\r\n$121=600.000\r\n"
        "$130=800.000\r\n$131=550.000\r\nok\r\n"
    )
    parsed = parse_grbl_settings(sample_dump)
    assert parsed.x_max_rate_mm_min == 35000.0
    assert parsed.y_max_rate_mm_min == 1800.0
    assert parsed.x_max_travel_mm == 800.0
    assert parsed.y_max_travel_mm == 550.0
    assert parsed.homing_dir_mask is None
    assert parsed.homing_pull_off_mm == 7.0

    class FakeWebSocket:
        def __init__(self) -> None:
            self.inbox: Queue[bytes | str] = Queue()
            self.inbox.put("CURRENT_ID:3")
            self.closed = False

        def recv(self, timeout: float = 0.2) -> bytes | str:
            if self.closed:
                raise RuntimeError("closed")
            try:
                return self.inbox.get(timeout=timeout)
            except Empty as exc:
                raise TimeoutError from exc

        def close(self) -> None:
            self.closed = True

    fake_ws = FakeWebSocket()
    seen_page_ids: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        cmd = request.url.params.get("commandText")
        seen_page_ids.append(request.url.params.get("PAGEID", ""))
        if cmd == "$$":
            fake_ws.inbox.put(sample_dump.encode("utf-8"))
        elif cmd == "?":
            fake_ws.inbox.put(b"<Idle|MPos:-7.000,7.000,0.000|FS:0,0|Pn:P>\r\n")
        return httpx.Response(200, text="")

    http_client = httpx.Client(transport=httpx.MockTransport(http_handler))
    gantry = Esp32WebGantryClient(
        base_url="http://mks_grbl.local",
        use_websocket=True,
        poll_interval_seconds=0.01,
        client=http_client,
        ws_connector=lambda url, open_timeout=5.0: fake_ws,
    )
    try:
        grbl = gantry.get_settings()
        assert grbl is not None
        assert grbl.x_max_travel_mm == 800.0

        live_status = gantry.query_status()
        assert live_status.state == "Idle"
        assert live_status.mpos_x == -7.0
        assert live_status.mpos_y == 7.0
        assert seen_page_ids == ["3", "3"]
    finally:
        gantry.close()
        http_client.close()


def test_scan_service_blocks_when_exceeding_esp32_max_travel(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, scan_save_dir=str(tmp_path), esp32_dry_run=True)
    service = ScanService(repository=ScanRepository(), settings=settings)

    session = service.run_scan_sync(
        ScanStartRequest(rows=3, cols=5, step_x_cm=25.0, step_y_cm=17.0, settle_seconds=0.0)
    )
    assert session.status == ScanStatus.FAILED
    assert session.error is not None
    assert "$130" in session.error
    assert session.commands_sent == []


def test_pull_off_return_tracks_custom_dollar27_and_web_speeds(tmp_path: Path) -> None:
    custom_grbl = GrblSettings(
        raw={23: 2.0, 27: 10.0, 110: 20000.0, 111: 1500.0, 130: 800.0, 131: 550.0},
        x_max_rate_mm_min=20000.0,
        y_max_rate_mm_min=1500.0,
        x_max_travel_mm=800.0,
        y_max_travel_mm=550.0,
        homing_dir_mask=2,
        homing_pull_off_mm=10.0,
    )
    assert compute_pull_off_machine_position(custom_grbl) == (-10.0, 10.0)

    settings = Settings(_env_file=None, scan_save_dir=str(tmp_path), esp32_dry_run=True)
    service = ScanService(
        repository=ScanRepository(),
        settings=settings,
        gantry_factory=lambda cfg: DryRunGantryClient(simulated_settings=custom_grbl),
    )

    session = service.run_scan_sync(
        ScanStartRequest(rows=3, cols=2, step_x_cm=10.0, step_y_cm=10.0, settle_seconds=0.0)
    )
    assert session.status == ScanStatus.COMPLETED
    assert session.commands_sent[0] == "$H"
    assert session.commands_sent[1] == "$J=G91 G21 X-100.000 F20000"
    assert session.commands_sent[2] == "$J=G91 G21 Y100.000 F1500"
    assert session.commands_sent[-1].startswith("$J=G53 G90 G21 X-10.000 Y10.000 F")
    assert session.commands_sent.count("$H") == 1


def test_resolve_base_url_ipv4() -> None:
    calls: list[str] = []

    def fake_resolver(host: str) -> str:
        calls.append(host)
        return "192.168.1.55"

    assert (
        resolve_base_url_ipv4("http://mks_grbl.local/", resolver=fake_resolver)
        == "http://192.168.1.55"
    )
    assert (
        resolve_base_url_ipv4("http://192.168.4.1/", resolver=fake_resolver)
        == "http://192.168.4.1"
    )
    assert calls == ["mks_grbl.local"]


def test_async_encode_and_save_does_not_block_next_gantry_move(tmp_path: Path) -> None:
    moved_to_step2 = Event()

    class TrackingGantry(DryRunGantryClient):
        def move_relative(
            self,
            dx_mm: float = 0.0,
            dy_mm: float = 0.0,
            feed_rate_mm_min: int = 3000,
        ) -> None:
            super().move_relative(dx_mm=dx_mm, dy_mm=dy_mm, feed_rate_mm_min=feed_rate_mm_min)
            moved_to_step2.set()

    class SlowEncodeCamera(MockCameraCapture):
        def grab_frame(self, label: str = "") -> str:
            return label

        def encode_jpeg(self, frame: object) -> bytes:
            assert moved_to_step2.wait(timeout=2.0)
            return self.capture_jpeg(flush_frames=0, label=str(frame))

    settings = Settings(_env_file=None, scan_save_dir=str(tmp_path), esp32_dry_run=True)
    service = ScanService(
        repository=ScanRepository(),
        settings=settings,
        gantry_factory=lambda cfg: TrackingGantry(),
        camera_factory=lambda cfg: SlowEncodeCamera(),
    )

    session = service.run_scan_sync(
        ScanStartRequest(rows=1, cols=2, step_x_cm=10.0, step_y_cm=10.0, settle_seconds=0.0)
    )
    assert session.status == ScanStatus.COMPLETED
    assert len(session.steps) == 2


def test_grpc_capture_client_retry_continue_and_stop_policies(tmp_path: Path) -> None:
    servicer = _FakeCaptureServicer(fail_steps={2}, fail_once_step=1)
    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    capture_pb2_grpc.add_CaptureServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()

    try:
        settings = Settings(
            _env_file=None,
            scan_save_dir=str(tmp_path),
            esp32_dry_run=True,
            scan_capture_mode="grpc",
            capture_grpc_target=f"127.0.0.1:{port}",
            minio_bucket="mushroom-images",
        )
        service = ScanService(
            repository=ScanRepository(),
            settings=settings,
            capture_client_factory=lambda cfg: GrpcCaptureClient(target=cfg.capture_grpc_target),
        )

        health = service.get_capture_health(dry_run=False)
        assert health.healthy is True

        # Policy A: continue -> step 1 retries once and succeeds, step 2 fails, step 3 succeeds
        s_continue = service.run_scan_sync(
            ScanStartRequest(
                rows=1,
                cols=3,
                step_x_cm=10.0,
                settle_seconds=0.0,
                capture_max_retries=2,
                on_capture_error="continue",
            )
        )
        assert s_continue.status == ScanStatus.COMPLETED
        assert len(s_continue.steps) == 3
        assert s_continue.steps[0].status == ScanStepStatus.CAPTURED
        assert s_continue.steps[0].attempts == 2
        assert s_continue.steps[1].status == ScanStepStatus.FAILED
        assert s_continue.steps[1].attempts == 3
        assert s_continue.steps[2].status == ScanStepStatus.CAPTURED
        assert s_continue.commands_sent[-1].startswith("$J=G53 G90 G21 X-7.000 Y7.000 ")

        # Policy B: stop -> aborts at step 2, still returns to $27 pull-off, marks FAILED
        servicer.calls_by_step.clear()
        s_stop = service.run_scan_sync(
            ScanStartRequest(
                rows=1,
                cols=3,
                step_x_cm=10.0,
                settle_seconds=0.0,
                capture_max_retries=1,
                on_capture_error="stop",
            )
        )
        assert s_stop.status == ScanStatus.FAILED
        assert s_stop.error is not None and "Step 2" in s_stop.error
        assert len(s_stop.steps) == 2
        assert s_stop.steps[1].status == ScanStepStatus.FAILED
        assert s_stop.steps[1].attempts == 2
        assert s_stop.commands_sent[-1].startswith("$J=G53 G90 G21 X-7.000 Y7.000 ")
    finally:
        server.stop(grace=1.0)
