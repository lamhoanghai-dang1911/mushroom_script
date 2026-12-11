"""HTTP Controller for automated mushroom rack scanning."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, status

from app.core.security import require_write_api_key
from app.dependencies import get_scan_service
from app.schemas.scan import (
    CaptureHealthRead,
    Esp32SettingsRead,
    ScanJobPage,
    ScanJobRead,
    ScanStartRequest,
)
from app.services.scan_service import ScanService

router = APIRouter(prefix="/scans", tags=["Rack Scanner"])
Service = Annotated[ScanService, Depends(get_scan_service)]


@router.post(
    "/start",
    response_model=ScanJobRead,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_write_api_key)],
)
def start_scan(
    service: Service,
    payload: Annotated[ScanStartRequest | None, Body()] = None,
) -> ScanJobRead:
    return ScanJobRead.model_validate(service.start_scan(payload))


@router.get("", response_model=ScanJobPage)
def list_scans(
    service: Service,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 10,
) -> ScanJobPage:
    return service.list_page(page, size)


@router.get("/current", response_model=ScanJobRead)
def get_current_scan(service: Service) -> ScanJobRead:
    return ScanJobRead.model_validate(service.get_current())


@router.get("/esp32-settings", response_model=Esp32SettingsRead)
def get_esp32_settings(
    service: Service,
    esp32_base_url: Annotated[str | None, Query()] = None,
    dry_run: Annotated[bool | None, Query()] = None,
) -> Esp32SettingsRead:
    return service.get_esp32_settings(esp32_base_url=esp32_base_url, dry_run=dry_run)


@router.get("/capture-health", response_model=CaptureHealthRead)
def get_capture_health(
    service: Service,
    capture_grpc_target: Annotated[str | None, Query()] = None,
    dry_run: Annotated[bool | None, Query()] = None,
) -> CaptureHealthRead:
    return service.get_capture_health(
        capture_grpc_target=capture_grpc_target,
        dry_run=dry_run,
    )


@router.get("/{scan_id}", response_model=ScanJobRead)
def get_scan(scan_id: str, service: Service) -> ScanJobRead:
    return ScanJobRead.model_validate(service.get(scan_id))


@router.post(
    "/{scan_id}/cancel",
    response_model=ScanJobRead,
    dependencies=[Depends(require_write_api_key)],
)
def cancel_scan(scan_id: str, service: Service) -> ScanJobRead:
    return ScanJobRead.model_validate(service.cancel(scan_id))
