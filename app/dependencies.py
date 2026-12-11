"""Composition root for route dependencies."""

from fastapi import Request

from app.core.config import get_settings
from app.repositories.scan_repository import ScanRepository
from app.services.scan_service import ScanService


def get_scan_service(request: Request) -> ScanService:
    service = getattr(request.app.state, "scan_service", None)
    if service is None:
        settings = get_settings()
        service = ScanService(repository=ScanRepository(), settings=settings)
        request.app.state.scan_service = service
    return service
