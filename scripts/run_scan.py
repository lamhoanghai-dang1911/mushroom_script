"""CLI runner for the automated mushroom rack scanning workflow.

Examples:
    # Dry-run test (no ESP32 or gRPC server required):
    python scripts/run_scan.py --dry-run --settle 0.1

    # Run against real ESP32-WEB controller & gRPC Capture Service (in mushroom_AI):
    python scripts/run_scan.py --esp32-url http://mks_grbl.local --grpc-target 127.0.0.1:50051
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import configure_logging  # noqa: E402
from app.repositories.scan_repository import ScanRepository  # noqa: E402
from app.schemas.scan import ScanStartRequest  # noqa: E402
from app.services.scan_service import ScanService  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automated 3x5 serpentine mushroom rack scanner (ESP32-WEB + gRPC Capture)"
    )
    parser.add_argument("--esp32-url", type=str, default=None, help="ESP32-WEB base URL")
    parser.add_argument("--camera", type=str, default=None, help="Local camera index or RTSP URL")
    parser.add_argument("--rows", type=int, default=None, help="Number of rack rows (default: 3)")
    parser.add_argument("--cols", type=int, default=None, help="Bags per row (default: 5)")
    parser.add_argument(
        "--step-x",
        type=float,
        default=None,
        help="Horizontal step in cm between adjacent bags (default: 16.5)",
    )
    parser.add_argument(
        "--step-y",
        type=float,
        default=None,
        help="Vertical step in cm between rows (default: 17.0)",
    )
    parser.add_argument(
        "--start-y",
        type=float,
        default=None,
        help="Initial vertical offset in cm from Home before Row 1 (default: 0.0)",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=None,
        help="Pause duration in seconds before each photo (default: 1.0)",
    )
    parser.add_argument(
        "--feed-rate",
        type=int,
        default=None,
        help="Optional override feed rate in mm/min for both axes (default: ESP32 $110/$111)",
    )
    parser.add_argument(
        "--feed-x",
        type=int,
        default=None,
        help="Optional X-axis feed rate override in mm/min",
    )
    parser.add_argument(
        "--feed-y",
        type=int,
        default=None,
        help="Optional Y-axis feed rate override in mm/min",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Base output directory for scan manifest (default: captures)",
    )
    parser.add_argument(
        "--capture-mode",
        choices=("grpc", "local"),
        default=None,
        help="Capture mode: 'grpc' (Capture Service -> MinIO) or 'local' (disk)",
    )
    parser.add_argument(
        "--grpc-target",
        type=str,
        default=None,
        help="gRPC target of Capture Service (default: 127.0.0.1:50051)",
    )
    parser.add_argument(
        "--bucket",
        type=str,
        default=None,
        help="MinIO bucket override (default: mushroom-images)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=None,
        help="Retry count when capture returns False (default: 2)",
    )
    parser.add_argument(
        "--on-error",
        choices=("continue", "stop"),
        default=None,
        help="Behavior when capture still returns False after retries ('continue' or 'stop')",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate gantry and capture service without connecting to real hardware",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = get_settings()
    configure_logging(settings.log_level)
    logger = logging.getLogger(__name__)

    payload = ScanStartRequest(
        rows=args.rows,
        cols=args.cols,
        step_x_cm=args.step_x,
        step_y_cm=args.step_y,
        start_y_cm=args.start_y,
        settle_seconds=args.settle,
        feed_rate_mm_min=args.feed_rate,
        feed_x_mm_min=args.feed_x,
        feed_y_mm_min=args.feed_y,
        esp32_base_url=args.esp32_url,
        camera_source=args.camera,
        output_dir=args.output_dir,
        capture_mode=args.capture_mode,
        capture_grpc_target=args.grpc_target,
        bucket=args.bucket,
        capture_max_retries=args.retries,
        on_capture_error=args.on_error,
        dry_run=True if args.dry_run else None,
    )

    service = ScanService(repository=ScanRepository(), settings=settings)
    logger.info("Starting mushroom rack scan workflow...")
    session = service.run_scan_sync(payload)

    captured_count = sum(1 for s in session.steps if s.status.value == "CAPTURED")
    failed_count = sum(1 for s in session.steps if s.status.value == "FAILED")

    print(f"\n=== Scan Summary ({session.scan_id}) ===")
    print(f"Status:       {session.status.value}")
    print(
        f"Capture mode: {session.capture_mode} "
        f"(retries={session.capture_max_retries}, on_error={session.on_capture_error})"
    )
    print(f"Grid:         {session.rows} rows x {session.cols} cols ({session.total_steps} steps)")
    print(
        f"Step size:    X={session.step_x_cm} cm, Y={session.step_y_cm} cm "
        f"(start_y={session.start_y_cm} cm)"
    )
    print(f"Settle time:  {session.settle_seconds} s")
    print(f"Output dir:   {session.output_dir}")
    print(f"Captured:     {captured_count}/{session.total_steps} (failed: {failed_count})")
    print(f"Commands:     {len(session.commands_sent)} G-code commands")
    if session.error:
        print(f"Error:        {session.error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
